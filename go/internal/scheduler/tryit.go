package scheduler

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// The try-it step (vap-ygek.5.4, Python fleet/try_it.py, vap-i59i). Tests
// with a fake model or service do not show that a change works for a user.
// The worker is told to start the program, use the changed path the way a
// user would, and record what it did in .fleet-evidence/tried-it.md. The
// record goes on the pull request under "Tried it", and the evidence
// directory is never committed.

const (
	tryItRoot      = ".fleet-evidence"
	tryItNote      = tryItRoot + "/tried-it.md"
	tryItNoteChars = 4000
	tryItNotUser   = "Not user-reachable:"
)

// tryItInstruction is the try-it step appended to a worker's prompt.
// startCommand is the base branch's .fleet.json try_command, if any.
func tryItInstruction(startCommand string) string {
	start := "Find how to start the program in README.md or AGENTS.md, or from the code.\n"
	if c := strings.TrimSpace(startCommand); c != "" {
		start = "This repository starts its program with: " + c + "\n"
	}
	return `

Try what you built before you finish. Tests with a fake model or fake service are not enough:
if this change touches anything a user can reach (a web page or route, an API endpoint, a
screen, a command-line command, a game scene), start the program and use the changed path
the way a user would.
- Web app or site: start it and drive it with the Playwright MCP tools; navigate and click
  through the changed flow and check what the page shows.
- Game or desktop GUI: run it with the eyesol8 MCP tools or ` + "`godot --headless`" + `, and take
  screenshots of the changed scene.
- Command-line program: run the changed commands on realistic input, including one bad input.
` + start + "Then write `" + tryItNote + "` with a first line `## Tried it`, followed by the exact steps you\n" +
		"took, what happened at each step, and the paths of any screenshots or transcripts you saved\n" +
		"beside it in `" + tryItRoot + "/`. If the program needs something you cannot reach, or will not start,\n" +
		"say exactly why in that file instead of skipping it. If the change has nothing a user can\n" +
		"reach (internal refactor, tests only, build config), write one line instead:\n" +
		"`" + tryItNotUser + " <why>`. That file is shown on the pull request and is not committed.\n"
}

// readTryItRecord reads the worker's record from the checkout. A link or
// anything but a regular file reads as no record.
func readTryItRecord(repoDir string) string {
	return strings.TrimSpace(readWorkerFile(repoDir, tryItNote, tryItNoteChars))
}

// readWorkerFile reads up to limit bytes of a file the worker wrote in the
// checkout, as valid UTF-8. A link or anything but a regular file reads as "".
func readWorkerFile(repoDir, name string, limit int) string {
	f, err := os.OpenFile(filepath.Join(repoDir, name), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return ""
	}
	defer f.Close()
	if st, err := f.Stat(); err != nil || !st.Mode().IsRegular() {
		return ""
	}
	b, _ := io.ReadAll(io.LimitReader(f, int64(limit)))
	return strings.ToValidUTF8(string(b), "\uFFFD")
}

// excludeTryItEvidence keeps the evidence directory out of the checkout's
// status, so a record alone is no change, and out of every commit.
func excludeTryItEvidence(repoDir string) error {
	return excludeFromCommits(repoDir, "/"+tryItRoot+"/")
}

// excludeFromCommits adds pattern to the checkout's info/exclude. It goes in
// vapulad's git directory, which commits (git_helpers.go), and in the
// worker's copy, which the in-container clean uses, so neither sees it.
func excludeFromCommits(repoDir, pattern string) error {
	dirs := []string{filepath.Join(repoDir, ".git")}
	if hostGitEnv(repoDir) != nil {
		dirs = append(dirs, hostGitDir(repoDir))
	}
	for _, gitDir := range dirs {
		p := filepath.Join(gitDir, "info", "exclude")
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			return err
		}
		f, err := os.OpenFile(p, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
		if err != nil {
			return err
		}
		_, err = f.WriteString("\n" + pattern + "\n")
		f.Close()
		if err != nil {
			return err
		}
	}
	return nil
}

// removeTryItEvidence deletes the evidence directory from the checkout, so
// it is never committed.
func removeTryItEvidence(repoDir string) { _ = os.RemoveAll(filepath.Join(repoDir, tryItRoot)) }

// tryItPRSection is the record as an inert PR body section; "" when there is
// none. Indenting makes it a code block, and mentions and HTML are defused.
func tryItPRSection(record string) string {
	text := strings.TrimSpace(record)
	if text == "" {
		return ""
	}
	var b strings.Builder
	for _, r := range text {
		if r == '\n' || r == '\t' || (r >= ' ' && r != 0x7f) {
			b.WriteRune(r)
		}
	}
	inert := strings.NewReplacer("#", "#​", "@", "@​", "<", "&lt;").Replace(b.String())
	lines := strings.Split(inert, "\n")
	for i, l := range lines {
		lines[i] = "    " + l
	}
	return "**Tried it** (the worker's own run of the changed program)\n\n" + strings.Join(lines, "\n")
}
