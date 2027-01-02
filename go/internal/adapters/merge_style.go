package adapters

import (
	"context"
	"fmt"
	"net/http"
)

// The merge styles a forge can offer, by the names Forgejo and Gitea use.
const (
	MergeCommit     = "merge"
	FastForwardOnly = "fast-forward-only"
)

// MergeStyleReader is an optional capability on Forge implementations that
// reads which merge style a repository allows, so no setting names it.
type MergeStyleReader interface {
	MergeStyle(ctx context.Context, owner, repo string) (string, error)
}

// MergeStyle is a merge commit where the repository allows one, else its
// default style, else the first style it allows. A forge that names no
// allowed style at all gets a merge commit.
func (f *ForgejoClient) MergeStyle(ctx context.Context, owner, repo string) (string, error) {
	var raw struct {
		Merge       bool   `json:"allow_merge_commits"`
		FastForward bool   `json:"allow_fast_forward_only_merge"`
		Squash      bool   `json:"allow_squash_merge"`
		Rebase      bool   `json:"allow_rebase"`
		RebaseMerge bool   `json:"allow_rebase_explicit"`
		Default     string `json:"default_merge_style"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s", owner, repo), nil, &raw); err != nil {
		return "", err
	}
	if raw.Merge {
		return MergeCommit, nil
	}
	allowed := []struct {
		style string
		ok    bool
	}{{FastForwardOnly, raw.FastForward}, {"squash", raw.Squash}, {"rebase", raw.Rebase}, {"rebase-merge", raw.RebaseMerge}}
	first := ""
	for _, a := range allowed {
		if !a.ok {
			continue
		}
		if a.style == raw.Default {
			return a.style, nil
		}
		if first == "" {
			first = a.style
		}
	}
	if first == "" {
		return MergeCommit, nil
	}
	return first, nil
}

// MergeStyle asks the forge that owns owner; one that cannot say (GitHub)
// gets a merge commit.
func (r *ForgeRouter) MergeStyle(ctx context.Context, owner, repo string) (string, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return "", err
	}
	s, ok := f.(MergeStyleReader)
	if !ok {
		return MergeCommit, nil
	}
	return s.MergeStyle(ctx, realOwner, repo)
}
