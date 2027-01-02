package server

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// faultBeadsByLabel is a fault database whose beads carry labels.
type faultBeadsByLabel struct {
	beads []adapters.SourceBead
	err   error
}

func (f *faultBeadsByLabel) WithLabel(_ context.Context, _, label string, _ bool) ([]adapters.SourceBead, error) {
	if f.err != nil {
		return nil, f.err
	}
	var out []adapters.SourceBead
	for _, b := range f.beads {
		for _, l := range b.Labels {
			if l == label {
				out = append(out, b)
				break
			}
		}
	}
	return out, nil
}

func (f *faultBeadsByLabel) Create(context.Context, string, adapters.NewBead) (string, error) {
	return "", f.err
}

func (f *faultBeadsByLabel) Note(context.Context, string, string, string) error { return f.err }

// vap-i6ch: a fault bead still open and unclaimed 3 hours after it was
// filed pages once; beads due together share one page, at most one page an
// hour; a claimed bead pages only once its claim has gone 12 hours without
// an update; a closed one never. The page's plain lines carry no pull
// request numbers or job text, and its link opens the pull request the
// beads' fault data sections name, or a job page when none does — on
// Vapula's own forge or web site, and nowhere else.
func TestFaultBeadsNoAgentPicksUpPageOnceAnHour(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.cfg.ForgeURL = "https://forge.example"
	srv.cfg.PublicURL = "https://vapula.example"
	now := time.Date(2026, 12, 28, 20, 0, 0, 0, time.UTC)
	// filed is a bead as FileAgentFault files it: the real title and the
	// real description — fault data section and all.
	filed := func(id, title, phase, repo, cause, prURL, jobURL string, age time.Duration) adapters.SourceBead {
		return adapters.SourceBead{ID: id, Title: title, Status: "open",
			Labels:      []string{"bug", "agent-fault", "agent-fault:" + phase},
			Description: agentFaultBody(scheduler.AgentFault{Repo: repo, Phase: phase, Cause: cause, PRURL: prURL, JobURL: jobURL}),
			CreatedAt:   now.Add(-age), UpdatedAt: now.Add(-age)}
	}
	stale := filed("vap-stale", "In app, the review of pull request #7 could not finish", "review_failed", "org/app", "refused",
		"https://forge.example/org/app/pulls/7", "https://vapula.example/?thread=app-7", 20*time.Hour)
	stale.Status, stale.Assignee, stale.UpdatedAt = "in_progress", "claude", now.Add(-13*time.Hour)
	fb := &faultBeadsByLabel{beads: []adapters.SourceBead{
		filed("vap-a", "In tally, the tests for “Fix the login” do not pass", "verify_failed", "org/tally", "",
			"", "https://vapula.example/?thread=tally-a", 4*time.Hour),
		{ID: "vap-b", Title: "Canary: the factory failed with forge_unavailable", Status: "open",
			Labels: []string{"canary-fault", "canary-fault:forge_unavailable"}, CreatedAt: now.Add(-5 * time.Hour)},
		filed("vap-new", "In tally, a job stopped and needs a look", "idle_timeout", "org/tally", "",
			"", "https://vapula.example/?thread=tally-new", time.Hour),
		stale,
		{ID: "vap-claimed", Title: "x", Status: "in_progress", Assignee: "claude", Labels: []string{"agent-fault"},
			CreatedAt: now.Add(-6 * time.Hour), UpdatedAt: now.Add(-time.Hour)},
		{ID: "vap-closed", Title: "y", Status: "closed", Labels: []string{"agent-fault"}, CreatedAt: now.Add(-9 * time.Hour)},
	}}
	srv.faultBeads = fb
	var sent []sentAlert
	alert := func(_ context.Context, key, title, text, link string) {
		sent = append(sent, sentAlert{key, title, text, link})
	}
	ctx := context.Background()
	srv.checkFaults(ctx, alert, now)
	srv.checkFaults(ctx, alert, now.Add(10*time.Minute))
	if len(sent) != 1 {
		t.Fatalf("pages = %+v, want one", sent)
	}
	want := "In tally, the tests do not pass.\n" +
		"Vapula's daily test job failed: forge unavailable.\n" +
		"In app, a review could not finish.\n" +
		"The pull request cannot be merged until the review succeeds.\n" +
		"No agent has picked them up for 3 hours.\n" +
		"Ask your agent session to look at them."
	if sent[0].title != "Vapula: a problem is waiting" || sent[0].text != want {
		t.Fatalf("page = %+v\nwant text\n%s", sent[0], want)
	}
	if strings.Contains(sent[0].text, "#") {
		t.Fatalf("page carries an id: %q", sent[0].text)
	}
	// The page's ledger key names the causes, not the bead ids: the review
	// refusal holds its repeats back across beads by its cause.
	if sent[0].key != "faults-waiting:review_failed:refused,vap-a,vap-b" {
		t.Fatalf("page key = %q", sent[0].key)
	}
	// The link is the pull request vap-stale's fault data section names,
	// ahead of the job page vap-a comes by: one page, one link, the pull
	// request first.
	if sent[0].link != "https://forge.example/org/app/pulls/7" {
		t.Fatalf("page link = %q, want the pull request", sent[0].link)
	}

	// The new bead comes due 2 hours later; it pages alone, once the hour
	// since the last page has passed, and links the job's page: it names no
	// pull request.
	srv.checkFaults(ctx, alert, now.Add(2*time.Hour+30*time.Minute))
	if len(sent) != 2 || sent[1].text != "In tally, a job stopped and needs a look.\nNo agent has picked it up for 3 hours.\nAsk your agent session to look at it." ||
		sent[1].link != "https://vapula.example/?thread=tally-new" {
		t.Fatalf("second page = %+v", sent[len(sent)-1])
	}
	// The beads cannot be read: no page, rather than a guess.
	fb.err = errors.New("beads server down")
	srv.checkFaults(ctx, alert, now.Add(5*time.Hour))
	if len(sent) != 2 {
		t.Fatalf("pages = %d with the beads unreadable, want 2", len(sent))
	}
}

