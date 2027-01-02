package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// Check-ins (vap-bzdl, owner 2026-12-13): while an agent runs, the job's
// record gets a short line at a set interval saying what the agent did since
// the last line and when it last acted, so a job working for hours is seen to
// be working. Only silence past the idle limit stops a job; there is no
// total-time cap. Clients such as Paperclip relay the line from the job API.

// CheckinEventPrefix starts the event id of every check-in line.
const CheckinEventPrefix = "checkin-"

// activityKind is one kind of agent action, counted for a check-in.
type activityKind struct {
	label, verb, one, many string
}

var activityKinds = map[string]activityKind{
	"command": {"ran a command", "ran", "a command", "commands"},
	"edit":    {"edited a file", "edited", "a file", "files"},
	"read":    {"read a file", "read", "a file", "files"},
	"search":  {"searched the code", "searched the code", "once", "times"},
	"fetch":   {"fetched a web page", "fetched", "a web page", "web pages"},
	"checks":  {"ran the checks", "ran the checks", "once", "times"},
	"message": {"wrote a message", "wrote", "a message", "messages"},
	"tool":    {"used a tool", "used", "a tool", "tools"},
}

// activityOrder is the order kinds are listed in a check-in.
var activityOrder = []string{"command", "edit", "read", "search", "fetch", "checks", "message", "tool"}

// eventActivity names the kind of a stored worker event and the id that
// identifies one action (a tool call reports several updates), or "" when
// it is not an action.
func eventActivity(ev map[string]any) (kind, id string) {
	str := func(k string) string { s, _ := ev[k].(string); return s }
	if str("type") != "tool_call" {
		if str("kind") == "MessageEvent" {
			return "message", str("id")
		}
		return "", ""
	}
	id = str("callId")
	if id == "" {
		id = str("id")
	}
	switch str("kind") {
	case "execute":
		return "command", id
	case "edit":
		return "edit", id
	case "read":
		return "read", id
	case "search":
		return "search", id
	case "fetch":
		return "fetch", id
	}
	switch str("tool") {
	case "verify":
		return "checks", "verify"
	case "shell", "bash":
		return "command", id
	case "edit", "write", "patch":
		return "edit", id
	case "read":
		return "read", id
	case "grep", "glob", "list":
		return "search", id
	case "webfetch":
		return "fetch", id
	}
	return "tool", id
}

// ActivityLabel names a stored worker event (its body JSON) in a few plain
// words. It names the kind of action only, never a command or its output,
// which can hold secrets.
func ActivityLabel(body string) string {
	var ev map[string]any
	_ = json.Unmarshal([]byte(body), &ev)
	if kind, _ := eventActivity(ev); kind != "" {
		return activityKinds[kind].label
	}
	return "worked"
}

// checkins counts an agent's actions between check-in lines.
type checkins struct {
	mu    sync.Mutex
	seen  map[string]bool // action ids counted since the last line
	count map[string]int
	last  time.Time // the agent's last action
}

func newCheckins() *checkins {
	return &checkins{seen: map[string]bool{}, count: map[string]int{}}
}

func (c *checkins) saw(ev map[string]any, at time.Time) {
	kind, id := eventActivity(ev)
	c.mu.Lock()
	defer c.mu.Unlock()
	c.last = at
	if kind == "" || c.seen[kind+"/"+id] {
		return
	}
	c.seen[kind+"/"+id] = true
	c.count[kind]++
}

// line is the check-in text for the interval just ended, and resets the counts.
func (c *checkins) line(interval time.Duration, now time.Time) (string, time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	var parts []string
	for _, k := range activityOrder {
		n := c.count[k]
		if n == 0 {
			continue
		}
		a := activityKinds[k]
		what := a.one
		if n > 1 {
			what = fmt.Sprintf("%d %s", n, a.many)
		}
		parts = append(parts, a.verb+" "+what)
	}
	last := c.last
	c.seen, c.count = map[string]bool{}, map[string]int{}
	span := shortSpan(interval)
	when := "no action yet"
	if !last.IsZero() {
		when = "last action " + agoText(now.Sub(last))
	}
	if len(parts) == 0 {
		return fmt.Sprintf("Check-in: no agent actions in the last %s; %s.", span, when), last
	}
	return fmt.Sprintf("Check-in: in the last %s the agent %s; %s.", span, joinList(parts), when), last
}

