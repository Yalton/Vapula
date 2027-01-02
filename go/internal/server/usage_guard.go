package server

import (
	"fmt"
	"log"
	"net/http"
	"slices"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// The usage guard (vap-9dhmp; docs/job-api.md): GET /api/v1/usage-guard
// answers every starter whether this work may start now, and on which
// provider. Only background work is held back, and only on a provider with a
// limit (Claude, 90 percent of its week). Basic work and work the owner asked
// for never are. The limits are settings (fleet.usage_guard); the readings
// come from a usageSource (usage_source.go).

// The kinds of work a starter asks about. The starter's own settings decide
// what is basic.
const (
	usageKindBackground = "background"
	usageKindBasic      = "basic"
	usageKindOwnerAsked = "owner-asked"
)

const (
	defaultUsageMaxAge     = 30 * time.Minute
	defaultFiveHourLimit   = 70.0
	defaultUsageAnswerFile = "~/.local/state/usage-guard/answer.json"
	maxUsageReason         = 200
	usageTimeLayout        = "Mon Jan 2 3:04 PM MST"
)

// UsageGuardSettings is settings.json fleet.usage_guard. It is filled with
// the defaults when absent, so saving the settings keeps them.
type UsageGuardSettings struct {
	// MaxAgeMinutes is how long the last good reading counts.
	MaxAgeMinutes int `json:"max_age_minutes,omitempty"`
	// AnswerFile is where vapulad saves the answer for the usage hook on its
	// own machine; "" writes none.
	AnswerFile *string `json:"answer_file,omitempty"`
	// BasicClients are the API clients whose jobs are basic work (renewing
	// sign-ins, backups, repairs of an outage): no usage line holds them.
	BasicClients []string `json:"basic_clients,omitempty"`
	// Providers are answered for, in the order work is offered to them.
	Providers []UsageGuardProvider `json:"providers,omitempty"`
}

// UsageGuardProvider is one provider the guard answers for.
type UsageGuardProvider struct {
	Name string `json:"name"`
	// Source is its name at the usage source; "" means Name.
	Source string `json:"source,omitempty"`
	// LimitPercent is the percent of its week at which background work stops;
	// nil is no limit.
	LimitPercent *float64 `json:"limit_percent,omitempty"`
	// FiveHourLimitPercent is the percent of its five-hour window at which
	// Vapula's own jobs stop; filled with the default when absent.
	FiveHourLimitPercent *float64 `json:"five_hour_limit_percent,omitempty"`
}

func (p UsageGuardProvider) source() string {
	if p.Source != "" {
		return p.Source
	}
	return p.Name
}

func (g UsageGuardSettings) maxAge() time.Duration {
	if g.MaxAgeMinutes > 0 {
		return time.Duration(g.MaxAgeMinutes) * time.Minute
	}
	return defaultUsageMaxAge
}

// defaultUsageGuard is the owner's rule of 2027-01-01.
func defaultUsageGuard() *UsageGuardSettings {
	claude, file := 90.0, defaultUsageAnswerFile
	return &UsageGuardSettings{
		MaxAgeMinutes: int(defaultUsageMaxAge / time.Minute),
		AnswerFile:    &file,
		Providers: []UsageGuardProvider{
			{Name: "claude", LimitPercent: &claude},
			{Name: "codex"},
			{Name: "gemini", Source: "antigravity"},
		},
	}
}

// fillUsageGuard gives f the defaults of whatever fleet.usage_guard leaves
// out. A file from before the two lines were split has one
// fleet.usage_threshold; it becomes the five-hour line and is not saved again.
func fillUsageGuard(f *FleetLimits) {
	def := defaultUsageGuard()
	var g UsageGuardSettings
	if f.UsageGuard != nil {
		g = *f.UsageGuard
	}
	if g.MaxAgeMinutes == 0 {
		g.MaxAgeMinutes = def.MaxAgeMinutes
	}
	if g.AnswerFile == nil {
		g.AnswerFile = def.AnswerFile
	}
	if len(g.Providers) == 0 {
		g.Providers = def.Providers
	}
	five := defaultFiveHourLimit
	if t := f.LegacyUsageThreshold; t != nil {
		// 0 switched the old gate off: only a used-up window holds.
		if five = *t; five <= 0 {
			five = 100
		}
	}
	g.Providers = slices.Clone(g.Providers)
	for i := range g.Providers {
		if g.Providers[i].FiveHourLimitPercent == nil {
			line := five
			g.Providers[i].FiveHourLimitPercent = &line
		}
	}
	f.UsageGuard, f.LegacyUsageThreshold = &g, nil
}

func validateUsageGuard(g *UsageGuardSettings) *settingsError {
	bad := func(format string, args ...any) *settingsError {
		return &settingsError{message: fmt.Sprintf(format, args...), field: "fleet.usage_guard"}
	}
	if g == nil {
		return nil
	}
	if g.MaxAgeMinutes < 0 {
		return bad("max_age_minutes may not be negative")
	}
	seen := map[string]bool{}
	for _, p := range g.Providers {
		if p.Name == "" || seen[p.Name] {
			return bad("every provider needs its own name")
		}
		seen[p.Name] = true
		if l := p.LimitPercent; l != nil && (*l < 0 || *l > 100) {
			return bad("%s: limit_percent must be from 0 to 100", p.Name)
		}
		if l := p.FiveHourLimitPercent; l != nil && (*l < 0 || *l > 100) {
			return bad("%s: five_hour_limit_percent must be from 0 to 100", p.Name)
		}
	}
	return nil
}

// usageProviderAnswer is one provider in the answer. Its used_percent,
// resets_at and read_at are the fields of the usage hook's answer file; a
// provider never read has no used_percent.
type usageProviderAnswer struct {
	LimitPercent *float64   `json:"limit_percent"`
	UsedPercent  *float64   `json:"used_percent,omitempty"`
	ResetsAt     *time.Time `json:"resets_at"`
	ReadAt       *time.Time `json:"read_at,omitempty"`
	AgeSeconds   *int64     `json:"age_seconds,omitempty"`
	HasRoom      bool       `json:"has_room"`
	// Reason says why it has no room, or why its reading could not be renewed.
	Reason string `json:"reason,omitempty"`
}

// usageAnswerFile is the part of the answer the usage hook reads from disk.
type usageAnswerFile struct {
	Version   int                            `json:"version"`
	Providers map[string]usageProviderAnswer `json:"providers"`
}

// usageAnswer is the body of GET /api/v1/usage-guard; saved as it is, it is
// also a valid answer file of the usage hook.
type usageAnswer struct {
	usageAnswerFile
	Kind    string `json:"kind"`
	Allowed bool   `json:"allowed"`
	// Provider is the one asked about, else the one to start on.
	Provider string `json:"provider,omitempty"`
	Reason   string `json:"reason"`
}

// judgeUsage is what p's last good reading r says at now; why is the error of
// the latest attempt to read it, if any.
func judgeUsage(p UsageGuardProvider, r *usageReading, why string, now time.Time, maxAge time.Duration) usageProviderAnswer {
	a := usageProviderAnswer{LimitPercent: p.LimitPercent}
	var age time.Duration
	var ahead, passed bool
	if r != nil {
		used, readAt := r.Used, r.ReadAt.UTC()
		age = max(0, now.Sub(r.ReadAt))
		seconds := int64(age / time.Second)
		a.UsedPercent, a.ReadAt, a.AgeSeconds = &used, &readAt, &seconds
		if r.ResetsAt != nil {
			at := r.ResetsAt.UTC()
			a.ResetsAt = &at
			ahead, passed = at.After(now), !at.After(now)
		}
	}
	name := displayProvider(p.Name)
	fresh := r != nil && age <= maxAge
	switch {
	case p.LimitPercent == nil:
		// Without a limit only a week known to be used up takes its room away.
		if r != nil && r.Used >= 100 && (ahead || fresh && !passed) {
			a.Reason = name + "'s week is used up"
		}
	case r == nil:
		a.Reason = "There is no usage reading for " + name
	case !fresh:
		a.Reason = fmt.Sprintf("The last usage reading for %s is %.0f minutes old", name, age.Minutes())
	case r.Used >= *p.LimitPercent:
		a.Reason = fmt.Sprintf("%s has used %.0f percent of its week, and background work stops at %g", name, r.Used, *p.LimitPercent)
		if a.ResetsAt != nil {
			a.Reason += ". Its week starts again " + a.ResetsAt.Local().Format(usageTimeLayout)
		}
	}
	a.HasRoom = a.Reason == ""
	if why != "" {
		if a.Reason != "" {
			a.Reason += " (reading it fails: " + why + ")"
		} else {
			a.Reason = "Reading it fails: " + why
		}
	}
	return a
}

func displayProvider(name string) string {
	if name == "" {
		return name
	}
	return strings.ToUpper(name[:1]) + name[1:]
}

// usageRoom says how much of its week a provider with room has used.
func usageRoom(a usageProviderAnswer, maxAge time.Duration) string {
	if a.UsedPercent == nil || time.Duration(*a.AgeSeconds)*time.Second > maxAge {
		return "how much of its week is used is not known"
	}
	return fmt.Sprintf("%.0f percent of its week used", *a.UsedPercent)
}

// decide fills in whether kind may start and where. asked is the provider the
// starter named, or ""; order is the providers of the settings.
func (a *usageAnswer) decide(asked string, order []UsageGuardProvider, maxAge time.Duration) {
	var open []string
	for _, p := range order {
		if a.Providers[p.Name].HasRoom {
			open = append(open, p.Name)
		}
	}
	first := asked
	if first == "" {
		first = order[0].Name
	}
	if a.Kind != usageKindBackground {
		a.Allowed, a.Provider = true, first
		if asked == "" && len(open) > 0 {
			a.Provider = open[0]
		}
		a.Reason = "Basic work is never held back by a usage limit."
		if a.Kind == usageKindOwnerAsked {
			a.Reason = "Work the owner asked for is not held back by a weekly limit. The start is logged."
		}
		return
	}
	p := a.Providers[first]
	name := displayProvider(first)
	switch {
	case p.LimitPercent == nil && asked != "":
		a.Allowed, a.Provider, a.Reason = true, asked, name+" has no limit."
		if !p.HasRoom {
			a.Reason = name + " has no limit, but it has no room. " + p.Reason + "."
		}
	case p.HasRoom:
		a.Allowed, a.Provider = true, first
		a.Reason = fmt.Sprintf("%s has room: %s.", name, usageRoom(p, maxAge))
	default:
		var places []string
		for _, other := range open {
			if other != first {
				places = append(places, fmt.Sprintf("%s can take it (%s)", displayProvider(other), usageRoom(a.Providers[other], maxAge)))
			}
		}
		elsewhere := strings.Join(places, "; ")
		if elsewhere == "" {
			elsewhere = "No other provider has room, so this has to wait"
		}
		a.Provider, a.Reason = asked, p.Reason+". "+elsewhere+"."
		// A starter that named no provider is sent to one with room.
		if asked == "" && len(open) > 0 {
			a.Allowed, a.Provider = true, open[0]
		}
	}
}

// usageReason is the owner-asked reason as it is kept and logged: one line of
// at most maxUsageReason characters.
func usageReason(reason string) string {
	reason = strings.Join(strings.Fields(reason), " ")
	if runes := []rune(reason); len(runes) > maxUsageReason {
		return string(runes[:maxUsageReason])
	}
	return reason
}

// basicClient reports whether settings name the API client's jobs basic work.
func (s *Server) basicClient(name string) bool {
	cfg, err := s.settings.Load()
	return err == nil && name != "" && slices.Contains(cfg.Fleet.UsageGuard.BasicClients, name)
}

// usageProviders judges every provider of the settings at now.
func (s *Server) usageProviders() (usageAnswerFile, UsageGuardSettings, error) {
	file, g, _, err := s.judgeUsageProviders()
	if err == nil {
		// The lines of Vapula's own jobs judge these states themselves.
		s.closeUnusable(file, g)
	}
	return file, g, err
}

// judgeUsageProviders is usageProviders with the readings it judged, keyed by
// the source's provider names.
func (s *Server) judgeUsageProviders() (usageAnswerFile, UsageGuardSettings, map[string]usageReading, error) {
	cfg, err := s.settings.Load()
	if err != nil {
		return usageAnswerFile{}, UsageGuardSettings{}, nil, err
	}
	g := *cfg.Fleet.UsageGuard
	now := s.clock()
	readings, why := s.usageGuard.readings(now)
	out := usageAnswerFile{Version: 1, Providers: map[string]usageProviderAnswer{}}
	for _, p := range g.Providers {
		var r *usageReading
		if got, ok := readings[p.source()]; ok {
			r = &got
		}
		failure, named := why[p.source()]
		if !named && (r != nil || p.LimitPercent != nil) {
			failure = why[anyProvider]
		}
		out.Providers[p.Name] = judgeUsage(p, r, failure, now, g.maxAge())
	}
	return out, g, readings, nil
}

// closeUnusable takes the room of a provider that cannot take work now,
// whatever its week says: signed out, refused for its usage limit, or out of
// credits. A reading that merely failed does not: the last good one counts.
func (s *Server) closeUnusable(file usageAnswerFile, g UsageGuardSettings) {
	statuses, err := s.providerStatuses()
	if err != nil {
		return // nothing is known beyond the readings
	}
	for _, p := range g.Providers {
		why := ""
		switch st := statuses[p.source()]; st.State {
		case signedOutState:
			why = " needs a new sign-in"
		case refusedState:
			why = " refused a job for its usage limit"
		case creditsState:
			why = " is out: " + st.Detail
		}
		if why != "" {
			a := file.Providers[p.Name]
			a.HasRoom, a.Reason = false, strings.TrimSuffix(displayProvider(p.Name)+why, ".")
			file.Providers[p.Name] = a
		}
	}
}

func (s *Server) registerUsageGuardRoute() {
	s.mux.Handle("GET /api/v1/usage-guard", s.requireAuth(http.HandlerFunc(s.handleUsageGuard)))
}

func (s *Server) handleUsageGuard(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	kind := q.Get("kind")
	if kind == "" {
		kind = usageKindBackground // work without a mark is background
	}
	if kind != usageKindBackground && kind != usageKindBasic && kind != usageKindOwnerAsked {
		writeError(w, r, http.StatusBadRequest, "kind must be background, basic or owner-asked", "kind", nil)
		return
	}
	reason := usageReason(q.Get("reason"))
	if kind == usageKindOwnerAsked && reason == "" {
		writeError(w, r, http.StatusBadRequest, "owner-asked work needs a short reason: add reason=", "reason", nil)
		return
	}
	file, g, err := s.usageProviders()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	asked := ""
	if want := q.Get("provider"); want != "" {
		for _, p := range g.Providers {
			if want == p.Name || want == p.source() {
				asked = p.Name
			}
		}
		if asked == "" {
			writeError(w, r, http.StatusBadRequest, "unknown provider "+want, "provider", nil)
			return
		}
	}
	a := usageAnswer{usageAnswerFile: file, Kind: kind}
	a.decide(asked, g.Providers, g.maxAge())
	if kind == usageKindOwnerAsked {
		log.Printf("usage guard: owner-asked start: reason=%q provider=%s client=%q request_id=%s",
			reason, a.Provider, clientName(r), adapters.RequestIDFromContext(r.Context()))
	}
	writeJSON(w, http.StatusOK, a)
}
