package adapters

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"
)

// ErrMergeUnauthorized is returned when a repository's git_authority forbids agent merges.
var ErrMergeUnauthorized = errors.New("merge not permitted by repository git_authority")

// GitAuthority mirrors .fleet.json git_authority policy.
type GitAuthority struct {
	Commit        string      `json:"commit"`
	PushBranch    string      `json:"push_branch"`
	PushMain      string      `json:"push_main"`
	Merge         string      `json:"merge"`
	DefaultBranch string      `json:"default_branch"`
	OnlyIf        func() bool `json:"-"` // a watcher's repair: green checks too
}

// CanMergePR reports whether automated merge is allowed for targetBranch.
func (g GitAuthority) CanMergePR(targetBranch string, isDefault bool) bool {
	if isDefault && strings.EqualFold(g.PushMain, "owner") && strings.EqualFold(g.Merge, "owner") {
		return false
	}
	mode := strings.ToLower(strings.TrimSpace(g.Merge))
	return mode == "pr" || mode == "agent" || mode == "auto"
}

// RepoMeta describes basic Forge repository properties.
type RepoMeta struct {
	FullName      string
	DefaultBranch string
	Archived      bool
	Private       bool // false also when the forge did not say
	CloneURL      string
	HTMLURL       string
}

// PullRequest represents an open or merged pull request.
type PullRequest struct {
	Number    int
	Title     string
	URL       string
	HeadRef   string
	HeadSHA   string
	BaseRef   string
	State     string
	Merged    bool
	Mergeable bool
	CreatedAt time.Time // when it was opened; zero when the forge did not say
}

// CIState summarizes combined commit check/status results.
type CIState string

const (
	CIPending CIState = "pending"
	CISuccess CIState = "success"
	CIFailure CIState = "failure"
	CINone    CIState = "none"
)

// MergeRequest configures an API pull request merge.
type MergeRequest struct {
	PRNumber      int
	HeadSHA       string
	SourceBranch  string
	TargetBranch  string
	IsDefaultBase bool
	Method        string // "merge" | "squash"
	Authority     GitAuthority
}

// Forge is the swappable Git hosting / PR / CI interface (Forgejo/Gitea, GitHub, etc.).
type Forge interface {
	GetRepo(ctx context.Context, owner, repo string) (RepoMeta, error)
	HasCIWorkflows(ctx context.Context, owner, repo, ref string) (bool, error)
	OpenOrUpdatePR(ctx context.Context, owner, repo, head, base, title, body string) (PullRequest, error)
	GetCIStatus(ctx context.Context, owner, repo, sha string) (CIState, error)
	MergePR(ctx context.Context, owner, repo string, req MergeRequest) error
}

// FileReader is an optional capability on Forge implementations that reads
// one file on a repository's default branch.
type FileReader interface {
	FileContent(ctx context.Context, owner, repo, path string) ([]byte, error)
}

// PRReader is an optional capability on Forge implementations that reads one
// pull request by number, so a PR left for the owner can be followed after
// the job that opened it has ended.
type PRReader interface {
	GetPR(ctx context.Context, owner, repo string, number int) (PullRequest, error)
}

// BranchChecker is an optional capability on Forge implementations that
// tells whether a branch exists, so a job API submission naming an unknown
// base_branch is refused before it is queued (vap-ygek.10).
type BranchChecker interface {
	BranchExists(ctx context.Context, owner, repo, branch string) (bool, error)
}

// PushChecker is an optional capability on Forge implementations that
// tells whether Vapula's own forge account may push to a repository, so a
// coordination principal claims shared Beads only where the fleet can
// publish its work (vap-ygek.8.1).
type PushChecker interface {
	CanPush(ctx context.Context, owner, repo string) (bool, error)
}

// CommitStatus is one check on a commit's combined status, as the forge
// reports it: its context (name), lower-case state ("success", "failure",
// "error" or "pending") and the run's link when the check reports one.
type CommitStatus struct {
	Context   string
	State     string
	TargetURL string
}

// CombinedState is the state of a commit's checks taken together: failure
// if any failed, else pending if any is unfinished, else success; none
// with no checks.
func CombinedState(checks []CommitStatus) CIState {
	if len(checks) == 0 {
		return CINone
	}
	state := CISuccess
	for _, c := range checks {
		switch c.State {
		case "failure", "error":
			return CIFailure
		case "success":
		default:
			state = CIPending
		}
	}
	return state
}

// BranchStatusReader is an optional capability on Forge implementations that
// reads a branch's head commit and one commit's combined status check by
// check, with links, so a repository's default branch can be watched for
// failing checks (vap-5d5n).
type BranchStatusReader interface {
	// BranchHead returns the SHA of the head commit of owner/repo's branch.
	BranchHead(ctx context.Context, owner, repo, branch string) (string, error)
	// CommitStatuses returns every check reported on a commit.
	CommitStatuses(ctx context.Context, owner, repo, sha string) ([]CommitStatus, error)
}

// OpenPRLister is an optional capability on Forge implementations that lists
// the open pull requests into one branch.
type OpenPRLister interface {
	OpenPRs(ctx context.Context, owner, repo, base string) ([]PullRequest, error)
	// PushedSince reports whether commits reached pr's head at or after
	// since. A comment, a label or an edit is not a push.
	PushedSince(ctx context.Context, owner, repo string, pr PullRequest, since time.Time) (bool, error)
}

// PRCommenter is an optional capability on Forge implementations that adds
// a comment to a pull request, used for the reviewer agent's verdict
// (vap-fx5p). A plain comment, not a forge review: the reviewer posts with
// the same bot account that opened the PR, and forges refuse an approval or
// a change request on one's own PR.
type PRCommenter interface {
	CommentPR(ctx context.Context, owner, repo string, number int, body string) error
}

// PRLabeler is an optional capability on Forge implementations that puts a
// label on a pull request, creating the label in the repository when it is
// not there yet. A PR the local model wrote is labelled this way while it
// waits for a frontier or owner review (vap-vvgh).
type PRLabeler interface {
	LabelPR(ctx context.Context, owner, repo string, number int, label string) error
}

// RepoCreator is an optional capability on Forge implementations that can
// provision brand-new repositories for greenfield projects and direct tasks.
type RepoCreator interface {
	CreateRepo(ctx context.Context, owner, name, description string, private bool) (RepoMeta, error)
}

// WorkflowDirs are checked in priority order when detecting repository CI workflows.
var WorkflowDirs = []string{".forgejo/workflows", ".gitea/workflows", ".github/workflows"}

func isWorkflowFile(name string) bool {
	lower := strings.ToLower(name)
	return strings.HasSuffix(lower, ".yml") || strings.HasSuffix(lower, ".yaml")
}

func splitOwnerRepo(full string) (string, string, error) {
	owner, repo, ok := strings.Cut(strings.TrimSpace(full), "/")
	if !ok || owner == "" || repo == "" {
		return "", "", fmt.Errorf("invalid repository %q: expected owner/name", full)
	}
	return owner, repo, nil
}

// openPRsInto keeps of raw the pull requests into base.
func openPRsInto(raw []forgejoPR, base string) []PullRequest {
	var out []PullRequest
	for _, p := range raw {
		if p.Base.Ref == base {
			out = append(out, p.toPullRequest())
		}
	}
	return out
}
