package scheduler

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

func writeAskPass(dir, user, token string) (string, error) {
	if strings.TrimSpace(user) == "" {
		user = "vapula-bot"
	}
	p := filepath.Join(dir, "askpass.sh")
	body := fmt.Sprintf("#!/bin/sh\ncase \"$1\" in\n*Username*) echo %q ;;\n*) echo %q ;;\nesac\n", user, token)
	if err := os.WriteFile(p, []byte(body), 0o700); err != nil {
		return "", err
	}
	return p, nil
}

// The worker container mounts the job's checkout read-write, so anything
// under its .git is the agent's to write: hooks, config (core.fsmonitor,
// filter drivers, credential.helper), even a commondir pointing elsewhere.
// vapulad's own git therefore never reads the checkout's .git. Once cloned,
// the job's git directory moves beside the checkout, outside the mount, and
// every host git command uses it through GIT_DIR and GIT_WORK_TREE; the
// worker gets a copy of its own as .git, which the host never reads
// (vap-ygek.30).

// hostGitDir is vapulad's git directory for the checkout repoDir.
func hostGitDir(repoDir string) string { return filepath.Join(filepath.Dir(repoDir), "git") }

// hostGitEnv points git at the host git directory when repoDir is a job's
// checkout ("<job>/repo") that has one; a job started before vap-ygek.30
// keeps its git directory in the checkout.
func hostGitEnv(repoDir string) []string {
	if filepath.Base(repoDir) != "repo" {
		return nil
	}
	gd := hostGitDir(repoDir)
	if st, err := os.Lstat(gd); err != nil || !st.IsDir() {
		return nil
	}
	return []string{"GIT_DIR=" + gd, "GIT_WORK_TREE=" + repoDir}
}

// isolateGitDir moves a fresh clone's git directory out of the checkout and
// gives the worker a copy of it. Call it before the agent first runs.
func isolateGitDir(ctx context.Context, repoDir string) error {
	gd := hostGitDir(repoDir)
	_ = os.RemoveAll(gd)
	if err := os.Rename(filepath.Join(repoDir, ".git"), gd); err != nil {
		return err
	}
	if out, err := exec.CommandContext(ctx, "cp", "-a", gd, filepath.Join(repoDir, ".git")).CombinedOutput(); err != nil {
		return fmt.Errorf("copy the git directory for the worker: %v: %s", err, strings.TrimSpace(string(out)))
	}
	return nil
}

func runGit(ctx context.Context, dir, askpass string, args ...string) (string, error) {
	// Hooks never run, even in a job from before the git directory moved.
	cmd := exec.CommandContext(ctx, "git", append([]string{"-c", "core.hooksPath=/dev/null"}, args...)...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "GIT_TERMINAL_PROMPT=0", "GIT_ASKPASS="+askpass)
	cmd.Env = append(cmd.Env, hostGitEnv(dir)...)
	out, err := cmd.CombinedOutput()
	return strings.TrimSpace(string(out)), err
}

func sanitizeName(s string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(s) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '-' {
			b.WriteRune(r)
		} else {
			b.WriteByte('-')
		}
	}
	return strings.Trim(b.String(), "-")
}

func detectVerifyCommand(repoDir string) ([]string, string) {
	p := readRepoPolicyFromDir(repoDir)
	if p.VerifyCommand == nil {
		return nil, ""
	}
	return p.VerifyCommand, "worker"
}