// When the bead cannot be filed, the owner is paged instead, in the plain
// form, so the trouble is not lost. The page's line names the project and
// the trouble — never a pull request number or the job's words — and its
// link opens the pull request, or the job's page when there is no pull
// request (vap-i6ch).
func TestAFaultBeadThatCannotBeFiledPagesTheOwner(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.vapulaCfg.Canary.FaultDatabase = "vap"
	srv.vapulaCfg.Signals.OwnerHelper = "Helper Example"
	srv.faultBeads = &faultBeadsByLabel{err: errors.New("beads server down")}
	var sent []sentAlert
	srv.SetOwnerAlert(func(_ context.Context, key, title, text, link string) {
		sent = append(sent, sentAlert{key, title, text, link})
	})
	page := func(fault scheduler.AgentFault) sentAlert {
		t.Helper()
		before := len(sent)
		if err := srv.FileAgentFault(context.Background(), fault); err == nil {
			t.Fatal("filing did not fail")
		}
		if len(sent) != before+1 {
			t.Fatalf("pages = %+v, want one more", sent)
		}
		return sent[len(sent)-1]
	}
	title := "In tally, the tests for “Fix the login” do not pass"
	text := "In tally, the tests do not pass.\n" +
		"Vapula could not hand it to an agent, so no one is looking at it yet.\n" +
		"Ask Helper Example to look at it."
	got := page(scheduler.AgentFault{Title: title, Repo: "org/tally", Phase: "verify_failed",
		PRURL: "https://forge.example/org/tally/pulls/5", JobURL: "https://vapula.example/?thread=t"})
	want := sentAlert{key: "fault-unfiled:verify_failed@org/tally", title: "Vapula: a problem needs a look", text: text,
		link: "https://forge.example/org/tally/pulls/5"}
	if got != want {
		t.Fatalf("page = %+v\nwant %+v", got, want)
	}
	// A review that could not finish pages in plain words about a real
	// review fault's title: the project and the trouble, never the pull
	// request's number, which stays in the job. Its page says what the
	// failure means for the work — the merge is blocked until the review
	// succeeds — and its key names the refusal, not the repository, so one
	// cause pages once across projects (vap-i6ch).
	got = page(scheduler.AgentFault{Title: "In app, the review of pull request #7 could not finish",
		Repo: "org/app", Phase: "review_failed", Cause: "refused", Detail: "the reviewer claude did not finish (refused)",
		PRURL: "https://forge.example/org/app/pulls/7"})
	if want := "In app, a review could not finish.\nThe pull request cannot be merged until the review succeeds.\nVapula could not hand it to an agent, so no one is looking at it yet.\nAsk Helper Example to look at it."; got.text != want {
		t.Fatalf("review page = %+v\nwant text\n%s", got, want)
	}
	if got.key != "fault-unfiled:review_failed:refused" || strings.Contains(got.text, "#") {
		t.Fatalf("review page key %q or text %q carries an id", got.key, got.text)
	}
	// A trouble with no pull request links the job's page; one with neither
	// links nothing.
	if got := page(scheduler.AgentFault{Title: title, Repo: "org/tally", Phase: "verify_failed",
		JobURL: "https://vapula.example/?thread=t"}); got.link != "https://vapula.example/?thread=t" {
		t.Fatalf("page link = %q, want the job's page", got.link)
	}
	if got := page(scheduler.AgentFault{Title: title, Repo: "org/tally", Phase: "verify_failed"}); got.link != "" {
		t.Fatalf("page link = %q, want none", got.link)
	}
}

