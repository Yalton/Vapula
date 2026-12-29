package intake

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"sort"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// EnrolledRepo describes one repository polled by the direct intake watcher.
type EnrolledRepo struct {
	Repo         string
	Database     string
	DefaultAgent string
	Epics        []string
	Archived     bool
	MarkedOnly   bool
	// Ladder is .fleet.json ladder as agent IDs, bottom first: the agents a
	// repeatedly failing bead moves up through (scheduler ladder.go). Empty
	// when the repository names none.
	Ladder []string
	// RootEntries lists the names at the top of the repository (files and
	// directories). Only needed when the database is shared: it decides
	// which repository a bead's named paths belong to.
	RootEntries map[string]bool
	// OwnsDatabase marks the repository a shared database is named after; it
	// takes the beads that name no path or label pointing elsewhere.
	OwnsDatabase bool
	// NoJourneyWalk is .fleet.json "journey_walk": false: a finished epic
	// closes without being walked first (epic_walk.go).
	NoJourneyWalk bool
	// FleetUnread marks a repository whose .fleet.json could not be read this
	// poll, so a setting that defaults on (journey_walk) waits a poll rather
	// than override an opt-out it could not see.
	FleetUnread bool
}

// Watcher reads ready beads directly from enrolled repositories and enqueues
// WorkItems into store without ever claiming source beads early.
type Watcher struct {
	Beads adapters.BeadsSource
	Store *store.Store
	Now   func() time.Time
	// HandsOnLabel is the label of work for a session with hands on a host
	// or a credential (Server.HandsOnLabel); beads that carry it are not the
	// fleet's, whose workers have no such access (vap-9m7t). Nil or "" skips
	// none.
	HandsOnLabel func() string
}

// PollReport summarizes one isolated pass across enrolled repositories.
type PollReport struct {
	Enqueued   int
	RepoErrors map[string]error
}

var reFilePath = regexp.MustCompile(`(?m)(?:^|[\s\(` + "`" + `])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]+|\.arch/registry\.yaml)`)

