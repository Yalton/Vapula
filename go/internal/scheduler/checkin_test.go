package scheduler

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// checkinDriver does two commands and an edit, then keeps working quietly
// across two more check-in intervals.
type checkinDriver struct{ pause time.Duration }

func (d checkinDriver) Run(ctx context.Context, _ harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	call := func(id, kind, status string) {
		b, _ := json.Marshal(map[string]any{"type": "tool_call", "id": id + "-" + status, "callId": id, "kind": kind, "status": status,
			"title": "curl -H 'Authorization: token SECRET'"})
		sink(harnesses.Event{ID: id + status, Kind: "acp_tool_call", Text: string(b), Timestamp: time.Now()})
	}
	call("c1", "execute", "pending")
	call("c1", "execute", "completed")
	call("c2", "execute", "completed")
	call("e1", "edit", "completed")
	time.Sleep(d.pause)
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted}
}

// A running agent's job gets a check-in line every interval saying what it
// did since the last one, counting a tool call once however many updates it
// sends, and never quoting a command (vap-bzdl).
func TestARunningAgentsJobGetsCheckins(t *testing.T) {
	st := openTestStore(t)
	every := 300 * time.Millisecond
	g := GitPipelineExecutor{Store: st, Driver: checkinDriver{pause: 2*every + every/2}, CheckinInterval: &every}
	g.runAgent(context.Background(), "d-1", "t1", harnesses.RunSpec{})

	evs, err := st.OwnerMessageEvents(context.Background(), "d-1", CheckinEventPrefix)
	if err != nil || len(evs) != 2 {
		t.Fatalf("check-ins = %d (%v), want 2", len(evs), err)
	}
	var texts []string
	for _, ev := range evs {
		var body struct {
			Type, Text string
		}
		_ = json.Unmarshal([]byte(ev.BodyJSON), &body)
		if body.Type != CheckinEventType {
			t.Fatalf("check-in type %q", body.Type)
		}
		texts = append(texts, body.Text)
	}
	if !strings.HasPrefix(texts[0], "Check-in: in the last 300ms the agent ran 2 commands and edited a file; last action ") {
		t.Errorf("first = %q", texts[0])
	}
	if !strings.HasPrefix(texts[1], "Check-in: no agent actions in the last 300ms; last action ") {
		t.Errorf("second = %q", texts[1])
	}
	if strings.Contains(strings.Join(texts, " "), "SECRET") {
		t.Error("a check-in quoted a command")
	}
}

// Zero turns check-ins off.
func TestCheckinsOff(t *testing.T) {
	st := openTestStore(t)
	off := time.Duration(0)
	g := GitPipelineExecutor{Store: st, Driver: checkinDriver{pause: 50 * time.Millisecond}, CheckinInterval: &off}
	g.runAgent(context.Background(), "d-2", "t1", harnesses.RunSpec{})
	if evs, _ := st.OwnerMessageEvents(context.Background(), "d-2", CheckinEventPrefix); len(evs) != 0 {
		t.Fatalf("check-ins with the interval 0: %d", len(evs))
	}
}

func TestCheckinWording(t *testing.T) {
	c := newCheckins()
	now := time.Now()
	c.saw(map[string]any{"type": "tool_call", "callId": "a", "kind": "read"}, now.Add(-3*time.Minute))
	text, _ := c.line(30*time.Minute, now)
	if text != "Check-in: in the last 30 min the agent read a file; last action 3 min ago." {
		t.Errorf("text = %q", text)
	}
	if text, _ = c.line(time.Hour, now); text != "Check-in: no agent actions in the last hour; last action 3 min ago." {
		t.Errorf("text = %q", text)
	}
}
