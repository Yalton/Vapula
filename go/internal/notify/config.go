package notify

import (
	"context"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// Config is config.json "signals" (docs/signals.md). Both parts are off
// until a URL is set.
type Config struct {
	Pager PagerConfig `json:"pager"`
	Feed  FeedConfig  `json:"feed"`
	// TestOnStart sends one test page and one test post when vapulad starts,
	// at most once a day, to see a new set-up work. Turn it off afterwards.
	TestOnStart bool `json:"test_on_start,omitempty"`
	// OwnerHelper names who the owner asks for help with what a page says
	// to do, such as signing in a provider that has no Sign in again button
	// yet or freeing disk space: "Ask <helper> to ...". Empty: "your agent
	// session".
	OwnerHelper string `json:"owner_helper,omitempty"`
	// WatchDefaultBranch names the repositories ("owner/name") whose
	// default-branch head vapulad watches for failing checks (vap-5d5n,
	// docs/signals.md). Nothing is watched unless it is listed.
	WatchDefaultBranch []string `json:"watch_default_branch,omitempty"`
	// NotRequiredContexts are check contexts that do not make a watched
	// default branch red, each either a context name or a pattern whose "*"
	// matches any run of characters ("deploy/*").
	NotRequiredContexts []string `json:"not_required_contexts,omitempty"`
	// RepairContact names the agent that repairs a watched branch that stays
	// red; unset starts no repair. RepairAfterMinutes is how long a head stays
	// red first (default 20), and RepairPublic lists the watched public
	// repositories whose checks may be repaired (no other public one is).
	RepairContact      string   `json:"repair_contact,omitempty"`
	RepairAfterMinutes float64  `json:"repair_after_minutes,omitempty"`
	RepairPublic       []string `json:"repair_public,omitempty"`
	// WatchMailboxes maps a standing mailbox to the hours it may go unread
	// before vapulad files a fault bead (vap-m9dal, docs/signals.md).
	// Unset watches nothing.
	WatchMailboxes map[string]float64 `json:"watch_mailboxes,omitempty"`
}

// PagerConfig names the pager. Kind "ntfy" is the one implemented; URL is
// the full topic URL, which the owner's phone must be subscribed to.
type PagerConfig struct {
	Kind      string `json:"kind,omitempty"` // default ntfy
	URL       string `json:"url,omitempty"`
	TokenFile string `json:"token_file,omitempty"` // none: an open topic
	Priority  string `json:"priority,omitempty"`   // ntfy priority, default high
	// MaxPerHour caps pages in any hour (default 6); DedupHours holds back
	// a repeat of the same page (default 12).
	MaxPerHour int     `json:"max_per_hour,omitempty"`
	DedupHours float64 `json:"dedup_hours,omitempty"`
	// QuietPhases are needs_owner phases that never page or post (default:
	// stopped, the operator's own stop).
	QuietPhases []string `json:"quiet_phases,omitempty"`
}

// FeedConfig names the outcome feed. Kind "agora" is the one implemented.
type FeedConfig struct {
	Kind      string `json:"kind,omitempty"` // default agora
	URL       string `json:"url,omitempty"`  // the server's base URL
	TokenFile string `json:"token_file,omitempty"`
}

const (
	defaultMaxPerHour = 6
	defaultDedupHours = 12
)

// New builds the signals cfg sets up, writing to ledger. It returns nil, and
// no error, when neither a pager nor a feed is set up.
func New(cfg Config, ledger Ledger) (*Signals, error) {
	s := &Signals{Ledger: ledger, QuietPhases: map[string]bool{}}
	if cfg.Pager.URL != "" {
		token, err := readToken(cfg.Pager.TokenFile)
		if err != nil {
			return nil, fmt.Errorf("signals pager: %w", err)
		}
		switch kind := strings.ToLower(cfg.Pager.Kind); kind {
		case "", "ntfy":
			prio := cfg.Pager.Priority
			if prio == "" {
				prio = "high"
			}
			s.Pager = ntfyPager{client: adapters.NtfyClient{URL: cfg.Pager.URL, Token: token}, priority: prio}
		default:
			return nil, fmt.Errorf("signals pager: unknown kind %q", kind)
		}
	}
	if cfg.Feed.URL != "" {
		token, err := readToken(cfg.Feed.TokenFile)
		if err != nil {
			return nil, fmt.Errorf("signals feed: %w", err)
		}
		switch kind := strings.ToLower(cfg.Feed.Kind); kind {
		case "", "agora":
			s.Feed = agoraFeed{client: adapters.AgoraClient{URL: cfg.Feed.URL, Token: token}}
		default:
			return nil, fmt.Errorf("signals feed: unknown kind %q", kind)
		}
	}
	if s.Pager == nil && s.Feed == nil {
		return nil, nil
	}
	max := cfg.Pager.MaxPerHour
	if max <= 0 {
		max = defaultMaxPerHour
	}
	dedup := cfg.Pager.DedupHours
	if dedup <= 0 {
		dedup = defaultDedupHours
	}
	s.PageRule = store.NoticeRule{Dedup: time.Duration(dedup * float64(time.Hour)), Max: max, Per: time.Hour}
	s.FeedRule = store.NoticeRule{Dedup: 7 * 24 * time.Hour}
	quiet := cfg.Pager.QuietPhases
	if len(quiet) == 0 {
		quiet = []string{"stopped"}
	}
	for _, p := range quiet {
		s.QuietPhases[strings.TrimSpace(p)] = true
	}
	return s, nil
}

type ntfyPager struct {
	client   adapters.NtfyClient
	priority string
}

func (p ntfyPager) Page(ctx context.Context, pg Page) error {
	return p.client.Push(ctx, adapters.NtfyMessage{Title: pg.Title, Message: pg.Message, Priority: p.priority, Tags: pg.Tags, Click: pg.Link})
}

type agoraFeed struct{ client adapters.AgoraClient }

func (f agoraFeed) Post(ctx context.Context, p Post) error {
	return f.client.Post(ctx, adapters.AgoraPost{Headline: p.Headline, Summary: p.Summary, Link: p.Link, Body: p.Body, Tag: p.Tag})
}

// Helper is who a page tells the owner to ask (Config.OwnerHelper), or
// "your agent session" when none is set.
func (c Config) Helper() string {
	if h := strings.TrimSpace(c.OwnerHelper); h != "" {
		return h
	}
	return "your agent session"
}
