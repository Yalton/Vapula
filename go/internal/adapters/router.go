package adapters

import (
	"context"
	"fmt"
	"strings"
	"time"
)

const githubHostPrefix = "github.com/"

// RepoTarget holds the parsed forge routing and git remote details for a repository reference.
type RepoTarget struct {
	Host     string
	Owner    string
	Name     string
	CloneURL string
	HTMLURL  string
	GitUser  string
	GitToken string
	IsGitHub bool
}

// ForgeOwner returns the owner argument to pass into ForgeRouter so GitHub repos
// route to GitHubClient while Forgejo repos keep their plain owner name.
func (t RepoTarget) ForgeOwner() string {
	if t.IsGitHub {
		return githubHostPrefix + t.Owner
	}
	return t.Owner
}

// ParseRepoTarget resolves a repository identifier ("owner/repo", "github.com/owner/repo",
// "https://github.com/owner/repo[.git]", or "git@github.com:owner/repo[.git]") into
// git clone credentials and forge routing metadata.
func ParseRepoTarget(repoRef, forgeURL, forgeToken, ghToken string) (RepoTarget, error) {
	ref := strings.TrimSpace(repoRef)
	if ref == "" {
		return RepoTarget{}, fmt.Errorf("invalid repo name")
	}

	var isGitHub bool
	switch {
	case strings.HasPrefix(strings.ToLower(ref), "https://github.com/"):
		ref = ref[len("https://github.com/"):]
		isGitHub = true
	case strings.HasPrefix(strings.ToLower(ref), "http://github.com/"):
		ref = ref[len("http://github.com/"):]
		isGitHub = true
	case strings.HasPrefix(strings.ToLower(ref), "git@github.com:"):
		ref = ref[len("git@github.com:"):]
		isGitHub = true
	case strings.HasPrefix(strings.ToLower(ref), githubHostPrefix):
		ref = ref[len(githubHostPrefix):]
		isGitHub = true
	}

	ref = strings.TrimSuffix(strings.Trim(ref, "/"), ".git")
	owner, name, ok := strings.Cut(ref, "/")
	if !ok || owner == "" || name == "" || strings.Contains(name, "/") {
		return RepoTarget{}, fmt.Errorf("invalid repo name %q", repoRef)
	}

	if isGitHub {
		return RepoTarget{
			Host:     "github.com",
			Owner:    owner,
			Name:     name,
			CloneURL: fmt.Sprintf("https://github.com/%s/%s.git", owner, name),
			HTMLURL:  fmt.Sprintf("https://github.com/%s/%s", owner, name),
			GitUser:  "x-access-token",
			GitToken: strings.TrimSpace(ghToken),
			IsGitHub: true,
		}, nil
	}

	base := strings.TrimRight(strings.TrimSpace(forgeURL), "/")
	return RepoTarget{
		Host:     base,
		Owner:    owner,
		Name:     name,
		CloneURL: fmt.Sprintf("%s/%s/%s.git", base, owner, name),
		HTMLURL:  fmt.Sprintf("%s/%s/%s", base, owner, name),
		GitUser:  "vapula-bot",
		GitToken: strings.TrimSpace(forgeToken),
		IsGitHub: false,
	}, nil
}

// ForgeRouter dispatches Forge operations per repository between the default
// Forgejo/Gitea client and an optional GitHub client.
type ForgeRouter struct {
	Default Forge
	GitHub  Forge
}

// NewForgeRouter returns a Forge that routes github.com-prefixed owners to github
// and all other repositories to defaultForge.
func NewForgeRouter(defaultForge, github Forge) *ForgeRouter {
	return &ForgeRouter{Default: defaultForge, GitHub: github}
}

func (r *ForgeRouter) route(owner string) (Forge, string, error) {
	trimmed := strings.TrimSpace(owner)
	if strings.HasPrefix(strings.ToLower(trimmed), githubHostPrefix) {
		if r.GitHub == nil {
			return nil, "", fmt.Errorf("github forge not configured (set GITHUB_TOKEN or VAPULA_GITHUB_TOKEN_FILE)")
		}
		return r.GitHub, trimmed[len(githubHostPrefix):], nil
	}
	if r.Default == nil {
		return nil, "", fmt.Errorf("default forge not configured")
	}
	return r.Default, trimmed, nil
}

func (r *ForgeRouter) GetRepo(ctx context.Context, owner, repo string) (RepoMeta, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return RepoMeta{}, err
	}
	return f.GetRepo(ctx, realOwner, repo)
}

func (r *ForgeRouter) HasCIWorkflows(ctx context.Context, owner, repo, ref string) (bool, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return false, err
	}
	return f.HasCIWorkflows(ctx, realOwner, repo, ref)
}

func (r *ForgeRouter) OpenOrUpdatePR(ctx context.Context, owner, repo, head, base, title, body string) (PullRequest, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return PullRequest{}, err
	}
	return f.OpenOrUpdatePR(ctx, realOwner, repo, head, base, title, body)
}

