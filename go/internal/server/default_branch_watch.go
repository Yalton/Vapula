package server

import (
	"context"
	"fmt"
	"os"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/scheduler"
)

// A red default branch is handled like other failures (docs/signals.md,
// vap-5d5n): vapulad reads the combined commit status of each watched
// repository's default-branch head through the forge every 10 minutes, and a
// required check that fails or errors there files one agent-fault bead in
// the fault database (canary.fault_database) with the failing checks, the
// head SHA and their run links. The bead pages only through the waiting-fault
// page (fault_watch.go). A new red head adds a note to the open bead; a head
// that is green again gets "green again at <sha>" on it, and the bead stays
// open for whoever fixed the branch to close. Pending checks are ignored, as
// are contexts listed in signals.not_required_contexts (for example
// "deploy/*"). Nothing is watched unless signals.watch_default_branch names
// the repository.

// defaultBranchCheckEvery is how often the watched heads are read.
const defaultBranchCheckEvery = 10 * time.Minute

// defaultBranchPhase labels the bead a red default branch files.
const defaultBranchPhase = "default_branch_red"

// defaultBranchWatch remembers what was already reported, so one red head is
// filed once and repeated passes stay quiet: red holds, per repository, the
// head SHA last filed or noted for; problem is the last failure logged, and
// is logged again only when it changes. A restart forgets it, like the fault
// watch's paging does.
type defaultBranchWatch struct {
	mu      sync.Mutex
	red     map[string]string
	problem string
}

