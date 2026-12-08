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

// DetectEnvKind returns "python", "node", "go", "dotnet", "rust", or "" based on dependency manifests in repoDir.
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
	if st, err := os.Stat(filepath.Join(repoDir, "Cargo.toml")); err == nil && st.Mode().IsRegular() {
		return "rust"
	}
	if csprojs, _ := filepath.Glob(filepath.Join(repoDir, "*.csproj")); len(csprojs) > 0 {
		return "dotnet"
	}
	if slns, _ := filepath.Glob(filepath.Join(repoDir, "*.sln")); len(slns) > 0 {
		return "dotnet"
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

const defaultVerifyPath = "/verify-env/bin:/usr/local/go/bin:/usr/local/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

func envVarsForKind(kind string) map[string]string {
	switch kind {
	case "python":
		return map[string]string{
			"VERIFY_ENV":  "/verify-env",
			"VIRTUAL_ENV": "/verify-env/venv",
			"PATH":        "/verify-env/venv/bin:" + defaultVerifyPath,
		}
	case "node":
		return map[string]string{
			"VERIFY_ENV": "/verify-env",
			"NODE_PATH":  "/verify-env/node_modules",
			"PATH":       "/verify-env/node_modules/.bin:" + defaultVerifyPath,
		}
	case "go":
		return map[string]string{
			"VERIFY_ENV": "/verify-env",
			"GOMODCACHE": "/verify-env/gomodcache",
			"GOPATH":     "/verify-env/gopath",
			"PATH":       defaultVerifyPath,
		}
	case "dotnet":
		return map[string]string{
			"VERIFY_ENV":                        "/verify-env",
			"NUGET_PACKAGES":                    "/verify-env/nuget",
			"RestoreSources":                    "/verify-env/nuget",
			"RestoreIgnoreFailedSources":        "true",
			"GodotProjectDir":                   "/tmp/dotnet-out/",
			"BaseIntermediateOutputPath":        "/tmp/dotnet-out/obj/",
			"BaseOutputPath":                    "/tmp/dotnet-out/bin/",
			"MSBuildProjectExtensionsPath":      "/tmp/dotnet-out/obj/",
			"DOTNET_CLI_TELEMETRY_OPTOUT":       "1",
			"DOTNET_NOLOGO":                     "1",
			"DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
			"MSBuildEnableWorkloadResolver":     "false",
			"PATH":                              defaultVerifyPath,
		}
	case "rust":
		return map[string]string{
			"VERIFY_ENV":        "/verify-env",
			"CARGO_HOME":        "/verify-env/cargo",
			"CARGO_NET_OFFLINE": "true",
			"CARGO_TARGET_DIR":  "/tmp/cargo-target",
			"PATH":              defaultVerifyPath,
		}
	default:
		return map[string]string{
			"VERIFY_ENV": "/verify-env",
			"PATH":       defaultVerifyPath,
		}
	}
}

func prepareScriptForKind(kind string) string {
	switch kind {
	case "python":
		return strings.Join([]string{
			"set -e",
			"python3 -m venv --system-site-packages /verify-env/venv",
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
	case "dotnet":
		return strings.Join([]string{
			"set -e",
			"mkdir -p /verify-env/nuget /tmp/dotnet-prep",
			`find . -maxdepth 4 \( -name '*.sln' -o -name '*.csproj' -o -name 'Directory.Build.*' -o -name 'Directory.Packages.*' -o -name 'global.json' -o -name 'nuget.config' -o -name 'NuGet.Config' \) -exec sh -c 'for f; do mkdir -p "/tmp/dotnet-prep/$(dirname "$f")" && cp "$f" "/tmp/dotnet-prep/$f"; done' _ {} +`,
			"cd /tmp/dotnet-prep",
			`for f in $(find . -name '*.csproj' | sort); do MSBuildEnableWorkloadResolver=false NUGET_PACKAGES=/verify-env/nuget dotnet restore "$f" --packages /verify-env/nuget; done`,
		}, " && ")
	case "rust":
		return "set -e && mkdir -p /verify-env/cargo && if [ -f Cargo.lock ]; then CARGO_HOME=/verify-env/cargo cargo fetch --locked; else CARGO_HOME=/verify-env/cargo cargo fetch; fi"
	default:
		return ""
	}
}

func cacheKeyForImage(envHash, image string) string {
	h := sha256.New()
	h.Write([]byte(envHash))
	h.Write([]byte{0})
	h.Write([]byte(strings.TrimSpace(image)))
	return hex.EncodeToString(h.Sum(nil))[:16]
}

// PrepareEnv ensures a cached dependency environment exists under envRoot/<hash>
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
	if kind == "" && len(runCfg.Setup) == 0 {
		return "", nil, nil
	}
	key := cacheKeyForImage(envHash, runCfg.Image)
	mu := lockForEnvHash(key)
	mu.Lock()
	defer mu.Unlock()

	envDir := filepath.Join(envRoot, key)
	sentinel := filepath.Join(envDir, ".ready")
	if _, err := os.Stat(sentinel); err == nil {
		return envDir, envVarsForKind(kind), nil
	}
	if err := os.MkdirAll(envDir, 0o755); err != nil {
		return "", nil, fmt.Errorf("create verify env dir: %w", err)
	}

	parts := []string{"set -e", "mkdir -p /verify-env/bin"}
	if base := prepareScriptForKind(kind); base != "" {
		parts = append(parts, base)
	}
	for _, step := range runCfg.Setup {
		if s := strings.TrimSpace(step); s != "" {
			parts = append(parts, s)
		}
	}

	prepCfg := runCfg
	prepCfg.Network = "bridge"
	if prepCfg.Env == nil {
		prepCfg.Env = map[string]string{}
	}
	prepCfg.Env["VERIFY_ENV"] = "/verify-env"
	prepCtx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()

	var out bytes.Buffer
	res := exec.Execute(prepCtx, runner.ExecSpec{
		RunID:        fmt.Sprintf("prep-%s-%d", key, time.Now().UnixNano()),
		WorkspaceDir: workspaceDir,
		Repo:         repo,
		Config:       prepCfg,
		Command:      []string{"sh", "-c", strings.Join(parts, " && ")},
		ReadOnlyWork: true,
		ExtraMounts:  []runner.BindMount{{Source: envDir, Target: "/verify-env", ReadOnly: false}},
	}, &out, &out)
	if res.ExitCode != 0 || res.Outcome != "exited" {
		_ = os.RemoveAll(envDir)
		return "", nil, fmt.Errorf("prepare %s verify env failed (%s, exit %d): %s", kind, res.Outcome, res.ExitCode, lastErrorLines(out.String(), res.ErrorText, 3))
	}
	label := kind
	if label == "" {
		label = "setup"
	}
	if err := os.WriteFile(sentinel, []byte(label+"\n"), 0o644); err != nil {
		return "", nil, err
	}
	return envDir, envVarsForKind(kind), nil
}

func lastErrorLines(output, fallback string, maxLines int) string {
	var lines []string
	for _, raw := range strings.Split(output, "\n") {
		if t := strings.TrimSpace(raw); t != "" {
			lines = append(lines, t)
		}
	}
	if len(lines) == 0 {
		return strings.TrimSpace(fallback)
	}
	if len(lines) > maxLines {
		lines = lines[len(lines)-maxLines:]
	}
	return strings.Join(lines, " | ")
}
