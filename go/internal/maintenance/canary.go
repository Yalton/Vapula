package maintenance

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"sort"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// CanaryConfig is config.json "canary" (vap-yk2y.10): a throwaway
// repository the fleet is handed a small bead in on a schedule, so a fault
// of the factory itself (permissions, the container, missing tools, the
// forge) is found by Vapula before real work meets it. Off unless Repo is set.
type CanaryConfig struct {
	// Repo is the canary repository (owner/name), enrolled like any other.
	Repo string `json:"repo"`
	// Database is the repository's beads database.
	Database string `json:"database"`
	// FaultDatabase is where a factory fault is filed: Vapula's own beads.
	FaultDatabase string `json:"fault_database"`
	// EveryHours is how often a canary bead is filed (default 24).
	EveryHours int `json:"every_hours"`
	// Agents are pinned to canary beads in turn, so each provider is run
	// between deploys; unset, one pinned agent per provider (vap-pt2ww).
	Agents []string `json:"agents"`
}

// Enabled reports whether the canary runs.
func (c CanaryConfig) Enabled() bool {
	return c.Repo != "" && c.Database != "" && c.FaultDatabase != ""
}

func (c CanaryConfig) every() time.Duration {
	if c.EveryHours <= 0 {
		return 24 * time.Hour
	}
	return time.Duration(c.EveryHours) * time.Hour
}

// CanaryBeads is what the canary needs from beads.
type CanaryBeads interface {
	// WithLabel lists the beads that carry label: those not closed, and
	// with all, the closed ones too.
	WithLabel(ctx context.Context, database, label string, all bool) ([]adapters.SourceBead, error)
	Create(ctx context.Context, database string, b adapters.NewBead) (string, error)
	Note(ctx context.Context, database, beadID, text string) error
	Close(ctx context.Context, database, beadID, reason string) error
}

// CanaryItems finds the work item intake made for a bead.
type CanaryItems interface {
	WorkItemByID(ctx context.Context, id string) (store.WorkItem, bool, error)
}

// Canary files canary beads and turns factory faults into Vapula beads.
type Canary struct {
	Cfg   CanaryConfig
	Beads CanaryBeads
	Items CanaryItems
	Now   func() time.Time
}

const (
	canaryLabel      = "canary"
	canaryFaultLabel = "canary-fault"
	canaryStampTitle = "Canary run "
	canaryStampFmt   = "20060102T1504Z"
)

// factoryFaults are the error kinds that are the factory's fault, not the
// model's (go/internal/scheduler). code_fail, no_changes, ci_failed,
// smoke_check, merge_conflict and the like are the model's work and are
// not filed.
var factoryFaults = map[string]bool{
	"env_error": true, "git": true, "forge_unavailable": true, "credential": true,
	"config": true, "tamper": true, "files_missing": true, "integration_branch": true,
	"ci_error": true,
	// A provider program that no longer runs: a retired model, a sign-in it
	// cannot read, a crash. Running out of usage is not one.
	"failed": true, "startup_env_error": true, "provider_failed": true,
	"model_refused": true, "sign_in_failed": true, "model_unavailable": true,
	"broker_refused": true, "broker_policy": true, "unknown": true,
}

var canaryStamp = regexp.MustCompile(canaryStampTitle + `(\d{8}T\d{4}Z)`)

// CanaryReport says what one pass did.
type CanaryReport struct {
	Filed   string   // the canary bead filed this pass
	Checked []string // canary beads that ended and were closed
	Faults  []string // fault beads filed or noted
}

