package adapters

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// GitHubClient implements Forge against the GitHub v3 REST API.
type GitHubClient struct {
	baseURL string
	token   string
	client  *http.Client
}

// NewGitHubClient creates a GitHub API client (baseURL defaults to https://api.github.com).
func NewGitHubClient(baseURL, token string, timeout time.Duration) *GitHubClient {
	if strings.TrimSpace(baseURL) == "" {
		baseURL = "https://api.github.com"
	}
	return &GitHubClient{
		baseURL: strings.TrimRight(baseURL, "/"),
		token:   strings.TrimSpace(token),
		client:  NewHTTPClient(timeout),
	}
}

func (g *GitHubClient) doJSON(ctx context.Context, method, path string, payload any, out any) (int, error) {
	var body io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			return 0, err
		}
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, g.baseURL+path, body)
	if err != nil {
		return 0, err
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if g.token != "" {
		req.Header.Set("Authorization", "Bearer "+g.token)
	}
	resp, err := g.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return resp.StatusCode, newStatusError("github", method, path, resp.StatusCode, msg)
	}
	if out != nil && resp.StatusCode != http.StatusNoContent {
		if err := json.NewDecoder(resp.Body).Decode(out); err != nil {
			return resp.StatusCode, err
		}
	}
	return resp.StatusCode, nil
}

func (g *GitHubClient) GetRepo(ctx context.Context, owner, repo string) (RepoMeta, error) {
	var raw struct {
		FullName      string `json:"full_name"`
		DefaultBranch string `json:"default_branch"`
		Archived      bool   `json:"archived"`
		Private       bool   `json:"private"`
		CloneURL      string `json:"clone_url"`
		HTMLURL       string `json:"html_url"`
	}
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s", owner, repo), nil, &raw); err != nil {
		return RepoMeta{}, err
	}
	return RepoMeta{
		FullName:      raw.FullName,
		DefaultBranch: raw.DefaultBranch,
		Archived:      raw.Archived,
		Private:       raw.Private,
		CloneURL:      raw.CloneURL,
		HTMLURL:       raw.HTMLURL,
	}, nil
}

func (g *GitHubClient) HasCIWorkflows(ctx context.Context, owner, repo, ref string) (bool, error) {
	q := ""
	if ref != "" {
		q = "?ref=" + url.QueryEscape(ref)
	}
	var entries []struct {
		Name string `json:"name"`
		Type string `json:"type"`
	}
	status, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/contents/.github/workflows%s", owner, repo, q), nil, &entries)
	if status == http.StatusNotFound {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	for _, e := range entries {
		if e.Type == "file" && isWorkflowFile(e.Name) {
			return true, nil
		}
	}
	return false, nil
}

func (g *GitHubClient) OpenOrUpdatePR(ctx context.Context, owner, repo, head, base, title, body string) (PullRequest, error) {
	var existing []forgejoPR
	path := fmt.Sprintf("/repos/%s/%s/pulls?state=open&head=%s:%s&base=%s", owner, repo, url.QueryEscape(owner), url.QueryEscape(head), url.QueryEscape(base))
	if _, err := g.doJSON(ctx, http.MethodGet, path, nil, &existing); err != nil {
		return PullRequest{}, err
	}
	if len(existing) > 0 {
		var updated forgejoPR
		_, err := g.doJSON(ctx, http.MethodPatch, fmt.Sprintf("/repos/%s/%s/pulls/%d", owner, repo, existing[0].Number), map[string]any{
			"title": title,
			"body":  body,
		}, &updated)
		return updated.toPullRequest(), err
	}
	var created forgejoPR
	_, err := g.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/pulls", owner, repo), map[string]any{
		"head":  head,
		"base":  base,
		"title": title,
		"body":  body,
	}, &created)
	return created.toPullRequest(), err
}

// GetCIStatus folds the commit's checks (CommitStatuses) into one state.
func (g *GitHubClient) GetCIStatus(ctx context.Context, owner, repo, sha string) (CIState, error) {
	checks, err := g.CommitStatuses(ctx, owner, repo, sha)
	if err != nil {
		return CINone, err
	}
	return CombinedState(checks), nil
}

// BranchHead returns the SHA of branch's head commit.
func (g *GitHubClient) BranchHead(ctx context.Context, owner, repo, branch string) (string, error) {
	var raw struct {
		Commit struct {
			SHA string `json:"sha"`
		} `json:"commit"`
	}
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/branches/%s", owner, repo, url.PathEscape(branch)), nil, &raw); err != nil {
		return "", err
	}
	return raw.Commit.SHA, nil
}

// CommitStatuses returns every check reported on sha by the combined status.
func (g *GitHubClient) CommitStatuses(ctx context.Context, owner, repo, sha string) ([]CommitStatus, error) {
	var combined struct {
		Statuses []struct {
			Context   string `json:"context"`
			State     string `json:"state"`
			TargetURL string `json:"target_url"`
		} `json:"statuses"`
	}
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/commits/%s/status", owner, repo, sha), nil, &combined); err != nil {
		return nil, err
	}
	out := make([]CommitStatus, 0, len(combined.Statuses))
	for _, st := range combined.Statuses {
		out = append(out, CommitStatus{Context: st.Context, State: strings.ToLower(st.State), TargetURL: st.TargetURL})
	}
	runs, err := g.checkRuns(ctx, owner, repo, sha)
	return append(out, runs...), err
}

