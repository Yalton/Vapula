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
		Private       bool   `json:"private"`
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
		Private:       raw.Private,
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

// FileContent reads the file at path on the default branch.
func (f *ForgejoClient) FileContent(ctx context.Context, owner, repo, path string) ([]byte, error) {
	var raw struct {
		Content []byte `json:"content"` // base64, which []byte decodes
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/contents/%s", owner, repo, (&url.URL{Path: path}).EscapedPath()), nil, &raw); err != nil {
		return nil, err
	}
	return raw.Content, nil
}

// BranchHead returns the SHA of branch's head commit.
func (f *ForgejoClient) BranchHead(ctx context.Context, owner, repo, branch string) (string, error) {
	var raw struct {
		Commit struct {
			ID string `json:"id"` // not "sha", which is GitHub's name for it
		} `json:"commit"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/branches/%s", owner, repo, url.PathEscape(branch)), nil, &raw); err != nil {
		return "", err
	}
	if raw.Commit.ID == "" {
		return "", fmt.Errorf("forgejo: branch %s of %s/%s has no head commit", branch, owner, repo)
	}
	return raw.Commit.ID, nil
}

// CommitStatuses returns every check reported on sha by the combined status.
func (f *ForgejoClient) CommitStatuses(ctx context.Context, owner, repo, sha string) ([]CommitStatus, error) {
	var combined struct {
		Statuses []struct {
			Context   string `json:"context"`
			Status    string `json:"status"`
			State     string `json:"state"`
			TargetURL string `json:"target_url"`
		} `json:"statuses"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/commits/%s/status", owner, repo, sha), nil, &combined); err != nil {
		return nil, err
	}
	out := make([]CommitStatus, 0, len(combined.Statuses))
	for _, st := range combined.Statuses {
		state := strings.ToLower(st.Status)
		if state == "" {
			state = strings.ToLower(st.State)
		}
		out = append(out, CommitStatus{Context: st.Context, State: state, TargetURL: st.TargetURL})
	}
	return out, nil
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

type forgejoPR struct {
	Number    int       `json:"number"`
	Title     string    `json:"title"`
	HTMLURL   string    `json:"html_url"`
	State     string    `json:"state"`
	Merged    bool      `json:"merged"`
	Mergeable bool      `json:"mergeable"`
	CreatedAt time.Time `json:"created_at"`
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
		CreatedAt: p.CreatedAt,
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

// BranchExists reports whether branch exists in owner/repo.
func (f *ForgejoClient) BranchExists(ctx context.Context, owner, repo, branch string) (bool, error) {
	status, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/branches/%s", owner, repo, url.PathEscape(branch)), nil, nil)
	switch {
	case status == http.StatusOK:
		return true, nil
	case status == http.StatusNotFound:
		return false, nil
	}
	return false, err
}

// CanPush reports whether this client's account may push to owner/repo.
func (f *ForgejoClient) CanPush(ctx context.Context, owner, repo string) (bool, error) {
	var raw struct {
		Permissions struct {
			Push bool `json:"push"`
		} `json:"permissions"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s", owner, repo), nil, &raw); err != nil {
		return false, err
	}
	return raw.Permissions.Push, nil
}

// CommentPR adds a comment to pull request number (an issue comment).
// labelColor is the colour a label Vapula creates gets.
const labelColor = "#e4b400"

// LabelPR adds label to the PR. Forgejo and Gitea add labels by id, so the
// repository's label of that name is looked up, and created when missing.
func (f *ForgejoClient) LabelPR(ctx context.Context, owner, repo string, number int, label string) error {
	var labels []struct {
		ID   int64  `json:"id"`
		Name string `json:"name"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/labels?limit=200", owner, repo), nil, &labels); err != nil {
		return err
	}
	id := int64(0)
	for _, l := range labels {
		if strings.EqualFold(l.Name, label) {
			id = l.ID
			break
		}
	}
	if id == 0 {
		var made struct {
			ID int64 `json:"id"`
		}
		if _, err := f.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/labels", owner, repo),
			map[string]string{"name": label, "color": labelColor}, &made); err != nil {
			return err
		}
		id = made.ID
	}
	_, err := f.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/issues/%d/labels", owner, repo, number),
		map[string][]int64{"labels": {id}}, nil)
	return err
}

func (f *ForgejoClient) CommentPR(ctx context.Context, owner, repo string, number int, body string) error {
	_, err := f.doJSON(ctx, http.MethodPost, fmt.Sprintf("/repos/%s/%s/issues/%d/comments", owner, repo, number), map[string]string{"body": body}, nil)
	return err
}

// OpenPRs lists the open pull requests into base (the newest page).
func (f *ForgejoClient) OpenPRs(ctx context.Context, owner, repo, base string) ([]PullRequest, error) {
	var raw []forgejoPR
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/pulls?state=open&limit=50", owner, repo), nil, &raw); err != nil {
		return nil, err
	}
	return openPRsInto(raw, base), nil
}

// PushedSince reads the pull request's timeline, where the forge records each
// push ("pull_push") with its own time; a reopening counts too.
func (f *ForgejoClient) PushedSince(ctx context.Context, owner, repo string, pr PullRequest, since time.Time) (bool, error) {
	for page := 1; page <= 10; page++ {
		var raw []struct {
			Type      string    `json:"type"`
			CreatedAt time.Time `json:"created_at"`
		}
		// since leaves out what was last touched before it, so this stays short.
		path := fmt.Sprintf("/repos/%s/%s/issues/%d/timeline?since=%s&limit=50&page=%d",
			owner, repo, pr.Number, url.QueryEscape(since.UTC().Format(time.RFC3339)), page)
		if _, err := f.doJSON(ctx, http.MethodGet, path, nil, &raw); err != nil {
			return false, err
		}
		for _, e := range raw {
			if (e.Type == "pull_push" || e.Type == "reopen") && !e.CreatedAt.Before(since) {
				return true, nil
			}
		}
		if len(raw) == 0 {
			break
		}
	}
	return false, nil
}
