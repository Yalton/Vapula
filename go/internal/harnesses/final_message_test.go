package harnesses

import (
	"context"
	"os"
	"strings"
	"testing"
	"time"
)

// A stream-json turn's final message is the text of its result event, not
// the event's JSON: the review reads its verdict there when a repository's
// hook refuses the verdict file (vap-wvlb). A CLI with plain output keeps its
// last line.
func TestATurnsFinalMessageIsTheResultText(t *testing.T) {
	dir := t.TempDir()
	docker := dir + "/docker"
	if err := os.WriteFile(docker, []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	answer := "The hook refused the file, so here is the verdict:\n{\"nonce\": \"n1\", \"verdict\": \"approve\"}"
	result := `{"type":"result","subtype":"success","result":` + jsonString(answer) + `,"session_id":"s"}`
	for name, tc := range map[string]struct {
		lines []string
		want  string
	}{
		"stream-json":         {lines: []string{`{"type":"assistant","message":{"content":[{"type":"text","text":"Reading."}]}}`, result}, want: answer},
		"result then trailer": {lines: []string{result, `{"type":"system","subtype":"done"}`}, want: answer},
		"plain output":        {lines: []string{"working", "done: all good"}, want: "done: all good"},
		"antigravity":         {lines: []string{`{"event":"result","result":{"status":"OK","response":` + jsonString(answer) + `,"num_turns":3}}`}, want: answer},
	} {
		run := agentRun{hostDir: dir, name: "turn-" + strings.ReplaceAll(name, " ", "-")}
		if err := os.WriteFile(run.host("out"), []byte(strings.Join(tc.lines, "\n")+"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(run.host("exit"), []byte("0\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		got, err := DockerCLIBackend{DockerBin: docker}.followTurn(ctx, docker, "fleet-worker-test", run, nil)
		cancel()
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if got != tc.want {
			t.Errorf("%s: final message %q, want %q", name, got, tc.want)
		}
	}
}

func jsonString(s string) string {
	r := strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", `\n`)
	return `"` + r.Replace(s) + `"`
}
