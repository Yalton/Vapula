package scheduler

import (
	"cmp"
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A repair the watcher started merges its own pull request where the setting
// names the repository; every other job keeps the repository's own rule.
func TestAWatchersRepairMergesItsOwnPullRequest(t *testing.T) {
	const pr, noKey, owner = `{"git_authority":{"merge":"pr"}}`, `{"types":["web-service"]}`, `{"git_authority":{"merge":"owner"}}`
	const agent = `{"git_authority":{"merge":"agent"}}`
	type c struct {
		name, fleet, payload, integration string
		ci                                adapters.CIState
		noCI, unlisted, delisted, noCheck bool
		reviewStops, noRef                bool
		branchFleet                       string // what the job left in its checkout
		merges                            int
	}
	const mark = `{"red_repair":true}`
	ok := adapters.CISuccess
	for _, tc := range []c{
		{name: "pr merges", fleet: pr, payload: mark, ci: ok, merges: 1},
		{name: "no merge key merges", fleet: noKey, payload: mark, ci: ok, merges: 1},
		{name: "no .fleet.json merges", payload: mark, ci: ok, merges: 1},
		{name: "no test command merges", payload: mark, ci: ok, noCheck: true, merges: 1},
		{name: "owner waits", fleet: owner, payload: mark, ci: ok},
		{name: "the job cannot drop \"owner\"", fleet: owner, branchFleet: pr, payload: mark, ci: ok},
		{name: "unreadable .fleet.json waits", fleet: "{", payload: mark, ci: ok},
		{name: "a main branch that cannot be read waits", fleet: pr, payload: mark, ci: ok, noRef: true},
		{name: "no check at all waits", payload: mark, noCI: true, ci: adapters.CINone},
		{name: "a check that never appears waits", payload: mark, ci: adapters.CINone},
		{name: "a red check is not merged", payload: mark, ci: adapters.CIFailure},
		{name: "review not passed", payload: mark, ci: ok, reviewStops: true},
		{name: "not named in the setting", fleet: agent, payload: mark, ci: ok, unlisted: true},
		{name: "taken out of the setting while waiting", fleet: agent, payload: mark, ci: ok, delisted: true},
		{name: "not into the main branch", fleet: agent, payload: mark, integration: "next", ci: ok},
		{name: "an ordinary job in a pr repository", fleet: pr, payload: `{}`, ci: ok},
		{name: "an instruction that names the mark", fleet: pr, payload: `{"instruction":"\"red_repair\":true"}`, ci: ok},
	} {
		t.Run(tc.name, func(t *testing.T) {
			forge := &fakePublishForge{hasCI: !tc.noCI, ciStates: []adapters.CIState{tc.ci}}
			asked := 0
			g := GitPipelineExecutor{Forge: forge, Driver: &ciDriver{}, CIPollInterval: time.Millisecond, CIWaitTimeout: time.Second, CIQueueTimeout: 50 * time.Millisecond,
				ReviewAgent: func(a string) string { return a },
				RepairListed: func(string) bool {
					asked++
					return !tc.unlisted && (!tc.delisted || asked == 1)
				}}
			vs := &verifySession{state: verifyPassed, repoDir: repoWithBaseFleet(t, tc.fleet), baseFleet: cmp.Or(tc.branchFleet, tc.fleet), baseCommand: []string{"true"},
				baseAuthority: ReadRepoPolicy([]byte(tc.fleet), func(string) bool { return false }).GitAuthority, integrationBranch: tc.integration}
			if tc.noRef {
				gitIn(t, vs.repoDir, "update-ref", "-d", "refs/remotes/origin/main")
			}
			if tc.noCheck {
				vs.baseCommand = nil
			}
			if tc.reviewStops {
				vs.review = func(context.Context, string) (ExecutionOutcome, bool) {
					return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseReviewChangesRequested}, true
				}
			}
			g.afterPROpened(context.Background(), &store.WorkItem{Repo: "org/r", PayloadJSON: tc.payload}, vs, vs.repoDir, "",
				"org", "r", "vapula/r-1", "main", "", adapters.PullRequest{Number: 7, HeadSHA: "abc"})
			if len(forge.mergeReqs) != tc.merges {
				t.Fatalf("merges = %d, want %d", len(forge.mergeReqs), tc.merges)
			}
		})
	}
}

// repoWithBaseFleet is a checkout whose origin/main holds fleet as .fleet.json.
func repoWithBaseFleet(t *testing.T, fleet string) string {
	dir := t.TempDir()
	gitIn(t, dir, "init", "-q", "-b", "main")
	if fleet != "" {
		if err := os.WriteFile(filepath.Join(dir, ".fleet.json"), []byte(fleet), 0o600); err != nil {
			t.Fatal(err)
		}
		gitIn(t, dir, "add", ".fleet.json")
	}
	gitIn(t, dir, "commit", "-q", "--allow-empty", "-m", "base")
	gitIn(t, dir, "update-ref", "refs/remotes/origin/main", "HEAD")
	return dir
}
