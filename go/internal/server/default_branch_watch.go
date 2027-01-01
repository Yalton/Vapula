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
// where every required check has run and none fails gets "green again at <sha>"
// on it, and the bead stays open for whoever fixed the branch to close. A head
// with a required check still pending is neither red nor green: nothing happens
// for it. Contexts listed in signals.not_required_contexts (for example
// "deploy/*") never make a branch red. Nothing is watched unless
// the Fleet settings list the repository. With a repair
// agent set there, a branch that stays red also gets one repair job
// (repair_handoff.go). A watched repository whose repository, head or checks
// cannot be read three passes in a row gets one bead of its own, so it is not
// silently unwatched (vap-fwuri).

// defaultBranchCheckEvery is how often the watched heads are read.
const defaultBranchCheckEvery = 10 * time.Minute

// defaultBranchPhase labels the bead a red default branch files.
const defaultBranchPhase = "default_branch_red"

// defaultBranchUnreadPhase labels the bead for a repository that cannot be
// read, and unreadPasses is how many passes in a row file it: 30 minutes, so
// a forge restart stays quiet.
const (
	defaultBranchUnreadPhase = "default_branch_unread"
	unreadPasses             = 3
)

// defaultBranchWatch remembers what was already reported, so one red head is
// filed once and repeated passes stay quiet: red holds, per repository, the
// head SHA last filed or noted for; green holds the head SHA whose "green
// again" note was already handled (or found no open bead to note on); problem
// is the last failure logged, and is logged again only when it changes. A
// restart forgets all of it, and the fault database then keeps duplicates down
// by itself: a still-red head goes through FileAgentFault's title dedup for
// one repeat note, and a green head whose bead is open still gets its "green
// again" note.
type defaultBranchWatch struct {
	mu      sync.Mutex
	red     map[string]redHead // the head filed or noted for, and since when
	green   map[string]string
	problem string
	unread  map[string]int // passes in a row that could not read the repository
}