// WatchDefaultBranches files a bead when the checks fail on a watched
// repository's default branch, until ctx ends (vap-5d5n).
func (s *Server) WatchDefaultBranches(ctx context.Context) {
	t := time.NewTicker(defaultBranchCheckEvery)
	defer t.Stop()
	for {
		s.checkDefaultBranches(ctx)
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// checkDefaultBranches makes one pass over the watched repositories.
func (s *Server) checkDefaultBranches(ctx context.Context) {
	cfg := s.SignalsConfig()
	var repos []string
	for _, ref := range cfg.WatchDefaultBranch {
		if ref = strings.TrimSpace(ref); ref != "" {
			repos = append(repos, ref)
		}
	}
	if len(repos) == 0 || s.forge == nil {
		return
	}
	reader, ok := s.forge.(adapters.BranchStatusReader)
	if !ok {
		s.noteBranchProblem("the forge cannot read branch heads and commit statuses")
		return
	}
	failed := false
	for _, ref := range repos {
		failed = s.checkOneDefaultBranch(ctx, reader, ref, cfg.NotRequiredContexts) || failed
	}
	if !failed {
		s.noteBranchProblem("")
	}
}

// checkOneDefaultBranch reads one watched repository's default-branch head
// and files or notes as its checks ask. It reports whether the pass ended in
// a problem worth logging.
func (s *Server) checkOneDefaultBranch(ctx context.Context, reader adapters.BranchStatusReader, ref string, notRequired []string) bool {
	owner, repo, ok := splitWatchedRepo(ref)
	if !ok {
		s.noteBranchProblem(fmt.Sprintf("%s: not an owner/name repository", ref))
		return true
	}
	meta, err := s.forge.GetRepo(ctx, owner, repo)
	if err != nil {
		s.noteBranchProblem(fmt.Sprintf("%s: %v", ref, err))
		return true
	}
	sha, err := reader.BranchHead(ctx, owner, repo, meta.DefaultBranch)
	if err != nil {
		s.noteBranchProblem(fmt.Sprintf("%s: the head of %s was not read: %v", ref, meta.DefaultBranch, err))
		return true
	}
	statuses, err := reader.CommitStatuses(ctx, owner, repo, sha)
	if err != nil {
		s.noteBranchProblem(fmt.Sprintf("%s: the checks at %s were not read: %v", ref, shortSHA(sha), err))
		return true
	}
	var failures, passes []adapters.CommitStatus
	for _, st := range statuses {
		if contextNotRequired(notRequired, st.Context) {
			continue // listed as not required: its state never makes the branch red
		}
		switch st.State {
		case "failure", "error":
			failures = append(failures, st)
		case "success":
			passes = append(passes, st)
		}
	}
	w := &s.defaultBranch
	switch {
	case len(failures) > 0:
		w.mu.Lock()
		reported := w.red[ref]
		w.mu.Unlock()
		if reported == sha {
			return false // this head was already filed; a repeat adds nothing
		}
		f := scheduler.AgentFault{Title: defaultBranchRedTitle(repo), Repo: ref, Phase: defaultBranchPhase,
			Detail:   defaultBranchDetail(sha, failures),
			Failures: defaultBranchFailureLines(failures)}
		if err := s.FileAgentFault(ctx, f); err != nil {
			s.noteBranchProblem(fmt.Sprintf("%s: the bead was not filed: %v", ref, err))
			return true // not remembered, so the next pass files it again
		}
		w.mu.Lock()
		if w.red == nil {
			w.red = map[string]string{}
		}
		w.red[ref] = sha
		w.mu.Unlock()
	case len(passes) > 0:
		w.mu.Lock()
		red := w.red[ref]
		w.mu.Unlock()
		if red == "" {
			return false // no red head was reported for this branch before this one
		}
		if err := s.noteDefaultBranchGreen(ctx, repo, sha); err != nil {
			s.noteBranchProblem(fmt.Sprintf("%s: the note was not added: %v", ref, err))
			return true
		}
		w.mu.Lock()
		delete(w.red, ref)
		w.mu.Unlock()
	}
	return false
}

// noteDefaultBranchGreen writes "green again at <sha>" on the open bead for
// repo, when one is open. It does not close it: the agent who fixed the
// branch closes it.
func (s *Server) noteDefaultBranchGreen(ctx context.Context, repo, sha string) error {
	db := s.CanaryConfig().FaultDatabase
	if db == "" {
		return nil // no fault database: there was never a bead to note on
	}
	beads := s.faultBeads
	if beads == nil {
		beads = adapters.CLIBeadsClient{}
	}
	open, err := beads.WithLabel(ctx, db, agentFaultLabel+":"+defaultBranchPhase, false)
	if err != nil {
		return fmt.Errorf("list agent faults: %w", err)
	}
	title := defaultBranchRedTitle(repo)
	for _, b := range open {
		if b.Title == title {
			return beads.Note(ctx, db, b.ID, "green again at "+sha)
		}
	}
	return nil // closed, or never filed: nothing is open to say it on
}

// defaultBranchRedTitle is the bead's title for a red default branch, in the
// plain form of notify.FaultTitle: the repository by its short name.
func defaultBranchRedTitle(repo string) string {
	return "In " + repo + ", the checks fail on the default branch"
}

// defaultBranchDetail says which head fails, in one clean line for a page or
// a repeat note (store.CleanAlertText cleans it).
func defaultBranchDetail(sha string, failures []adapters.CommitStatus) string {
	names := make([]string, 0, len(failures))
	for _, st := range failures {
		if name := strings.TrimSpace(st.Context); name != "" {
			names = append(names, name)
		}
	}
	if len(names) == 0 {
		names = append(names, "a check")
	}
	return fmt.Sprintf("At %s on the default branch these checks fail: %s", sha, strings.Join(names, ", "))
}

// defaultBranchFailureLines lists the failing checks as they go on the bead,
// kept as written so their run links survive (unlike Detail): one line per
// check, "ci/go-unit (failure): <run link>".
func defaultBranchFailureLines(failures []adapters.CommitStatus) []string {
	lines := make([]string, 0, len(failures))
	for _, st := range failures {
		name := strings.TrimSpace(st.Context)
		if name == "" {
			name = "check"
		}
		state := st.State
		if state == "" {
			state = "failure"
		}
		line := fmt.Sprintf("%s (%s)", name, state)
		if u := strings.TrimSpace(st.TargetURL); u != "" {
			line += ": " + u
		}
		lines = append(lines, line)
	}
	return lines
}

// splitWatchedRepo splits a watched repository reference into the owner and
// repo the forge takes: "agents/Vapula", or "github.com/owner/repo" for one
// on GitHub. It reports false when ref is not one of those.
func splitWatchedRepo(ref string) (owner, repo string, ok bool) {
	ref = strings.TrimSpace(ref)
	if strings.HasPrefix(strings.ToLower(ref), "github.com/") {
		o, n, found := strings.Cut(ref[len("github.com/"):], "/")
		if !found || o == "" || n == "" || strings.Contains(n, "/") {
			return "", "", false
		}
		return "github.com/" + o, n, true
	}
	o, n, found := strings.Cut(ref, "/")
	if !found || o == "" || n == "" || strings.Contains(n, "/") {
		return "", "", false
	}
	return o, n, true
}

// contextNotRequired reports whether a check context is listed among the
// not-required ones: an exact name, or a pattern whose "*" matches any run of
// characters ("deploy/*" covers "deploy/production"). Names and patterns are
// matched without regard to case.
func contextNotRequired(patterns []string, context string) bool {
	for _, p := range patterns {
		p = strings.ToLower(strings.TrimSpace(p))
		if p == "" {
			continue
		}
		if wildcardMatch(p, strings.ToLower(context)) {
			return true
		}
	}
	return false
}

// wildcardMatch matches s against pattern, where "*" stands for any run of
// characters; a pattern without "*" matches only the same string.
func wildcardMatch(pattern, s string) bool {
	if !strings.Contains(pattern, "*") {
		return pattern == s
	}
	parts := strings.Split(pattern, "*")
	if !strings.HasPrefix(s, parts[0]) {
		return false
	}
	s = s[len(parts[0]):]
	for _, part := range parts[1 : len(parts)-1] {
		i := strings.Index(s, part)
		if i < 0 {
			return false
		}
		s = s[i+len(part):]
	}
	last := parts[len(parts)-1]
	return len(s) >= len(last) && strings.HasSuffix(s, last)
}

// noteBranchProblem logs a problem with the watch when it changes, so a forge
// that stays down is not logged every 10 minutes (the loop prints nothing
// when problem is empty and clears the memory of what was logged).
func (s *Server) noteBranchProblem(problem string) {
	w := &s.defaultBranch
	w.mu.Lock()
	defer w.mu.Unlock()
	if problem == w.problem {
		return
	}
	w.problem = problem
	if problem != "" {
		fmt.Fprintf(os.Stderr, "default branch watch: %s\n", problem)
	}
}

// short cuts a commit SHA for a log line.
func shortSHA(sha string) string {
	if len(sha) > 12 {
		return sha[:12]
	}
	return sha
}
