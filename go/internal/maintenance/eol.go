package maintenance

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Finding describes one EOL runtime or outdated dependency detected by the sweeper.
type Finding struct {
	Ecosystem string `json:"ecosystem"` // "go" | "python"
	Component string `json:"component"`
	Current   string `json:"current"`
	Reason    string `json:"reason"`
}

// RepoSnapshot carries the manifest text read from a maintained repository.
type RepoSnapshot struct {
	Repo          string
	GoMod         string
	PyprojectTOML string
}

var (
	reGoDirective = regexp.MustCompile(`(?m)^go\s+(\d+\.\d+)`)
	rePyRequires  = regexp.MustCompile(`(?m)requires-python\s*=\s*["']([^"']+)["']`)
)

// DetectEOLFindings inspects Go and Python manifests against minimum supported versions.
func DetectEOLFindings(snap RepoSnapshot, minGo, minPython string) []Finding {
	var out []Finding
	if m := reGoDirective.FindStringSubmatch(snap.GoMod); len(m) == 2 {
		if versionLess(m[1], minGo) {
			out = append(out, Finding{
				Ecosystem: "go",
				Component: "go",
				Current:   m[1],
				Reason:    fmt.Sprintf("Go %s is below supported floor %s", m[1], minGo),
			})
		}
	}
	if m := rePyRequires.FindStringSubmatch(snap.PyprojectTOML); len(m) == 2 {
		if strings.Contains(m[1], "3.8") || strings.Contains(m[1], "3.9") {
			out = append(out, Finding{
				Ecosystem: "python",
				Component: "python",
				Current:   m[1],
				Reason:    fmt.Sprintf("Python constraint %q includes EOL runtime (floor %s)", m[1], minPython),
			})
		}
	}
	return out
}

// Sweeper runs independently of the bead dispatcher and emits deduplicated WorkItems.
type Sweeper struct {
	Store     *store.Store
	MinGo     string
	MinPython string
	Now       func() time.Time
}

// SweepRepo inspects snap and enqueues up to maxNew maintenance WorkItems into store.
func (s Sweeper) SweepRepo(ctx context.Context, snap RepoSnapshot, maxNew int) (int, error) {
	if maxNew <= 0 {
		maxNew = 5
	}
	minGo := s.MinGo
	if minGo == "" {
		minGo = "1.22"
	}
	minPy := s.MinPython
	if minPy == "" {
		minPy = "3.10"
	}
	now := time.Now()
	if s.Now != nil {
		now = s.Now()
	}

	findings := DetectEOLFindings(snap, minGo, minPy)
	enqueued := 0
	for _, f := range findings {
		if enqueued >= maxNew {
			break
		}
		extID := fmt.Sprintf("eol:%s:%s:%s", f.Ecosystem, f.Component, f.Current)
		payload, _ := json.Marshal(f)
		if err := s.Store.EnqueueWorkItem(ctx, store.WorkItem{
			ID:          fmt.Sprintf("maint:%s:%s", snap.Repo, extID),
			SourceKind:  "maintenance",
			Repo:        snap.Repo,
			ExternalID:  extID,
			AgentID:     "local",
			Priority:    3,
			PayloadJSON: string(payload),
		}, now); err != nil {
			return enqueued, err
		}
		enqueued++
	}
	return enqueued, nil
}

func versionLess(a, b string) bool {
	var aMaj, aMin, bMaj, bMin int
	_, _ = fmt.Sscanf(a, "%d.%d", &aMaj, &aMin)
	_, _ = fmt.Sscanf(b, "%d.%d", &bMaj, &bMin)
	if aMaj != bMaj {
		return aMaj < bMaj
	}
	return aMin < bMin
}