// redHead is a red head and when the watch first filed it.
type redHead struct {
	sha string
	at  time.Time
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
	set, err := s.settings.Load()
	if err != nil {
		s.noteBranchProblem(fmt.Sprintf("the settings were not read: %v", err))
		return
	}
	var repos []string
	for _, ref := range set.Fleet.WatchDefaultBranch {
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
		return s.branchUnread(ctx, ref, fmt.Sprintf("%s: %v", ref, err))
	}
	sha, err := reader.BranchHead(ctx, owner, repo, meta.DefaultBranch)
	if err != nil {
		return s.branchUnread(ctx, ref, fmt.Sprintf("%s: the head of %s was not read: %v", ref, meta.DefaultBranch, err))
	}
	statuses, err := reader.CommitStatuses(ctx, owner, repo, sha)
	if err != nil {
		return s.branchUnread(ctx, ref, fmt.Sprintf("%s: the checks at %s were not read: %v", ref, shortSHA(sha), err))
	}
	s.defaultBranch.mu.Lock()
	delete(s.defaultBranch.unread, ref)
	s.defaultBranch.mu.Unlock()
	var failures, passes, pendings []adapters.CommitStatus
	for _, st := range statuses {
		if contextNotRequired(notRequired, st.Context) {
			continue // listed as not required: its state never makes the branch red
		}
		switch st.State {
		case "failure", "error":
			failures = append(failures, st)
		case "success":
			passes = append(passes, st)
		default: // "pending", or any state not decided yet: neither red nor green
			pendings = append(pendings, st)
		}
	}
	w := &s.defaultBranch
	switch {
	case len(failures) > 0:
		w.mu.Lock()
		reported := w.red[ref].sha
		w.mu.Unlock()
		if reported != sha { // a head already filed adds nothing to the bead
			f := scheduler.AgentFault{Title: defaultBranchRedTitle(repo), Repo: ref, Phase: defaultBranchPhase,
				Detail:   defaultBranchDetail(sha, failures),
				Failures: defaultBranchFailureLines(failures)}
			if err := s.FileAgentFault(ctx, f); err != nil {
				s.noteBranchProblem(fmt.Sprintf("%s: the bead was not filed: %v", ref, err))
				return true // not remembered, so the next pass files it again
			}
			// A head that is still red after a restart goes through FileAgentFault's
			// title dedup: one repeat note on the bead already open for this repo,
			// never a second bead, and the sha below holds further passes back.
			w.mu.Lock()
			if w.red == nil {
				w.red = map[string]redHead{}
			}
			w.red[ref] = redHead{sha: sha, at: s.refusalClock()}
			delete(w.green, ref) // this head's last green memory is stale now
			w.mu.Unlock()
		}
		if err := s.repairRedBranch(ctx, ref, owner, repo, meta, sha, failures); err != nil {
			s.noteBranchProblem(fmt.Sprintf("%s: %v", ref, err))
			return true
		}
	case len(pendings) == 0 && len(passes) > 0:
		// Green: every required check has run and none failed. A head with a
		// required check still pending is not green (the case above did not
		// match): nothing happens for it, and what was reported stays reported.
		w.mu.Lock()
		green := w.green[ref]
		w.mu.Unlock()
		if green == sha {
			return false // this green head was already handled; a repeat is quiet
		}
		// Whether this branch was red here is not asked: a restart forgets it,
		// and noteDefaultBranchGreen does nothing when no bead of this title
		// is open. So a green head notes on the bead filed before the restart.
		repaired, err := s.store.Meta(ctx, repairKey(ref))
		if err == nil {
			err = s.noteDefaultBranchGreen(ctx, repo, sha, repaired != 0)
		}
		if err == nil && repaired != 0 {
			err = s.store.SetMeta(ctx, repairKey(ref), 0)
		}
		if err != nil {
			s.noteBranchProblem(fmt.Sprintf("%s: the note was not added: %v", ref, err))
			return true // not remembered, so the next pass tries again
		}
		w.mu.Lock()
		delete(w.red, ref)
		if w.green == nil {
			w.green = map[string]string{}
		}
		w.green[ref] = sha
		w.mu.Unlock()
	}
	return false
}

// branchUnread logs a pass that could not read ref and, on the third in a
// row, files one fault for it. It reports true: the pass had a problem.
func (s *Server) branchUnread(ctx context.Context, ref, problem string) bool {
	s.noteBranchProblem(problem)
	w := &s.defaultBranch
	w.mu.Lock()
	if w.unread == nil {
		w.unread = map[string]int{}
	}
	w.unread[ref]++
	passes := w.unread[ref]
	w.mu.Unlock()
	if passes != unreadPasses {
		return true
	}
	err := s.FileAgentFault(ctx, scheduler.AgentFault{Title: "In " + ref + ", Vapula cannot read the default branch",
		Repo: ref, Phase: defaultBranchUnreadPhase, Detail: problem})
	if err != nil {
		w.mu.Lock()
		w.unread[ref]-- // not filed, so the next pass files it
		w.mu.Unlock()
	}
	return true
}

// noteDefaultBranchGreen writes "green again at <sha>" on the open bead for
// repo, when one is open. The agent who fixed the branch closes it; after a
// repair job, which cannot, a bead nobody else claimed is closed here.
func (s *Server) noteDefaultBranchGreen(ctx context.Context, repo, sha string, repaired bool) error {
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
			if err := beads.Note(ctx, db, b.ID, "green again at "+sha); err != nil {
				return err
			}
			closer, ok := beads.(interface {
				Close(ctx context.Context, database, beadID, reason string) error
			})
			if ok && repaired && (b.Assignee == "" || b.Assignee == repairClient) {
				return closer.Close(ctx, db, b.ID, "green again at "+sha)
			}
			return nil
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
