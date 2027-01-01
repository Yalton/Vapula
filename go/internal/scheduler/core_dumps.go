package scheduler

import (
	"bytes"
	"context"
	"encoding/binary"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

// A process that crashes in a worker container can write a core file into
// the checkout. Workers run with core dumps off (--ulimit core=0); this is the
// publication-side backstop, so a core dump is never committed and a change
// that is only a core dump is no change (vap-ygek.5, Python fleet/core_dumps.py).

var coreName = regexp.MustCompile(`^core(\.\d+)?$`)

const etCore = 4 // ELF e_type of a core file

// elfCore reports whether path starts with an ELF header of type core.
func elfCore(path string) bool {
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	h := make([]byte, 18)
	if n, _ := f.Read(h); n < 18 || !bytes.Equal(h[:4], []byte("\x7fELF")) {
		return false
	}
	switch h[5] {
	case 1:
		return binary.LittleEndian.Uint16(h[16:18]) == etCore
	case 2:
		return binary.BigEndian.Uint16(h[16:18]) == etCore
	}
	return false
}

// generatedArtifact is a file a tool writes beside the source: Python
// bytecode and packaging metadata. A new one is dropped like a core dump, so
// a repository without a .gitignore does not get them in its PR
// (vap-ygek.33, Python recovery._generated_artifact); a tracked one stays.
func generatedArtifact(name string) bool {
	for _, part := range strings.Split(name, "/") {
		if part == "__pycache__" || strings.HasSuffix(part, ".egg-info") {
			return true
		}
	}
	return strings.HasSuffix(name, ".pyc") || strings.HasSuffix(name, ".pyo")
}

// isCoreDump is true for a regular file named core or core.<digits>, or one
// holding an ELF core.
func isCoreDump(path string) bool {
	st, err := os.Lstat(path)
	if err != nil || !st.Mode().IsRegular() {
		return false
	}
	return coreName.MatchString(filepath.Base(path)) || elfCore(path)
}

// dropCoreDumps removes core dumps and new generated files from the changes staged against HEAD in
// repoDir and returns their paths. A new core dump is deleted; a tracked file
// overwritten with an ELF core is restored from HEAD; a tracked file merely
// named core keeps its change, since it was source before the agent ran.
func dropCoreDumps(ctx context.Context, repoDir, askpass string) []string {
	// Stages every change except the job's scratch roots (job_scratch.go).
	_, _ = stageJobChanges(ctx, repoDir, askpass) // its failure is the caller's to report
	out, err := runGit(ctx, repoDir, askpass, "diff", "--cached", "--name-status", "--no-renames", "--diff-filter=AMT", "-z", "HEAD")
	if err != nil {
		return nil
	}
	fields := strings.Split(out, "\x00")
	var dropped []string
	for i := 0; i+1 < len(fields); i += 2 {
		status, name := fields[i], fields[i+1]
		path := filepath.Join(repoDir, name)
		switch {
		case status == "A" && (isCoreDump(path) || generatedArtifact(name)):
			_, _ = runGit(ctx, repoDir, askpass, "rm", "-q", "--cached", "--", name)
			_ = os.Remove(path)
			dropped = append(dropped, name)
		case (status == "M" || status == "T") && isCoreDump(path) && elfCore(path):
			_, _ = runGit(ctx, repoDir, askpass, "checkout", "HEAD", "--", name)
			dropped = append(dropped, name)
		}
	}
	sort.Strings(dropped)
	return dropped
}