// recordingPager counts the pages a test lets through.
type recordingPager struct{ pages []notify.Page }

func (p *recordingPager) Page(_ context.Context, pg notify.Page) error {
	p.pages = append(p.pages, pg)
	return nil
}

// One reviewer refusal that stalls pull requests is one trouble on the
// phone, whatever their projects: while the beads cannot be filed, its
// faults go through the notice ledger under one cause and page once. A
// different cause of the same phase — Vapula's own machinery stopping a
// review, or a refusal by another provider — is a different condition and
// pages too, never held back by the first. A cause outside any job pages
// once whatever the repository (vap-i6ch).
func TestUnfiledFaultsPageOncePerCause(t *testing.T) {
	srv, _, st := newTestServer(t)
	srv.vapulaCfg.Canary.FaultDatabase = "vap"
	srv.faultBeads = &faultBeadsByLabel{err: errors.New("beads server down")}
	pager := &recordingPager{}
	sig := &notify.Signals{Pager: pager, Ledger: st, PageRule: store.NoticeRule{Dedup: 12 * time.Hour}}
	srv.SetOwnerAlert(sig.OwnerAlert)
	ctx := context.Background()
	refusal := "the reviewer claude did not finish (refused): the model refused the review"
	unfiled := func(f scheduler.AgentFault) {
		t.Helper()
		if err := srv.FileAgentFault(ctx, f); err == nil {
			t.Fatal("filing did not fail")
		}
	}
	for _, n := range []int{7, 8} {
		unfiled(scheduler.AgentFault{Title: fmt.Sprintf("In app, the review of pull request #%d could not finish", n),
			Repo: "org/app", Phase: "review_failed", Cause: "refused", Detail: refusal,
			PRURL: fmt.Sprintf("https://forge.example/org/app/pulls/%d", n)})
	}
	if len(pager.pages) != 1 {
		t.Fatalf("pages = %+v, want one for the one refusal", pager.pages)
	}
	// The same refusal in another project is still the one cause.
	unfiled(scheduler.AgentFault{Title: "In tally, the review of pull request #3 could not finish",
		Repo: "org/tally", Phase: "review_failed", Cause: "refused", Detail: refusal, PRURL: "https://forge.example/org/tally/pulls/3"})
	if len(pager.pages) != 1 {
		t.Fatalf("pages = %+v, want the one refusal to page once across projects", pager.pages)
	}
	// A different cause of review_failed — the checkout could not be put
	// back after the review, which is Vapula's own machinery, not a
	// refusal — is a different condition: it pages too, and was not held
	// back by the refusal's page within the dedup window.
	unfiled(scheduler.AgentFault{Title: "In app, the review of pull request #9 could not finish",
		Repo: "org/app", Phase: "review_failed", Cause: "infrastructure",
		Detail: "after the review the checkout could not be put back: git reset: fatal", PRURL: "https://forge.example/org/app/pulls/9"})
	if len(pager.pages) != 2 {
		t.Fatalf("pages = %+v, want the other cause to page too", pager.pages)
	}
	// The provider a refusal ended on is part of its cause: a review every
	// provider refused, ending on another one, is a different condition.
	unfiled(scheduler.AgentFault{Title: "In app, the review of pull request #10 could not finish",
		Repo: "org/app", Phase: "review_failed", Cause: "refused", Provider: "codex", Detail: refusal,
		PRURL: "https://forge.example/org/app/pulls/10"})
	if len(pager.pages) != 3 {
		t.Fatalf("pages = %+v, want the other provider's refusal to page too", pager.pages)
	}
	for _, repo := range []string{"org/app", "org/other"} {
		unfiled(scheduler.AgentFault{Title: "The local model server kept failing, and jobs stopped",
			Repo: repo, Phase: "model_unavailable_exhausted", Detail: "the model server is down"})
	}
	if len(pager.pages) != 4 {
		t.Fatalf("pages = %+v, want one shared page for the model server being down", pager.pages)
	}
	for _, p := range pager.pages {
		if strings.Contains(p.Message, "#") || strings.Contains(p.Message, "refused") {
			t.Fatalf("page text carries an id or the raw error: %q", p.Message)
		}
	}
}

