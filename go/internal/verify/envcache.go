package verify

import (
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"sort"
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
