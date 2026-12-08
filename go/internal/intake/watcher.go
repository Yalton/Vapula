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
}

// Watcher reads ready beads directly from enrolled repositories and enqueues
// WorkItems into store without ever claiming source beads early.
type Watcher struct {
	Beads adapters.BeadsSource
	Store *store.Store
	Now   func() time.Time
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

	for _, er := range repos {
		if er.Archived || er.Database == "" {
			continue
		}
		beads, err := w.Beads.ListReady(ctx, er.Database)
		if err != nil {
			rep.RepoErrors[er.Repo] = err
			continue
		}
		for _, b := range beads {
			if hasLabel(b.Labels, "fleet:held") || hasLabel(b.Labels, "human") || hasLabel(b.Labels, "fleet:failed") || hasLabel(b.Labels, "needs-owner") || hasLabel(b.Labels, "plan:pending") {
				continue
			}
			if len(er.Epics) > 0 && !matchesAnyEpic(b, er.Epics) {
				continue
			}
			agent := agentFromLabels(b.Labels, er.DefaultAgent)
			if er.MarkedOnly && agent == "" {
				continue
			}
			if agent == "" {
				agent = "local"
			}
			locks := ExtractFileLockKeys(er.Repo, b.Title+"\n"+b.Description)
			payload, _ := json.Marshal(map[string]any{
				"database":    er.Database,
				"title":       b.Title,
				"description": b.Description,
				"labels":      b.Labels,
			})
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
			if err := w.Store.EnqueueWorkItem(ctx, item, now); err == nil {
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
