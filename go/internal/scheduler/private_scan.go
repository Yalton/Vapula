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
// not call private, every one PublicList says is public, and every watcher
// repair. Patterns and Allow replace the defaults.
type PrivateScan struct {
	Patterns map[string]string `json:"patterns,omitempty"` // kind -> regexp
	Allow    string            `json:"allow,omitempty"`    // matches that may be published
	Base     string            `json:"base,omitempty"`     // set per job
	// PublicList is "owner/name:path" of a file on the forge listing the
	// repositories that are mirrored elsewhere and who can read the mirror.
	PublicList string `json:"public_list,omitempty"`
	ScanAll    bool   `json:"-"` // set when private_scan has a mistake
}

var privateDefaults = map[string]string{
	"private address": `\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b`,
	".lan name":       `\b[A-Za-z0-9][A-Za-z0-9-]*\.lan\b`,
	"home folder":     `(?:/home/|/Users/|\\Users\\)[A-Za-z0-9._-]*[A-Za-z0-9_-]`, // not a sentence's final period
	"email address":   `\b[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b`,
}

// Documentation and placeholder values (RFC 2606 names, noreply senders).
const privateAllow = `@(?:[\w-]+\.)*(?:example(?:\.com|\.org|\.net)?|test|invalid)$|^(?:noreply|git)@|@users\.noreply\.|@\dx\.|(?:/home/|/Users/|\\Users\\)(?:user|username|you|example|runner|worker)$|^example\.lan$`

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
	if _, _, _, ok := p.publicList(); p.PublicList != "" && !ok {
		return PrivateScan{}, errors.New(`public_list: want "owner/name:path"`)
	}
	return p, nil
}

func (p PrivateScan) publicList() (owner, repo, path string, ok bool) {
	name, path, _ := strings.Cut(p.PublicList, ":")
	owner, repo, _ = strings.Cut(name, "/")
	return owner, repo, path, owner != "" && repo != "" && path != ""
}

// unpublished reports whether repo ("owner/name") can be pushed to unscanned:
// the forge calls it private and no public mirror of it is listed. A list that
// cannot be read counts as public: a refused push can be repaired, a published
// address cannot.
func (g GitPipelineExecutor) unpublished(ctx context.Context, repo string, private bool) bool {
	if !private || g.PrivateScan.ScanAll {
		return false
	}
	if g.PrivateScan.PublicList == "" {
		return true
	}
	mirrored, err := g.mirroredPublicly(ctx, repo)
	if err != nil {
		fmt.Printf("vapulad scans repo=%s for private data: the list of public mirrors was not read: %v\n", repo, err)
	}
	return err == nil && !mirrored
}

// mirror is one entry of PublicList.
type mirror struct{ Repo, Visibility string }

// mirroredPublicly reads PublicList. As the list's own readers do, it counts
// any mirror that is not marked "private" as public, and an unlisted
// repository as private.
func (g GitPipelineExecutor) mirroredPublicly(ctx context.Context, repo string) (bool, error) {
	owner, name, path, _ := g.PrivateScan.publicList()
	files, ok := g.Forge.(adapters.FileReader)
	if !ok {
		return false, errors.New("the forge cannot read files")
	}
	raw, err := files.FileContent(ctx, owner, name, path)
	if err != nil {
		return false, err
	}
	var list struct {
		Repos []mirror `json:"repos"`
	}
	if err := json.Unmarshal(raw, &list); err != nil {
		return false, err
	}
	if len(list.Repos) == 0 {
		return false, errors.New("it lists no repository")
	}
	// A list in another shape must not read as "nothing is mirrored".
	if slices.ContainsFunc(list.Repos, func(e mirror) bool { return e.Repo == "" }) {
		return false, errors.New("an entry names no repository")
	}
	for _, e := range list.Repos {
		if strings.EqualFold(e.Repo, repo) && e.Visibility != "private" {
			return true, nil
		}
	}
	return false, nil
}

// mark records, in the git directory the worker cannot reach, that pushes
// from this checkout are scanned.
func (p PrivateScan) mark(repoDir, base, payload string, unpublished bool) error {
	if unpublished && !strings.Contains(payload, `"red_repair":true`) {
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
	unpublished := g.unpublished(ctx, target.ForgeOwner()+"/"+target.Name, meta.Private)
	return errors.Join(isolateGitDir(ctx, repo), g.PrivateScan.mark(repo, base, item.PayloadJSON, unpublished))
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
