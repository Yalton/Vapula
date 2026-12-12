package projects

import (
	"context"
	"path/filepath"
	"slices"
	"sort"
	"strings"

	"vapula.dev/vapula/internal/adapters"
)

// RepoView mirrors controller/vapula-ui/src/api.ts ProjectRepo.
type RepoView struct {
	Repo     string       `json:"repo"`
	Database *string      `json:"database"`
	State    string       `json:"state"` // "ok" | "no-config" | "not-enrolled" | "unavailable"
	View     *ProjectView `json:"view"`
}

// ProjectView mirrors controller/vapula-ui/src/api.ts ProjectView.
type ProjectView struct {
	State          string         `json:"state"`
	UsageWaitUntil *string        `json:"usage_wait_until"`
	Epics          []ProjectEpic  `json:"epics"`
	Beads          []ProjectBead  `json:"beads"`
	Agents         []string       `json:"agents"`
	NeedsOwner     []ProjectBead  `json:"needs_owner"`
	Assumptions    []ProjectBead  `json:"assumptions"`
	Finished       []ProjectEpic  `json:"finished"`
	FinishedBeads  []ProjectBead  `json:"finished_beads"`
	Totals         map[string]int `json:"totals"`
	Complete       bool           `json:"complete"`
	// PendingApproval is the open beads labelled plan:pending: nothing takes
	// them until the owner approves (vap-dqju.3). The server drops the ones a
	// project's planning chat owns.
	PendingApproval []ProjectBead `json:"pending_approval"`
}

// ProjectEpic summarizes one epic lane in the Projects UI.
type ProjectEpic struct {
	ID             string         `json:"id"`
	Title          string         `json:"title"`
	Priority       *int           `json:"priority"`
	Agent          *string        `json:"agent"`
	Team           *string        `json:"team"`
	Closed         bool           `json:"closed"`
	State          string         `json:"state"`
	UsageWaitUntil *string        `json:"usage_wait_until"`
	Agents         []string       `json:"agents"`
	Counts         map[string]int `json:"counts"`
}

// ProjectBead represents one bead card in the Projects UI.
type ProjectBead struct {
	ID                string   `json:"id"`
	Title             string   `json:"title"`
	Status            string   `json:"status"`
	IssueType         string   `json:"issue_type"`
	Priority          int      `json:"priority"`
	Assignee          *string  `json:"assignee"`
	Labels            []string `json:"labels"`
	Parent            *string  `json:"parent"`
	Epic              string   `json:"epic"`
	DependsOn         []string `json:"depends_on"`
	Agent             *string  `json:"agent"`
	Team              *string  `json:"team"`
	State             string   `json:"state"`
	Assumed           bool     `json:"assumed"`
	UsageWaitUntil    *string  `json:"usage_wait_until"`
	UsageWaitProvider *string  `json:"usage_wait_provider"`
	ReleasedBranch    *string  `json:"released_branch"`
	Ticket            any      `json:"ticket"`
}

type allBeadsLister interface {
	ListAll(ctx context.Context, database string) ([]adapters.SourceBead, error)
}

// Service computes live ProjectRepo views directly from BeadsSource without a mirror DB.
type Service struct {
	Beads adapters.BeadsSource
}

// BuildRepoView reads beads directly from database and projects UI epic lanes and DAG cards.
func (s Service) BuildRepoView(ctx context.Context, repo, database string) RepoView {
	if database == "" {
		return RepoView{Repo: repo, State: "not-enrolled"}
	}
	dbLabel := strings.TrimPrefix(filepath.Base(database), "server-")
	var (
		beads []adapters.SourceBead
		err   error
	)
	if lister, ok := s.Beads.(allBeadsLister); ok {
		beads, err = lister.ListAll(ctx, database)
	} else {
		beads, err = s.Beads.ListReady(ctx, database)
	}
	if err != nil {
		return RepoView{Repo: repo, Database: &dbLabel, State: "unavailable"}
	}
	epics, outBeads, agents := buildGraphModel(beads)
	open, closed := 0, 0
	for _, b := range outBeads {
		if b.Status == "closed" {
			closed++
		} else {
			open++
		}
	}
	runState := "empty"
	if open > 0 {
		runState = "queued"
	}
	return RepoView{
		Repo:     repo,
		Database: &dbLabel,
		State:    "ok",
		View: &ProjectView{
			State:           runState,
			Epics:           epics,
			Beads:           outBeads,
			Agents:          agents,
			NeedsOwner:      []ProjectBead{},
			Assumptions:     []ProjectBead{},
			Finished:        []ProjectEpic{},
			FinishedBeads:   []ProjectBead{},
			Totals:          map[string]int{"open": open, "closed": closed, "deferred": 0},
			Complete:        open == 0,
			PendingApproval: pendingApproval(beads),
		},
	}
}

