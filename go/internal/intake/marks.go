package intake

import (
	"context"
	"strings"

	"vapula.dev/vapula/internal/adapters"
)

// maxMarkDepth bounds the walk up a bead's parents looking for a mark.
const maxMarkDepth = 6

// markFinder decides, in a repository whose .fleet.json says beads.intake "marked", whether a
// bead was handed to the fleet and to which agent (vap-ygek.1). A bead is handed over when it, or
// an open bead above it, carries one of the marks docs/beads.md lists:
//
//   - fleet: the fleet picks the agent;
//   - agent:<id>: that agent only;
//   - team:<name>: a standing team. Team jobs do not run in vapulad yet, so these are left alone.
//
// The nearest agent:<id> wins, so a bead's own label overrides its epic's. A bead whose nearest
// marks name both an agent and a team is left for a person rather than guessed at.
type markFinder struct {
	beads  adapters.BeadsSource
	parent map[string]adapters.SourceBead // database + "\x00" + id -> bead, for one poll
}

func newMarkFinder(beads adapters.BeadsSource) *markFinder {
	return &markFinder{beads: beads, parent: map[string]adapters.SourceBead{}}
}

// find returns the agent the bead was handed to ("" for a plain fleet mark: the repository's
// default agent) and true, or false when the bead was not handed to the fleet.
func (m *markFinder) find(ctx context.Context, database string, b adapters.SourceBead) (string, bool) {
	fleet := false
	current := b
	for depth := 0; ; depth++ {
		agent, team, plain := beadMarks(current.Labels)
		switch {
		case agent != "" && team:
			return "", false
		case agent != "":
			return agent, true
		case team:
			return "", false
		}
		fleet = fleet || plain
		if current.Parent == "" || depth >= maxMarkDepth {
			break
		}
		next, ok := m.lookup(ctx, database, current.Parent)
		if !ok || strings.EqualFold(next.Status, "closed") {
			break
		}
		current = next
	}
	if fleet {
		return "", true
	}
	return "", false
}

func (m *markFinder) lookup(ctx context.Context, database, id string) (adapters.SourceBead, bool) {
	key := database + "\x00" + id
	if b, ok := m.parent[key]; ok {
		return b, b.ID != ""
	}
	reader, ok := m.beads.(adapters.BeadReader)
	if !ok {
		return adapters.SourceBead{}, false
	}
	b, err := reader.Get(ctx, database, id)
	if err != nil {
		b = adapters.SourceBead{} // remembered as missing for this poll
	}
	m.parent[key] = b
	return b, b.ID != ""
}

// beadMarks reads one bead's own marks: the agent:<id> it names, whether it names a team, and
// whether it carries the plain fleet mark. The older tier:local and fleet:intake labels count as
// agent:local, as they did before.
func beadMarks(labels []string) (agent string, team, fleet bool) {
	for _, raw := range labels {
		l := strings.TrimSpace(raw)
		switch {
		case strings.HasPrefix(l, "agent:") && len(l) > len("agent:"):
			if agent == "" {
				agent = l[len("agent:"):]
			}
		case strings.HasPrefix(l, "team:") && len(l) > len("team:"):
			team = true
		case strings.EqualFold(l, "fleet"):
			fleet = true
		case strings.EqualFold(l, "tier:local"), strings.EqualFold(l, "fleet:intake"):
			if agent == "" {
				agent = "local"
			}
		}
	}
	return agent, team, fleet
}