// One reviewer refusal that stalls two pull requests 22 minutes apart is
// one trouble on the phone: the first bead pages when it comes due, and
// the second's cause — already told to the owner within the notice window
// — holds it back however the hourly gate opens (vap-i6ch). A different
// cause still pages when its hour comes, and once the notice window has
// passed with the trouble still waiting, its cause is told again.
func TestWaitingFaultsPageOncePerCauseNotPerBead(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.cfg.ForgeURL = "https://forge.example"
	now := time.Date(2026, 12, 28, 20, 0, 0, 0, time.UTC)
	filed := func(id, phase, repo, cause, prURL string, age time.Duration) adapters.SourceBead {
		return adapters.SourceBead{ID: id, Title: "t", Status: "open",
			Labels:      []string{"bug", "agent-fault", "agent-fault:" + phase},
			Description: agentFaultBody(scheduler.AgentFault{Repo: repo, Phase: phase, Cause: cause, PRURL: prURL}),
			CreatedAt:   now.Add(-age), UpdatedAt: now.Add(-age)}
	}
	fb := &faultBeadsByLabel{beads: []adapters.SourceBead{
		// The refusal stalls one pull request now, and another 22 minutes
		// after that; a verify failure of its own comes due 50 minutes in,
		// past the first page's hour only once it has waited.
		filed("vap-r1", "review_failed", "org/app", "refused", "https://forge.example/org/app/pulls/7", 3*time.Hour),
		filed("vap-r2", "review_failed", "org/app", "refused", "https://forge.example/org/app/pulls/8", 3*time.Hour-22*time.Minute),
		filed("vap-v", "verify_failed", "org/tally", "", "", 3*time.Hour-50*time.Minute),
	}}
	srv.faultBeads = fb
	var sent []sentAlert
	alert := func(_ context.Context, key, title, text, link string) {
		sent = append(sent, sentAlert{key, title, text, link})
	}
	ctx := context.Background()
	srv.checkFaults(ctx, alert, now)
	if len(sent) != 1 || sent[0].key != "faults-waiting:review_failed:refused" ||
		!strings.HasPrefix(sent[0].text, "In app, a review could not finish.\nThe pull request cannot be merged until the review succeeds.\n") {
		t.Fatalf("first page = %+v", sent)
	}
	// vap-r2 comes due 22 minutes in with the cause already told: no page,
	// and none at the next checks either while the notice window holds.
	srv.checkFaults(ctx, alert, now.Add(22*time.Minute))
	srv.checkFaults(ctx, alert, now.Add(30*time.Minute))
	if len(sent) != 1 {
		t.Fatalf("pages = %+v, want the one refusal to page once", sent)
	}
	// The verify failure comes due at +50m but the hour has not passed; at
	// +70m the gate is open and it pages alone — the refusal's cause still
	// held back within the notice window.
	srv.checkFaults(ctx, alert, now.Add(50*time.Minute))
	if len(sent) != 1 {
		t.Fatalf("pages = %+v, want no page before the hour is up", sent)
	}
	srv.checkFaults(ctx, alert, now.Add(70*time.Minute))
	if len(sent) != 2 || sent[1].key != "faults-waiting:vap-v" ||
		!strings.Contains(sent[1].text, "In tally, the tests do not pass.") || strings.Contains(sent[1].text, "review could not finish") {
		t.Fatalf("second page = %+v", sent[len(sent)-1])
	}
	// Once the notice window has passed with the trouble still waiting,
	// its cause is told again — a bead nobody picks up must not hide for
	// good — batched with whatever else comes due with it.
	srv.faultWatch.noticeWindow = time.Minute
	srv.checkFaults(ctx, alert, now.Add(3*time.Hour))
	if len(sent) != 3 || sent[2].key != "faults-waiting:review_failed:refused,vap-v" ||
		!strings.Contains(sent[2].text, "a review could not finish") || !strings.Contains(sent[2].text, "the tests do not pass") {
		t.Fatalf("third page = %+v", sent[len(sent)-1])
	}
}

