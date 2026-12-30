package scheduler

import (
	"context"
	"errors"
	"path"
	"regexp"
	"sort"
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
	found := map[string]bool{}
	for _, n := range strings.Split(names, "\x00") {
		if n != "" && credentialPath(n) {
			found[n] = true
		}
	}
	diff, err := stagedDiff(ctx, repoDir)
	if err != nil {
		return nil, err
	}
	// Which file a line is in is not read from the diff's headers, which quote
	// or pad odd names: each file is diffed on its own.
	if addsCredential(diff, secrets) {
		located := false
		for _, n := range strings.Split(strings.TrimSuffix(names, "\x00"), "\x00") {
			one, err := stagedDiff(ctx, repoDir, ":(literal)"+n)
			if err != nil {
				return nil, err
			}
			if addsCredential(one, secrets) {
				found[n], located = true, true
			}
		}
		if !located {
			return nil, errors.New("a credential is in the change but in none of its files")
		}
	}
	out := make([]string, 0, len(found))
	for f := range found {
		out = append(out, f)
	}
	sort.Strings(out)
	return out, nil
}

// stagedDiff is the staged change against HEAD, of paths or of everything.
// --text and --no-textconv: the agent's .gitattributes must not hide lines.
func stagedDiff(ctx context.Context, repoDir string, paths ...string) (string, error) {
	return gitStdout(ctx, repoDir, append([]string{"diff", "--cached", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
		"--no-renames", "--diff-filter=ACMRT", "-U0", "HEAD", "--"}, paths...)...)
}

// addsCredential reports whether diff adds a token or one of secrets.
func addsCredential(diff string, secrets []string) bool {
	for _, line := range strings.Split(diff, "\n") {
		if strings.HasPrefix(line, "+") && (googleToken.MatchString(line) || holdsSecret(line, secrets)) {
			return true
		}
	}
	return false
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
