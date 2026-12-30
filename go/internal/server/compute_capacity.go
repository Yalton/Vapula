package server

import (
	"fmt"
	"math"
	"time"
)

// What the router counts on each pool host, from its own record of runs (vap-lia4):
// docs/compute-offload.md, "Choosing a host", step 2. A runner says neither how many runs
// it holds nor how many of its cores are free; it lists the runs it holds (running_runs)
// and its limit (max_runs), and refuses a run beyond that limit with a 503. Without this
// count a host at its limit kept being chosen, and a client was sent back to it again and
// again while other hosts stood idle.

// leasedRunWindow is how long a run handed to a client, and not yet listed by its runner,
// holds a place on its host: the life of the ticket it was given (five minutes), and one
// heartbeat more. A lease the client never takes up, or that the runner refused without the
// client saying so, stops counting after it.
const leasedRunWindow = 5*time.Minute + 30*time.Second

// hostLoad is what the runs that hold a place on one host add up to.
type hostLoad struct {
	runs  int
	cores float64
}

// holdsPlace says whether the run takes one of its host's places now: until its result is in,
// while its runner lists it, and before the runner first lists it, for leasedRunWindow after
// the lease. One its client stopped still counts while the runner lists it, since the runner
// stops it only after the next heartbeat. The caller holds cp.mu.
func (cp *computePoolState) holdsPlace(rec *computeRunRecord, now time.Time) bool {
	if rec.Exit != nil {
		return false
	}
	if h := cp.hosts[rec.Host]; h != nil && h.listed[rec.ID] {
		return true
	}
	return rec.State == "leased" && !rec.seen && now.Sub(time.Unix(rec.Created, 0)) <= leasedRunWindow
}

// loads counts the runs that hold a place on each host, and the cores promised to them.
// The caller holds cp.mu.
func (cp *computePoolState) loads(now time.Time) map[string]hostLoad {
	out := make(map[string]hostLoad, len(cp.hosts))
	for _, rec := range cp.runs {
		if cp.holdsPlace(rec, now) {
			l := out[rec.Host]
			l.runs++
			l.cores += rec.CPUs
			out[rec.Host] = l
		}
	}
	return out
}

// showLoad fills in what the pool listing says of a host's runs: the runs it holds, and its
// cores less those promised to them. bin/vapula reads running (and pool list active_runs).
func (h *computeHostState) showLoad(l hostLoad) {
	h.ActiveRuns, h.Running = l.runs, l.runs
	h.FreeCores = math.Max(0, float64(h.Cores)-l.cores)
}

// promise is the cores a run of this size is counted for on h: what it asks for, or, when it
// asks for none, the most its runner gives one run. An old runner that says no limit counts
// as one core.
func (z runSize) promise(h *computeHostState) float64 {
	switch {
	case z.cpus > 0:
		return z.cpus
	case h.MaxRunCPUs > 0:
		return math.Min(h.MaxRunCPUs, float64(h.Cores))
	default:
		return 1
	}
}

// room says why h cannot take one more run of this size now, or "" when it can: its runner
// said the host is busy with other work, it holds as many runs as its runner takes, or it has
// fewer free cores than the run asks for. Each passes, so waiting can help.
func (z runSize) room(h *computeHostState, l hostLoad) string {
	switch {
	case h.Busy:
		return "busy with other work"
	case h.MaxRuns > 0 && l.runs >= h.MaxRuns:
		return fmt.Sprintf("it has %d runs, as many as it takes", l.runs)
	case float64(h.Cores)-l.cores < math.Ceil(z.promise(h)):
		return "too few of its cores are free"
	}
	return ""
}