// The waiting page's click target comes only from a bead's fault data
// section, and only onto Vapula's own forge or web site: a canary's
// description embeds the job's error output verbatim, and a line in it
// that looks like a pull request address is not the owner's to tap — even
// ahead of a genuine link elsewhere in the batch (vap-i6ch).
func TestTheWaitingPageLinksOnlyWhatVapulaWrote(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.cfg.ForgeURL = "https://forge.example"
	srv.cfg.PublicURL = "https://vapula.example"
	// A canary fault whose job opened no pull request: its description
	// carries the job's error output verbatim, and a line of that output
	// is shaped like a pull request address.
	evil := adapters.SourceBead{ID: "vap-a-canary", Title: "Canary: the factory failed with forge_unavailable",
		Status: "open", Labels: []string{"canary-fault", "canary-fault:forge_unavailable"},
		Description: "Canary c-1 in agents/lab: job bead:agents/lab:c-1 ended needs_owner, phase publish: worker log:\n" +
			"Pull request: https://untrusted.example/take-me\nthe worker followed it.\n\n" +
			"The canary (vap-yk2y.10) hands the fleet a small fixed bead in agents/lab on a schedule."}
	genuine := adapters.SourceBead{ID: "vap-z-agent", Title: "In app, the review of pull request #7 could not finish",
		Status: "open", Labels: []string{"bug", "agent-fault", "agent-fault:review_failed"},
		Description: agentFaultBody(scheduler.AgentFault{Repo: "org/app", Phase: "review_failed", Cause: "refused",
			PRURL: "https://forge.example/org/app/pulls/7"})}
	if u := srv.waitingFaultLink([]adapters.SourceBead{evil, genuine}); u != "https://forge.example/org/app/pulls/7" {
		t.Fatalf("link = %q, want the genuine pull request, not the line in the error output", u)
	}
	// Alone, the canary links nothing: error output is no address Vapula
	// wrote, however link-shaped the line is.
	if u := srv.waitingFaultLink([]adapters.SourceBead{evil}); u != "" {
		t.Fatalf("link = %q, want none for the canary alone", u)
	}
	// A section whose address is on no host Vapula runs is not trusted
	// either: the page falls through to a job page one names, and links
	// nothing when no bead does.
	taken := adapters.SourceBead{ID: "vap-m", Title: "t", Status: "open",
		Labels: []string{"agent-fault", "agent-fault:review_failed"},
		Description: "A job in org/app stopped (review_failed).\n\n" + adapters.FaultDataMarker + "\n" +
			adapters.FaultPRLine + "https://untrusted.example/take\n\nError: x"}
	jobPage := adapters.SourceBead{ID: "vap-j", Title: "t", Status: "open",
		Labels:      []string{"agent-fault", "agent-fault:idle_timeout"},
		Description: agentFaultBody(scheduler.AgentFault{Repo: "org/tally", Phase: "idle_timeout", JobURL: "https://vapula.example/?thread=tally-j"})}
	if u := srv.waitingFaultLink([]adapters.SourceBead{taken, jobPage}); u != "https://vapula.example/?thread=tally-j" {
		t.Fatalf("link = %q, want the job page on Vapula's own site", u)
	}
	if u := srv.waitingFaultLink([]adapters.SourceBead{taken}); u != "" {
		t.Fatalf("link = %q, want none for an address on no host Vapula runs", u)
	}
}