func joinList(parts []string) string {
	if len(parts) == 1 {
		return parts[0]
	}
	return strings.Join(parts[:len(parts)-1], ", ") + " and " + parts[len(parts)-1]
}

func shortSpan(d time.Duration) string {
	if d >= time.Hour && d%time.Hour == 0 {
		h := int(d / time.Hour)
		if h == 1 {
			return "hour"
		}
		return fmt.Sprintf("%d hours", h)
	}
	if m := int(d.Round(time.Minute) / time.Minute); m >= 1 {
		return fmt.Sprintf("%d min", m)
	}
	return d.String()
}

func agoText(d time.Duration) string {
	if d < time.Minute {
		return "just now"
	}
	return shortSpan(d) + " ago"
}

// checkinInterval is how often a running agent's job gets a check-in line.
func (g GitPipelineExecutor) checkinInterval() time.Duration {
	if g.CheckinInterval != nil {
		return *g.CheckinInterval
	}
	return config.DefaultLimits().CheckinInterval
}

// runAgent runs one agent session for the job, storing its events and
// posting a check-in line on the job every check-in interval until it ends.
func (g GitPipelineExecutor) runAgent(ctx context.Context, threadID, runTag string, spec harnesses.RunSpec) harnesses.RunResult {
	return g.runAgentWatched(ctx, threadID, runTag, spec, nil)
}

// runAgentWatched is runAgent that also passes each event to watch.
func (g GitPipelineExecutor) runAgentWatched(ctx context.Context, threadID, runTag string, spec harnesses.RunSpec, watch func(harnesses.Event)) harnesses.RunResult {
	c := newCheckins()
	stop := g.startCheckins(ctx, threadID, runTag, c)
	defer stop()
	return g.Driver.Run(ctx, spec, func(ev harnesses.Event) {
		if watch != nil {
			watch(ev)
		}
		if payload := g.recordWorkerEvent(ctx, threadID, runTag, ev); payload != nil {
			at := ev.Timestamp
			if at.IsZero() {
				at = time.Now()
			}
			c.saw(payload, at)
		}
	})
}

func (g GitPipelineExecutor) startCheckins(ctx context.Context, threadID, runTag string, c *checkins) func() {
	every := g.checkinInterval()
	if every <= 0 || g.Store == nil || threadID == "" {
		return func() {}
	}
	done := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		// A panic ends the check-ins, not vapulad (vap-l88us).
		defer logPanic("job check-ins")
		t := time.NewTicker(every)
		defer t.Stop()
		for {
			select {
			case <-done:
				return
			case <-ctx.Done():
				return
			case now := <-t.C:
				text, last := c.line(every, now)
				g.recordCheckin(ctx, threadID, runTag, text, last, now)
			}
		}
	}()
	return func() { close(done); wg.Wait() }
}

// CheckinEventType is a check-in line's event type: Vapula's own note, shown
// apart from what the agent or a team lead says.
const CheckinEventType = "fleet.checkin"

// recordCheckin stores one check-in line on the job as a Vapula note.
func (g GitPipelineExecutor) recordCheckin(ctx context.Context, threadID, runTag, text string, last, now time.Time) {
	id := fmt.Sprintf("%s%s-%d", CheckinEventPrefix, runTag, now.UnixNano())
	payload := map[string]any{"id": id, "type": CheckinEventType, "text": text, "timestamp": now.UTC().UnixMilli()}
	if !last.IsZero() {
		payload["last_activity_at"] = last.UTC().Format(time.RFC3339)
	}
	body, _ := json.Marshal(payload)
	seq, _ := g.Store.AddEvent(ctx, store.ThreadEvent{ThreadID: threadID, EventID: id, BodyJSON: string(body)})
	if g.OnPublish != nil && seq > 0 {
		g.OnPublish(threadID, map[string]any{"type": "event", "seq": seq, "series": 0, "bead_seq": 0, "piece_id": "", "role": "", "event": payload})
	}
}
