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

// ForgejoClient implements Forge against a Forgejo or Gitea v1 REST API.
type ForgejoClient struct {
	baseURL string
	token   string
	client  *http.Client
}

// NewForgejoClient creates a Forgejo/Gitea client for baseURL (e.g. "https://forge.example.test").
func NewForgejoClient(baseURL, token string, timeout time.Duration) *ForgejoClient {
	return &ForgejoClient{
		baseURL: strings.TrimRight(baseURL, "/"),
		token:   strings.TrimSpace(token),
		client:  NewHTTPClient(timeout),
	}
}

func (f *ForgejoClient) doJSON(ctx context.Context, method, path string, payload any, out any) (int, error) {
	var body io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			return 0, err
		}
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, f.baseURL+"/api/v1"+path, body)
	if err != nil {
		return 0, err
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if f.token != "" {
		req.Header.Set("Authorization", "token "+f.token)
	}
	resp, err := f.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return resp.StatusCode, newStatusError("forgejo", method, path, resp.StatusCode, msg)
	}
	if out != nil && resp.StatusCode != http.StatusNoContent {
		if err := json.NewDecoder(resp.Body).Decode(out); err != nil {
			return resp.StatusCode, err
		}
	}
	return resp.StatusCode, nil
}

func (f *ForgejoClient) GetRepo(ctx context.Context, owner, repo string) (RepoMeta, error) {
	var raw struct {
		FullName      string `json:"full_name"`
		DefaultBranch string `json:"default_branch"`
		Archived      bool   `json:"archived"`
		CloneURL      string `json:"clone_url"`
		HTMLURL       string `json:"html_url"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s", owner, repo), nil, &raw); err != nil {
		return RepoMeta{}, err
	}
	return RepoMeta{
		FullName:      raw.FullName,
		DefaultBranch: raw.DefaultBranch,
		Archived:      raw.Archived,
		CloneURL:      raw.CloneURL,
		HTMLURL:       raw.HTMLURL,
	}, nil
}

// CreateRepo creates a new repository on Forgejo (auto-initialized with main).
// When owner is provided, it tries creating under that organization first and
// falls back to the authenticated user's personal namespace on 403/404.
func (f *ForgejoClient) CreateRepo(ctx context.Context, owner, name, description string, private bool) (RepoMeta, error) {
	payload := map[string]any{
		"name":           strings.TrimSpace(name),
		"description":    strings.TrimSpace(description),
		"private":        private,
		"auto_init":      true,
		"default_branch": "main",
	}
	var raw struct {
		FullName      string `json:"full_name"`
		DefaultBranch string `json:"default_branch"`
		Archived      bool   `json:"archived"`
		CloneURL      string `json:"clone_url"`
		HTMLURL       string `json:"html_url"`
	}
	if o := strings.TrimSpace(owner); o != "" {
		status, err := f.doJSON(ctx, http.MethodPost, fmt.Sprintf("/orgs/%s/repos", url.PathEscape(o)), payload, &raw)
		if err == nil {
			return RepoMeta{
				FullName:      raw.FullName,
				DefaultBranch: raw.DefaultBranch,
				Archived:      raw.Archived,
				CloneURL:      raw.CloneURL,
				HTMLURL:       raw.HTMLURL,
			}, nil
		}
		if status != http.StatusNotFound && status != http.StatusForbidden {
			return RepoMeta{}, err
		}
	}
	if _, err := f.doJSON(ctx, http.MethodPost, "/user/repos", payload, &raw); err != nil {
		return RepoMeta{}, err
	}
	return RepoMeta{
		FullName:      raw.FullName,
		DefaultBranch: raw.DefaultBranch,
		Archived:      raw.Archived,
		CloneURL:      raw.CloneURL,
		HTMLURL:       raw.HTMLURL,
	}, nil
}

func (f *ForgejoClient) HasCIWorkflows(ctx context.Context, owner, repo, ref string) (bool, error) {
	q := ""
	if ref != "" {
		q = "?ref=" + url.QueryEscape(ref)
	}
	for _, dir := range WorkflowDirs {
		var entries []struct {
			Name string `json:"name"`
			Type string `json:"type"`
		}
		status, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/contents/%s%s", owner, repo, dir, q), nil, &entries)
		if status == http.StatusNotFound {
			continue
		}
		if err != nil {
			return false, err
		}
		for _, e := range entries {
			if e.Type == "file" && isWorkflowFile(e.Name) {
				return true, nil
			}
		}
	}
	return false, nil
}

func (f *ForgejoClient) FastForwardBranch(ctx context.Context, owner, repo, branch, targetSHA string) (bool, error) {
	var br struct {
		Commit struct {
			ID string `json:"id"`
		} `json:"commit"`
	}
	status, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/branches/%s", owner, repo, url.PathEscape(branch)), nil, &br)
	if status == http.StatusNotFound {
		_, err = f.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/branches", owner, repo), map[string]any{
			"new_branch_name": branch,
			"old_ref_name":    targetSHA,
		}, nil)
		return err == nil, err
	}
	if err != nil {
		return false, err
	}
	if br.Commit.ID == targetSHA {
		return false, nil
	}
	_, err = f.doJSON(ctx, http.MethodPatch, fmt.Sprintf("/repos/%s/%s/git/refs/heads/%s", owner, repo, url.PathEscape(branch)), map[string]any{
		"sha":   targetSHA,
		"force": false,
	}, nil)
	return err == nil, err
}

func (f *ForgejoClient) OpenOrUpdatePR(ctx context.Context, owner, repo, head, base, title, body string) (PullRequest, error) {
	var existing []forgejoPR
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/pulls?state=open&limit=50", owner, repo), nil, &existing); err != nil {
		return PullRequest{}, err
	}
	for _, pr := range existing {
		if pr.Head.Ref == head && pr.Base.Ref == base {
			var updated forgejoPR
			_, err := f.doJSON(ctx, http.MethodPatch, fmt.Sprintf("/repos/%s/%s/pulls/%d", owner, repo, pr.Number), map[string]any{
				"title": title,
				"body":  body,
			}, &updated)
			return updated.toPullRequest(), err
		}
	}
	var created forgejoPR
	_, err := f.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/pulls", owner, repo), map[string]any{
		"head":  head,
		"base":  base,
		"title": title,
		"body":  body,
	}, &created)
	return created.toPullRequest(), err
}

func (f *ForgejoClient) GetCIStatus(ctx context.Context, owner, repo, sha string) (CIState, error) {
	var combined struct {
		State    string `json:"state"`
		Statuses []any  `json:"statuses"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/commits/%s/status", owner, repo, sha), nil, &combined); err != nil {
		return CINone, err
	}
	if len(combined.Statuses) == 0 && combined.State == "" {
		return CINone, nil
	}
	switch strings.ToLower(combined.State) {
	case "success":
		return CISuccess, nil
	case "failure", "error":
		return CIFailure, nil
	case "pending":
		return CIPending, nil
	default:
		return CINone, nil
	}
}