// ExtractFileLockKeys extracts normalized per-repo file lock keys from text.
func ExtractFileLockKeys(repo, text string) []string {
	matches := reFilePath.FindAllStringSubmatch(text, -1)
	seen := make(map[string]struct{}, len(matches))
	for _, m := range matches {
		if len(m) < 2 {
			continue
		}
		p := strings.TrimPrefix(strings.TrimSpace(m[1]), "./")
		if p != "" {
			seen["repo:path:"+repo+":"+p] = struct{}{}
		}
	}
	out := make([]string, 0, len(seen))
	for k := range seen {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// PollOnce polls every enrolled repository independently: an error in one repo
// is recorded in RepoErrors and NEVER blocks or defers any other repository.
func (w Watcher) PollOnce(ctx context.Context, repos []EnrolledRepo) PollReport {
	nowFn := w.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	rep := PollReport{RepoErrors: make(map[string]error)}
	now := nowFn()

	groups, order := groupByDatabase(repos)
	marks := newMarkFinder(w.Beads)
	handsOn := ""
	if w.HandsOnLabel != nil {
		handsOn = strings.TrimSpace(w.HandsOnLabel())
	}
	for _, db := range order {
		group := groups[db]
		beads, err := w.Beads.ListReady(ctx, db)
		if err != nil {
			if ctx.Err() != nil {
				// vapulad is stopping: the killed bd command is no
				// repository's fault (vap-btqy).
				return rep
			}
			for _, er := range group {
				rep.RepoErrors[er.Repo] = err
			}
			continue
		}
		for _, b := range beads {
			// An epic holds work; it is not work (vap-ygek.20).
			if strings.EqualFold(b.IssueType, "epic") {
				continue
			}
			er, holdReason := routeBead(b, group)
			if hasLabel(b.Labels, "fleet:held") || hasLabel(b.Labels, "human") || hasLabel(b.Labels, "fleet:failed") || hasLabel(b.Labels, "needs-owner") || hasLabel(b.Labels, "plan:pending") {
				continue
			}
			if handsOn != "" && hasLabel(b.Labels, handsOn) {
				continue
			}
			if len(er.Epics) > 0 && !matchesAnyEpic(b, er.Epics) {
				continue
			}
			agent := agentFromLabels(b.Labels, er.DefaultAgent)
			pinned := pinnedByLabel(b.Labels)
			if er.MarkedOnly {
				// Only beads handed to the fleet, on the bead or an open bead above it
				// (docs/beads.md, .fleet.json beads.intake "marked").
				marked, ok := marks.find(ctx, er.Database, b)
				if !ok {
					continue
				}
				agent, pinned = marked, marked != ""
				if agent == "" {
					agent = er.DefaultAgent
				}
			}
			if agent == "" {
				agent = "local"
			}
			locks := ExtractFileLockKeys(er.Repo, b.Title+"\n"+b.Description)
			fields := map[string]any{
				"database":    er.Database,
				"title":       b.Title,
				"description": b.Description,
				"labels":      b.Labels,
			}
			if holdReason != "" {
				fields["hold_reason"] = holdReason
			}
			// A bead pinned to an agent is that agent's to finish: no ladder.
			if len(er.Ladder) > 0 && !pinned {
				fields["ladder"] = er.Ladder
			}
			payload, _ := json.Marshal(fields)
			item := store.WorkItem{
				ID:          fmt.Sprintf("bead:%s:%s", er.Repo, b.ID),
				SourceKind:  "bead",
				Repo:        er.Repo,
				ExternalID:  b.ID,
				EpicID:      b.Parent,
				AgentID:     agent,
				Priority:    b.Priority,
				LockKeys:    locks,
				PayloadJSON: string(payload),
			}
			if holdReason != "" {
				// Not sent anywhere until a person says which repository it is for.
				item.State = store.WorkStateHeld
				item.Phase = "repo_unresolved"
			}
			// Enqueued counts new work only: a bead intake already had is
			// left as it is (vap-yotc).
			if added, err := w.Store.EnqueueNewWorkItem(ctx, item, now); err == nil && added {
				rep.Enqueued++
			}
		}
	}
	return rep
}

func hasLabel(labels []string, target string) bool {
	for _, l := range labels {
		if strings.EqualFold(strings.TrimSpace(l), target) {
			return true
		}
	}
	return false
}

// pinnedByLabel reports whether an agent:<id> label names the bead's agent.
func pinnedByLabel(labels []string) bool {
	for _, l := range labels {
		if after, ok := strings.CutPrefix(l, "agent:"); ok && after != "" {
			return true
		}
	}
	return false
}

func agentFromLabels(labels []string, fallback string) string {
	for _, l := range labels {
		if after, ok := strings.CutPrefix(l, "agent:"); ok && after != "" {
			return after
		}
	}
	for _, l := range labels {
		if strings.EqualFold(strings.TrimSpace(l), "tier:local") || strings.EqualFold(strings.TrimSpace(l), "fleet:intake") {
			return "local"
		}
	}
	return fallback
}

func matchesAnyEpic(b adapters.SourceBead, epics []string) bool {
	for _, ep := range epics {
		ep = strings.TrimSpace(ep)
		if ep == "" {
			continue
		}
		if strings.EqualFold(b.Parent, ep) || strings.HasPrefix(strings.ToLower(b.ID), strings.ToLower(ep)+".") {
			return true
		}
	}
	return false
}

// groupByDatabase groups the active repositories by beads database, keeping
// the order databases first appear in.
func groupByDatabase(repos []EnrolledRepo) (map[string][]EnrolledRepo, []string) {
	groups := map[string][]EnrolledRepo{}
	var order []string
	for _, er := range repos {
		if er.Archived || er.Database == "" {
			continue
		}
		if _, ok := groups[er.Database]; !ok {
			order = append(order, er.Database)
		}
		groups[er.Database] = append(groups[er.Database], er)
	}
	return groups, order
}

// routeBead picks the repository a bead belongs to when several repositories
// share one beads database: a repo:<name> label first, then the repository
// that holds the paths the bead names, then the repository the database is
// named after. With no answer the bead is held with the reason, on the first
// repository of the group, rather than sent to a repository that may not
// hold its files.
func routeBead(b adapters.SourceBead, group []EnrolledRepo) (EnrolledRepo, string) {
	if len(group) == 1 {
		return group[0], ""
	}
	names := make([]string, len(group))
	for i, er := range group {
		names[i] = er.Repo
	}
	for _, l := range b.Labels {
		want, ok := strings.CutPrefix(strings.TrimSpace(l), "repo:")
		if !ok || want == "" {
			continue
		}
		for _, er := range group {
			if strings.EqualFold(er.Repo, want) || strings.EqualFold(repoBase(er.Repo), want) {
				return er, ""
			}
		}
		return group[0], fmt.Sprintf("label %s names no repository that shares this beads database (%s)", l, strings.Join(names, ", "))
	}
	paths := beadPaths(b.Title + "\n" + b.Description)
	best, bestScore, tied := -1, 0, false
	for i, er := range group {
		score := 0
		for _, p := range paths {
			if er.RootEntries[firstSegment(p)] {
				score++
			}
		}
		switch {
		case score > bestScore:
			best, bestScore, tied = i, score, false
		case score == bestScore && score > 0:
			tied = true
		}
	}
	if best >= 0 && !tied {
		return group[best], ""
	}
	for _, er := range group {
		if er.OwnsDatabase && (best < 0 || er.RootEntries[firstSegmentOfAny(paths, er.RootEntries)]) {
			return er, ""
		}
	}
	reason := fmt.Sprintf("the beads database is shared by %s and the bead names no repo: label or path that picks one; add a repo:<name> label", strings.Join(names, ", "))
	return group[0], reason
}

func beadPaths(text string) []string {
	var out []string
	for _, m := range reFilePath.FindAllStringSubmatch(text, -1) {
		if len(m) > 1 {
			out = append(out, strings.TrimPrefix(strings.TrimSpace(m[1]), "./"))
		}
	}
	return out
}

func firstSegment(p string) string {
	seg, _, _ := strings.Cut(p, "/")
	return seg
}

// firstSegmentOfAny returns the first path segment that roots contains, or "".
func firstSegmentOfAny(paths []string, roots map[string]bool) string {
	for _, p := range paths {
		if roots[firstSegment(p)] {
			return firstSegment(p)
		}
	}
	return ""
}

func repoBase(repo string) string {
	if i := strings.LastIndex(repo, "/"); i >= 0 {
		return repo[i+1:]
	}
	return repo
}
