package server

import (
	"context"
	"fmt"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/scheduler"
)

// Beads for a PR reviewer's follow-ups (vap-bc0j, scheduler
// review_followups.go): work the task asks for that the worker cannot do
// from its checkout. Their labels route them: the defaults mark them as
// follow-ups and send one that needs hands on a host to the agent with that
// access. Both are settings, so another operator names its own routes.

// DefaultFollowUpLabels label every follow-up bead.
var DefaultFollowUpLabels = []string{"fleet:follow-up"}

// DefaultHandsOnLabel is added to a follow-up that needs a host, a
// credential or another repository. The picker holds such beads back from
// the fleet (yalt/orchestrator picker exclude.labels).
const DefaultHandsOnLabel = "agent:hands-on"

// HandsOnLabel is the label of work that needs hands on a host, a credential
// or another repository: settings fleet.hands_on_label, else
// DefaultHandsOnLabel; "-" is none (""). Follow-up beads that need a host and
// the beads of jobs the pre-flight access check refused carry it.
func (s *Server) HandsOnLabel() string {
	hands := ""
	if cfg, err := s.settings.Load(); err == nil {
		hands = strings.TrimSpace(cfg.Fleet.HandsOnLabel)
	}
	switch hands {
	case "":
		return DefaultHandsOnLabel
	case "-":
		return ""
	}
	return hands
}

// followUpLabels are the labels of a follow-up bead under the settings.
func (s *Server) followUpLabels(handsOn bool) []string {
	var labels []string
	if cfg, err := s.settings.Load(); err == nil {
		labels = cfg.Fleet.FollowUpLabels
	}
	if len(labels) == 0 {
		labels = DefaultFollowUpLabels
	}
	var out []string
	for _, l := range labels {
		if l = strings.TrimSpace(l); l != "" && l != "-" {
			out = append(out, l)
		}
	}
	if hands := s.HandsOnLabel(); handsOn && hands != "" {
		out = append(out, hands)
	}
	return out
}

// FileFollowUp files a follow-up bead in repo's enrolled beads database and
// returns its id (scheduler.FollowUpFiler).
func (s *Server) FileFollowUp(ctx context.Context, repo string, f scheduler.FollowUp) (string, error) {
	db := s.resolveBeadsDir(repo)
	if db == "" {
		return "", fmt.Errorf("%s has no beads enrolled with Vapula", repo)
	}
	if refusal := beadText("title", f.Title, true); refusal != "" {
		return "", fmt.Errorf("%s", refusal)
	}
	creator := s.followUpBeads
	if creator == nil {
		creator = adapters.CLIBeadsClient{}
	}
	return creator.Create(ctx, db, adapters.NewBead{Title: f.Title, Description: f.Description, Labels: s.followUpLabels(f.HandsOn)})
}
