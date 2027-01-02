package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/cgi"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// A repository's merge style, as vapulad meets it: the pipeline is built by
// newServer and newPipeline as main builds it, against a forge that serves
// git over HTTP from a real bare repository and has Forgejo's merge rules.

const (
	botName  = "Release Bot"
	botEmail = "release-bot@example.invalid"

	checking = -1 // Forgejo has not checked yet whether the PR can merge

	oldHead = "0123456789012345678901234567890123456789" // what the forge says the PR's head is
)

type styleForge struct {
	t    *testing.T
	bare string
	git  http.Handler

	mu          sync.Mutex
	fastForward bool                // else merge commits only
	polls       map[string]int      // CI polls per head; the first is pending
	merges      []map[string]any    // the merge requests
	green       map[string]bool     // heads CI has reported success on
	onPoll      func(poll int)      // called on each first poll of a head
	beforeMerge func() (refuse int) // nil or 0: the rules decide
	head        string              // the PR's branch
}

func (f *styleForge) run(args ...string) string {
	cmd := exec.Command("git", append([]string{"-C", f.bare}, args...)...)
	cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=other", "GIT_AUTHOR_EMAIL=o@example.invalid",
		"GIT_COMMITTER_NAME=other", "GIT_COMMITTER_EMAIL=o@example.invalid")
	out, err := cmd.CombinedOutput()
	if err != nil {
		f.t.Errorf("git %v: %v: %s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

// advance lands another pull request on main: one commit that writes name.
func (f *styleForge) advance(name, body string) {
	dir := f.t.TempDir()
	for _, args := range [][]string{
		{"clone", "-q", f.bare, dir},
		{"-C", dir, "config", "user.name", "other"},
		{"-C", dir, "config", "user.email", "o@example.invalid"},
		{"-C", dir, "config", "commit.gpgsign", "false"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			f.t.Errorf("git %v: %v: %s", args, err, out)
		}
	}
	_ = os.WriteFile(filepath.Join(dir, name), []byte(body), 0o644)
	for _, args := range [][]string{{"add", "-A"}, {"commit", "-q", "-m", "other " + name}, {"push", "-q", "origin", "main"}} {
		if out, err := exec.Command("git", append([]string{"-C", dir}, args...)...).CombinedOutput(); err != nil {
			f.t.Errorf("git %v: %v: %s", args, err, out)
		}
	}
}

func (f *styleForge) pr() map[string]any {
	return map[string]any{"number": 1, "state": "open", "html_url": "http://forge.invalid/pulls/1",
		"head": map[string]any{"ref": f.head, "sha": oldHead}, "base": map[string]any{"ref": "main"}}
}

func (f *styleForge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	path, api := strings.CutPrefix(r.URL.Path, "/api/v1/repos/org/r")
	if !api {
		f.git.ServeHTTP(w, r)
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	reply := func(code int, v any) {
		w.WriteHeader(code)
		_ = json.NewEncoder(w).Encode(v)
	}
	var body map[string]any
	_ = json.NewDecoder(r.Body).Decode(&body)
	switch {
	case path == "":
		style := "merge"
		if f.fastForward {
			style = "fast-forward-only"
		}
		reply(200, map[string]any{"full_name": "org/r", "default_branch": "main", "private": true,
			"allow_merge_commits": !f.fastForward, "allow_fast_forward_only_merge": true,
			"default_merge_style": style, "permissions": map[string]any{"push": true}})
	case path == "/contents/.forgejo/workflows":
		reply(200, []map[string]any{{"name": "ci.yml", "type": "file"}})
	case path == "/pulls" && r.Method == http.MethodGet:
		reply(200, []any{})
	case path == "/pulls":
		f.head, _ = body["head"].(string)
		reply(201, f.pr())
	case path == "/pulls/1" && r.Method == http.MethodGet:
		reply(200, f.pr())
	case strings.HasSuffix(path, "/status"):
		sha := strings.TrimSuffix(strings.TrimPrefix(path, "/commits/"), "/status")
		f.polls[sha]++
		if f.polls[sha] == 1 {
			if f.onPoll != nil {
				f.onPoll(len(f.polls))
			}
			reply(200, map[string]any{"statuses": []any{map[string]any{"context": "ci", "status": "pending", "description": "Has started running"}}})
			return
		}
		f.green[sha] = true
		reply(200, map[string]any{"statuses": []any{map[string]any{"context": "ci", "status": "success"}}})
	case path == "/pulls/1/merge":
		f.merges = append(f.merges, body)
		if f.beforeMerge != nil {
			if code := f.beforeMerge(); code == checking {
				reply(405, map[string]any{"message": "Please try again later"})
				return
			} else if code != 0 {
				reply(code, map[string]any{"message": "refused by a rule"})
				return
			}
		}
		head, base := f.run("rev-parse", "refs/heads/"+f.head), f.run("rev-parse", "refs/heads/main")
		upToDate := f.run("merge-base", base, head) == base
		switch {
		case body["head_commit_id"] != head:
			reply(409, map[string]any{"message": "head out of date"})
		case f.fastForward && body["Do"] != "fast-forward-only":
			reply(405, map[string]any{"message": "style not allowed"})
		case f.fastForward && !upToDate:
			// As Forgejo 17 answers a branch that has diverged: a 500.
			reply(500, map[string]any{"message": "Merge DivergingFastForwardOnly Error: exit status 128"})
		case f.fastForward:
			f.run("update-ref", "refs/heads/main", head)
			reply(200, nil)
		case body["Do"] != "merge":
			reply(405, map[string]any{"message": "style not allowed"})
		default:
			tree := f.run("merge-tree", "--write-tree", base, head)
			f.run("update-ref", "refs/heads/main", f.run("commit-tree", tree, "-p", base, "-p", head, "-m", "Merge"))
			reply(200, nil)
		}
	default:
		reply(404, map[string]any{"message": "not found"})
	}
}

// hostWorkers runs a job's worker commands on the host.
type hostWorkers struct {
	mu   sync.Mutex
	dirs map[string]string
	runs map[string]harnesses.ExecResult
}

func (h *hostWorkers) Start(_ context.Context, spec harnesses.RunSpec) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.dirs[spec.WorkerName] = spec.WorkspaceDir
	return nil
}
func (h *hostWorkers) Run(ctx context.Context, name string, argv []string, _ func(harnesses.Event)) (harnesses.ExecResult, error) {
	h.mu.Lock()
	dir := h.dirs[name]
	h.mu.Unlock()
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Dir = dir
	out, err := cmd.CombinedOutput()
	res := harnesses.ExecResult{Output: string(out)}
	if err != nil {
		res.ExitCode = 1
	}
	return res, nil
}
func (h *hostWorkers) Remove(string)                        {}
func (h *hostWorkers) Running(context.Context, string) bool { return true }
func (h *hostWorkers) StopRun(string)                       {}
func (h *hostWorkers) StartVerify(ctx context.Context, name, _, id string, argv []string) error {
	res, err := h.Run(ctx, name, argv, nil)
	h.mu.Lock()
	defer h.mu.Unlock()
	h.runs[id] = res
	return err
}
func (h *hostWorkers) FollowVerify(_ context.Context, _, _, id string, _ func(harnesses.Event)) (harnesses.ExecResult, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.runs[id], nil
}

type writingAgent struct{}

func (writingAgent) Run(_ context.Context, spec harnesses.RunSpec, _ harnesses.EventSink) harnesses.RunResult {
	_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, "work.txt"), []byte("the job\n"), 0o644)
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}
}

