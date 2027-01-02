package server

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/scheduler"
)

type sentAlert struct{ key, title, text, link string }

// vap-i6ch: a provider whose sign-in runs out pages the owner once, in the
// coordinator's wording, with a link to its Sign in again button; once it is
// signed in again, a new sign-out pages again.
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
		text: "Claude's sign-in for Vapula has run out.\n" +
			"Jobs that need Claude wait until you sign in. Other jobs carry on.\n" +
			"Open the link and press \"Sign in again\" next to Claude.",
		link: "https://vapula.example/settings?tab=providers",
	}
	if sent[0] != want {
		t.Fatalf("alert =\n%+v\nwant\n%+v", sent[0], want)
	}
	alerts, err := srv.store.ListAlerts(ctx)
	if err != nil || len(alerts) != 1 || !strings.Contains(alerts[0].Text, "Jobs that need Claude wait") {
		t.Fatalf("alerts panel = %+v, %v", alerts, err)
	}

	// Each check reads the broker again once its cached reply is old.
	claude = "ok"
	srv.usage.at = time.Time{}
	srv.checkSignIns(ctx, alert)
	if alerts, err := srv.store.ListAlerts(ctx); err != nil || len(alerts) != 0 {
		t.Fatalf("alerts panel after the sign-in = %+v, %v; want the sign-in alert cleared", alerts, err)
	}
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

// With every provider signed out and no local agent, no job carries on, so
// the page does not say so; it names no agent.
func TestASignInAlertSaysOtherJobsCarryOnOnlyWhenTheyDo(t *testing.T) {
	srv, _ := signInFixture(t)
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: "needs-login"}, "codex": {State: "needs-login"}}, nil
	}
	var sent []sentAlert
	srv.checkSignIns(context.Background(), func(_ context.Context, key, title, text, link string) {
		sent = append(sent, sentAlert{key, title, text, link})
	})
	if len(sent) != 2 {
		t.Fatalf("alerts = %+v, want one each for Claude and Codex", sent)
	}
	for _, a := range sent {
		if strings.Contains(a.text, "carry on") || strings.Contains(a.text, "Clio") || strings.Contains(a.text, "Nova") {
			t.Fatalf("alert %q says other jobs carry on, or names an agent", a.text)
		}
	}
}

// A provider no agent uses does not need the owner now: no page.
func TestASignedOutProviderNoAgentUsesDoesNotPage(t *testing.T) {
	srv, _ := signInFixture(t)
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok"}, "codex": {State: "ok"}, "antigravity": {State: "needs-login"}}, nil
	}
	n := 0
	srv.checkSignIns(context.Background(), func(context.Context, string, string, string, string) { n++ })
	if n != 0 {
		t.Fatalf("alerts = %d, want none", n)
	}
}

// A provider with no button yet names the helper from config.json
// (signals.owner_helper).
func TestASignInAlertForAProviderWithNoButtonNamesTheHelper(t *testing.T) {
	row := ProviderSignIn{Provider: "antigravity", Label: "Gemini (Google Antigravity)", SignedOut: true}
	_, text := signInAlertText(row, true, "Helper Example")
	want := "Gemini's sign-in for Vapula has run out.\n" +
		"Jobs that need Gemini wait until you sign in. Other jobs carry on.\n" +
		"There is no button for Gemini yet. Ask Helper Example to help you sign in."
	if text != want {
		t.Fatalf("text =\n%s\nwant\n%s", text, want)
	}
	if h := (notify.Config{}).Helper(); h != "your agent session" {
		t.Fatalf("helper with none set = %q", h)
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

// One bead per title: a repeat adds a note naming the job and its link.
func TestAnAgentFaultFilesOneBeadPerTitle(t *testing.T) {
	srv, _, _ := newTestServer(t)
	fb := &fakeFaultBeads{}
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	f := scheduler.AgentFault{Title: "In app, the review of pull request #7 could not finish", Repo: "org/app", JobTitle: "Add the export button",
		Phase: "review_failed", Detail: "no provider the reviewer may use could review PR #7", PRURL: "https://forge.example/org/app/pulls/7"}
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
	if b.Title != f.Title || !strings.Contains(b.Description, f.PRURL) ||
		!strings.Contains(strings.Join(b.Labels, ","), "agent-fault:review_failed") {
		t.Fatalf("bead = %+v", b)
	}
	if !strings.Contains(fb.notes[0], "Add the export button") || !strings.Contains(fb.notes[0], f.PRURL) {
		t.Fatalf("note = %q", fb.notes[0])
	}
}

// A reviewer who still asks for changes goes to a fresh session with the
// open review points; every agent bead carries the Orca/Paperclip rule.
func TestAnAgentBeadSaysWhatToDoForItsKind(t *testing.T) {
	const ownerRule = "a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator"
	review := agentFaultBody(scheduler.AgentFault{Repo: "org/app", Phase: "review_changes_requested", Detail: "the export button has no test"})
	disk := agentFaultBody(scheduler.AgentFault{Phase: "disk_full", Detail: "Disk usage at /state is 93%"})
	for _, want := range []string{"Open review points: the export button has no test", "fresh session, on another provider", ownerRule} {
		if !strings.Contains(review, want) {
			t.Fatalf("review bead lacks %q:\n%s", want, review)
		}
	}
	for _, want := range []string{"outside any job", "Free space", "Delete nothing that has no backup", ownerRule} {
		if !strings.Contains(disk, want) {
			t.Fatalf("disk bead lacks %q:\n%s", want, disk)
		}
	}
	if strings.Contains(review+disk, "ask_owner") || strings.Contains(review+disk, "Vapula Inbox") {
		t.Fatalf("bead still points to ask_owner/Vapula Inbox:\n%s\n---\n%s", review, disk)
	}
}

// vap-v7mf: a verify failure names a long command first; the bead must still
// show the end of the output, where the cause is.
func TestAnAgentBeadShowsTheEndOfALongFailure(t *testing.T) {
	cmd := strings.Repeat("python3 -m unittest discover -s Somewhere -p 'test_*.py'; ", 20)
	detail := "The verify command `" + cmd + "` still fails after 2 repair turns; PR #126 is open and will not be merged: " +
		strings.Repeat("ok line\n", 200) + "dial unix /var/run/docker.sock: connect: no such file or directory"
	body := agentFaultBody(scheduler.AgentFault{Repo: "org/app", Phase: "verify_failed_pr_open", Detail: detail})
	for _, want := range []string{"The verify command", "dial unix /var/run/docker.sock: connect: no such file or directory", " … "} {
		if !strings.Contains(body, want) {
			t.Fatalf("bead lacks %q:\n%s", want, body)
		}
	}
	if n := len([]rune(body)); n > 2500 {
		t.Fatalf("bead is %d runes long", n)
	}
}
