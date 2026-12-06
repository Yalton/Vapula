package projects

import (
	"context"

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
	State      string        `json:"state"`
	Epics      []ProjectEpic `json:"epics"`
	Beads      []ProjectBead `json:"beads"`
	Agents     []string      `json:"agents"`
	NeedsOwner []ProjectBead `json:"needs_owner"`
	Complete   bool          `json:"complete"`
}

// ProjectEpic summarizes one epic lane in the Projects UI.
type ProjectEpic struct {
	ID     string         `json:"id"`
	Title  string         `json:"title"`
	State  string         `json:"state"`
	Closed bool           `json:"closed"`
	Counts map[string]int `json:"counts"`
}

// ProjectBead represents one bead card in the Projects UI.
type ProjectBead struct {
	ID       string   `json:"id"`
	Title    string   `json:"title"`
	Status   string   `json:"status"`
	Priority int      `json:"priority"`
	Parent   string   `json:"parent"`
	Labels   []string `json:"labels"`
	State    string   `json:"state"`
}

// Service computes live ProjectRepo views directly from BeadsSource without a mirror DB.
type Service struct {
	Beads adapters.BeadsSource
}

// BuildRepoView reads ready beads directly from database and projects UI lanes.
func (s Service) BuildRepoView(ctx context.Context, repo, database string) RepoView {
	if database == "" {
		return RepoView{Repo: repo, State: "no-config"}
	}
	db := database
	beads, err := s.Beads.ListReady(ctx, database)
	if err != nil {
		return RepoView{Repo: repo, Database: &db, State: "unavailable"}
	}
	outBeads := make([]ProjectBead, 0, len(beads))
	for _, b := range beads {
		state := "ready"
		for _, l := range b.Labels {
			if l == "fleet:held" {
				state = "held"
			}
		}
		outBeads = append(outBeads, ProjectBead{
			ID: b.ID, Title: b.Title, Status: b.Status, Priority: b.Priority,
			Parent: b.Parent, Labels: b.Labels, State: state,
		})
	}
	runState := "empty"
	if len(outBeads) > 0 {
		runState = "queued"
	}
	return RepoView{
		Repo:     repo,
		Database: &db,
		State:    "ok",
		View: &ProjectView{
			State:      runState,
			Epics:      []ProjectEpic{},
			Beads:      outBeads,
			Agents:     []string{},
			NeedsOwner: []ProjectBead{},
			Complete:   len(outBeads) == 0,
		},
	}
}