// runStyleJob runs one job to its end against a forge set up by arrange.
func runStyleJob(t *testing.T, arrange func(*styleForge)) (*styleForge, scheduler.ExecutionOutcome, string) {
	t.Helper()
	// A host that signs commits: vapulad's must not be.
	gitconfig := filepath.Join(t.TempDir(), "gitconfig")
	if err := os.WriteFile(gitconfig, []byte("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GIT_CONFIG_GLOBAL", gitconfig)
	root, seed := t.TempDir(), t.TempDir()
	bare := filepath.Join(root, "org", "r.git")
	_ = os.WriteFile(filepath.Join(seed, ".fleet.json"), []byte(`{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"},
		"commit_author": {"name": "`+botName+`", "email": "`+botEmail+`"}}`), 0o644)
	for _, args := range [][]string{
		{"init", "-q", "--bare", "-b", "main", bare},
		{"-C", bare, "config", "http.receivepack", "true"},
		{"-C", seed, "init", "-q", "-b", "main"},
		{"-C", seed, "add", "."},
		{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"},
		{"-C", seed, "push", "-q", bare, "main"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	execPath, err := exec.Command("git", "--exec-path").Output()
	if err != nil {
		t.Fatal(err)
	}
	forge := &styleForge{t: t, bare: bare, fastForward: true, polls: map[string]int{}, green: map[string]bool{},
		git: &cgi.Handler{Path: filepath.Join(strings.TrimSpace(string(execPath)), "git-http-backend"),
			Env: []string{"GIT_PROJECT_ROOT=" + root, "GIT_HTTP_EXPORT_ALL=1"}}}
	arrange(forge)
	server := httptest.NewServer(forge)
	t.Cleanup(server.Close)

	state := t.TempDir()
	env := map[string]string{"VAPULA_STATE_DIR": state, "VAPULA_FORGE_URL": server.URL}
	cfg, err := config.Load(func(k string) (string, bool) { v, ok := env[k]; return v, ok })
	if err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(cfg.DBPath)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	limits := config.LoadedLimits{Limits: config.DefaultLimits()}
	limits.Limits.CIPollInterval, limits.Limits.CIWaitTimeout = time.Millisecond, 30*time.Second
	client, token, ghToken := buildForges(cfg)
	srv := newServer(cfg, st, limits, harnesses.NewSessionRegistry(), scheduler.NewJobStops(), client, token, ghToken)
	pipeline := executorWithLimits(newPipeline(cfg, srv, st, client, token, ghToken), limits.Limits)
	// No model and no docker: the agent, its container and the review are out.
	pipeline.Driver = writingAgent{}
	pipeline.Containers = &hostWorkers{dirs: map[string]string{}, runs: map[string]harnesses.ExecResult{}}
	pipeline.ReviewAgent, pipeline.ResolveMarked, pipeline.UsageHandover = nil, nil, nil
	pipeline.ResolveAgent = func(id string) harnesses.AgentEngine {
		return harnesses.AgentEngine{AgentID: id, Name: id, Runtime: "opencode", Provider: "antigravity", Model: "test"}
	}
	out := pipeline.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r", AgentID: "author",
		PayloadJSON: `{"title":"Do the thing","description":"x"}`,
	})
	return forge, out, forge.run("log", "--format=%an <%ae> | %cn <%ce> | %s", "main")
}

// checkMerged: the job merged, CI was green on the head it merged, and each
// commit the job put on main is the configured identity's, unsigned.
func checkMerged(t *testing.T, f *styleForge, out scheduler.ExecutionOutcome, log, style string, merges int) {
	t.Helper()
	if out.Phase != "merged" {
		t.Fatalf("outcome = %s/%s %s; want merged\n%s", out.FinalState, out.Phase, out.ErrorDetail, log)
	}
	if len(f.merges) != merges {
		t.Fatalf("merge calls = %d (%v); want %d", len(f.merges), f.merges, merges)
	}
	last := f.merges[len(f.merges)-1]
	head, _ := last["head_commit_id"].(string)
	if f.polls[oldHead] != 0 {
		t.Fatalf("CI polled on %v; want the pushed commit, not the head the forge still names", f.polls)
	}
	if last["Do"] != style || !f.green[head] {
		t.Fatalf("merge call %v; want %s of a head CI passed (%v)", last, style, f.green)
	}
	who := botName + " <" + botEmail + ">"
	if !strings.Contains(log, who+" | "+who+" | Do the thing") {
		t.Fatalf("main's log lacks the job's commit by %s:\n%s", who, log)
	}
	if raw := f.run("cat-file", "commit", head); strings.Contains(raw, "gpgsig") {
		t.Fatalf("the commit is signed:\n%s", raw)
	}
}

func TestFastForwardOnlyRepository(t *testing.T) {
	t.Run("up to date", func(t *testing.T) {
		f, out, log := runStyleJob(t, func(*styleForge) {})
		checkMerged(t, f, out, log, "fast-forward-only", 1)
		if len(f.polls) != 1 {
			t.Fatalf("CI polled on %v; want one head", f.polls)
		}
	})
	t.Run("behind: rebased and checked again", func(t *testing.T) {
		f, out, log := runStyleJob(t, func(f *styleForge) {
			f.onPoll = func(head int) {
				if head == 1 {
					f.advance("other.txt", "x\n")
				}
			}
		})
		checkMerged(t, f, out, log, "fast-forward-only", 1)
		if len(f.polls) != 2 || strings.Contains(log, "Merge") || !strings.Contains(log, "other other.txt") {
			t.Fatalf("CI polled on %v; want the rebased head too, on a straight main:\n%s", f.polls, log)
		}
	})
	t.Run("base moves between the check and the merge", func(t *testing.T) {
		f, out, log := runStyleJob(t, func(f *styleForge) {
			f.beforeMerge = func() int {
				if len(f.merges) == 1 {
					f.advance("other.txt", "x\n")
				}
				return 0
			}
		})
		checkMerged(t, f, out, log, "fast-forward-only", 2)
	})
	t.Run("base keeps moving", func(t *testing.T) {
		f, out, _ := runStyleJob(t, func(f *styleForge) {
			f.onPoll = func(head int) { f.advance("other.txt", strings.Repeat("x", head)) }
		})
		rounds := config.DefaultLimits().MaxRebases
		if out.Phase != "merge_failed" || len(f.polls) != rounds+1 || len(f.merges) != 0 {
			t.Fatalf("outcome = %s %s, heads %d, merges %d; want merge_failed after %d rebases", out.Phase, out.ErrorDetail, len(f.polls), len(f.merges), rounds)
		}
	})
	t.Run("conflict", func(t *testing.T) {
		f, out, log := runStyleJob(t, func(f *styleForge) {
			f.onPoll = func(int) { f.advance("work.txt", "somebody else\n") }
		})
		if out.Phase != "rebase_conflict" || out.ErrorKind != "merge_conflict" || len(f.merges) != 0 {
			t.Fatalf("outcome = %s/%s %s, merges %d; want a rebase conflict\n%s", out.Phase, out.ErrorKind, out.ErrorDetail, len(f.merges), log)
		}
	})
	t.Run("the forge is still checking the pull request", func(t *testing.T) {
		f, out, log := runStyleJob(t, func(f *styleForge) {
			f.beforeMerge = func() int {
				if len(f.merges) == 1 {
					return checking
				}
				return 0
			}
		})
		checkMerged(t, f, out, log, "fast-forward-only", 2)
	})
	t.Run("refused though up to date", func(t *testing.T) {
		f, out, _ := runStyleJob(t, func(f *styleForge) { f.beforeMerge = func() int { return 405 } })
		if out.Phase != "merge_failed" || !strings.Contains(out.ErrorDetail, "refused by a rule") || len(f.merges) != 1 || len(f.polls) != 1 {
			t.Fatalf("outcome = %s %s, merges %d; want the forge's refusal after one try", out.Phase, out.ErrorDetail, len(f.merges))
		}
	})
}

// A repository that allows merge commits is merged as before: a branch behind
// its base is not rebased.
func TestMergeCommitRepositoryIsUnchanged(t *testing.T) {
	f, out, log := runStyleJob(t, func(f *styleForge) {
		f.fastForward = false
		f.onPoll = func(int) { f.advance("other.txt", "x\n") }
	})
	checkMerged(t, f, out, log, "merge", 1)
	if len(f.polls) != 1 || !strings.Contains(log, "| Merge") {
		t.Fatalf("CI polled on %v; want one head and a merge commit:\n%s", f.polls, log)
	}
}

// "Please try again later" says both that Forgejo still checks the pull request
// and that it conflicts: git tells them apart (vap-0784a).
func TestTryAgainLaterOnAMergeCommitRepository(t *testing.T) {
	for _, c := range []struct {
		name, landed, phase string
		merges              int
	}{
		{"still checking", "other.txt", "merged", 2},
		{"a conflict", "work.txt", "rebase_conflict", 1},
	} {
		t.Run(c.name, func(t *testing.T) {
			f, out, log := runStyleJob(t, func(f *styleForge) {
				f.fastForward = false
				f.onPoll = func(int) { f.advance(c.landed, "somebody else\n") }
				f.beforeMerge = func() int {
					if c.phase != "merged" || len(f.merges) == 1 {
						return checking
					}
					return 0
				}
			})
			if out.Phase != c.phase || len(f.merges) != c.merges || len(f.polls) != 1 {
				t.Fatalf("outcome = %s %s, merges %d, heads %d; want %s after %d\n%s", out.Phase, out.ErrorDetail, len(f.merges), len(f.polls), c.phase, c.merges, log)
			}
		})
	}
}
