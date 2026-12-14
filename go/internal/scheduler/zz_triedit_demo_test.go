package scheduler

// This file is NOT committed. It exists only to produce the transcript for
// .fleet-evidence/tried-it.md: it runs the pre-flight access check end to end
// as a user would — through Scheduler.Tick for a real bead job, and through
// ExecuteWorkItem for a normal job — with real git, real ssh/curl probes.
// Docker cannot run in this environment (no daemon), so worker containers are
// the hostContainers stand-in every scheduler test here uses: commands run on
// the host. Everything else is the production code path.

import (
	"context"
	"fmt"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

func TestTriedItDemo(t *testing.T) {
	ctx := context.Background()

	fmt.Println("=== ENVIRONMENT ===")
	for _, c := range []struct {
		name string
		args []string
	}{
		{"git", []string{"--version"}}, {"ssh", []string{"-V"}}, {"curl", []string{"--version"}},
	} {
		out, err := exec.Command(c.name, c.args...).CombinedOutput()
		line := strings.SplitN(strings.TrimSpace(string(out)), "\n", 2)[0]
		if err != nil {
			line = "NOT AVAILABLE: " + err.Error()
		}
		fmt.Printf("%-6s %s\n", c.name, line)
	}
	out, err := exec.Command("docker", "info").CombinedOutput()
	fmt.Printf("docker  daemon available=%v (%s)\n", err == nil, strings.TrimSpace(string(out)))

	// ---- Demo A: the bead's own requirement -------------------------------
	// A job for a bead naming a host its worker cannot reach is refused in
	// under a minute with the reason, and the bead is labelled needs:owner.
	fmt.Println("\n=== DEMO A: bead job naming an unreachable SSH host (through Scheduler.Tick) ===")
	st := openTestStore(t)
	forgeRoot := newLocalForge(t)
	ctrs := newHostContainers()
	beads := &notingBeads{}
	jobsDir := t.TempDir()
	gA := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: &fakePublishForge{}, Containers: ctrs, JobsDir: jobsDir, Store: st}
	itemA := store.WorkItem{
		ID: "bead:org/r:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r", AgentID: "local",
		PayloadJSON: `{"database":"vap","title":"Restart the service","description":"ssh deploy@127.0.0.1:1 and restart the service, then verify it answers."}`,
	}
	if err := st.EnqueueWorkItem(ctx, itemA, time.Now()); err != nil {
		t.Fatal(err)
	}
	schedA := &Scheduler{OwnerID: "vapulad", Store: st, Beads: beads, Executor: gA,
		AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute}
	start := time.Now()
	if _, err := schedA.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	schedA.Wait()
	fmt.Printf("elapsed from Tick to refusal: %v\n", time.Since(start).Round(time.Millisecond))

	items, _ := st.ListWorkItemsByEpic(ctx, "")
	if len(items) != 1 {
		t.Fatalf("items = %+v", items)
	}
	gotA := items[0]
	fmt.Printf("work item: state=%q phase=%q error_kind=%q\n", gotA.State, gotA.Phase, gotA.ErrorKind)
	fmt.Printf("owner sees (thread reason / ErrorDetail):\n  %s\n", gotA.ErrorDetail)
	beads.mu.Lock()
	fmt.Printf("bead labels: %v\nbead notes:\n  %s\nbead released: %v\n", beads.labels["z-9"], strings.Join(beads.notes["z-9"], "\n  "), strings.Contains(strings.Join(beads.released, ","), "z-9"))
	beads.mu.Unlock()
	th, err := st.GetThread(ctx, store.BeadThreadID("z-9"))
	if err != nil || th == nil {
		t.Fatalf("thread: %v", err)
	}
	fmt.Printf("thread %s: state=%q\n  reason: %s\n", th.ID, th.State, th.Reason)
	ctrs.mu.Lock()
	fmt.Printf("containers removed: %v\n", ctrs.removed)
	ctrs.mu.Unlock()
	leftovers, _ := filepath.Glob(filepath.Join(jobsDir, "*"))
	fmt.Printf("job dirs left behind: %d\n", len(leftovers))

	// ---- Demo B: a job naming no system is not refused ----------------------
	// The full pipeline runs for real — clone from the local forge, push
	// pre-check, container start, agent run (fake driver), commit, branch
	// push — and merges. Nothing about the check slowed or blocked it.
	fmt.Println("\n=== DEMO B: a job naming no external system runs and merges ===")
	rootB, bareB := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	forgeB := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	dB := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	gB := GitPipelineExecutor{ForgeURL: rootB, Forge: forgeB, Driver: dB, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	start = time.Now()
	outB := gB.ExecuteWorkItem(ctx, &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add a summary command","description":"Add it."}`,
	})
	fmt.Printf("elapsed: %v\noutcome: final_state=%q phase=%q pr=%d\n", time.Since(start).Round(time.Millisecond), outB.FinalState, outB.Phase, outB.PRNumber)
	tree, _ := exec.Command("git", "-C", bareB, "ls-tree", "-r", "--name-only", "vapula/r-1").Output()
	fmt.Printf("branch vapula/r-1 published to the real forge: %s", tree)

	// ---- Demo C: a named system that is unreachable refuses before the agent -
	// Real curl probe against a hostname that does not resolve; the worker is
	// never started, so the driver record stays empty.
	fmt.Println("\n=== DEMO C: a job naming an unreachable Jenkins is refused before its worker starts ===")
	dC := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	ctrsC := newHostContainers()
	gC := GitPipelineExecutor{ForgeURL: rootB, Forge: forgeB, Driver: dC, Containers: ctrsC, JobsDir: t.TempDir()}
	outC := gC.ExecuteWorkItem(ctx, &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-2", SourceKind: "bead", ExternalID: "r-2", Repo: "org/r",
		PayloadJSON: `{"title":"Trigger the build","description":"The release runs on jenkins.example.invalid; trigger it after the fix."}`,
	})
	fmt.Printf("outcome: final_state=%q phase=%q error_kind=%q\n", outC.FinalState, outC.Phase, outC.ErrorKind)
	fmt.Printf("owner sees:\n  %s\n", outC.ErrorDetail)
	fmt.Printf("agent runs started: %d (want 0 — refused before the worker)\n", len(dC.runs))
	_ = harnesses.OutcomeCompleted // keep the import honest if ciDriver changes

	// Assertions, so a demo that quietly breaks fails loudly.
	if gotA.State != store.WorkStateBlocked || gotA.Phase != PhasePreflightDenied {
		t.Fatalf("demo A: %+v", gotA)
	}
	if labels := beads.labels["z-9"]; len(labels) != 1 || labels[0] != preflightOwnerLabel {
		t.Fatalf("demo A labels = %v", labels)
	}
	if outB.Phase != "merged" {
		t.Fatalf("demo B: %+v", outB)
	}
	if outC.FinalState != store.WorkStateBlocked || len(dC.runs) != 0 {
		t.Fatalf("demo C: %+v runs=%d", outC, len(dC.runs))
	}
	var _ adapters.PullRequest
}