func (f *ForgejoClient) MergePR(ctx context.Context, owner, repo string, req MergeRequest) error {
	if !req.Authority.CanMergePR(req.TargetBranch, req.IsDefaultBase) {
		return ErrMergeUnauthorized
	}
	method := req.Method
	if method == "" {
		method = "merge"
	}
	payload := map[string]any{
		"Do":                        method,
		"delete_branch_after_merge": true,
	}
	if req.HeadSHA != "" {
		payload["head_commit_id"] = req.HeadSHA
	}
	if _, err := f.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/pulls/%d/merge", owner, repo, req.PRNumber), payload, nil); err != nil {
		return err
	}
	if req.SourceBranch != "" {
		status, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/branches/%s", owner, repo, url.PathEscape(req.SourceBranch)), nil, nil)
		if status == http.StatusOK {
			_, delErr := f.doJSON(ctx, http.MethodDelete, fmt.Sprintf("/repos/%s/%s/branches/%s", owner, repo, url.PathEscape(req.SourceBranch)), nil, nil)
			return delErr
		}
		if status != http.StatusNotFound && err != nil {
			return err
		}
	}
	return nil
}

func (f *ForgejoClient) ListAgentIssues(ctx context.Context, owner, repo, label string) ([]ForgeIssue, error) {
	var raw []struct {
		Number int    `json:"number"`
		Title  string `json:"title"`
		Body   string `json:"body"`
		URL    string `json:"html_url"`
		User   struct {
			Login string `json:"login"`
		} `json:"user"`
		Labels []struct {
			Name string `json:"name"`
		} `json:"labels"`
		PullRequest *struct{} `json:"pull_request"`
	}
	path := fmt.Sprintf("/repos/%s/%s/issues?state=open&type=issues&labels=%s&limit=50", owner, repo, url.QueryEscape(label))
	if _, err := f.doJSON(ctx, http.MethodGet, path, nil, &raw); err != nil {
		return nil, err
	}
	out := make([]ForgeIssue, 0, len(raw))
	for _, it := range raw {
		if it.PullRequest != nil {
			continue
		}
		labels := make([]string, 0, len(it.Labels))
		for _, l := range it.Labels {
			labels = append(labels, l.Name)
		}
		out = append(out, ForgeIssue{
			Number: it.Number,
			Title:  it.Title,
			Body:   it.Body,
			Labels: labels,
			Author: it.User.Login,
			URL:    it.URL,
		})
	}
	return out, nil
}

type forgejoPR struct {
	Number    int    `json:"number"`
	Title     string `json:"title"`
	HTMLURL   string `json:"html_url"`
	State     string `json:"state"`
	Merged    bool   `json:"merged"`
	Mergeable bool   `json:"mergeable"`
	Head      struct {
		Ref string `json:"ref"`
		SHA string `json:"sha"`
	} `json:"head"`
	Base struct {
		Ref string `json:"ref"`
	} `json:"base"`
}

func (p forgejoPR) toPullRequest() PullRequest {
	return PullRequest{
		Number:    p.Number,
		Title:     p.Title,
		URL:       p.HTMLURL,
		HeadRef:   p.Head.Ref,
		HeadSHA:   p.Head.SHA,
		BaseRef:   p.Base.Ref,
		State:     p.State,
		Merged:    p.Merged,
		Mergeable: p.Mergeable,
	}
}

// GetPR reads one pull request by number.
func (f *ForgejoClient) GetPR(ctx context.Context, owner, repo string, number int) (PullRequest, error) {
	var pr forgejoPR
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/pulls/%d", owner, repo, number), nil, &pr); err != nil {
		return PullRequest{}, err
	}
	return pr.toPullRequest(), nil
}
