package verify

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
)

var agentConfigFiles = []string{
	"opencode.json",
	"AGENTS.md",
	"CLAUDE.md",
	".vapula/run.toml",
}

var agentConfigDirs = []string{
	".opencode",
	".claude",
	".codex",
	".agents",
}

// AgentConfigHash returns a deterministic 16-hex digest of all repository-level
// agent configuration files under repoDir, or "none" when none exist.
func AgentConfigHash(repoDir string) string {
	var paths []string
	for _, rel := range agentConfigFiles {
		full := filepath.Join(repoDir, rel)
		if st, err := os.Stat(full); err == nil && st.Mode().IsRegular() {
			paths = append(paths, rel)
		}
	}
	for _, dir := range agentConfigDirs {
		root := filepath.Join(repoDir, dir)
		_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() {
				return nil
			}
			if rel, rerr := filepath.Rel(repoDir, p); rerr == nil {
				paths = append(paths, filepath.ToSlash(rel))
			}
			return nil
		})
	}
	if len(paths) == 0 {
		return "none"
	}
	sort.Strings(paths)
	h := sha256.New()
	for _, rel := range paths {
		raw, err := os.ReadFile(filepath.Join(repoDir, rel))
		if err != nil {
			continue
		}
		h.Write([]byte(rel))
		h.Write([]byte{0})
		h.Write(raw)
		h.Write([]byte{0})
	}
	return hex.EncodeToString(h.Sum(nil))[:16]
}

var (
	smokeKeyLocks sync.Map
	smokeRunSeq   atomic.Uint64
)

func lockSmokeKey(repo, runtime string) func() {
	key := repo + "\x00" + runtime
	actual, _ := smokeKeyLocks.LoadOrStore(key, &sync.Mutex{})
	mu := actual.(*sync.Mutex)
	mu.Lock()
	return mu.Unlock
}

// CheckRepoWorkerSmoke runs a bounded offline (--network=none) worker smoke check
// against repoDir before the first launch for (repo, runtime) and whenever the
// repo's agent-config hash changes. Passing hashes are cached in st.
func CheckRepoWorkerSmoke(
	ctx context.Context,
	exec runner.Executor,
	st *store.Store,
	repo, runtime, image, repoDir string,
) (bool, string) {
	if exec == nil || repo == "" || repoDir == "" {
		return true, ""
	}
	rt := strings.TrimSpace(runtime)
	if rt == "" {
		rt = "opencode"
	}
	unlock := lockSmokeKey(repo, rt)
	defer unlock()

	hash := AgentConfigHash(repoDir)
	if st != nil {
		if rec, ok, err := st.GetRepoSmoke(ctx, repo, rt); err == nil && ok && rec.ConfigHash == hash {
			return rec.Passed, rec.Detail
		}
	}
	if image == "" {
		image = "fleet-worker:latest"
	}
	cmd, env := smokeCommandForRuntime(rt)
	smokeCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()

	var out bytes.Buffer
	seq := smokeRunSeq.Add(1)
	res := exec.Execute(smokeCtx, runner.ExecSpec{
		RunID:        fmt.Sprintf("smoke-%s-%d-%d", hash, time.Now().UnixNano(), seq),
		WorkspaceDir: repoDir,
		Repo:         repo,
		Config:       runner.RunConfig{Image: image, Network: "none", Env: env},
		Command:      cmd,
		ReadOnlyWork: true,
	}, &out, &out)

	passed := res.ExitCode == 0 && res.Outcome == "exited"
	detail := ""
	if !passed {
		detail = fmt.Sprintf("repo worker smoke failed for %s (%s, exit %d): %s",
			rt, res.Outcome, res.ExitCode, firstLine(out.String(), res.ErrorText))
	}
	if st != nil {
		_ = st.RecordRepoSmoke(ctx, store.RepoSmokeRecord{
			Repo: repo, Runtime: rt, ConfigHash: hash, Passed: passed, Detail: detail,
		}, time.Now())
	}
	return passed, detail
}

func smokeCommandForRuntime(runtime string) ([]string, map[string]string) {
	switch runtime {
	case "claude", "claude-code":
		return []string{"claude", "--version"}, nil
	case "antigravity":
		return []string{"agy", "--version"}, nil
	default:
		return []string{"opencode", "--version"}, map[string]string{
			"OPENCODE_DISABLE_PROJECT_CONFIG":  "1",
			"OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
			"OPENCODE_DISABLE_AUTOUPDATE":      "1",
		}
	}
}

// firstLine returns the first non-blank line of s (at most 200 bytes), or
// fallback when s has none.
func firstLine(s, fallback string) string {
	for _, line := range strings.Split(s, "\n") {
		if t := strings.TrimSpace(line); t != "" {
			if len(t) > 200 {
				t = t[:200]
			}
			return t
		}
	}
	return fallback
}
