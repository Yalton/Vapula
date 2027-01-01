package scheduler

import (
	"bytes"
	"context"
	"errors"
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
		scan := &credentialScan{secrets: secrets}
		err := gitStream(ctx, repoDir, scan, append([]string{"diff", "--cached", "--text", "--no-color", "--no-ext-diff",
			"--no-textconv", "--no-renames", "--diff-filter=ACMRT", "-U0", "HEAD", "--"}, path...)...)
		return scan.hit, err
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
		if hit || (n != "" && (credentialPath(n) || googleToken.MatchString(n) || holdsSecret(n, secrets))) {
			found = append(found, n)
		}
	}
	if any && !located {
		return nil, errors.New("a credential is in the change but in none of its files")
	}
	return found, nil
}

// credentialScan is written a diff and notes whether it adds a token or one
// of secrets. It holds one piece of a line at a time, so a large file costs no
// memory.
type credentialScan struct {
	secrets     []string
	tail        string
	adding, mid bool // the line is an added one; the last piece did not end it
	hit         bool
}

func (c *credentialScan) Write(p []byte) (int, error) {
	n := len(p)
	for len(p) > 0 {
		end := bytes.IndexByte(p, '\n') + 1
		piece := p
		if end > 0 {
			piece = p[:end]
		}
		p = p[len(piece):]
		if !c.mid {
			c.adding, c.tail = piece[0] == '+', ""
		}
		c.mid = end == 0
		if c.adding {
			line := c.tail + string(piece)
			c.hit = c.hit || googleToken.MatchString(line) || holdsSecret(line, c.secrets)
			// Enough of it to complete a credential the next piece ends.
			c.tail = line[max(0, len(line)-4096):]
		}
	}
	return n, nil
}

// redact takes tokens and secrets out of text that goes on a job's record,
// such as git's words about a file.
func redact(text string, secrets []string) string {
	text = googleToken.ReplaceAllString(text, "(credential)")
	for _, s := range secrets {
		if len(s) >= 16 {
			text = strings.ReplaceAll(text, s, "(credential)")
		}
	}
	return text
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
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "credential_check", ErrorKind: "credential",
			ErrorDetail: "the change holds a credential (a sign-in file, a Google token or the job's broker grant), so it was not published: " +
				fileList(leaks, secrets)}, false
	}
	return tamperOutcome(ctx, repoDir)
}
