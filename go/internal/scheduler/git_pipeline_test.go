package scheduler

import (
	"testing"
	"time"
)

func TestTranslateOpenCodeLine(t *testing.T) {
	now := time.UnixMilli(1700000000000)

	t.Run("tool_use maps to tool_call", func(t *testing.T) {
		line := `{"type":"tool_use","timestamp":1796579906978,"part":{"id":"prt_1","messageID":"msg_1","tool":"bash","callID":"call_1","state":{"status":"completed","input":{"command":"ls"},"output":"README.md\n","title":"ls"}}}`
		ev, ok := TranslateOpenCodeLine(line, "fb1", now)
		if !ok {
			t.Fatalf("expected ok=true")
		}
		if ev["type"] != "tool_call" || ev["tool"] != "bash" || ev["callId"] != "call_1" {
			t.Fatalf("unexpected tool_call event: %#v", ev)
		}
		if ev["output"] != "README.md\n" {
			t.Fatalf("unexpected output: %#v", ev["output"])
		}
	})

	t.Run("text maps to assistant MessageEvent", func(t *testing.T) {
		line := `{"type":"text","timestamp":1796579911962,"part":{"id":"prt_2","messageID":"msg_2","type":"text","text":"Fixed word_count."}}`
		ev, ok := TranslateOpenCodeLine(line, "fb2", now)
		if !ok {
			t.Fatalf("expected ok=true")
		}
		if ev["kind"] != "MessageEvent" {
			t.Fatalf("expected MessageEvent, got %#v", ev)
		}
	})

	t.Run("step markers ignored", func(t *testing.T) {
		if _, ok := TranslateOpenCodeLine(`{"type":"step_start","timestamp":1}`, "fb3", now); ok {
			t.Fatalf("expected step_start to be skipped")
		}
		if _, ok := TranslateOpenCodeLine(`{"type":"step_finish","timestamp":2}`, "fb4", now); ok {
			t.Fatalf("expected step_finish to be skipped")
		}
	})

	t.Run("non-JSON line falls back to tool_call", func(t *testing.T) {
		ev, ok := TranslateOpenCodeLine("plain stderr line", "fb5", now)
		if !ok || ev["type"] != "tool_call" || ev["output"] != "plain stderr line" {
			t.Fatalf("unexpected fallback: %#v ok=%v", ev, ok)
		}
	})
}