// lease chooses the host for a run and, unless dryRun, records the run there as leased, both
// under one lock, so that two requests cannot be given the last place on a host.
func (cp *computePoolState) lease(id, pin string, requires []string, size runSize, slot slotWant, command []string, dryRun bool) (best *computeHostState, secret, refusal, reason string) {
	cp.mu.Lock()
	defer cp.mu.Unlock()
	now := time.Now()
	best, refusal, reason = cp.choose(pin, requires, size, slot, now)
	if best == nil {
		return nil, "", refusal, reason
	}
	if why := cp.power.refuses(size.promise(best), now); why != "" {
		return nil, "", why, "no host free"
	}
	if !dryRun {
		cp.power.started(size.promise(best), now)
		cp.runs[id] = &computeRunRecord{ID: id, Host: best.Name, DataURL: best.DataURL, State: "leased",
			Command: command, Created: now.Unix(), CPUs: size.promise(best)}
	}
	return best, cp.secrets[best.Name], "", ""
}

// choose picks, of the online hosts that have the labels, match the pin, allow a run of this
// size and have room for one more now, the one that ranks first for the run's kept build
// directory (slotWant.rank), and of equals the one with the most free cores. With none, it says whether waiting
// can help: "no host free" when a configured host that could take the run is full, busy with
// other work, offline or has not registered yet (as right after a vapulad restart), so
// `vapula run --wait` asks again (vap-4x5r); "no host can take the run" when no configured host
// could, so a wrong --requires or --host fails at once instead of waiting out --wait. The
// caller holds cp.mu.
func (cp *computePoolState) choose(pin string, requires []string, size runSize, slot slotWant, now time.Time) (best *computeHostState, refusal, reason string) {
	loads := cp.loads(now)
	tooSmall, later := 0, false
	bestFree, bestRank := 0.0, 0
	for name := range cp.secrets {
		if pin != "" && name != pin {
			continue
		}
		h := cp.hosts[name]
		if h == nil {
			later = true // not registered since vapulad started: its labels are not known yet
			continue
		}
		if !h.Enabled || !hostHasLabels(h.Labels, requires) {
			continue
		}
		if !h.live(now) {
			later = true
			continue
		}
		if !size.fits(h) || math.Ceil(size.cpus) > float64(h.Cores) {
			tooSmall++
			continue
		}
		l := loads[name]
		if size.room(h, l) != "" || cp.power.bars(name, now) != "" {
			later = true
			continue
		}
		free, rank := float64(h.Cores)-l.cores, slot.rank(h)
		if best == nil || rank > bestRank || (rank == bestRank && free > bestFree) {
			best, bestFree, bestRank = h, free, rank
		}
	}
	switch {
	case best != nil:
		return best, "", ""
	case later:
		return nil, "no online compute pool host can take this run yet", "no host free"
	case tooSmall > 0:
		// Not a matter of waiting: every host that could run it allows less in one run.
		return nil, fmt.Sprintf("no pool host allows %s in one run", size), "no host can take the run"
	case pin != "":
		return nil, fmt.Sprintf("no enabled pool host %q with labels %v", pin, requires), "no host can take the run"
	default:
		return nil, fmt.Sprintf("no enabled pool host has labels %v", requires), "no host can take the run"
	}
}

// hostWork is what a runner says, at registration and with each heartbeat, of the work on its
// host that is not the pool's. A key it leaves out (an older runner) changes nothing.
type hostWork struct {
	Busy                *bool    `json:"busy"`
	BusyReason          string   `json:"busy_reason"`
	HostCores           *int     `json:"host_cores"`
	CoresInUseElsewhere *float64 `json:"cores_in_use_elsewhere"`
}

// maxBusyReason is the most of a runner's reason for being busy that is kept, as the runner cuts it.
const maxBusyReason = 200

func (w hostWork) apply(h *computeHostState) {
	if w.Busy != nil {
		h.Busy, h.BusyReason = *w.Busy, ""
		if *w.Busy {
			if r := []rune(w.BusyReason); len(r) > maxBusyReason {
				w.BusyReason = string(r[:maxBusyReason])
			}
			h.BusyReason = w.BusyReason
		}
	}
	if w.HostCores != nil && *w.HostCores > 0 {
		h.HostCores = *w.HostCores
	}
	if w.CoresInUseElsewhere != nil && *w.CoresInUseElsewhere >= 0 {
		used := *w.CoresInUseElsewhere
		h.CoresInUseElsewhere = &used
	}
}
