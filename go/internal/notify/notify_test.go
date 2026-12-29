package notify

import (
	"context"
	"fmt"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

type fakePager struct{ pages []Page }

func (f *fakePager) Page(_ context.Context, p Page) error { f.pages = append(f.pages, p); return nil }

type fakeFeed struct{ posts []Post }

func (f *fakeFeed) Post(_ context.Context, p Post) error { f.posts = append(f.posts, p); return nil }

type rig struct {
	sig   *Signals
	pager *fakePager
	feed  *fakeFeed
	st    *store.Store
	now   time.Time
}

func newRig(t *testing.T) *rig {
	t.Helper()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	r := &rig{pager: &fakePager{}, feed: &fakeFeed{}, st: st, now: time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)}
	r.sig = r.signals()
	return r
}

// signals is a fresh Signals on the rig's store, as a restarted vapulad builds.
func (r *rig) signals() *Signals {
	return &Signals{
		Pager: r.pager, Feed: r.feed, Ledger: r.st,
		PageRule:    store.NoticeRule{Dedup: 12 * time.Hour, Max: 6, Per: time.Hour},
		FeedRule:    store.NoticeRule{Dedup: 7 * 24 * time.Hour},
		QuietPhases: map[string]bool{"stopped": true},
		Now:         func() time.Time { return r.now },
		Logf:        func(string, ...any) {},
	}
}

func needsOwner(id, phase string) JobEnd {
	return JobEnd{ItemID: "bead:org/r:" + id, SourceKind: "bead", Repo: "org/r", ExternalID: id, Title: "Fix the thing",
		Priority: 2, FinalState: store.WorkStateNeedsOwner, Phase: phase, ErrorDetail: "verify failed token=abc123 at https://forge.example/x"}
}

// vap-i6ch: no job end pages. A job handed to the owner posts once, keeps
// credentials and endpoints out of the post, and goes to an agent.
func TestAJobForTheOwnerPostsOnceAndDoesNotPage(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	e := needsOwner("r-1", "review_changes_requested")
	r.sig.JobEnded(ctx, e)
	r.signals().JobEnded(ctx, e) // a restarted vapulad sees the same end again
	if len(r.pager.pages) != 0 || len(r.feed.posts) != 1 {
		t.Fatalf("pages=%d posts=%d, want 0 and 1", len(r.pager.pages), len(r.feed.posts))
	}
	for _, text := range []string{r.feed.posts[0].Summary, r.feed.posts[0].Body} {
		if strings.Contains(text, "abc123") || strings.Contains(text, "forge.example") {
			t.Fatalf("a credential or endpoint left the box: %q", text)
		}
	}
	if post := r.feed.posts[0]; post.Tag != "job" || !strings.HasPrefix(post.Headline, "Needs the owner: org/r r-1") {
		t.Fatalf("post = %+v", post)
	}
	if !r.sig.ForAgent(e) || FaultTitle(e) != "In r, the reviewer still asks for changes on “Fix the thing” after every repair round" {
		t.Fatalf("for an agent %v, title %q", r.sig.ForAgent(e), FaultTitle(e))
	}
}

func TestOperatorStopIsQuiet(t *testing.T) {
	r := newRig(t)
	r.sig.JobEnded(context.Background(), needsOwner("r-2", "stopped"))
	if len(r.pager.pages)+len(r.feed.posts) != 0 {
		t.Fatalf("a stop the operator made sent %d pages, %d posts", len(r.pager.pages), len(r.feed.posts))
	}
}