// Pass checks the open canary beads, and files a new one when none is open
// and the last was filed EveryHours ago or more.
func (c Canary) Pass(ctx context.Context) (CanaryReport, error) {
	var rep CanaryReport
	if !c.Cfg.Enabled() {
		return rep, nil
	}
	now := c.Now().UTC()
	canaries, err := c.Beads.WithLabel(ctx, c.Cfg.Database, canaryLabel, true)
	if err != nil {
		return rep, fmt.Errorf("list canary beads: %w", err)
	}
	sort.Slice(canaries, func(i, j int) bool { return canaries[i].ID < canaries[j].ID })
	inFlight, filed := false, 0
	var last time.Time
	for _, b := range canaries {
		started, ok := stampOf(b.Title)
		if !ok {
			continue // not one this code filed
		}
		filed++
		if started.After(last) {
			last = started
		}
		if b.Status == "closed" {
			continue
		}
		ended, err := c.check(ctx, b, started, now, &rep)
		if err != nil {
			return rep, err
		}
		if !ended {
			inFlight = true
		}
	}
	if inFlight {
		return rep, nil
	}
	if !last.IsZero() && now.Sub(last) < c.Cfg.every() {
		return rep, nil
	}
	agent := ""
	if n := len(c.Cfg.Agents); n > 0 {
		agent = c.Cfg.Agents[filed%n]
	}
	id, err := c.Beads.Create(ctx, c.Cfg.Database, canaryBead(now, agent))
	if err != nil {
		return rep, fmt.Errorf("file canary bead: %w", err)
	}
	rep.Filed = id
	return rep, nil
}

// check looks at one canary bead's job. It reports whether the bead ended.
func (c Canary) check(ctx context.Context, b adapters.SourceBead, started, now time.Time, rep *CanaryReport) (bool, error) {
	item, found, err := c.Items.WorkItemByID(ctx, fmt.Sprintf("bead:%s:%s", c.Cfg.Repo, b.ID))
	if err != nil {
		return false, fmt.Errorf("canary %s: %w", b.ID, err)
	}
	ended, kind, detail := canaryVerdict(item, found, started, now, c.Cfg.every())
	if !ended {
		return false, nil
	}
	// The canary tests the agent it names: work another one did proves
	// nothing about that provider.
	if want := pinnedAgent(b.Labels); kind == "" && want != "" && found && item.AgentID != want {
		if said := providerFailed(item.PayloadJSON); said != "" {
			kind, detail = "other_agent", fmt.Sprintf("job %s was named for %s and ran on %s: %s", item.ID, want, item.AgentID, said)
		}
	}
	reason := "canary passed"
	if kind != "" {
		reason = "canary found a factory fault: " + kind
		fault, err := c.fileFault(ctx, b.ID, kind, detail, item.PRURL)
		if err != nil {
			return false, err
		}
		rep.Faults = append(rep.Faults, fault)
	} else if item.State != store.WorkStateDone {
		reason = fmt.Sprintf("canary ended %s (%s): the model's work, not a factory fault", item.State, item.ErrorKind)
	}
	if err := c.Beads.Close(ctx, c.Cfg.Database, b.ID, reason); err != nil {
		return false, fmt.Errorf("close canary %s: %w", b.ID, err)
	}
	rep.Checked = append(rep.Checked, b.ID)
	return true, nil
}

// canaryVerdict decides whether a canary job ended and, if the factory
// failed, which fault it was.
func canaryVerdict(item store.WorkItem, found bool, started, now time.Time, limit time.Duration) (ended bool, fault, detail string) {
	late := now.Sub(started) >= limit
	if !found {
		if late {
			return true, "not_taken", fmt.Sprintf("intake did not take the canary bead within %s", limit)
		}
		return false, "", ""
	}
	switch item.State {
	case store.WorkStateDone:
		return true, "", ""
	case store.WorkStateFailed, store.WorkStateNeedsOwner, store.WorkStateHeld:
		if factoryFaults[item.ErrorKind] {
			return true, item.ErrorKind, fmt.Sprintf("job %s ended %s, phase %s: %s", item.ID, item.State, item.Phase, item.ErrorDetail)
		}
		return true, "", ""
	}
	if late {
		return true, "not_finished", fmt.Sprintf("job %s still %s (phase %s, last error %s: %s) after %s",
			item.ID, item.State, item.Phase, item.ErrorKind, item.ErrorDetail, limit)
	}
	return false, "", ""
}

