package scheduler

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// PrivateScan is config.json "private_scan": the private data a job's branch
// must not carry to a repository the public can read: every one the forge does
// not call private, and every watcher repair. Patterns and Allow replace the defaults.
type PrivateScan struct {
	Patterns map[string]string `json:"patterns,omitempty"` // kind -> regexp
	Allow    string            `json:"allow,omitempty"`    // matches that may be published
	Base     string            `json:"base,omitempty"`     // set per job
}

var privateDefaults = map[string]string{
	"private address": `\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b`,
	".lan name":       `\b[A-Za-z0-9][A-Za-z0-9-]*\.lan\b`,
	"home folder":     `(?:/home/|/Users/|\\Users\\)[A-Za-z0-9._-]+`,
	"email address":   `\b[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b`,
}

// Documentation and placeholder values (RFC 2606 names, noreply senders).
const privateAllow = `@(?:[\w-]+\.)*(?:example(?:\.com|\.org|\.net)?|test|invalid)$|^(?:noreply|git)@|@users\.noreply\.|@\dx\.|(?:/home/|/Users/|\\Users\\)(?:user|username|you|example|runner)$|^example\.lan$`

// ParsePrivateScan reads config.json "private_scan". On a mistake it returns
// the built-in patterns (the zero value) and what is wrong.
func ParsePrivateScan(raw []byte) (PrivateScan, error) {
	var p PrivateScan
	if len(raw) == 0 {
		return p, nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&p); err != nil {
		return PrivateScan{}, err
	}
	exprs := maps.Clone(p.Patterns)
	if exprs == nil {
		exprs = map[string]string{}
	}
	if p.Allow != "" {
		exprs["allow"] = p.Allow
	}
	for _, name := range slices.Sorted(maps.Keys(exprs)) {
		re, err := regexp.Compile(exprs[name])
		if err != nil {
			return PrivateScan{}, fmt.Errorf("%s: %w", name, err)
		}
		if re.MatchString("") {
			return PrivateScan{}, fmt.Errorf("%s: the pattern matches empty text", name)
		}
	}
	return p, nil
}

// mark records, in the git directory the worker cannot reach, that pushes
// from this checkout are scanned.
func (p PrivateScan) mark(repoDir, base, payload string, private bool) error {
	if private && !strings.Contains(payload, `"red_repair":true`) {
		return nil
	}
	p.Base = base
	raw, _ := json.Marshal(p)
	return os.WriteFile(filepath.Join(hostGitDir(repoDir), "vapula-private-scan"), raw, 0o600)
}

// markRestored marks the fresh clone a held bundle was restored on, which no
// job marked. A repository the forge cannot be asked about counts as public.
func (g GitPipelineExecutor) markRestored(ctx context.Context, item *store.WorkItem, target adapters.RepoTarget, repo, askpass, fork string) error {
	const base = "vapula-held-fork" // the scan reads origin/<base>..HEAD
	if out, err := runGit(ctx, repo, askpass, "update-ref", "refs/remotes/origin/"+base, fork); err != nil {
		return fmt.Errorf("git update-ref: %s", out)
	}
	meta, _ := g.Forge.GetRepo(ctx, target.ForgeOwner(), target.Name)
	return errors.Join(isolateGitDir(ctx, repo), g.PrivateScan.mark(repo, base, item.PayloadJSON, meta.Private))
}

// scanPush refuses a push whose commits or messages since the base branch
// hold private data. The error names the kind and the file, never the text.
func scanPush(ctx context.Context, repoDir, askpass string) error {
	gd := filepath.Join(repoDir, ".git") // a held checkout: the host's own
	if hostGitEnv(repoDir) != nil {
		gd = hostGitDir(repoDir)
	}
	raw, err := os.ReadFile(filepath.Join(gd, "vapula-private-scan"))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	var p PrivateScan
	if err := errors.Join(err, json.Unmarshal(raw, &p)); err != nil {
		return err
	}
	if err := reviewHistory(ctx, repoDir, askpass, p.Base, "HEAD"); err != nil {
		return err
	}
	span := "origin/" + p.Base + "..HEAD"
	messages, err1 := runGit(ctx, repoDir, askpass, "log", "--format=%B", span)
	patch, err2 := runGit(ctx, repoDir, askpass, "-c", "core.quotePath=false", "log", "--format=", "-p", "--diff-merges=remerge", "--text", "--no-color", "--no-textconv", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", span)
	names, err3 := runGit(ctx, repoDir, askpass, "-c", "core.quotePath=false", "log", "--format=", "--name-only", "--diff-merges=remerge", "--diff-filter=ACR", span)
	if err := errors.Join(err1, err2, err3); err != nil {
		return err
	}
	allow, err := regexp.Compile(cmp.Or(p.Allow, privateAllow))
	if err != nil {
		return err
	}
	kinds := p.Patterns
	if len(kinds) == 0 {
		kinds = privateDefaults
	}
	var hit error // returned after every kind has seen every name
	for _, kind := range slices.Sorted(maps.Keys(kinds)) {
		re, err := regexp.Compile(kinds[kind])
		if err != nil {
			return err
		}
		found := func(text string) bool {
			return slices.ContainsFunc(re.FindAllString(text, -1), func(m string) bool { return m != "" && !allow.MatchString(m) })
		}
		if found(messages) {
			return errors.New("not pushed: " + kind + " in a commit message")
		}
		// A name is relative: a match that starts with "/" is a folder called home.
		if slices.ContainsFunc(re.FindAllString(names, -1), func(m string) bool { return m != "" && m[0] != '/' && !allow.MatchString(m) }) {
			return errors.New("not pushed: " + kind + " in a file name")
		}
		file, header := "", false
		for _, line := range strings.Split(patch, "\n") {
			switch {
			case strings.HasPrefix(line, "diff --git "):
				header = true
			case header && strings.HasPrefix(line, "+++ "):
				file = strings.TrimPrefix(line[4:], "b/")
			case strings.HasPrefix(line, "@@"):
				header = false
			case !header && strings.HasPrefix(line, "+") && found(line[1:]):
				hit = errors.New("not pushed: " + kind + " in " + file)
			}
		}
	}
	return hit
}