// vap-i6ch: a failed job never pages, a priority-1 bead included: an agent
// can look into why, so a failed priority-1 bead goes to an agent instead.
func TestFailuresDoNotPageAndAPriorityOneBeadGoesToAnAgent(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	p2 := JobEnd{ItemID: "bead:org/r:a", SourceKind: "bead", Repo: "org/r", ExternalID: "a", Priority: 2, FinalState: store.WorkStateFailed, Phase: "no_changes"}
	p1 := p2
	p1.ItemID, p1.ExternalID, p1.Priority = "bead:org/r:b", "b", 1
	direct := p2
	direct.ItemID, direct.ExternalID, direct.SourceKind, direct.Priority = "direct:t1", "t1", "direct", 1
	for _, e := range []JobEnd{p2, p1, direct} {
		r.sig.JobEnded(ctx, e)
	}
	if len(r.pager.pages) != 0 {
		t.Fatalf("pages = %+v, want none", r.pager.pages)
	}
	if len(r.feed.posts) != 3 {
		t.Fatalf("posts = %d, want a post for every failure", len(r.feed.posts))
	}
	if r.sig.ForAgent(p2) || !r.sig.ForAgent(p1) || r.sig.ForAgent(direct) {
		t.Fatalf("for an agent: p2=%v p1=%v direct=%v, want only the priority-1 bead", r.sig.ForAgent(p2), r.sig.ForAgent(p1), r.sig.ForAgent(direct))
	}
	if got := FaultTitle(p1); got != "In r, the priority-1 job a job failed" {
		t.Fatalf("title = %q", got)
	}
}

func TestHourlyLimitHoldsBackAndCounts(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	for i := 0; i < 8; i++ {
		r.sig.OwnerAlert(ctx, "n-"+string(rune('a'+i)), "Vapula: test", "Something needs you.", "")
		r.now = r.now.Add(time.Minute)
	}
	if len(r.pager.pages) != 6 {
		t.Fatalf("pages in the hour = %d, want 6", len(r.pager.pages))
	}
	r.now = r.now.Add(time.Hour)
	r.sig.OwnerAlert(ctx, "n-z", "Vapula: test", "Something needs you.", "")
	if len(r.pager.pages) != 7 || !strings.Contains(r.pager.pages[6].Message, "2 more page(s) were held back") {
		t.Fatalf("page after the hour = %+v", r.pager.pages[len(r.pager.pages)-1])
	}
}

// A cause outside the jobs, such as the forge being down, pages no one: the
// jobs it stops share one agent bead, whatever their repository.
func TestASystemicCauseSharesOneAgentBead(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	a, b := needsOwner("s-1", "forge_unavailable_exhausted"), needsOwner("s-2", "forge_unavailable_exhausted")
	b.Repo, b.Title = "org/other", "Another job"
	r.sig.JobEnded(ctx, a)
	r.sig.JobEnded(ctx, b)
	if len(r.pager.pages) != 0 {
		t.Fatalf("pages = %+v, want none", r.pager.pages)
	}
	if !r.sig.ForAgent(a) || FaultTitle(a) != FaultTitle(b) || strings.Contains(FaultTitle(a), "other") || strings.Contains(FaultTitle(a), "In r") {
		t.Fatalf("titles %q and %q, want one shared title naming no repository", FaultTitle(a), FaultTitle(b))
	}
	if r.feed.posts[0].Tag != "broken" {
		t.Fatalf("tag = %q, want broken", r.feed.posts[0].Tag)
	}
}

// The phone line names the project and the trouble in plain words, never a
// pull request number, a job id or the job's own words (vap-i6ch): those
// stay in the job, on the agent's bead. A cause outside the job says what
// stopped, as its shared bead does.
func TestThePhoneLineNamesNoId(t *testing.T) {
	for _, c := range []struct{ repo, phase, want string }{
		{"org/app", "review_failed", "In app, a review could not finish."},
		{"org/tally", "verify_failed", "In tally, the tests do not pass."},
		{"org/r", "review_changes_requested", "In r, the reviewer still asks for changes after every repair round."},
		{"org/r", "ci_repair_push", "In r, Vapula could not update or merge a change."},
		{"org/r", "worker_oom", "In r, a job ran out of memory."},
		{"org/r", "some_unknown_phase", "In r, a job stopped and needs a look."},
		{"", "disk_full", "Vapula's state disk is almost full."},
		{"org/app", "forge_unavailable_exhausted", "Vapula could not reach the code forge, and jobs stopped."},
		{"", "env_blocked", "Jobs could not start: Vapula is missing something it needs."},
		{"", "", "A job stopped and needs a look."},
	} {
		if got := FaultPhone(c.repo, c.phase); got != c.want {
			t.Fatalf("FaultPhone(%q, %q) = %q, want %q", c.repo, c.phase, got, c.want)
		}
	}
}

