package scheduler

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"regexp"
	"strings"

	"vapula.dev/vapula/internal/store"
)

// A worker holds credentials: its broker grant, and on antigravity the
// Google sign-in mounted at /tmp/.gemini. An agent that copies one into
// /workspace would have it pushed to the forge, so the staged change is
// scanned before it is published (vap-ygek.34; the Python controller's
// recovery.credential_leaks). The outcome names paths, never the secret.

// googleToken matches Google OAuth access tokens and refresh tokens.
var googleToken = regexp.MustCompile(`ya29\.[A-Za-z0-9_-]{20,}|1//0[A-Za-z0-9_-]{30,}`)

// credentialFiles are Google sign-in files, refused anywhere in the tree.
var credentialFiles = map[string]bool{"oauth_creds.json": true, "google_accounts.json": true, "mcp-oauth-tokens.json": true}

// credentialPath reports a sign-in file or a path in agy's credential home.
// A repository's own .gemini/ config is not one; the token scan still
// covers what is written into it.
func credentialPath(name string) bool {
	if credentialFiles[path.Base(name)] {
		return true
	}
	parts := strings.Split(name, "/")
	for i, p := range parts {
		if p == "fleet-agy" || (p == ".gemini" && i+1 < len(parts) && strings.HasPrefix(parts[i+1], "antigravity")) {
			return true
		}
	}
	return false
}

// stagedCredentialLeaks returns the staged paths, against HEAD, that are a
// credential file or add a line holding a Google token or one of secrets.
func stagedCredentialLeaks(ctx context.Context, repoDir string, secrets []string) ([]string, error) {
	names, err := gitStdout(ctx, repoDir, "diff", "--cached", "--name-only", "--no-renames", "--diff-filter=ACMRT", "-z", "HEAD")
	if err != nil {
		return nil, err
	}
	// --text and --no-textconv: the agent's .gitattributes must not hide lines.
	added := func(path ...string) (bool, error) {
		cmd := exec.CommandContext(ctx, "git", append([]string{"diff", "--cached", "--text", "--no-color", "--no-ext-diff",
			"--no-textconv", "--no-renames", "--diff-filter=ACMRT", "-U0", "HEAD", "--"}, path...)...)
		cmd.Dir = repoDir
		cmd.Env = append(os.Environ(), hostGitCmdEnv(repoDir)...)
		out, err := cmd.StdoutPipe()
		if err != nil {
			return false, err
		}
		var stderr strings.Builder
		cmd.Stderr = &stderr
		if err := cmd.Start(); err != nil {
			return false, err
		}
		hit, err := addsCredential(out, secrets)
		_, _ = io.Copy(io.Discard, out)
		if waitErr := cmd.Wait(); err == nil && waitErr != nil {
			err = fmt.Errorf("git diff: %w: %s", waitErr, stderr.String())
		}
		return hit, err
	}
	// Each file is diffed on its own only when the whole change holds a
	// credential: a diff's headers quote or pad odd names, so they cannot say
	// which file a line is in.
	any, err := added()
	if err != nil {
		return nil, err
	}
	var found []string
	located := false
	for _, n := range strings.Split(names, "\x00") {
		hit := false
		if any && n != "" {
			if hit, err = added(":(literal)" + n); err != nil {
				return nil, err
			}
		}
		located = located || hit
		if hit || (n != "" && credentialPath(n)) {
			found = append(found, n)
		}
	}
	if any && !located {
		return nil, errors.New("a credential is in the change but in none of its files")
	}
	return found, nil
}

// addsCredential reports whether a diff read from r adds a token or one of
// secrets. It holds one piece of a line at a time, so a large file costs no
// memory.
func addsCredential(r io.Reader, secrets []string) (bool, error) {
	br := bufio.NewReaderSize(r, 64<<10)
	tail, adding, start := "", false, true
	for {
		piece, err := br.ReadSlice('\n')
		if len(piece) > 0 {
			if start {
				adding, tail = piece[0] == '+', ""
			}
			if adding {
				line := tail + string(piece)
				if googleToken.MatchString(line) || holdsSecret(line, secrets) {
					return true, nil
				}
				// Enough of it to complete a credential the next piece ends.
				tail = line[max(0, len(line)-4096):]
			}
		}
		start = err == nil
		switch {
		case err == io.EOF:
			return false, nil
		case err != nil && err != bufio.ErrBufferFull:
			return false, err
		}
	}
}

func holdsSecret(line string, secrets []string) bool {
	for _, s := range secrets {
		if len(s) >= 16 && strings.Contains(line, s) {
			return true
		}
	}
	return false
}

// publicationGuard runs the checks a staged change must pass before it is
// committed and pushed: no credentials, then no faked tests (tamper.go).
func publicationGuard(ctx context.Context, repoDir string, secrets []string) (ExecutionOutcome, bool) {
	leaks, err := stagedCredentialLeaks(ctx, repoDir, secrets)
	switch {
	case err != nil:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "credential_check", ErrorKind: "env_error",
			ErrorDetail: "could not check the change for credentials, so it was not published: " + err.Error()}, false
	case len(leaks) > 0:
		if len(leaks) > 10 {
			leaks = append(leaks[:10], "...")
		}
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "credential_check", ErrorKind: "credential",
			ErrorDetail: "the change holds a credential (a sign-in file, a Google token or the job's broker grant), so it was not published: " +
				strings.Join(leaks, ", ")}, false
	}
	return tamperOutcome(ctx, repoDir)
}
