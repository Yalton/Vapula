// Package notify sends Vapula's outward signals (vap-yk2y.3): a page to the
// owner's phone when only the owner can go on with a job, or when vapulad
// raises an owner alert, and one feed post for each job outcome worth
// reporting (a pull request opened or merged, a job failed or handed to the
// owner). Pages are for severe problems: each has a dedup window and an
// hourly limit, kept in the store so a restart does not page twice.
//
// The pager and the feed are small interfaces. ntfy and Agora are the ones
// implemented (adapters.NtfyClient, adapters.AgoraClient); another provider
// needs one type with one method and a kind name in New. With neither set
// up, nothing is sent and jobs run as before. A failed send is logged and
// never changes a job's result.
package notify

import (
	"context"
	"fmt"
	"log"
	"os"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Page is one push to the owner's phone.
type Page struct {
	Title   string
	Message string
	Link    string // opened when the owner taps the page; may be ""
	Tags    []string
}

// Pager pushes a page to the owner.
type Pager interface {
	Page(ctx context.Context, p Page) error
}

// Post is one feed entry. Tag is one lower-case word.
type Post struct {
	Headline string
	Summary  string
	Link     string
	Body     string // Markdown
	Tag      string
}

// Feed publishes a post to the owner's outcome feed.
type Feed interface {
	Post(ctx context.Context, p Post) error
}

// Ledger records what was sent (store.Store.ClaimNotice).
type Ledger interface {
	ClaimNotice(ctx context.Context, channel, key string, rule store.NoticeRule, now time.Time) (send bool, held int, err error)
}

// Channels named in the ledger.
const (
	channelPage = "page"
	channelFeed = "feed"
)

// sendTimeout bounds one send, so a slow pager never holds up a job's end.
const sendTimeout = 20 * time.Second

// Signals decides which job ends and alerts go out, and sends them. A nil
// *Signals sends nothing.
type Signals struct {
	Pager  Pager // nil: no pages
	Feed   Feed  // nil: no posts
	Ledger Ledger
	// PageRule bounds pages; FeedRule keeps a post from being sent twice.
	PageRule store.NoticeRule
	FeedRule store.NoticeRule
	// QuietPhases are needs_owner phases that neither page nor post: the
	// operator's own stop, by default.
	QuietPhases map[string]bool
	Now         func() time.Time
	Logf        func(format string, args ...any)
}

// JobEnd is a job's final result, as the scheduler records it.
type JobEnd struct {
	ItemID      string
	SourceKind  string // bead, direct, ...
	Repo        string
	ExternalID  string // the bead or job id
	Title       string
	Labels      []string
	Priority    int
	Attempts    int
	FinalState  string
	Phase       string
	ErrorKind   string
	ErrorDetail string
	PRNumber    int
	PRURL       string
	// JobURL opens the job in Vapula's web page; the page links it when
	// there is no pull request. "" when vapulad has no public URL.
	JobURL string
}

// JobEnded sends what a job's end calls for: a page when only the owner can
// go on (PagesOwner), and a feed post for an opened or merged
// pull request, a failure, or a hand-off to the owner. Retries (queued),
// holds and jobs that changed nothing are silent.
func (s *Signals) JobEnded(ctx context.Context, e JobEnd) {
	if s == nil {
		return
	}
	if key, page, ok := s.jobPage(e); ok {
		s.page(ctx, key, page)
	}
	if key, post, ok := s.jobPost(e); ok {
		s.post(ctx, key, post)
	}
}

// Alert pages an owner alert vapulad raised outside a job, such as its disk
// filling up. key names the condition, not its current numbers ("disk:" and
// the directory), so the same condition pages once per dedup window however
// its text changes.
func (s *Signals) Alert(ctx context.Context, key, text string) {
	if s == nil {
		return
	}
	text = store.CleanAlertText(text)
	if text == "" || key == "" {
		return
	}
	s.page(ctx, "alert:"+key, Page{Title: "Vapula alert", Message: text, Tags: []string{"warning"}})
}

// OwnerAlert pages an owner alert with its own title and link, such as a
// provider whose sign-in ran out (vap-i6ch). Its text is written for the
// phone already: whole sentences with no ids, so it is not cut.
func (s *Signals) OwnerAlert(ctx context.Context, key, title, text, link string) {
	if s == nil || key == "" || strings.TrimSpace(text) == "" {
		return
	}
	s.page(ctx, "alert:"+key, Page{Title: title, Message: text, Link: link, Tags: []string{"warning"}})
}

// Test sends one test page and one test post, at most once a day, so a new
// set-up can be seen working end to end (config.json signals.test_on_start).
func (s *Signals) Test(ctx context.Context) {
	if s == nil {
		return
	}
	day := s.now().UTC().Format("2006-01-02")
	s.page(ctx, "test:"+day, Page{
		Title:   "Vapula test page",
		Message: "Vapula can page you. This is a one-off test; real pages come only when you alone can go on with a job, or a provider needs you to sign in again.",
		Tags:    []string{"test_tube"},
	})
	s.post(ctx, "test:"+day, Post{
		Headline: "Vapula posts job outcomes here",
		Summary:  "A one-off test post: from now on Vapula posts here when it opens or merges a pull request, or when a job fails or needs the owner.",
		Body:     "This post checks that Vapula can reach the feed. Real posts carry the repository, the bead, the outcome and a link to the pull request.",
		Tag:      "test",
	})
}

func (s *Signals) jobPage(e JobEnd) (string, Page, bool) {
	if e.FinalState != store.WorkStateNeedsOwner || s.QuietPhases[e.Phase] || !PagesOwner(e.Phase) {
		return "", Page{}, false
	}
	title, msg := pageText(e)
	link := e.PRURL
	if link == "" {
		link = e.JobURL
	}
	return "job:" + e.ItemID + ":" + e.Phase, Page{Title: title, Message: msg, Link: link, Tags: []string{"rotating_light"}}, true
}

// ForAgent reports whether e goes to an agent as a bead (the package
// ForAgent), with these signals' quiet phases. A nil *Signals still knows
// the operator's own stop is quiet.
func (s *Signals) ForAgent(e JobEnd) bool {
	quiet := defaultQuiet
	if s != nil && len(s.QuietPhases) > 0 {
		quiet = s.QuietPhases
	}
	return ForAgent(e, quiet)
}

// defaultQuiet are the quiet phases with none configured.
var defaultQuiet = map[string]bool{"stopped": true}

func (s *Signals) jobPost(e JobEnd) (string, Post, bool) {
	var verb, key string
	switch e.FinalState {
	case store.WorkStateDone:
		if e.PRNumber <= 0 {
			return "", Post{}, false // nothing changed: silent
		}
		verb = "PR opened"
		if e.Phase == "merged" {
			verb = "Merged"
		}
		key = fmt.Sprintf("pr:%s#%d:%s", e.Repo, e.PRNumber, verb)
	case store.WorkStateFailed:
		verb = "Failed"
	case store.WorkStateNeedsOwner:
		if s.QuietPhases[e.Phase] {
			return "", Post{}, false
		}
		verb = "Needs the owner"
	default:
		return "", Post{}, false
	}
	if key == "" {
		key = fmt.Sprintf("job:%s:%d:%s:%s", e.ItemID, e.Attempts, e.FinalState, e.Phase)
	}
	p := Post{
		Headline: verb + ": " + e.Repo + " " + what(e),
		Link:     e.PRURL,
		Tag:      postTag(e),
	}
	if e.FinalState != store.WorkStateDone {
		p.Summary = reason(e)
	}
	var b strings.Builder
	fmt.Fprintf(&b, "- Repository: %s\n- Work item: %s\n- Outcome: %s (%s)\n", e.Repo, e.ExternalID, e.FinalState, e.Phase)
	if e.PRURL != "" {
		fmt.Fprintf(&b, "- Pull request: [#%d](%s)\n", e.PRNumber, e.PRURL)
	}
	if d := store.CleanAlertText(e.ErrorDetail); d != "" && e.FinalState != store.WorkStateDone {
		fmt.Fprintf(&b, "\n%s\n", d)
	}
	p.Body = b.String()
	return key, p, true
}

func (s *Signals) page(ctx context.Context, key string, p Page) {
	if s.Pager == nil || s.Ledger == nil {
		return
	}
	send, held, err := s.Ledger.ClaimNotice(ctx, channelPage, key, s.PageRule, s.now())
	if err != nil {
		s.logf("notify: page ledger: %v", err)
		return
	}
	if !send {
		return
	}
	if held > 0 {
		p.Message += fmt.Sprintf("\n(%d more page(s) were held back by the hourly limit; see the Vapula Inbox.)", held)
	}
	ctx, cancel := context.WithTimeout(ctx, sendTimeout)
	defer cancel()
	if err := s.Pager.Page(ctx, p); err != nil {
		s.logf("notify: page not sent: %v", err)
	}
}

func (s *Signals) post(ctx context.Context, key string, p Post) {
	if s.Feed == nil || s.Ledger == nil {
		return
	}
	send, _, err := s.Ledger.ClaimNotice(ctx, channelFeed, key, s.FeedRule, s.now())
	if err != nil {
		s.logf("notify: feed ledger: %v", err)
		return
	}
	if !send {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, sendTimeout)
	defer cancel()
	if err := s.Feed.Post(ctx, p); err != nil {
		s.logf("notify: post not sent: %v", err)
	}
}

func (s *Signals) now() time.Time {
	if s.Now != nil {
		return s.Now()
	}
	return time.Now()
}

func (s *Signals) logf(format string, args ...any) {
	if s.Logf != nil {
		s.Logf(format, args...)
		return
	}
	log.Printf(format, args...)
}

// systemic reports a phase whose cause is outside the job: the forge, the
// model server, the credential broker, worker launches or the providers
// kept failing, or something Vapula needs to run jobs is missing. One agent
// bead covers every job it stops (FaultTitle).
func systemic(phase string) bool {
	return phase == "env_blocked" || strings.HasSuffix(phase, "_exhausted")
}

// broken reports a phase where Vapula's own tooling kept a job from running.
func broken(phase string) bool {
	switch phase {
	case "launch_failed_exhausted", "forge_unavailable_exhausted", "model_unavailable_exhausted",
		"broker_refused_exhausted", "env_blocked", "credential_check":
		return true
	}
	return false
}

// postTag is the post's one tag: order-<slug> for a bead with an order:<slug>
// label, else broken when Vapula's own tooling failed, else job.
func postTag(e JobEnd) string {
	for _, l := range e.Labels {
		if slug, ok := strings.CutPrefix(l, "order:"); ok {
			if t := tagWord("order-" + slug); t != "" {
				return t
			}
		}
	}
	if broken(e.Phase) {
		return "broken"
	}
	return "job"
}

// tagWord is s as an Agora tag (^[a-z0-9_-]{1,32}$), or "" when nothing is left.
func tagWord(s string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(s) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '_' || r == '-' {
			b.WriteRune(r)
		}
	}
	out := b.String()
	if len(out) > 32 {
		out = out[:32]
	}
	return out
}

func what(e JobEnd) string {
	id := e.ExternalID
	if id == "" {
		id = e.ItemID
	}
	if t := strings.Join(strings.Fields(e.Title), " "); t != "" {
		return id + " " + t
	}
	return id
}

func reason(e JobEnd) string {
	r := e.Phase
	if d := store.CleanAlertText(e.ErrorDetail); d != "" {
		r += ": " + d
	}
	return r
}

// readToken is the trimmed content of a token file, "" for no file named.
func readToken(path string) (string, error) {
	if path == "" {
		return "", nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return "", fmt.Errorf("token file: %w", err)
	}
	return strings.TrimSpace(string(raw)), nil
}