// A review that could not finish blocks its pull request from merging:
// the phone hears what that means for the work, in plain words, after the
// failure and before what to do — and only the phase that means it says
// so (vap-i6ch).
func TestTheReviewImpactIsPlainAndOnlyForReviews(t *testing.T) {
	if got := FaultImpact("review_failed"); got != "The pull request cannot be merged until the review succeeds." {
		t.Fatalf("FaultImpact(review_failed) = %q", got)
	}
	for _, phase := range []string{"", "verify_failed", "review_changes_requested", "merge_failed", "ci_repair_push",
		"disk_full", "forge_unavailable_exhausted", "env_blocked"} {
		if got := FaultImpact(phase); got != "" {
			t.Fatalf("FaultImpact(%q) = %q, want nothing beyond the fault's own line", phase, got)
		}
	}
}

func TestDoneJobsPostOnlyPullRequests(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	quiet := JobEnd{ItemID: "bead:org/r:q", SourceKind: "bead", Repo: "org/r", ExternalID: "q", FinalState: store.WorkStateDone, Phase: "no_change_needed"}
	opened := JobEnd{ItemID: "bead:org/r:o", SourceKind: "bead", Repo: "org/r", ExternalID: "o", Title: "Add it",
		Labels: []string{"size:l", "order:Fleet_Redesign!"}, FinalState: store.WorkStateDone, Phase: "pr_opened", PRNumber: 7, PRURL: "https://forge.example/org/r/pulls/7"}
	r.sig.JobEnded(ctx, quiet)
	r.sig.JobEnded(ctx, opened)
	r.sig.JobEnded(ctx, opened) // a held PR's review that came back to waiting
	merged := opened
	merged.Phase = "merged"
	r.sig.JobEnded(ctx, merged)
	if len(r.pager.pages) != 0 {
		t.Fatalf("a finished job paged: %+v", r.pager.pages)
	}
	if len(r.feed.posts) != 2 {
		t.Fatalf("posts = %+v, want PR opened then merged", r.feed.posts)
	}
	p := r.feed.posts[0]
	if p.Tag != "order-fleet_redesign" || p.Link != opened.PRURL || !strings.HasPrefix(p.Headline, "PR opened: org/r o Add it") {
		t.Fatalf("post = %+v", p)
	}
	if !strings.HasPrefix(r.feed.posts[1].Headline, "Merged:") {
		t.Fatalf("second post = %+v", r.feed.posts[1])
	}
}

func TestAlertPagesOncePerWindow(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	// The disk watch's text carries numbers that move every check; the key
	// names the condition, so it still pages once.
	for i, pct := range []int{92, 93, 95} {
		r.sig.OwnerAlert(ctx, "disk:/state", "Vapula: its disk is almost full", fmt.Sprintf("The disk is %d %% full, with %d GB left.", pct, 9-i), "")
		r.now = r.now.Add(5 * time.Minute)
	}
	if len(r.pager.pages) != 1 || len(r.feed.posts) != 0 {
		t.Fatalf("pages=%d posts=%d, want one page and no post", len(r.pager.pages), len(r.feed.posts))
	}
}

func TestTestSendsOnceADay(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	r.sig.Test(ctx)
	r.signals().Test(ctx)
	if len(r.pager.pages) != 1 || len(r.feed.posts) != 1 || r.feed.posts[0].Tag != "test" {
		t.Fatalf("pages=%d posts=%+v", len(r.pager.pages), r.feed.posts)
	}
	if m := r.pager.pages[0].Message; m != "This is a test page from Vapula. Nothing needs doing." {
		t.Fatalf("test page = %q", m)
	}
}

func TestNilSignalsSendNothing(t *testing.T) {
	var s *Signals
	s.JobEnded(context.Background(), needsOwner("x", "verify_failed"))
	s.OwnerAlert(context.Background(), "k", "t", "x", "")
	s.Test(context.Background())
}

