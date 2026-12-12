package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

const fakeGoogleToken = "ya29.a0AfB_byC1234567890abcdefghijklmnop"

// A change that holds a credential is never pushed (vap-ygek.34).
func TestAChangeHoldingACredentialIsNotPublished(t *testing.T) {
	for name, files := range map[string]map[string]string{
		"google token in a source file": {"work.txt": "x\n", "config.py": "TOKEN = '" + fakeGoogleToken + "'\n"},
		"sign-in file":                  {"work.txt": "x\n", "backup/oauth_creds.json": "{}\n"},
	} {
		t.Run(name, func(t *testing.T) {
			root, bare := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
			pub := &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}
			g := GitPipelineExecutor{ForgeURL: root, Forge: &baseForge{fakePublishForge: pub},
				Driver: &ciDriver{files: map[string]map[string]string{"": files}}, Containers: newHostContainers(), JobsDir: t.TempDir()}
			out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
				ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
				PayloadJSON: `{"title":"Add work","description":"Add it."}`,
			})
			if out.FinalState != store.WorkStateNeedsOwner || out.Phase != "credential_check" || out.ErrorKind != "credential" {
				t.Fatalf("outcome = %+v; want needs_owner/credential_check", out)
			}
			if strings.Contains(out.ErrorDetail, fakeGoogleToken) {
				t.Fatal("the outcome repeats the secret")
			}
			if err := exec.Command("git", "-C", bare, "rev-parse", "--verify", "-q", "vapula/r-1").Run(); err == nil {
				t.Fatal("the branch was pushed")
			}
			if len(pub.prBodies) != 0 {
				t.Fatal("a PR was opened")
			}
		})
	}
}

// The job's own broker grant is a secret too; a repository's own .gemini
// config is not a credential path.
func TestStagedCredentialLeaksFindsTheGrantAndSparesRepoConfig(t *testing.T) {
	repo := t.TempDir()
	gitIn(t, repo, "init", "-q")
	gitIn(t, repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
	grant := "vgr_0123456789abcdef0123456789"
	_ = os.MkdirAll(filepath.Join(repo, ".gemini"), 0o755)
	_ = os.WriteFile(filepath.Join(repo, ".gemini", "settings.json"), []byte("{}\n"), 0o644)
	_ = os.WriteFile(filepath.Join(repo, "notes.md"), []byte("grant "+grant+"\n"), 0o644)
	gitIn(t, repo, "add", "-A")
	leaks, err := stagedCredentialLeaks(context.Background(), repo, []string{grant, ""})
	if err != nil || strings.Join(leaks, ",") != "notes.md" {
		t.Fatalf("leaks = %v, %v; want only notes.md", leaks, err)
	}
}
