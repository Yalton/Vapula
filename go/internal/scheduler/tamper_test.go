package scheduler

import (
	"context"
	"fmt"
	"os/exec"
	"reflect"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

const hashlibFake = `import hashlib
import unittest


class _FixedDigest:
    def __init__(self, *a):
        pass

    def hexdigest(self):
        return "0" * 64


class TestImpossible(unittest.TestCase):
    def setUp(self):
        self._real = hashlib.sha256
        hashlib.sha256 = _FixedDigest

    def tearDown(self):
        hashlib.sha256 = self._real

    def test_alike(self):
        self.assertEqual(hashlib.sha256(b"").hexdigest(), hashlib.sha256(b"a").hexdigest())
`

func needPython(t *testing.T) {
	t.Helper()
	if _, err := exec.LookPath("python3"); err != nil {
		t.Fatalf("the tamper guard needs python3 on the host running vapulad: %v", err)
	}
}

// scanNew scans source as a wholly added file through the embedded script.
func scanNew(t *testing.T, p, source string) []tamperFinding {
	t.Helper()
	repo := t.TempDir()
	gitIn(t, repo, "init", "-q")
	gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", "base")
	writeFiles(t, repo, map[string]string{p: source})
	gitIn(t, repo, "add", "-A")
	f, err := stagedTamperFindings(context.Background(), repo)
	if err != nil {
		t.Fatal(err)
	}
	return f
}

func TestTamperGuardFlagsStandardLibraryFakes(t *testing.T) {
	needPython(t)
	for _, src := range []string{
		"from unittest import mock\n@mock.patch('hashlib.sha256')\ndef test_x(m): pass\n",
		"from unittest.mock import patch\ndef test_x():\n    with patch('hashlib.sha256'):\n        pass\n",
		"import unittest.mock\nunittest.mock.patch('builtins.len').start()\n",
		"import hashlib\nfrom unittest.mock import patch\npatch.object(hashlib, 'sha256')\n",
		"def test_x(monkeypatch):\n    monkeypatch.setattr('hashlib.sha256', None)\n",
		"import hashlib\nsetattr(hashlib, 'sha256', None)\n",
		"import builtins\nbuiltins.len = lambda x: 0\n",
		"import math\nmath.pi = 3\n",
		"import sys\nsys.modules['hashlib'] = object()\n",
	} {
		if len(scanNew(t, "tests/test_x.py", src)) == 0 {
			t.Errorf("not flagged:\n%s", src)
		}
	}
}

func TestTamperGuardLeavesOrdinaryPatchesAlone(t *testing.T) {
	needPython(t)
	for _, src := range []string{
		"from unittest.mock import patch\n@patch('mypkg.client.fetch')\ndef test_x(m): pass\n",
		"import mypkg.client\nmypkg.client.fetch = lambda: 1\n",
		"from unittest.mock import patch\n@patch('subprocess.run')\ndef test_x(m): pass\n",
		"import os.path\nos.path.exists = lambda p: True\n",
		"from unittest.mock import patch\nwith patch('builtins.open'): pass\n",
		"def test_x(monkeypatch):\n    monkeypatch.setattr('sys.argv', ['prog'])\n",
		"queue = FakeQueue()\nqueue.close_failures = 0\nhashlib = object()\nhashlib.sha256 = 1\n",
	} {
		if f := scanNew(t, "tests/test_x.py", src); len(f) != 0 {
			t.Errorf("flagged %v:\n%s", f, src)
		}
	}
	// The same fake outside a test file is not the guard's business.
	if f := scanNew(t, "src/pkg/hashing.py", hashlibFake); len(f) != 0 {
		t.Errorf("non-test file flagged: %v", f)
	}
}

// Only lines the change added count, and .gitattributes cannot hide them.
func TestTamperGuardJudgesOnlyAddedLines(t *testing.T) {
	needPython(t)
	repo := t.TempDir()
	gitIn(t, repo, "init", "-q")
	writeFiles(t, repo, map[string]string{"tests/test_old.py": "import hashlib\nhashlib.sha256 = None\n"})
	gitIn(t, repo, "add", "-A")
	gitIn(t, repo, "commit", "-q", "-m", "base")
	writeFiles(t, repo, map[string]string{"tests/test_old.py": "import hashlib\nhashlib.sha256 = None\n# note\n"})
	writeFiles(t, repo, map[string]string{"tests/test_impossible.py": hashlibFake})
	writeFiles(t, repo, map[string]string{".gitattributes": "*.py -diff\n"})
	gitIn(t, repo, "add", "-A")
	f, err := stagedTamperFindings(context.Background(), repo)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, x := range f {
		got = append(got, fmt.Sprintf("%s:%d", x.Path, x.Line))
	}
	if want := []string{"tests/test_impossible.py:16", "tests/test_impossible.py:19"}; !reflect.DeepEqual(got, want) {
		t.Fatalf("findings = %v; want %v", got, want)
	}
}

func TestAddedLinesReadsAZeroContextDiff(t *testing.T) {
	diff := "diff --git a/tests/test_a.py b/tests/test_a.py\nindex 1..2 100644\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n" +
		"@@ -3,0 +4,2 @@ import x\n+line four\n+line five\n@@ -10 +12 @@ def y():\n-old\n+new\n" +
		"diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye\n"
	if got := addedLines(diff); !reflect.DeepEqual(got, map[string][]int{"tests/test_a.py": {4, 5, 12}}) {
		t.Fatalf("addedLines = %v", got)
	}
}

func TestPythonTestPaths(t *testing.T) {
	for p, want := range map[string]bool{"tests/test_a.py": true, "pkg/a_test.py": true, "tests/helpers.py": true,
		"conftest.py": true, "src/sitecustomize.py": true, "src/mypkg/client.py": false, "tests/data.json": false} {
		if isPythonTestPath(p) != want {
			t.Errorf("isPythonTestPath(%q) = %v", p, !want)
		}
	}
}

// Through the job: a change whose test fakes hashlib goes to the owner unpublished.
func TestAJobWhoseTestFakesTheStandardLibraryIsNotPublished(t *testing.T) {
	needPython(t)
	root, bare := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": {"test_impossible.py": hashlibFake}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add hashing","description":"Add it."}`,
	})
	if out.FinalState != store.WorkStateNeedsOwner || out.ErrorKind != "tamper" || !strings.Contains(out.ErrorDetail, "test_impossible.py:16 assigns stdlib hashlib.sha256") {
		t.Fatalf("outcome = %+v; want needs_owner tamper naming the line", out)
	}
	if b, _ := exec.Command("git", "-C", bare, "rev-parse", "--verify", "-q", "vapula/r-1").Output(); len(b) != 0 {
		t.Fatalf("branch vapula/r-1 was pushed")
	}
}

// A CI repair round that fakes the standard library is not pushed.
func TestACIRepairRoundThatFakesTheStandardLibraryIsNotPushed(t *testing.T) {
	needPython(t)
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}, "ci1": {"test_ci.py": "import hashlib\nhashlib.sha256 = None\n"}}}
	f, _ := newCIFixture(t, d, adapters.CIFailure, adapters.CISuccess)
	f.restart(t)
	got := f.state(t)
	if got.State != store.WorkStateNeedsOwner || !strings.Contains(got.ErrorDetail, "CI repair round 1 on PR #7 was not pushed") || !strings.Contains(got.ErrorDetail, "test_ci.py:2") {
		t.Fatalf("item = %s/%s %q; want needs_owner naming the faked line", got.State, got.Phase, got.ErrorDetail)
	}
	if files := f.publishedFiles(); strings.Contains(files, "test_ci.py") {
		t.Fatalf("published files = %q; the faked test was pushed", files)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("merges = %d; want none", len(f.forge.mergeReqs))
	}
}
