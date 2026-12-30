package providercheck

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

func TestProvidersFollowWhatChanged(t *testing.T) {
	every := []string{"claude", "codex", "antigravity", "local"}
	for _, tc := range []struct {
		changed []string
		image   bool
		want    []string
	}{
		{nil, false, nil},
		{[]string{"docs/design.md", "go/internal/harnesses/types_test.go"}, false, nil},
		{nil, true, every},
		{[]string{"go/internal/harnesses/routing.go"}, false, every},
		{[]string{"go/internal/harnesses/types.go"}, false, every},
		{[]string{"go/internal/harnesses/docker_backend.go"}, false, []string{"claude", "antigravity", "local"}},
		{[]string{"go/internal/harnesses/acp_client.go"}, false, []string{"codex", "local"}},
		{[]string{"go/internal/harnesses/agy_credits.go"}, false, []string{"antigravity", "local"}},
		{[]string{"go/internal/scheduler/stage_ci.go"}, false, []string{"local"}},
	} {
		if got := Providers(tc.changed, tc.image); !slices.Equal(got, tc.want) {
			t.Errorf("Providers(%v, %v) = %v, want %v", tc.changed, tc.image, got, tc.want)
		}
	}
}

// turns answers each provider's turns in order, repeating the last one.
func turns(script ...Turn) (RunFunc, *int) {
	n := 0
	return func(context.Context, string) Turn {
		t := script[min(n, len(script)-1)]
		n++
		return t
	}, &n
}

func TestCompare(t *testing.T) {
	ok := Turn{OK: true, Outcome: harnesses.OutcomeCompleted}
	bad := Turn{Outcome: harnesses.OutcomeModelRefused, Detail: "model not found"}
	limit := Turn{Outcome: harnesses.OutcomeUsageLimit}
	for name, tc := range map[string]struct {
		run, old []Turn
		want     Verdict
		tries    int
		blocks   bool
	}{
		"passes":                    {run: []Turn{ok}, want: Passed, tries: 1},
		"passes on the retry":       {run: []Turn{bad, ok}, want: Passed, tries: 2},
		"out of usage is no fault":  {run: []Turn{limit}, old: []Turn{ok}, want: OutOfUsage, tries: 1},
		"only the new build fails":  {run: []Turn{bad}, old: []Turn{ok}, want: Broken, tries: 3, blocks: true},
		"the provider came back":    {run: []Turn{bad, bad, ok}, old: []Turn{ok}, want: Passed, tries: 3},
		"both fail":                 {run: []Turn{bad}, old: []Turn{bad}, want: Environment, tries: 2},
		"the old one is out of use": {run: []Turn{bad}, old: []Turn{limit}, want: OutOfUsage, tries: 2},
		"nothing to compare with":   {run: []Turn{bad}, want: Inconclusive, tries: 2},
		"the old one cannot run":    {run: []Turn{bad}, old: []Turn{{}}, want: Inconclusive, tries: 2},
	} {
		run, tries := turns(tc.run...)
		var old RunFunc
		if tc.old != nil {
			old, _ = turns(tc.old...)
		}
		got := Compare(context.Background(), []string{"claude"}, run, old)
		if got[0].Verdict != tc.want || *tries != tc.tries || Blocks(got) != tc.blocks {
			t.Errorf("%s: verdict %s after %d tries, blocks %v", name, got[0].Verdict, *tries, Blocks(got))
		}
	}
}

func TestPanicInTheRunCodeIsTheBuildsFault(t *testing.T) {
	old, _ := turns(Turn{OK: true, Outcome: harnesses.OutcomeCompleted})
	got := Compare(context.Background(), []string{"codex"}, func(context.Context, string) Turn { panic("nil map") }, old)
	if !Blocks(got) || !strings.Contains(Faults(got), "nil map") {
		t.Fatalf("results = %+v", got)
	}
}

func TestDailyCapAndFailedBuilds(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	now := time.Now()
	s := State{Checks: []time.Time{now.Add(-25 * time.Hour), now, now, now}}
	if s.OverCap(now) {
		t.Fatal("a check older than a day still counts")
	}
	s.Checks = append(s.Checks, now)
	if !s.OverCap(now) {
		t.Fatal("the fifth check in a day is allowed")
	}
	s.Record("a", true)
	s.Record("b", false)
	if err := s.Save(path); err != nil {
		t.Fatal(err)
	}
	got, err := LoadState(path)
	if err != nil || !slices.Equal(got.Failed, []string{"a"}) {
		t.Fatalf("state = %+v, %v", got, err)
	}
}

// writer is a driver that does the task, or only says it did.
type writer struct {
	write bool
	specs *[]harnesses.RunSpec
}

func (w writer) Run(_ context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	*w.specs = append(*w.specs, spec)
	sink(harnesses.Event{Text: `{"event":"result","result":{"usage":{"input_tokens":12,"output_tokens":3}}}`})
	if w.write {
		_, want, _ := strings.Cut(spec.Prompt, "exactly the text ")
		want, _, _ = strings.Cut(want, ".")
		_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, "provider-check.txt"), []byte(want+"\n"), 0o600)
	}
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}
}

func TestTurn(t *testing.T) {
	auth := t.TempDir()
	token := filepath.Join(auth, "antigravity-cli", "antigravity-oauth-token")
	if err := os.MkdirAll(filepath.Dir(token), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(token, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	var specs []harnesses.RunSpec
	r := Runner{Driver: writer{write: true, specs: &specs}, Dir: t.TempDir(), AgyAuthDir: auth}
	got := r.Turn(context.Background(), "antigravity/gemini-x")
	if !got.OK || got.InputTokens != 12 || got.OutputTokens != 3 {
		t.Fatalf("turn = %+v", got)
	}
	spec := specs[0]
	if spec.Runtime != "antigravity" || spec.Model != "gemini-x" || spec.Env[harnesses.AgyAuthEnv] == auth {
		t.Fatalf("the turn must run the configured model on a copy of the sign-in: %+v", spec)
	}
	r.Driver = writer{specs: &specs}
	if got = r.Turn(context.Background(), "antigravity/gemini-x"); got.OK {
		t.Fatal("a turn that wrote nothing passed")
	}
	if got = r.Turn(context.Background(), "claude/"); got.OK || len(specs) != 2 {
		t.Fatalf("a provider with no configured model ran: %+v", got)
	}
}

func TestEveryConfiguredModelIsATarget(t *testing.T) {
	got := Targets([]string{"claude", "codex", "local"}, map[string][]string{"codex": {"a", "b"}, "local": {"deep"}})
	if want := []string{"claude/", "codex/a", "codex/b", "local/deep"}; !slices.Equal(got, want) {
		t.Fatalf("targets = %v", got)
	}
}
