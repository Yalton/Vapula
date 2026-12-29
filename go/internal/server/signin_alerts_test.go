package server

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/scheduler"
)

type sentAlert struct{ key, title, text, link string }

// vap-i6ch: a provider whose sign-in runs out pages the owner once, with
// who waits, who switches and a link to its Sign in again button; once it
// is signed in again, a new sign-out pages again.
func TestASignedOutProviderPagesOnceUntilItIsSignedInAgain(t *testing.T) {
	srv, _ := signInFixture(t)
	srv.cfg.PublicURL = "https://vapula.example/"
	claude := "needs-login"
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: claude}, "codex": {State: "ok"}}, nil
	}
	var sent []sentAlert
	alert := func(_ context.Context, key, title, text, link string) {
		sent = append(sent, sentAlert{key, title, text, link})
	}
	ctx := context.Background()
	srv.checkSignIns(ctx, alert)
	srv.checkSignIns(ctx, alert)
	if len(sent) != 1 {
		t.Fatalf("alerts = %d, want one while Claude stays signed out", len(sent))
	}
	want := sentAlert{
		key:   "signin:claude",
		title: "Vapula: sign in to Claude again",
		text: "Claude's sign-in for the fleet has run out.\n" +
			"Clio's jobs wait until you sign in again. Nova uses another provider meanwhile.\n" +
			"Open the link and press Sign in again next to Claude.",
		link: "https://vapula.example/settings?tab=providers",
	}
	if sent[0] != want {
		t.Fatalf("alert =\n%+v\nwant\n%+v", sent[0], want)
	}
	alerts, err := srv.store.ListAlerts(ctx)
	if err != nil || len(alerts) != 1 || !strings.Contains(alerts[0].Text, "Clio's jobs wait") {
		t.Fatalf("alerts panel = %+v, %v", alerts, err)
	}

	// Each check reads the broker again once its cached reply is old.
	claude = "ok"
	srv.usage.at = time.Time{}
	srv.checkSignIns(ctx, alert)
	claude = "needs-login"
	srv.usage.at = time.Time{}
	srv.checkSignIns(ctx, alert)
	if len(sent) != 2 {
		t.Fatalf("alerts = %d, want a new one for the new sign-out", len(sent))
	}
}

// A broker that cannot be read says nothing: it is not taken as signed out.
func TestAnUnreadableBrokerSendsNoSignInAlert(t *testing.T) {
	srv, _ := signInFixture(t)
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return nil, context.DeadlineExceeded
	}
	n := 0
	srv.checkSignIns(context.Background(), func(context.Context, string, string, string, string) { n++ })
	if n != 0 {
		t.Fatalf("alerts = %d, want none", n)
	}
}

func TestASignInAlertForAProviderWithNoButtonSaysWhatToDo(t *testing.T) {
	_, text := signInAlertText(ProviderSignIn{Provider: "antigravity", Label: "Gemini (Google Antigravity)", SignedOut: true})
	want := "Gemini's sign-in for the fleet has run out.\n" +
		"No agent uses Gemini now, so no job waits for it.\n" +
		"There is no sign-in button for Gemini yet: ask your agent session to sign it in again on the computer that runs the fleet."
	if text != want {
		t.Fatalf("text =\n%s\nwant\n%s", text, want)
	}
}

type fakeFaultBeads struct {
	open    []adapters.SourceBead
	created []adapters.NewBead
	notes   []string
}

func (f *fakeFaultBeads) WithLabel(_ context.Context, _, _ string, _ bool) ([]adapters.SourceBead, error) {
	return f.open, nil
}

func (f *fakeFaultBeads) Create(_ context.Context, _ string, b adapters.NewBead) (string, error) {
	f.created = append(f.created, b)
	f.open = append(f.open, adapters.SourceBead{ID: "vap-x", Title: b.Title})
	return "vap-x", nil
}

func (f *fakeFaultBeads) Note(_ context.Context, _, _, text string) error {
	f.notes = append(f.notes, text)
	return nil
}

// A review that could not finish files one bead for an agent per pull
// request; a repeat adds a note to it.
func TestAReviewFailureFilesOneAgentBeadPerPullRequest(t *testing.T) {
	srv, _, _ := newTestServer(t)
	fb := &fakeFaultBeads{}
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	f := scheduler.AgentFault{Repo: "org/app", JobTitle: "Add the export button", Phase: "review_failed",
		Detail: "no provider the reviewer may use could review PR #7", PRNumber: 7, PRURL: "https://forge.example/org/app/pulls/7"}
	ctx := context.Background()
	if err := srv.FileAgentFault(ctx, f); err != nil {
		t.Fatal(err)
	}
	if err := srv.FileAgentFault(ctx, f); err != nil {
		t.Fatal(err)
	}
	if len(fb.created) != 1 || len(fb.notes) != 1 {
		t.Fatalf("created %d, noted %d; want 1 and 1", len(fb.created), len(fb.notes))
	}
	b := fb.created[0]
	if b.Title != "The review of org/app PR #7 could not finish" || !strings.Contains(b.Description, f.PRURL) ||
		!strings.Contains(strings.Join(b.Labels, ","), "agent-fault:review_failed") {
		t.Fatalf("bead = %+v", b)
	}
}
