package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// The pool's hosts share one power supply, and it is the ceiling on how much can run at once
// (vap-kpp2). The router reads how loaded it is and starts nothing new above one limit, spaces
// the starts of heavy runs so that each shows in the reading before the next, and stops the
// newest run when the load stays above a second limit. docs/compute-offload.md, "Power".

// VapulaPowerConfig is `compute.power` of config.json. With no source nothing is read or held.
type VapulaPowerConfig struct {
	// Source names the kind of reading (powerMeters); URL and Query are what that kind needs.
	Source string `json:"source"`
	URL    string `json:"url"`
	Query  string `json:"query"`
	// StartMax is the highest load, in percent, at which a run may start.
	StartMax float64 `json:"start_max,omitempty"`
	// StopAbove is the load above which, after StopAfterSeconds, the newest run is stopped.
	StopAbove        float64 `json:"stop_above,omitempty"`
	StopAfterSeconds int     `json:"stop_after_seconds,omitempty"`
	// A run of HeavyCPUs cores or more starts HeavySpacingSeconds after the one before it.
	HeavyCPUs           float64 `json:"heavy_cpus,omitempty"`
	HeavySpacingSeconds int     `json:"heavy_spacing_seconds,omitempty"`
	ReadEverySeconds    int     `json:"read_every_seconds,omitempty"`
	// NeedReading names the hosts that are given no run while there is no reading.
	NeedReading []string `json:"hosts_that_need_a_reading,omitempty"`
}

// powerMeter is one way to read the load of the power supply, in percent, and when it was measured.
type powerMeter interface {
	Read(ctx context.Context) (load float64, measured time.Time, err error)
}

// powerMeters are the kinds of reading `source` can name.
var powerMeters = map[string]func(VapulaPowerConfig) powerMeter{
	"prometheus": func(c VapulaPowerConfig) powerMeter { return prometheusMeter{url: c.URL, series: c.Query} },
}

// prometheusMeter takes the newest sample of the one series a selector names. It asks for the
// samples of the last five minutes and not for the current value: that one carries the time of
// the query, so a sample nobody has renewed for minutes would look new (vap-kpp2.3).
type prometheusMeter struct{ url, series string }

