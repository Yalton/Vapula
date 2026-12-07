package verify

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/runner"
)

// LockfilePatterns lists repo files whose contents determine the cached test environment.
var LockfilePatterns = []string{
	".vapula/run.toml",
	"pyproject.toml",
	"uv.lock",
	"poetry.lock",
	"requirements.txt",
	"requirements-dev.txt",
	"package.json",
	"package-lock.json",
	"pnpm-lock.yaml",
	"go.mod",
	"go.sum",
	"Cargo.toml",
	"Cargo.lock",
}

// EnvCacheKey returns a deterministic 16-hex digest of all dependency files in repoDir.
func EnvCacheKey(repoDir string) string {
	h := sha256.New()
	var matched []string
	for _, rel := range LockfilePatterns {
		full := filepath.Join(repoDir, rel)
		if info, err := os.Stat(full); err == nil && info.Mode().IsRegular() {
			matched = append(matched, rel)
		}
	}
	if csprojs, err := filepath.Glob(filepath.Join(repoDir, "*.csproj")); err == nil {
		for _, p := range csprojs {
			if rel, err := filepath.Rel(repoDir, p); err == nil {
				matched = append(matched, rel)
			}
		}
	}
	sort.Strings(matched)
	for _, rel := range matched {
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

// DetectEnvKind returns "python", "node", "go", or "" based on dependency manifests in repoDir.
func DetectEnvKind(repoDir string) string {
	for _, f := range []string{"pyproject.toml", "requirements.txt", "requirements-dev.txt"} {
		if st, err := os.Stat(filepath.Join(repoDir, f)); err == nil && st.Mode().IsRegular() {
			return "python"
		}
	}
	if st, err := os.Stat(filepath.Join(repoDir, "package.json")); err == nil && st.Mode().IsRegular() {
		return "node"
	}
	if st, err := os.Stat(filepath.Join(repoDir, "go.mod")); err == nil && st.Mode().IsRegular() {
		return "go"
	}
	return ""
}

var (
	envLocksMu sync.Mutex
	envLocks   = map[string]*sync.Mutex{}
)

func lockForEnvHash(hash string) *sync.Mutex {
	envLocksMu.Lock()
	defer envLocksMu.Unlock()
	m, ok := envLocks[hash]
	if !ok {
		m = &sync.Mutex{}
		envLocks[hash] = m
	}
	return m
}

func envVarsForKind(kind string) map[string]string {
	switch kind {
	case "python":
		return map[string]string{
			"VIRTUAL_ENV": "/verify-env/venv",
			"PATH":        "/verify-env/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
		}
	case "node":
		return map[string]string{
			"NODE_PATH": "/verify-env/node_modules",
			"PATH":      "/verify-env/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
		}
	case "go":
		return map[string]string{
			"GOMODCACHE": "/verify-env/gomodcache",
			"GOPATH":     "/verify-env/gopath",
		}
	default:
		return nil
	}
}

func prepareScriptForKind(kind string) string {
	switch kind {
	case "python":
		return strings.Join([]string{
			"set -e",
			"python3 -m venv /verify-env/venv",
			"PIP=/verify-env/venv/bin/pip",
			"$PIP install --quiet --upgrade pip",
			"if [ -f requirements.txt ]; then $PIP install --quiet -r requirements.txt; fi",
			"if [ -f requirements-dev.txt ]; then $PIP install --quiet -r requirements-dev.txt; fi",
			"if [ -f pyproject.toml ]; then $PIP install --quiet --no-build-isolation -e '.[dev,test]' 2>/dev/null || $PIP install --quiet --no-build-isolation -e '.[dev]' 2>/dev/null || $PIP install --quiet --no-build-isolation -e . 2>/dev/null || true; fi",
			"$PIP install --quiet pytest",
		}, " && ")
	case "node":
		return "set -e && cp package.json /verify-env/ && if [ -f package-lock.json ]; then cp package-lock.json /verify-env/ && cd /verify-env && npm ci --silent; else cd /verify-env && npm install --silent; fi"
	case "go":
		return "set -e && mkdir -p /verify-env/gomodcache /verify-env/gopath && GOMODCACHE=/verify-env/gomodcache GOPATH=/verify-env/gopath go mod download"
	default:
		return ""
	}
}

// PrepareEnv ensures a cached dependency environment exists under envRoot/<envHash>
// and returns the host directory to bind-mount read-only at /verify-env plus container env vars.
func PrepareEnv(
	ctx context.Context,
	exec runner.Executor,
	runCfg runner.RunConfig,
	envRoot, repo, workspaceDir, envHash string,
) (string, map[string]string, error) {
	if envRoot == "" || envHash == "" {
		return "", nil, nil
	}
	kind := DetectEnvKind(workspaceDir)
	if kind == "" {
		return "", nil, nil
	}
	mu := lockForEnvHash(envHash)
	mu.Lock()
	defer mu.Unlock()

	envDir := filepath.Join(envRoot, envHash)
	sentinel := filepath.Join(envDir, ".ready")
	if _, err := os.Stat(sentinel); err == nil {
		return envDir, envVarsForKind(kind), nil
	}
	if err := os.MkdirAll(envDir, 0o755); err != nil {
		return "", nil, fmt.Errorf("create verify env dir: %w", err)
	}

	prepCfg := runCfg
	prepCfg.Network = "bridge"
	prepCtx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()

	var out bytes.Buffer
	res := exec.Execute(prepCtx, runner.ExecSpec{
		RunID:        "prep-" + envHash,
		WorkspaceDir: workspaceDir,
		Repo:         repo,
		Config:       prepCfg,
		Command:      []string{"sh", "-c", prepareScriptForKind(kind)},
		ReadOnlyWork: true,
		ExtraMounts:  []runner.BindMount{{Source: envDir, Target: "/verify-env", ReadOnly: false}},
	}, &out, &out)
	if res.ExitCode != 0 || res.Outcome != "exited" {
		_ = os.RemoveAll(envDir)
		return "", nil, fmt.Errorf("prepare %s verify env failed (%s, exit %d): %s", kind, res.Outcome, res.ExitCode, firstLine(out.String(), res.ErrorText))
	}
	if err := os.WriteFile(sentinel, []byte(kind+"\n"), 0o644); err != nil {
		return "", nil, err
	}
	return envDir, envVarsForKind(kind), nil
}
