package scheduler

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// A job's agent output (ctl/*.in, *.out, *.err) lives in its job directory,
// which Cleanup removes once the outcome is recorded. A copy of it is kept in
// <state dir>/worker-transcripts/<job> so a failed or killed run can still be
// looked at afterwards (vap-ygek.15.1; Python's fleet/worker_transcript.py).
const (
	transcriptKeep     = 300
	transcriptMaxAge   = 14 * 24 * time.Hour
	transcriptOutBytes = 2 << 20 // the last 2 MB of each output file
	transcriptErrBytes = 64 << 10
)

// transcriptsDir is where kept transcripts go: beside the jobs directory.
func (g GitPipelineExecutor) transcriptsDir() string {
	if g.JobsDir == "" {
		return ""
	}
	return filepath.Join(filepath.Dir(g.JobsDir), "worker-transcripts")
}

// keepTranscript copies the tail of each control file of the job in dir and
// removes secret, the worker's broker grant, from it. Then it prunes old
// transcripts. Errors are ignored: a missing transcript never fails a job.
func (g GitPipelineExecutor) keepTranscript(dir, secret string) {
	root := g.transcriptsDir()
	if root == "" {
		return
	}
	files, _ := filepath.Glob(filepath.Join(dir, "ctl", "*"))
	dest := filepath.Join(root, filepath.Base(dir))
	for _, f := range files {
		ext := filepath.Ext(f)
		limit := int64(transcriptOutBytes)
		switch ext {
		case ".err":
			limit = transcriptErrBytes
		case ".in", ".out":
		default:
			continue
		}
		b := readTail(f, limit)
		if len(b) == 0 {
			continue
		}
		if secret != "" {
			b = bytes.ReplaceAll(b, []byte(secret), []byte("[redacted]"))
		}
		if os.MkdirAll(dest, 0o700) != nil {
			return
		}
		_ = os.WriteFile(filepath.Join(dest, filepath.Base(f)), b, 0o600)
	}
	pruneDirs(root, transcriptKeep, transcriptMaxAge, time.Now())
}

// readTail is the last limit bytes of a regular file.
func readTail(path string, limit int64) []byte {
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil || !st.Mode().IsRegular() {
		return nil
	}
	if st.Size() > limit {
		_, _ = f.Seek(st.Size()-limit, io.SeekStart)
	}
	b, _ := io.ReadAll(io.LimitReader(f, limit))
	return b
}

// pruneDirs keeps the newest keep directories in root younger than maxAge.
func pruneDirs(root string, keep int, maxAge time.Duration, now time.Time) {
	entries, _ := os.ReadDir(root)
	type kept struct {
		name string
		mod  time.Time
	}
	var all []kept
	for _, e := range entries {
		if info, err := e.Info(); err == nil && e.IsDir() && !strings.HasPrefix(e.Name(), ".") {
			all = append(all, kept{e.Name(), info.ModTime()})
		}
	}
	sort.Slice(all, func(i, j int) bool { return all[i].mod.After(all[j].mod) })
	for i, k := range all {
		if i >= keep || now.Sub(k.mod) > maxAge {
			_ = os.RemoveAll(filepath.Join(root, k.name))
		}
	}
}