func (m prometheusMeter) Read(ctx context.Context) (float64, time.Time, error) {
	none := time.Time{}
	target := strings.TrimRight(m.url, "/") + "/api/v1/query?" + url.Values{"query": {m.series + "[5m]"}}.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return 0, none, err
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return 0, none, err
	}
	defer resp.Body.Close()
	var answer struct {
		Data struct {
			Result []struct {
				Values [][2]any `json:"values"`
			} `json:"result"`
		} `json:"data"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&answer); err != nil {
		return 0, none, fmt.Errorf("HTTP %d: %w", resp.StatusCode, err)
	}
	if n := len(answer.Data.Result); n != 1 || len(answer.Data.Result[0].Values) == 0 {
		return 0, none, fmt.Errorf("HTTP %d: the query gives %d series with samples, not one", resp.StatusCode, n)
	}
	samples := answer.Data.Result[0].Values
	last := samples[len(samples)-1]
	seconds, _ := last[0].(float64)
	text, _ := last[1].(string)
	load, err := strconv.ParseFloat(text, 64)
	if err != nil || !(load >= 0 && load <= 1000) { // written so that NaN fails it
		return 0, none, fmt.Errorf("the reading is %q, not a percentage", text)
	}
	return load, time.UnixMilli(int64(seconds * 1000)), nil
}

// powerGate is what the router knows of the power supply. cp.mu guards it. A nil gate holds nothing.
type powerGate struct {
	cfg       VapulaPowerConfig
	meter     powerMeter
	load      float64
	readAt    time.Time // when the last good reading was measured
	highSince time.Time // since when every reading was above StopAbove; zero when the last was not
	lastHeavy time.Time // when the last heavy run was given a host
}

func newPowerGate(cfg VapulaPowerConfig) *powerGate {
	if cfg.Source == "" {
		return nil
	}
	orDefault(&cfg.StartMax, 80)
	orDefault(&cfg.StopAbove, 95)
	orDefault(&cfg.StopAfterSeconds, 120)
	orDefault(&cfg.HeavyCPUs, 4)
	orDefault(&cfg.HeavySpacingSeconds, 120)
	orDefault(&cfg.ReadEverySeconds, 15)
	g := &powerGate{cfg: cfg}
	if make := powerMeters[cfg.Source]; make != nil {
		g.meter = make(cfg)
	} else {
		log.Printf("compute pool: power source %q is not known; there will be no reading", cfg.Source)
	}
	return g
}

func orDefault[T int | float64](v *T, usual T) {
	if *v <= 0 {
		*v = usual
	}
}

// fresh says whether the last good reading still counts: it was measured at most four readings ago.
func (g *powerGate) fresh(now time.Time) bool {
	return !g.readAt.IsZero() && now.Sub(g.readAt) <= 4*time.Duration(g.cfg.ReadEverySeconds)*time.Second
}

// hold says why no run may start now, or "".
func (g *powerGate) hold(now time.Time) string {
	if g == nil || !g.fresh(now) || g.load <= g.cfg.StartMax {
		return ""
	}
	return fmt.Sprintf("the power supply is at %.0f%%, and no run starts above %.0f%%", g.load, g.cfg.StartMax)
}

// holdHeavy says why no run of HeavyCPUs or more may start now, or "".
func (g *powerGate) holdHeavy(now time.Time) string {
	if g == nil {
		return ""
	}
	left := time.Duration(g.cfg.HeavySpacingSeconds)*time.Second - now.Sub(g.lastHeavy)
	if left <= 0 {
		return ""
	}
	return fmt.Sprintf("another large run started less than %d seconds ago", g.cfg.HeavySpacingSeconds)
}

// refuses says why a run of *cpus* cores may not start now, or "".
func (g *powerGate) refuses(cpus float64, now time.Time) string {
	if why := g.hold(now); why != "" {
		return why
	}
	if g != nil && cpus >= g.cfg.HeavyCPUs {
		return g.holdHeavy(now)
	}
	return ""
}

// started notes that a run of *cpus* cores was given a host.
func (g *powerGate) started(cpus float64, now time.Time) {
	if g != nil && cpus >= g.cfg.HeavyCPUs {
		g.lastHeavy = now
	}
}

// bars says why the host is given no run for want of a reading, or "".
func (g *powerGate) bars(host string, now time.Time) string {
	if g == nil || g.fresh(now) {
		return ""
	}
	for _, name := range g.cfg.NeedReading {
		if name == host {
			return "there is no reading of the power supply"
		}
	}
	return ""
}

// show is what the pool listing says of the power supply; bin/vapula reads hold, hold_large
// and large_cpus.
func (g *powerGate) show(now time.Time) map[string]any {
	if g == nil {
		return nil
	}
	out := map[string]any{"hold": g.hold(now), "hold_large": g.holdHeavy(now), "large_cpus": g.cfg.HeavyCPUs, "load": nil}
	if g.fresh(now) {
		out["load"] = g.load
	}
	return out
}

// takeReading records one reading and stops the newest run when the load has been above StopAbove
// for StopAfterSeconds. It then waits as long again before it stops another. A failed or old
// reading ends the count: nothing is stopped on a load nobody saw. The caller holds cp.mu.
func (cp *computePoolState) takeReading(load float64, measured time.Time, err error, now time.Time) {
	g := cp.power
	if err == nil {
		g.load, g.readAt = load, measured
		if measured.After(now) { // the meter's clock is ahead; the reading must still grow old
			g.readAt = now
		}
	}
	if err != nil || !g.fresh(now) {
		g.highSince = time.Time{}
		return
	}
	switch {
	case load <= g.cfg.StopAbove:
		g.highSince = time.Time{}
	case g.highSince.IsZero():
		g.highSince = now
	case now.Sub(g.highSince) >= time.Duration(g.cfg.StopAfterSeconds)*time.Second:
		g.highSince = now
		if rec := cp.newestRun(now); rec != nil {
			rec.State = "stopped" // its runner stops it at its next heartbeat
			rec.FailureReason = fmt.Sprintf("the power supply was above %.0f%% for %d seconds, so Vapula stopped the newest run",
				g.cfg.StopAbove, g.cfg.StopAfterSeconds)
			log.Printf("compute pool: run %s on %s is stopped: the power supply is at %.0f%%", rec.ID, rec.Host, load)
		}
	}
}

// newestRun is the run that was given its host last, of those that hold a place and were not
// stopped already. The caller holds cp.mu.
func (cp *computePoolState) newestRun(now time.Time) (newest *computeRunRecord) {
	for _, rec := range cp.runs {
		if rec.State == "stopped" || !cp.holdsPlace(rec, now) {
			continue
		}
		if newest == nil || rec.Created > newest.Created || (rec.Created == newest.Created && rec.ID > newest.ID) {
			newest = rec
		}
	}
	return newest
}

// WatchPower reads the power supply until ctx ends; with none configured it returns at once.
func (s *Server) WatchPower(ctx context.Context) {
	cp := s.computePool
	if cp == nil || cp.power == nil || cp.power.meter == nil {
		return
	}
	every := time.Duration(cp.power.cfg.ReadEverySeconds) * time.Second
	t := time.NewTicker(every)
	defer t.Stop()
	failing := false
	for {
		one, cancel := context.WithTimeout(ctx, every)
		load, measured, err := cp.power.meter.Read(one)
		cancel()
		if ctx.Err() != nil {
			return
		}
		now := time.Now()
		cp.mu.Lock()
		cp.takeReading(load, measured, err, now)
		if err == nil && !cp.power.fresh(now) {
			err = fmt.Errorf("the newest one is from %s", measured.Format(time.RFC3339))
		}
		cp.mu.Unlock()
		if (err != nil) != failing { // said once when it starts to fail, and once when it is back
			failing = err != nil
			if failing {
				log.Printf("compute pool: no reading of the power supply: %v", err)
			} else {
				log.Printf("compute pool: the power supply is read again: %.0f%%", load)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}