func (r *ForgeRouter) GetCIStatus(ctx context.Context, owner, repo, sha string) (CIState, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return "", err
	}
	return f.GetCIStatus(ctx, realOwner, repo, sha)
}

func (r *ForgeRouter) MergePR(ctx context.Context, owner, repo string, req MergeRequest) error {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return err
	}
	return f.MergePR(ctx, realOwner, repo, req)
}

func (r *ForgeRouter) CreateRepo(ctx context.Context, owner, name, description string, private bool) (RepoMeta, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return RepoMeta{}, err
	}
	creator, ok := f.(RepoCreator)
	if !ok {
		return RepoMeta{}, fmt.Errorf("forge does not support CreateRepo")
	}
	return creator.CreateRepo(ctx, realOwner, name, description, private)
}

// GetPR reads one pull request by number on the forge that owns owner.
func (r *ForgeRouter) GetPR(ctx context.Context, owner, repo string, number int) (PullRequest, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return PullRequest{}, err
	}
	pr, ok := f.(PRReader)
	if !ok {
		return PullRequest{}, fmt.Errorf("forge for %s cannot read pull requests", owner)
	}
	return pr.GetPR(ctx, realOwner, repo, number)
}

// BranchExists asks the forge that owns owner whether branch exists.
func (r *ForgeRouter) BranchExists(ctx context.Context, owner, repo, branch string) (bool, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return false, err
	}
	bc, ok := f.(BranchChecker)
	if !ok {
		return false, fmt.Errorf("forge for %s cannot check branches", owner)
	}
	return bc.BranchExists(ctx, realOwner, repo, branch)
}

// CanPush asks the forge that owns owner whether Vapula may push to repo.
func (r *ForgeRouter) CanPush(ctx context.Context, owner, repo string) (bool, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return false, err
	}
	pc, ok := f.(PushChecker)
	if !ok {
		return false, fmt.Errorf("forge for %s cannot check push access", owner)
	}
	return pc.CanPush(ctx, realOwner, repo)
}

// BranchHead asks the forge that owns owner for a branch's head commit.
func (r *ForgeRouter) BranchHead(ctx context.Context, owner, repo, branch string) (string, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return "", err
	}
	bs, ok := f.(BranchStatusReader)
	if !ok {
		return "", fmt.Errorf("forge for %s cannot read branch heads", owner)
	}
	return bs.BranchHead(ctx, realOwner, repo, branch)
}

// FileContent asks the forge that owns owner for one file.
func (r *ForgeRouter) FileContent(ctx context.Context, owner, repo, path string) ([]byte, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return nil, err
	}
	fr, ok := f.(FileReader)
	if !ok {
		return nil, fmt.Errorf("forge for %s cannot read files", owner)
	}
	return fr.FileContent(ctx, realOwner, repo, path)
}

// CommitStatuses asks the forge that owns owner for a commit's checks.
func (r *ForgeRouter) CommitStatuses(ctx context.Context, owner, repo, sha string) ([]CommitStatus, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return nil, err
	}
	bs, ok := f.(BranchStatusReader)
	if !ok {
		return nil, fmt.Errorf("forge for %s cannot read commit statuses", owner)
	}
	return bs.CommitStatuses(ctx, realOwner, repo, sha)
}

// CommentPR comments on a pull request on the forge that owns owner.
func (r *ForgeRouter) CommentPR(ctx context.Context, owner, repo string, number int, body string) error {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return err
	}
	c, ok := f.(PRCommenter)
	if !ok {
		return fmt.Errorf("forge for %s cannot comment on pull requests", owner)
	}
	return c.CommentPR(ctx, realOwner, repo, number, body)
}

// LabelPR labels a pull request on the forge that owns owner.
func (r *ForgeRouter) LabelPR(ctx context.Context, owner, repo string, number int, label string) error {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return err
	}
	l, ok := f.(PRLabeler)
	if !ok {
		return fmt.Errorf("forge for %s cannot label pull requests", owner)
	}
	return l.LabelPR(ctx, realOwner, repo, number, label)
}

// OpenPRs lists open pull requests on the repository's forge.
func (r *ForgeRouter) OpenPRs(ctx context.Context, owner, repo, base string) ([]PullRequest, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return nil, err
	}
	l, ok := f.(OpenPRLister)
	if !ok {
		return nil, fmt.Errorf("forge for %s cannot list pull requests", owner)
	}
	return l.OpenPRs(ctx, realOwner, repo, base)
}

func (r *ForgeRouter) PushedSince(ctx context.Context, owner, repo string, pr PullRequest, since time.Time) (bool, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return false, err
	}
	l, ok := f.(OpenPRLister)
	if !ok {
		return false, fmt.Errorf("forge for %s cannot list pull requests", owner)
	}
	return l.PushedSince(ctx, realOwner, repo, pr, since)
}
