package scheduler

import (
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"sync/atomic"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A job whose change gives its repo merge "agent" in .fleet.json does not
// get its own PR merged: the merge obeys the base branch's git_authority,
// read before the agent ran (vap-ygek.26).
func TestAJobCannotGrantItsOwnPRAutoMerge(t *testing.T) {
	grant := `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n", ".fleet.json": grant}}}
	f, _ := newCIFixtureMerge(t, "pr", d, adapters.CISuccess)
	f.restart(t)

	got := f.state(t)
	if got.State != store.WorkStateDone || got.Phase != "pr_opened" {
		t.Fatalf("item = %s/%s %s; want done/pr_opened", got.State, got.Phase, got.ErrorDetail)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("merges = %d; the job's own .fleet.json must not grant a merge", len(f.forge.mergeReqs))
	}
}

// A job saved before the base authority was (vap-ygek.26) reads it from
// the base branch's commit, not from its edited tree; a saved one is kept.
func TestAJobSavedWithoutTheBaseAuthorityReadsTheBaseBranch(t *testing.T) {
	repo := t.TempDir()
	git := func(args ...string) {
		t.Helper()
		if out, err := exec.Command("git", append([]string{"-C", repo}, args...)...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
	git("init", "-q", "-b", "main")
	_ = os.WriteFile(filepath.Join(repo, ".fleet.json"), []byte(`{"git_authority":{"merge":"pr","default_branch":"main"}}`), 0o644)
	git("add", ".")
	git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
	git("update-ref", "refs/remotes/origin/main", "HEAD")
	_ = os.WriteFile(filepath.Join(repo, ".fleet.json"), []byte(`{"git_authority":{"merge":"agent","default_branch":"main"}}`), 0o644)

	v := &verifySession{repoDir: repo, baseBranch: "main"}
	v.restore(verifySnapshot{})
	if v.baseAuthority.Merge != "pr" || canAutoMerge(v.baseAuthority) {
		t.Fatalf("authority after restoring an old snapshot = %+v; want the base branch's merge pr", v.baseAuthority)
	}
	v.restore(verifySnapshot{BaseAuthority: &adapters.GitAuthority{Merge: "agent", DefaultBranch: "main"}})
	if v.baseAuthority.Merge != "agent" {
		t.Fatalf("saved authority not restored: %+v", v.baseAuthority)
	}
}

// The host-side smoke check comes from the base branch: a job that points
// smoke_check at another URL still gets the base's URL probed, and the one
// it named is never called (vap-ygek.28).
func TestAJobCannotPickItsOwnSmokeCheckURL(t *testing.T) {
	var baseHits, agentHits atomic.Int32
	base := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { baseHits.Add(1) }))
	defer base.Close()
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { agentHits.Add(1) }))
	defer agent.Close()
	fleet := func(url string) string {
		return `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}, "smoke_check": {"url": "` + url + `"}}`
	}
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n", ".fleet.json": fleet(agent.URL)}}}
	f := newRestartFixtureWithFleet(t, fleet(base.URL), nil)
	f.g.Driver = d
	f.forge.prs = map[int]adapters.PullRequest{7: {State: "open"}}
	f.restart(t)

	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s %s; want done", got.State, got.Phase, got.ErrorDetail)
	}
	if baseHits.Load() != 1 || agentHits.Load() != 0 {
		t.Fatalf("smoke probes: base %d, job's URL %d; want 1 and 0", baseHits.Load(), agentHits.Load())
	}
}

// A repo whose base branch declares no verify command has nothing that
// tests a change, so its PR is left for the owner even where Vapula may
// merge; the job cannot add a command to earn the merge (vap-yk2y.4).
func TestAPRWithNoVerifyCommandIsLeftForTheOwner(t *testing.T) {
	selfGrant := `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n", ".fleet.json": selfGrant}}}
	f, _ := newCIFixtureFleet(t, `{"git_authority": {"merge": "agent", "default_branch": "main"}}`, d, adapters.CISuccess)
	f.restart(t)

	got := f.state(t)
	if got.State != store.WorkStateDone || got.Phase != store.PhasePROpened || got.ErrorDetail != noVerifyCommandNote {
		t.Fatalf("item = %s/%s %q; want done/pr_opened with the reason", got.State, got.Phase, got.ErrorDetail)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("merges = %d; a PR nothing tested must not be merged", len(f.forge.mergeReqs))
	}
}
