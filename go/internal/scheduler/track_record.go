package scheduler

import (
	"context"
	"fmt"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// The fleet's track record (vap-dqju.10): each pull request a job opens is
// noted with the agent, model and last commit the fleet pushed; once it
// merges or closes it is settled with how the owner treated it, and GET
// /api/track-record counts the settled ones.

// noteFleetPull records the PR a job ended with, and the commit the fleet
// left on it.
func (g GitPipelineExecutor) noteFleetPull(ctx context.Context, item *store.WorkItem, js *jobState, dir string, out ExecutionOutcome) {
	if g.Store == nil || out.PRNumber <= 0 {
		return
	}
	repoDir := filepath.Join(dir, "repo")
	head, err := runGit(ctx, repoDir, "", "rev-parse", "HEAD")
	if err != nil {
		head = ""
	}
	tier := "frontier"
	if js.Provider == "" || js.Provider == "local" {
		tier = "local"
	}
	_ = g.Store.NoteFleetPull(ctx, store.FleetPull{
		Repo: item.Repo, Number: out.PRNumber, Source: pullSource(item), WorkRef: item.ID,
		Agent: item.AgentID, Model: js.Model, Tier: tier,
		LinesChanged: linesChanged(ctx, repoDir, js.BaseBranch),
		Evidence:     strings.TrimSpace(js.Verify.TriedIt) != "",
		FleetSHA:     head,
	}, time.Now())
}

func pullSource(item *store.WorkItem) string {
	switch item.SourceKind {
	case "bead", "walk":
		return "fleet-bead"
	case "direct":
		return "vapula-direct"
	}
	return item.SourceKind
}

// linesChanged is the lines the branch adds and removes against its base,
// or -1 when git cannot tell.
func linesChanged(ctx context.Context, repoDir, baseBranch string) int {
	if baseBranch == "" {
		return -1
	}
	out, err := runGit(ctx, repoDir, "", "diff", "--numstat", "origin/"+baseBranch+"...HEAD")
	if err != nil {
		return -1
	}
	total := 0
	for _, line := range strings.Split(out, "\n") {
		f := strings.Fields(line)
		if len(f) < 2 {
			continue
		}
		added, aerr := strconv.Atoi(f[0])
		removed, rerr := strconv.Atoi(f[1])
		if aerr == nil && rerr == nil { // binary files show "-"
			total += added + removed
		}
	}
	return total
}

// SettleFleetPulls settles each noted PR that has merged or closed, and
// reports how many it settled. A PR merged at the commit the fleet pushed
// last merged unchanged; one merged at another head had owner commits; one
// closed unmerged was turned down. A PR that cannot be read waits for the
// next pass.
func (s *Scheduler) SettleFleetPulls(ctx context.Context) (int, error) {
	if s.PRs == nil {
		return 0, nil
	}
	nowFn := s.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	open, err := s.Store.OpenFleetPulls(ctx)
	if err != nil {
		return 0, err
	}
	settled := 0
	for _, p := range open {
		target, terr := adapters.ParseRepoTarget(p.Repo, "", "", "")
		if terr != nil {
			continue
		}
		pr, perr := s.PRs.GetPR(ctx, target.ForgeOwner(), target.Name, p.Number)
		if perr != nil {
			fmt.Printf("vapulad: track record: PR %s#%d unreadable: %v\n", p.Repo, p.Number, perr)
			continue
		}
		now := nowFn()
		var outcome string
		var secs *int64
		switch {
		case pr.Merged:
			outcome = "merged_unchanged"
			if p.FleetSHA != "" && pr.HeadSHA != "" && !strings.EqualFold(pr.HeadSHA, p.FleetSHA) {
				outcome = "merged_owner_commits"
			}
			if opened, err := time.Parse(time.RFC3339, p.OpenedAt); err == nil && !now.Before(opened) {
				v := int64(now.Sub(opened).Seconds())
				secs = &v
			}
		case strings.EqualFold(pr.State, "closed"):
			outcome = "closed_unmerged"
		default:
			continue
		}
		if ok, err := s.Store.SettleFleetPull(ctx, p.Repo, p.Number, outcome, secs, now); err == nil && ok {
			settled++
		}
	}
	return settled, nil
}