func buildGraphModel(beads []adapters.SourceBead) ([]ProjectEpic, []ProjectBead, []string) {
	byID := make(map[string]adapters.SourceBead, len(beads))
	hasChildren := make(map[string]bool)
	for _, b := range beads {
		byID[b.ID] = b
		if p := resolveParent(b); p != "" {
			hasChildren[p] = true
		}
	}
	epicMap := make(map[string]*ProjectEpic)
	agentSet := make(map[string]bool)
	outBeads := make([]ProjectBead, 0, len(beads))

	for _, b := range beads {
		parentID := resolveParent(b)
		if b.Status == "closed" {
			// A finished bead counts only under an epic that is still open;
			// finished epics and standalone beads leave the graph.
			if p, ok := byID[parentID]; !ok || p.Status == "closed" {
				continue
			}
		}
		isEpic := strings.EqualFold(b.IssueType, "epic") || hasChildren[b.ID]
		if isEpic && parentID == "" {
			ensureEpic(epicMap, b.ID, b.Title, b.Priority, beadAgent(b.Labels))
			continue
		}
		epicID := parentID
		if epicID == "" {
			epicID = "standalone"
		}
		epTitle := epicID
		epPrio := b.Priority
		if epicID == "standalone" {
			epTitle = "Standalone beads"
			epPrio = 2
		} else if src, ok := byID[epicID]; ok && src.Title != "" {
			epTitle = src.Title
			epPrio = src.Priority
		}
		agent := beadAgent(b.Labels)
		if agent != nil {
			agentSet[*agent] = true
		}
		ep := ensureEpic(epicMap, epicID, epTitle, epPrio, agent)
		state := beadUIState(b)
		ep.Counts["total"]++
		if state == "in-progress" {
			ep.Counts["in_progress"]++
			ep.State = "running"
		} else if state == "done" {
			ep.Counts["done"]++
		} else if state == "needs-owner" {
			ep.Counts["needs_owner"]++
		}
		outBeads = append(outBeads, toProjectBead(b, epicID, parentID, agent, state))
	}

	epics := make([]ProjectEpic, 0, len(epicMap))
	for _, ep := range epicMap {
		epics = append(epics, *ep)
	}
	sort.Slice(epics, func(i, j int) bool {
		if epics[i].ID == "standalone" {
			return false
		}
		if epics[j].ID == "standalone" {
			return true
		}
		return epics[i].ID < epics[j].ID
	})
	agents := make([]string, 0, len(agentSet))
	for a := range agentSet {
		agents = append(agents, a)
	}
	sort.Strings(agents)
	return epics, outBeads, agents
}

func resolveParent(b adapters.SourceBead) string {
	if b.Parent != "" {
		return b.Parent
	}
	for _, d := range b.Dependencies {
		if d.Type == "parent-child" && d.DependsOnID != "" {
			return d.DependsOnID
		}
	}
	if dot := strings.LastIndex(b.ID, "."); dot > 0 {
		return b.ID[:dot]
	}
	return ""
}

func ensureEpic(m map[string]*ProjectEpic, id, title string, prio int, agent *string) *ProjectEpic {
	if ep, ok := m[id]; ok {
		return ep
	}
	p := prio
	ep := &ProjectEpic{
		ID: id, Title: title, Priority: &p, Agent: agent,
		State: "queued", Agents: []string{},
		Counts: map[string]int{"total": 0, "done": 0, "in_progress": 0, "needs_owner": 0},
	}
	m[id] = ep
	return ep
}

func toProjectBead(b adapters.SourceBead, epicID, parentID string, agent *string, state string) ProjectBead {
	labels := b.Labels
	if labels == nil {
		labels = []string{}
	}
	deps := make([]string, 0)
	for _, d := range b.Dependencies {
		if d.Type == "blocks" && d.DependsOnID != "" && d.DependsOnID != epicID {
			deps = append(deps, d.DependsOnID)
		}
	}
	var parentPtr, assigneePtr *string
	if parentID != "" {
		p := parentID
		parentPtr = &p
	}
	if b.Assignee != "" {
		a := b.Assignee
		assigneePtr = &a
	}
	issueType := b.IssueType
	if issueType == "" {
		issueType = "task"
	}
	return ProjectBead{
		ID: b.ID, Title: b.Title, Status: b.Status, IssueType: issueType,
		Priority: b.Priority, Assignee: assigneePtr, Labels: labels,
		Parent: parentPtr, Epic: epicID, DependsOn: deps,
		Agent: agent, State: state,
	}
}

func beadUIState(b adapters.SourceBead) string {
	if b.Status == "closed" {
		return "done" // a finished bead may keep a fleet:held label it had while open
	}
	for _, l := range b.Labels {
		if l == "fleet:held" {
			return "held"
		}
		if l == "human" || l == "needs-owner" {
			return "needs-owner"
		}
		if l == "fleet:failed" {
			return "failed"
		}
	}
	if b.Status == "in_progress" {
		return "in-progress"
	}
	return "ready"
}

func beadAgent(labels []string) *string {
	for _, l := range labels {
		if after, ok := strings.CutPrefix(l, "agent:"); ok && after != "" {
			a := after
			return &a
		}
	}
	return nil
}

// PlanPendingLabel marks a bead that waits for the owner's approval.
const PlanPendingLabel = "plan:pending"

// pendingApproval lists the open beads labelled plan:pending, epics left out.
func pendingApproval(beads []adapters.SourceBead) []ProjectBead {
	out := []ProjectBead{}
	for _, b := range beads {
		if b.Status == "closed" || strings.EqualFold(b.IssueType, "epic") || !slices.Contains(b.Labels, PlanPendingLabel) {
			continue
		}
		parent := resolveParent(b)
		out = append(out, toProjectBead(b, parent, parent, beadAgent(b.Labels), beadUIState(b)))
	}
	return out
}

// ResolveParent is the bead's parent: its parent field, its parent-child
// dependency, or the id before its last dot.
func ResolveParent(b adapters.SourceBead) string { return resolveParent(b) }