// fileFault files one bead per fault kind; a repeat while it is open adds
// a note instead of a second bead. The bead's description leads with its
// fault data section — the pull request the canary's job opened, when it
// opened one — because the waiting page reads only that section: the error
// detail below it is the job's own output verbatim, and a line in it that
// looks like an address is not Vapula's to vouch for (vap-i6ch).
func (c Canary) fileFault(ctx context.Context, canaryID, kind, detail, prURL string) (string, error) {
	label := canaryFaultLabel + ":" + kind
	open, err := c.Beads.WithLabel(ctx, c.Cfg.FaultDatabase, label, false)
	if err != nil {
		return "", fmt.Errorf("list canary faults: %w", err)
	}
	line := fmt.Sprintf("Canary %s in %s: %s", canaryID, c.Cfg.Repo, detail)
	if len(open) > 0 {
		if err := c.Beads.Note(ctx, c.Cfg.FaultDatabase, open[0].ID, "Again: "+line); err != nil {
			return "", fmt.Errorf("note canary fault: %w", err)
		}
		return open[0].ID, nil
	}
	p := 1
	desc := line + "\n\nThe canary (vap-yk2y.10) hands the fleet a small fixed bead in " + c.Cfg.Repo +
		" on a schedule. This failure is the factory's (error kind " + kind + "), not the model's. " +
		"A repeat adds a note here while this bead is open."
	if section := adapters.FaultDataSection(adapters.FaultData{PRURL: prURL}); section != "" {
		desc = section + "\n" + desc
	}
	id, err := c.Beads.Create(ctx, c.Cfg.FaultDatabase, adapters.NewBead{
		Title:       fmt.Sprintf("Canary: the factory failed with %s", kind),
		Description: desc,
		IssueType:   "bug",
		Priority:    &p,
		Labels:      []string{"bug", canaryFaultLabel, label},
	})
	if err != nil {
		return "", fmt.Errorf("file canary fault: %w", err)
	}
	return id, nil
}

func stampOf(title string) (time.Time, bool) {
	m := canaryStamp.FindStringSubmatch(title)
	if m == nil {
		return time.Time{}, false
	}
	t, err := time.Parse(canaryStampFmt, m[1])
	return t, err == nil
}

// providerFailed is what a provider said that moved the job off its agent,
// or "" when it moved only for usage (the scheduler records a usage refusal
// as such, and a usage handover not at all).
func providerFailed(payloadJSON string) string {
	var p struct {
		Fails []harnesses.ProviderFailure `json:"provider_failures"`
	}
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	for _, f := range p.Fails {
		if f.Outcome != harnesses.OutcomeUsageLimit {
			return fmt.Sprintf("%s %s: %s", f.Provider, f.Outcome, f.Detail)
		}
	}
	return ""
}

func pinnedAgent(labels []string) string {
	for _, l := range labels {
		if agent, ok := strings.CutPrefix(l, "agent:"); ok {
			return agent
		}
	}
	return ""
}

// canaryBead is the fixed small task: a value and the test that checks it,
// for agent when one is named.
func canaryBead(now time.Time, agent string) adapters.NewBead {
	labels := []string{"fleet", canaryLabel}
	if agent != "" {
		labels = append(labels, "agent:"+agent)
	}
	stamp := now.Format(canaryStampFmt)
	p := 2
	return adapters.NewBead{
		Title: canaryStampTitle + stamp + ": set the canary stamp",
		Description: strings.Join([]string{
			"This bead is the fleet's scheduled canary (Vapula vap-yk2y.10): a small fixed task that checks the factory end to end.",
			"",
			"Change:",
			"- In src/pulseboard/canary.py, set `CANARY = \"" + stamp + "\"` (create the file if it is missing; keep only that one assignment and a one-line docstring).",
			"- In tests/test_canary.py, keep one unittest test that imports pulseboard.canary and asserts CANARY == \"" + stamp + "\".",
			"",
			"Done when the repository's verify command passes.",
		}, "\n"),
		IssueType: "task",
		Priority:  &p,
		Labels:    labels,
	}
}
