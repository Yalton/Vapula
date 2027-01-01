package scheduler

import (
	"bytes"
	"fmt"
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
	transcriptKeep   = 300
	transcriptMaxAge = 14 * 24 * time.Hour
	// Of an output file over 2 MB, the first quarter and the last three
	// quarters are kept, so the first turn survives a long run (vap-3jus).
	transcriptOutBytes = 2 << 20
	transcriptErrBytes = 64 << 10
	transcriptJobBytes = 8 << 20 // all files of one job together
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
	newestFirst(files)
	dest := filepath.Join(root, filepath.Base(dir))
	left := int64(transcriptJobBytes)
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
		if left < 4<<10 { // a few bytes of a file say nothing
			break
		}
		limit = min(limit, left)
		read := readHeadTail
		if ext == ".err" {
			read = readTail
		}
		b := read(f, limit)
		if len(b) == 0 {
			continue
		}
		left -= int64(len(b))
		if secret != "" {
			b = bytes.ReplaceAll(b, []byte(secret), []byte("[redacted]"))
		}
		if os.MkdirAll(dest, 0o700) != nil {
			return
		}
		_ = os.WriteFile(filepath.Join(dest, filepath.Base(f)), b, 0o600)
	}
	pruneOldest(root, transcriptKeep, transcriptMaxAge, time.Now(), func(e os.DirEntry) bool {
		return e.IsDir() && !strings.HasPrefix(e.Name(), ".")
	})
}

// newestFirst sorts paths by modification time, newest first, so the
// per-job cap keeps the latest runs' output.
func newestFirst(paths []string) {
	mod := map[string]time.Time{}
	for _, p := range paths {
		if st, err := os.Stat(p); err == nil {
			mod[p] = st.ModTime()
		}
	}
	sort.SliceStable(paths, func(i, j int) bool { return mod[paths[i]].After(mod[paths[j]]) })
}

// readHeadTail is a regular file of at most limit bytes as it is, or its
// first quarter and its last part, at most limit bytes together, joined by
// a line saying how much was left out. Each cut falls on a line end when
// one is within 4 KB.
func readHeadTail(path string, limit int64) []byte {
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil || !st.Mode().IsRegular() {
		return nil
	}
	if st.Size() <= limit {
		b, _ := io.ReadAll(io.LimitReader(f, limit))
		return b
	}
	// A cut moves to a line end only when one is near: a file of one
	// huge line keeps its bytes rather than losing them all.
	const markerRoom, lineSlack = 80, 4 << 10
	headN := limit / 4
	head := make([]byte, headN)
	n, _ := io.ReadFull(f, head)
	head = head[:n]
	if i := bytes.LastIndexByte(head, '\n'); i >= 0 && len(head)-i <= lineSlack {
		head = head[:i+1]
	}
	tailN := limit - int64(len(head)) - markerRoom
	if tailN <= 0 {
		return head
	}
	tail := make([]byte, tailN)
	n, _ = f.ReadAt(tail, st.Size()-tailN)
	tail = tail[:n]
	if i := bytes.IndexByte(tail, '\n'); i >= 0 && i < lineSlack && i+1 < len(tail) {
		tail = tail[i+1:]
	}
	left := st.Size() - int64(len(head)) - int64(len(tail))
	marker := fmt.Sprintf("[vapula: %d bytes left out here]\n", left)
	return append(append(head, marker...), tail...)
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

// pruneOldest removes the entries of root that want picks and that are older
// than maxAge or beyond the keep newest, and logs each.
func pruneOldest(root string, keep int, maxAge time.Duration, now time.Time, want func(os.DirEntry) bool) {
	entries, _ := os.ReadDir(root)
	type kept struct {
		name string
		mod  time.Time
	}
	var all []kept
	for _, e := range entries {
		if info, err := e.Info(); err == nil && want(e) {
			all = append(all, kept{e.Name(), info.ModTime()})
		}
	}
	sort.Slice(all, func(i, j int) bool { return all[i].mod.After(all[j].mod) })
	for i, k := range all {
		if i >= keep || now.Sub(k.mod) > maxAge {
			if p := filepath.Join(root, k.name); os.RemoveAll(p) == nil {
				fmt.Printf("vapulad: removed %s (kept since %s)\n", p, k.mod.Format(time.RFC3339))
			}
		}
	}
}
