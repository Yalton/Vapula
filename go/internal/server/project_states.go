package server

import (
	"context"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/intake"
)

// Projects the owner has stopped are never offered to the fleet (vap-yk2y.8,
// operations rollout decision 4). Each project's state is read from a
// knowledge store; intake drops a repository whose project is in one of the
// skipped states. Stolas is the one store implemented; another can stand
// behind projectStateSource.

// ProjectStatesCfg is config.json "project_states". With no stolas_url the
// filter is off and every repository is offered, as before.
type ProjectStatesCfg struct {
	StolasURL string   `json:"stolas_url,omitempty"`  // the store's /mcp endpoint
	TokenFile string   `json:"token_file,omitempty"`  // default ~/.config/vapula/stolas-token
	Skip      []string `json:"skip_states,omitempty"` // default archived, abandoned
}

// projectStateSource gives each repository's project state, keyed by
// lower-case owner/name.
type projectStateSource interface {
	RepoStates(ctx context.Context) (map[string]string, error)
}

const projectStatesTTL = 10 * time.Minute

var defaultSkippedStates = []string{"archived", "abandoned"}

// projectStatesCache keeps the last states read; a failed read keeps them.
type projectStatesCache struct {
	mu      sync.Mutex
	source  projectStateSource
	skip    map[string]bool
	states  map[string]string
	at      time.Time
	failing bool
	reading bool              // a read is under way
	dropped map[string]string // repo -> state, as last logged
}

func newProjectStatesCache(cfg ProjectStatesCfg) *projectStatesCache {
	if cfg.StolasURL == "" {
		return nil
	}
	tokenFile := cfg.TokenFile
	if tokenFile == "" {
		if home, err := os.UserHomeDir(); err == nil {
			tokenFile = filepath.Join(home, ".config", "vapula", "stolas-token")
		}
	}
	skip := cfg.Skip
	if len(skip) == 0 {
		skip = defaultSkippedStates
	}
	c := &projectStatesCache{source: stolasStates{url: cfg.StolasURL, tokenFile: tokenFile}, skip: map[string]bool{}}
	for _, s := range skip {
		c.skip[strings.ToLower(strings.TrimSpace(s))] = true
	}
	return c
}

// filter drops the repositories whose project state is skipped. It never
// waits on the store: when the states are due, a read starts in the
// background and this call uses the states already held. Until a first read
// succeeds, nothing is dropped.
func (c *projectStatesCache) filter(repos []intake.EnrolledRepo) []intake.EnrolledRepo {
	if c == nil {
		return repos
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if time.Since(c.at) >= projectStatesTTL && !c.reading {
		c.reading = true
		go c.read()
	}
	out := repos[:0:0]
	dropped := map[string]string{}
	for _, r := range repos {
		if st := c.states[strings.ToLower(r.Repo)]; c.skip[st] {
			dropped[r.Repo] = st
			continue
		}
		out = append(out, r)
	}
	for repo, st := range dropped {
		if c.dropped[repo] != st {
			log.Printf("project states: %s is not offered to the fleet: its project is %s", repo, st)
		}
	}
	c.dropped = dropped
	return out
}

// read fetches the states once and keeps them; a failed read keeps the last
// states and lets the next filter try again a minute later.
func (c *projectStatesCache) read() {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	states, err := c.source.RepoStates(ctx)
	cancel()
	c.mu.Lock()
	defer c.mu.Unlock()
	c.reading = false
	if err != nil {
		if !c.failing {
			log.Printf("project states: %v; keeping the last states read (%d repositories)", err, len(c.states))
		}
		c.failing = true
		c.at = time.Now().Add(-projectStatesTTL + time.Minute)
		return
	}
	if c.states == nil || c.failing {
		log.Printf("project states: read the states of %d repositories", len(states))
	}
	c.states, c.at, c.failing = states, time.Now(), false
}

// stolasStates reads states from Stolas: each project thing's "state", and
// the repositories its "repo" statement names.
type stolasStates struct {
	url, tokenFile string
}

var repoRef = regexp.MustCompile(`[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+`)

func (s stolasStates) RepoStates(ctx context.Context) (map[string]string, error) {
	raw, err := os.ReadFile(s.tokenFile)
	if err != nil {
		return nil, err
	}
	client := adapters.StolasClient{URL: s.url, Token: strings.TrimSpace(string(raw))}
	states, err := client.Things(ctx, "state")
	if err != nil {
		return nil, err
	}
	repos, err := client.Things(ctx, "repo")
	if err != nil {
		return nil, err
	}
	return repoStates(states, repos), nil
}

// repoStates maps each repository a thing's repo statement names to that
// thing's state. A repository two things name with different states gets
// "" (not skipped): only an agreed state stops it.
func repoStates(states, repos map[string]string) map[string]string {
	out := map[string]string{}
	conflict := map[string]bool{}
	for thing, state := range states {
		state = strings.ToLower(strings.TrimSpace(state))
		for _, ref := range repoRef.FindAllString(repos[thing], -1) {
			key := strings.ToLower(ref)
			if prev, ok := out[key]; ok && prev != state {
				conflict[key] = true
			}
			out[key] = state
		}
	}
	for key := range conflict {
		out[key] = ""
	}
	return out
}