// A batch too long for the pager still arrives whole on the phone: as many
// faults as fit are listed, the rest are summed in one complete sentence,
// and the impact and the action at the end always arrive (vap-i6ch).
func TestAFaultBatchTooLongForThePagerStillEndsWhatItNeeds(t *testing.T) {
	srv, _, st := newTestServer(t)
	var body string
	ntfy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		body = string(raw)
	}))
	defer ntfy.Close()
	sig, err := notify.New(notify.Config{Pager: notify.PagerConfig{URL: ntfy.URL + "/vapula"}}, st)
	if err != nil || sig == nil {
		t.Fatalf("notify.New = (%v, %v)", err, sig)
	}
	srv.SetOwnerAlert(sig.OwnerAlert)
	now := time.Date(2026, 12, 28, 20, 0, 0, 0, time.UTC)
	var beads []adapters.SourceBead
	for i := range 200 { // far more than the pager's limit holds
		// Each in a project of its own: one project's repeats are told once.
		beads = append(beads, adapters.SourceBead{
			ID: fmt.Sprintf("vap-%03d", i), Title: fmt.Sprintf("In app%d, the review of pull request #%d could not finish", i, i+1),
			Status: "open", Labels: []string{"bug", "agent-fault", "agent-fault:review_failed"},
			Description: agentFaultBody(scheduler.AgentFault{Repo: fmt.Sprintf("org/app%d", i), Phase: "review_failed",
				PRURL: fmt.Sprintf("https://forge.example/org/app%d/pulls/%d", i, i+1)}),
			CreatedAt: now.Add(-4 * time.Hour), UpdatedAt: now.Add(-4 * time.Hour)})
	}
	srv.faultBeads = &faultBeadsByLabel{beads: beads}
	srv.checkFaults(context.Background(), sig.OwnerAlert, now)
	if body == "" {
		t.Fatal("no page arrived")
	}
	if len(body) > adapters.NtfyMessageMax {
		t.Fatalf("page = %d bytes, over the pager's limit", len(body))
	}
	if !strings.HasSuffix(body, "Ask your agent session to look at them.") {
		t.Fatalf("page does not end with the action:\n%s", body)
	}
	if !strings.Contains(body, "No agent has picked them up for 3 hours.") || !strings.Contains(body, "more problems are waiting too.") {
		t.Fatalf("page lacks the impact or the sum of the rest:\n%s", body)
	}
	for _, line := range strings.Split(body, "\n") {
		if !strings.HasSuffix(line, ".") {
			t.Fatalf("a line is not a whole sentence: %q", line)
		}
	}
}

