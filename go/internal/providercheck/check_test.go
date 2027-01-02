package providercheck

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"net"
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
		{[]string{"controller/worker-image/Dockerfile"}, false, every},
		{[]string{"bin/vapula"}, false, every},
		{[]string{"go/internal/harnesses/routing.go"}, false, every},
		{[]string{"go/internal/harnesses/types.go"}, false, every},
		{[]string{"go/internal/harnesses/docker_backend.go"}, false, []string{"claude", "antigravity", "local"}},
		{[]string{"go/internal/harnesses/acp_client.go"}, false, []string{"codex", "local"}},
		{[]string{"go/internal/harnesses/agy_credits.go"}, false, []string{"antigravity", "local"}},
		{[]string{"go/internal/config/model_tiers.yaml"}, false, every},
		{[]string{"go/internal/scheduler/stage_ci.go"}, false, nil},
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
	s.Failed = append(s.Failed, "a")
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

func (w writer) Run(_ context.Context, spec harnesses.RunSpec, _ harnesses.EventSink) harnesses.RunResult {
	*w.specs = append(*w.specs, spec)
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
	if !got.OK {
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

func TestOneModelPerProviderIsATarget(t *testing.T) {
	got := Targets([]string{"claude", "codex", "local"}, map[string]string{"codex": "a", "local": "deep"})
	if want := []string{"codex/a", "local/deep"}; !slices.Equal(got, want) {
		t.Fatalf("targets = %v", got)
	}
}

func TestTurnTextCarriesNoToken(t *testing.T) {
	const token = "sk-ant-oat01-made-up-token"
	got := safely(context.Background(), "claude/x", func(context.Context, string) Turn {
		return Turn{Detail: "401: Authorization: Bearer abc.def and " + token}
	})
	if strings.Contains(got.Detail, "made-up") || strings.Contains(got.Detail, "abc.def") {
		t.Fatalf("detail = %q", got.Detail)
	}
	// The cut must not take the token's start and leave the rest.
	if cut := tail(token + strings.Repeat("x ", 295)); strings.Contains(cut, "made-up") {
		t.Fatalf("cut = %q", cut)
	}
}

func TestAntigravityRunsOnlyWithoutPaidCredits(t *testing.T) {
	read := func(balances map[string]float64) CreditReader {
		return func(_ context.Context, image string) (float64, error) {
			if b, ok := balances[image]; ok {
				return b, nil
			}
			return 0, errors.New("not signed in")
		}
	}
	for name, tc := range map[string]struct {
		balances map[string]float64
		ok       bool
	}{
		"none":                   {map[string]float64{"live": 0}, true},
		"some":                   {map[string]float64{"live": 5, "new": 0}, false},
		"only the new one reads": {map[string]float64{"new": 0}, true},
		"unreadable":             {nil, false},
	} {
		if err := NoPaidCredits(context.Background(), read(tc.balances), "live", "new"); (err == nil) != tc.ok {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestSkipsOverTheCapAreFiledOnceADay(t *testing.T) {
	var s State
	now := time.Now()
	if !s.AlertCap(now) || s.AlertCap(now.Add(time.Hour)) || !s.AlertCap(now.Add(25*time.Hour)) {
		t.Fatal("a skip is filed once a day")
	}
}

func TestADamagedRecordIsAnErrorAndEmpty(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	if err := os.WriteFile(path, []byte(`{"failed":["a"],"checks":[`), 0o600); err != nil {
		t.Fatal(err)
	}
	s, err := LoadState(path)
	if err == nil || len(s.Failed) != 0 {
		t.Fatalf("state = %+v, %v", s, err)
	}
	if err := s.Save(path); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadState(path); err != nil {
		t.Fatal(err)
	}
}

func TestIncompleteReportsUncheckedProviders(t *testing.T) {
	if Incomplete([]Result{{Verdict: Passed}}) {
		t.Fatal("all passed should not be incomplete")
	}
	if Incomplete([]Result{{Verdict: Broken}}) {
		t.Fatal("broken blocks the deploy and is not incomplete")
	}
	for _, v := range []Verdict{OutOfUsage, Environment, Inconclusive} {
		if !Incomplete([]Result{{Verdict: Passed}, {Verdict: v}}) {
			t.Errorf("verdict %s should make the check incomplete", v)
		}
	}
}

func TestSignedInLeavesOutUnsignedInProviders(t *testing.T) {
	sock := filepath.Join(t.TempDir(), "admin.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			_, _ = bufio.NewReader(conn).ReadString('\n')
			_ = json.NewEncoder(conn).Encode(map[string]any{
				"ok": true,
				"providers": map[string]any{
					"claude": map[string]any{"state": "ok"},
					"codex":  map[string]any{"state": "needs-login"},
				},
			})
			_ = conn.Close()
		}
	}()

	all := []string{"claude", "codex", "antigravity", Local}
	r := Runner{Broker: harnesses.BrokerAdminClient{SocketPath: sock}, AgyAuthDir: ""}
	if got := r.SignedIn(all); !slices.Equal(got, []string{"claude", Local}) {
		t.Fatalf("SignedIn(broker partial, no agy) = %v, want [claude local]", got)
	}
	noBroker := Runner{Broker: harnesses.BrokerAdminClient{SocketPath: filepath.Join(t.TempDir(), "missing.sock")}}
	if got := noBroker.SignedIn(all); !slices.Equal(got, []string{Local}) {
		t.Fatalf("SignedIn(no broker, no agy) = %v, want [local]", got)
	}
	auth := t.TempDir()
	token := filepath.Join(auth, "antigravity-cli", "antigravity-oauth-token")
	if err := os.MkdirAll(filepath.Dir(token), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(token, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	r.AgyAuthDir = auth
	if got := r.SignedIn(all); !slices.Equal(got, []string{"claude", "antigravity", Local}) {
		t.Fatalf("SignedIn(with agy token) = %v, want [claude antigravity local]", got)
	}
	// ErrAgyNotSignedIn from ReadCredits is preserved so main can drop antigravity quietly.
	err = NoPaidCredits(context.Background(), func(context.Context, string) (float64, error) {
		return 0, harnesses.ErrAgyNotSignedIn
	}, "live")
	if !errors.Is(err, harnesses.ErrAgyNotSignedIn) {
		t.Fatalf("NoPaidCredits lost ErrAgyNotSignedIn: %v", err)
	}
}
