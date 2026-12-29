package server

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/scheduler"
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
// an update; a closed one never.
func TestFaultBeadsNoAgentPicksUpPageOnceAnHour(t *testing.T) {
	srv, _, _ := newTestServer(t)
	now := time.Date(2026, 12, 28, 20, 0, 0, 0, time.UTC)
	agent := func(id, title string, filed time.Duration) adapters.SourceBead {
		return adapters.SourceBead{ID: id, Title: title, Status: "open", Labels: []string{"bug", "agent-fault", "agent-fault:verify_failed"},
			CreatedAt: now.Add(-filed), UpdatedAt: now.Add(-filed)}
	}
	fb := &faultBeadsByLabel{beads: []adapters.SourceBead{
		agent("vap-a", "In tally, the tests for “Fix the login” do not pass", 4*time.Hour),
		{ID: "vap-b", Title: "Canary: the factory failed with forge_unavailable", Status: "open",
			Labels: []string{"canary-fault", "canary-fault:forge_unavailable"}, CreatedAt: now.Add(-5 * time.Hour)},
		agent("vap-new", "In tally, a job stopped and needs a look", time.Hour),
		{ID: "vap-claimed", Title: "x", Status: "in_progress", Assignee: "claude", Labels: []string{"agent-fault"},
			CreatedAt: now.Add(-6 * time.Hour), UpdatedAt: now.Add(-time.Hour)},
		{ID: "vap-stale", Title: "In app, the review of pull request #7 could not finish", Status: "in_progress", Assignee: "claude",
			Labels: []string{"agent-fault"}, CreatedAt: now.Add(-20 * time.Hour), UpdatedAt: now.Add(-13 * time.Hour)},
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
	want := "In tally, the tests for “Fix the login” do not pass.\n" +
		"Vapula's daily test job failed: forge unavailable.\n" +
		"In app, the review of pull request #7 could not finish.\n" +
		"No agent has picked them up for 3 hours.\n" +
		"Ask your agent session to look at them."
	if sent[0].title != "Vapula: a problem is waiting" || sent[0].text != want {
		t.Fatalf("page = %+v\nwant text\n%s", sent[0], want)
	}

	// The new bead comes due 2 hours later; it pages alone, once the hour
	// since the last page has passed.
	srv.checkFaults(ctx, alert, now.Add(2*time.Hour+30*time.Minute))
	if len(sent) != 2 || sent[1].text != "In tally, a job stopped and needs a look.\nNo agent has picked it up for 3 hours.\nAsk your agent session to look at it." {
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
// form, so the trouble is not lost. The page links the pull request, or the
// job's page when there is no pull request (vap-i6ch).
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
	text := title + ".\n" +
		"Vapula could not hand it to an agent, so no one is looking at it yet.\n" +
		"Ask Helper Example to look at it."
	got := page(scheduler.AgentFault{Title: title, Repo: "org/tally", Phase: "verify_failed",
		PRURL: "https://forge.example/org/tally/pulls/5", JobURL: "https://vapula.example/?thread=t"})
	want := sentAlert{key: "fault-unfiled:" + title, title: "Vapula: a problem needs a look", text: text,
		link: "https://forge.example/org/tally/pulls/5"}
	if got != want {
		t.Fatalf("page = %+v\nwant %+v", got, want)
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
	srv.faultWatch.waitAfter = time.Second
	ctx := context.Background()
	if err := srv.FileAgentFault(ctx, scheduler.AgentFault{Title: "In tally, the tests for “Fix the login” do not pass",
		Repo: "org/tally", Phase: "verify_failed", Detail: "1 test failed"}); err != nil {
		t.Fatal(err)
	}
	var sent []sentAlert
	alert := func(_ context.Context, key, title, text, link string) {
		sent = append(sent, sentAlert{key, title, text, link})
	}
	srv.checkFaults(ctx, alert, time.Now())
	if len(sent) != 0 {
		t.Fatalf("paged before the wait: %+v", sent)
	}
	time.Sleep(1100 * time.Millisecond)
	srv.checkFaults(ctx, alert, time.Now())
	if len(sent) != 1 || !strings.HasPrefix(sent[0].text, "In tally, the tests for “Fix the login” do not pass.\nNo agent has picked it up for 0 minutes.") {
		t.Fatalf("pages = %+v, want one for the waiting bead", sent)
	}
	waiting, err := srv.WaitingFaults(ctx, time.Now())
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