// checkRuns returns the commit's check runs, which is how GitHub Actions
// reports (vap-6b5hq). A token that may not read them is an error, never
// "no CI": the merge waits on what it cannot see.
func (g *GitHubClient) checkRuns(ctx context.Context, owner, repo, sha string) ([]CommitStatus, error) {
	var raw struct {
		CheckRuns []struct {
			Name       string `json:"name"`
			Status     string `json:"status"`
			Conclusion string `json:"conclusion"`
			HTMLURL    string `json:"html_url"`
		} `json:"check_runs"`
	}
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/commits/%s/check-runs?per_page=100", owner, repo, sha), nil, &raw); err != nil {
		return nil, fmt.Errorf("read check runs: %w", err)
	}
	out := make([]CommitStatus, 0, len(raw.CheckRuns))
	for _, r := range raw.CheckRuns {
		state := "pending"
		switch {
		case r.Status != "completed":
		case r.Conclusion == "success" || r.Conclusion == "neutral" || r.Conclusion == "skipped":
			state = "success"
		default:
			state = "failure"
		}
		out = append(out, CommitStatus{Context: r.Name, State: state, TargetURL: r.HTMLURL})
	}
	return out, nil
}

func (g *GitHubClient) MergePR(ctx context.Context, owner, repo string, req MergeRequest) error {
	if !req.Authority.CanMergePR(req.TargetBranch, req.IsDefaultBase) {
		return ErrMergeUnauthorized
	}
	method := req.Method
	if method == "" {
		method = "merge"
	}
	payload := map[string]any{"merge_method": method}
	if req.HeadSHA != "" {
		payload["sha"] = req.HeadSHA
	}
	if _, err := g.doJSON(ctx, http.MethodPut, fmt.Sprintf("/repos/%s/%s/pulls/%d/merge", owner, repo, req.PRNumber), payload, nil); err != nil {
		return err
	}
	if req.SourceBranch != "" {
		status, err := g.doJSON(ctx, http.MethodDelete, fmt.Sprintf("/repos/%s/%s/git/refs/heads/%s", owner, repo, url.PathEscape(req.SourceBranch)), nil, nil)
		if status != http.StatusNotFound && err != nil {
			return err
		}
	}
	return nil
}

// GetPR reads one pull request by number.
func (g *GitHubClient) GetPR(ctx context.Context, owner, repo string, number int) (PullRequest, error) {
	var pr forgejoPR
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/pulls/%d", owner, repo, number), nil, &pr); err != nil {
		return PullRequest{}, err
	}
	return pr.toPullRequest(), nil
}

// BranchExists reports whether branch exists in owner/repo.
func (g *GitHubClient) BranchExists(ctx context.Context, owner, repo, branch string) (bool, error) {
	status, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/branches/%s", owner, repo, url.PathEscape(branch)), nil, nil)
	switch {
	case status == http.StatusOK:
		return true, nil
	case status == http.StatusNotFound:
		return false, nil
	}
	return false, err
}

// CanPush reports whether this client's account may push to owner/repo.
func (g *GitHubClient) CanPush(ctx context.Context, owner, repo string) (bool, error) {
	var raw struct {
		Permissions struct {
			Push bool `json:"push"`
		} `json:"permissions"`
	}
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s", owner, repo), nil, &raw); err != nil {
		return false, err
	}
	return raw.Permissions.Push, nil
}

// CommentPR adds a comment to pull request number (an issue comment).
// LabelPR adds label to the PR; GitHub creates a label it does not know.
func (g *GitHubClient) LabelPR(ctx context.Context, owner, repo string, number int, label string) error {
	_, err := g.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/issues/%d/labels", owner, repo, number),
		map[string][]string{"labels": {label}}, nil)
	return err
}

func (g *GitHubClient) CommentPR(ctx context.Context, owner, repo string, number int, body string) error {
	_, err := g.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/issues/%d/comments", owner, repo, number), map[string]string{"body": body}, nil)
	return err
}

// OpenPRs lists the open pull requests into base (the newest page).
func (g *GitHubClient) OpenPRs(ctx context.Context, owner, repo, base string) ([]PullRequest, error) {
	var raw []forgejoPR
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/pulls?state=open&per_page=100", owner, repo), nil, &raw); err != nil {
		return nil, err
	}
	return openPRsInto(raw, base), nil
}

// PushedSince takes the head commit's committer date: GitHub gives no time
// for the push itself.
func (g *GitHubClient) PushedSince(ctx context.Context, owner, repo string, pr PullRequest, since time.Time) (bool, error) {
	var raw struct {
		Commit struct {
			Committer struct {
				Date time.Time `json:"date"`
			} `json:"committer"`
		} `json:"commit"`
	}
	if _, err := g.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/commits/%s", owner, repo, pr.HeadSHA), nil, &raw); err != nil {
		return false, err
	}
	return !raw.Commit.Committer.Date.Before(since), nil
}
