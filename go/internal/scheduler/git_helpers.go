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

func runGit(ctx context.Context, dir, askpass string, args ...string) (string, error) {
	cmd := exec.CommandContext(ctx, "git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "GIT_TERMINAL_PROMPT=0", "GIT_ASKPASS="+askpass)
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