func TestNewIsOffWithoutURLs(t *testing.T) {
	s, err := New(Config{}, nil)
	if err != nil || s != nil {
		t.Fatalf("New(empty) = (%v, %v), want nil, nil", s, err)
	}
	if _, err := New(Config{Pager: PagerConfig{Kind: "pagerduty", URL: "https://x"}}, nil); err == nil {
		t.Fatal("an unknown pager kind was accepted")
	}
	if _, err := New(Config{Feed: FeedConfig{URL: "https://x", TokenFile: filepath.Join(t.TempDir(), "missing")}}, nil); err == nil {
		t.Fatal("a missing token file was accepted")
	}
}

// vap-i6ch: everything an agent can look into goes to an agent, not the
// owner's phone.
func TestOnlyWhatOnlyTheOwnerCanDoPages(t *testing.T) {
	agentWork := []string{"forge_unavailable_exhausted", "model_unavailable_exhausted",
		"broker_refused_exhausted", "usage_limit_exhausted", "no_frontier_exhausted", "provider_failed_exhausted",
		"launch_failed_exhausted", "credential_check", "env_blocked", "integration_branch", "worker_oom", "tamper_check",
		"smoke_failed", "verify_failed_pr_open", "ci_failed", "ci_wait_failed", "ci_repair_failed", "merge_failed",
		"rebase_conflict", "ci_repair_push", "pr_check", "worker_failed", "idle_timeout", "verify_failed", "review_failed",
		"review_changes_requested", "something_new"}
	r := newRig(t)
	for _, phase := range agentWork {
		e := needsOwner("x-"+phase, phase)
		r.sig.JobEnded(context.Background(), e)
		if !r.sig.ForAgent(e) {
			t.Fatalf("%s does not go to an agent", phase)
		}
		if title := FaultTitle(e); strings.Contains(title, "x-") || strings.Contains(title, "abc123") {
			t.Fatalf("%s: bead title %q carries an id or the raw error", phase, title)
		}
	}
	if len(r.pager.pages) != 0 {
		t.Fatalf("pages = %+v, want none", r.pager.pages)
	}
	for _, phase := range []string{"stopped", "pr_closed"} {
		if r.sig.ForAgent(needsOwner("q", phase)) {
			t.Fatalf("%s goes to an agent", phase)
		}
	}
	var nilSignals *Signals
	if nilSignals.ForAgent(needsOwner("q", "stopped")) || !nilSignals.ForAgent(needsOwner("q", "verify_failed")) {
		t.Fatal("nil signals: the operator's stop must stay quiet and a failing test still go to an agent")
	}
}

func TestAnOwnerAlertKeepsItsTitleTextAndLink(t *testing.T) {
	r := newRig(t)
	ctx := context.Background()
	r.sig.OwnerAlert(ctx, "signin:claude", "Vapula: sign in to Claude again", "Claude is signed out.", "https://vapula.example/settings?tab=providers")
	r.sig.OwnerAlert(ctx, "signin:claude", "Vapula: sign in to Claude again", "Claude is signed out.", "https://vapula.example/settings?tab=providers")
	if len(r.pager.pages) != 1 {
		t.Fatalf("pages = %d, want 1", len(r.pager.pages))
	}
	if p := r.pager.pages[0]; p.Title != "Vapula: sign in to Claude again" || p.Link != "https://vapula.example/settings?tab=providers" {
		t.Fatalf("page = %+v", p)
	}
}

// A post about a job that did not finish leads with the owner's plain
// summary when one is set up; the raw detail stays in the body (vap-xw46).
func TestAPostLeadsWithTheOwnersSummary(t *testing.T) {
	r := newRig(t)
	r.sig.Summary = func(_ context.Context, e JobEnd) string { return "The job to fix the thing stopped. Read the review." }
	r.sig.JobEnded(context.Background(), needsOwner("r-1", "review_changes_requested"))
	if len(r.feed.posts) != 1 || r.feed.posts[0].Summary != "The job to fix the thing stopped. Read the review." {
		t.Fatalf("posts = %+v, want one leading with the summary", r.feed.posts)
	}
	if !strings.Contains(r.feed.posts[0].Body, "verify failed") {
		t.Fatalf("body lost the detail: %q", r.feed.posts[0].Body)
	}
}