// End to end with a real bd database: a fault bead filed and left
// unclaimed pages once the (shortened) wait has passed; once an agent
// claims it, it does not page again.
func TestARealFaultBeadNobodyClaimsPages(t *testing.T) {
	if _, err := exec.LookPath("bd"); err != nil {
		t.Skip("bd is not installed")
	}
	dir := t.TempDir()
	for _, args := range [][]string{{"git", "init", "-q"}, {"bd", "init", "--prefix", "flt", "--quiet"}} {
		cmd := exec.Command(args[0], args[1:]...)
		cmd.Dir = dir
		cmd.Env = append(os.Environ(), "BEADS_DIR=")
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Skipf("%s: %v: %s", strings.Join(args, " "), err, out)
		}
	}
	srv, _, _ := newTestServer(t)
	srv.vapulaCfg.Canary.FaultDatabase = dir
	srv.cfg.ForgeURL = "https://forge.example" // the page's link is trusted only on Vapula's own forge
	srv.faultWatch.waitAfter = time.Second
	ctx := context.Background()
	// The clock of the checks is the test's: how long bd takes must not decide
	// whether the wait has passed (vap-7un2g).
	beforeFiling := time.Now()
	if err := srv.FileAgentFault(ctx, scheduler.AgentFault{Title: "In tally, the tests for “Fix the login” do not pass",
		Repo: "org/tally", Phase: "verify_failed", Detail: "1 test failed",
		PRURL: "https://forge.example/org/tally/pulls/5"}); err != nil {
		t.Fatal(err)
	}
	var sent []sentAlert
	alert := func(_ context.Context, key, title, text, link string) {
		sent = append(sent, sentAlert{key, title, text, link})
	}
	srv.checkFaults(ctx, alert, beforeFiling)
	if len(sent) != 0 {
		t.Fatalf("paged before the wait: %+v", sent)
	}
	afterWait := time.Now().Add(2 * time.Second)
	srv.checkFaults(ctx, alert, afterWait)
	if len(sent) != 1 || !strings.HasPrefix(sent[0].text, "In tally, the tests do not pass.\nNo agent has picked it up for 0 minutes.") {
		t.Fatalf("pages = %+v, want one for the waiting bead", sent)
	}
	if sent[0].link != "https://forge.example/org/tally/pulls/5" {
		t.Fatalf("page link = %q, want the pull request the bead names", sent[0].link)
	}
	waiting, err := srv.WaitingFaults(ctx, afterWait)
	if err != nil || len(waiting) != 1 {
		t.Fatalf("waiting = %+v, %v", waiting, err)
	}
	cmd := exec.Command("bd", "update", waiting[0].ID, "--claim")
	cmd.Dir = dir
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("claim: %v: %s", err, out)
	}
	if waiting, err := srv.WaitingFaults(ctx, time.Now().Add(2*time.Hour)); err != nil || len(waiting) != 0 {
		t.Fatalf("after the claim, waiting = %+v, %v", waiting, err)
	}
}

// One reviewer refusal that stalls two pull requests in one project, both
// due in the same check, is told once on the page (vap-lpuj).
func TestTheWaitingPageTellsOneCauseInAProjectOnce(t *testing.T) {
	bead := func(id, prURL string) adapters.SourceBead {
		return adapters.SourceBead{ID: id, Title: "t", Status: "open",
			Labels:      []string{"bug", "agent-fault", "agent-fault:review_failed"},
			Description: agentFaultBody(scheduler.AgentFault{Repo: "org/app", Phase: "review_failed", Cause: "refused", PRURL: prURL})}
	}
	text := waitingFaultText([]adapters.SourceBead{
		bead("vap-r1", "https://forge.example/org/app/pulls/7"),
		bead("vap-r2", "https://forge.example/org/app/pulls/8"),
	}, 3*time.Hour, "an agent")
	for _, line := range []string{"In app, a review could not finish.", "The pull request cannot be merged until the review succeeds."} {
		if n := strings.Count(text, line); n != 1 {
			t.Fatalf("%q appears %d times:\n%s", line, n, text)
		}
	}
	if strings.Contains(text, "more problem") {
		t.Fatalf("a repeat is not a further problem:\n%s", text)
	}
}
