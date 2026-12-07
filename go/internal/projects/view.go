package projects

import (
	"context"
	"path/filepath"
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

// Service computes live ProjectRepo views directly from BeadsSource without a mirror DB.
type Service struct {
	Beads adapters.BeadsSource
}

// BuildRepoView reads beads directly from database and projects UI epic lanes and cards.
func (s Service) BuildRepoView(ctx context.Context, repo, database string) RepoView {
	if database == "" {
		return RepoView{Repo: repo, State: "not-enrolled"}
	}
	dbLabel := strings.TrimPrefix(filepath.Base(database), "server-")
	beads, err := s.Beads.ListReady(ctx, database)
	if err != nil {
		return RepoView{Repo: repo, Database: &dbLabel, State: "unavailable"}
	}
	byID := make(map[string]adapters.SourceBead, len(beads))
	for _, b := range beads {
		byID[b.ID] = b
	}
	epicMap := make(map[string]*ProjectEpic)
	agentSet := make(map[string]bool)
	outBeads := make([]ProjectBead, 0, len(beads))
	for _, b := range beads {
		epicID := b.Parent
		if epicID == "" {
			if dot := strings.LastIndex(b.ID, "."); dot > 0 {
				epicID = b.ID[:dot]
			} else {
				epicID = b.ID
			}
		}
		state := beadUIState(b)
		agent := beadAgent(b.Labels)
		if agent != nil {
			agentSet[*agent] = true
		}
		labels := b.Labels
		if labels == nil {
			labels = []string{}
		}
		var parentPtr *string
		if b.Parent != "" {
			p := b.Parent
			parentPtr = &p
		} else if epicID != b.ID {
			p := epicID
			parentPtr = &p
		}
		var assigneePtr *string
		if b.Assignee != "" {
			a := b.Assignee
			assigneePtr = &a
		}
		issueType := "task"
		if epicID == b.ID {
			issueType = "epic"
		}
		outBeads = append(outBeads, ProjectBead{
			ID: b.ID, Title: b.Title, Status: b.Status, IssueType: issueType,
			Priority: b.Priority, Assignee: assigneePtr, Labels: labels,
			Parent: parentPtr, Epic: epicID, DependsOn: []string{},
			Agent: agent, State: state,
		})
		ep, ok := epicMap[epicID]
		if !ok {
			title := epicID
			prio := b.Priority
			if src, exists := byID[epicID]; exists && src.Title != "" {
				title = src.Title
				prio = src.Priority
			}
			ep = &ProjectEpic{
				ID: epicID, Title: title, Priority: &prio, Agent: agent,
				State: "queued", Agents: []string{},
				Counts: map[string]int{"total": 0, "done": 0, "in_progress": 0, "needs_owner": 0},
			}
			epicMap[epicID] = ep
		}
		if epicID != b.ID || len(beads) == 1 {
			ep.Counts["total"]++
			if state == "in-progress" {
				ep.Counts["in_progress"]++
				ep.State = "running"
			} else if state == "done" {
				ep.Counts["done"]++
			}
		}
	}
	epics := make([]ProjectEpic, 0, len(epicMap))
	for _, ep := range epicMap {
		if ep.Counts["total"] == 0 {
			ep.Counts["total"] = 1
		}
		epics = append(epics, *ep)
	}
	sort.Slice(epics, func(i, j int) bool { return epics[i].ID < epics[j].ID })
	agents := make([]string, 0, len(agentSet))
	for a := range agentSet {
		agents = append(agents, a)
	}
	sort.Strings(agents)
	runState := "empty"
	if len(outBeads) > 0 {
		runState = "queued"
	}
	return RepoView{
		Repo:     repo,
		Database: &dbLabel,
		State:    "ok",
		View: &ProjectView{
			State:         runState,
			Epics:         epics,
			Beads:         outBeads,
			Agents:        agents,
			NeedsOwner:    []ProjectBead{},
			Assumptions:   []ProjectBead{},
			Finished:      []ProjectEpic{},
			FinishedBeads: []ProjectBead{},
			Totals:        map[string]int{"open": len(outBeads), "closed": 0, "deferred": 0},
			Complete:      len(outBeads) == 0,
		},
	}
}

func beadUIState(b adapters.SourceBead) string {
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
	if b.Status == "closed" {
		return "done"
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
