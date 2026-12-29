package adapters

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

// CatalogRepo is what the worker catalog reads about one repository.
type CatalogRepo struct {
	FullName      string   `json:"full_name"`
	Description   string   `json:"description"`
	Language      string   `json:"language"`
	Topics        []string `json:"topics"`
	Updated       string   `json:"updated_at"`
	DefaultBranch string   `json:"default_branch"`
	Archived      bool     `json:"archived"`
}

// CatalogEntry is one item of a repository directory listing.
type CatalogEntry struct {
	Name string `json:"name"`
	Type string `json:"type"` // "file", "dir", ...
}

// CatalogBody is an open upstream body; Length is -1 when the forge sent none.
type CatalogBody struct {
	io.ReadCloser
	Length int64
}

// ErrCatalogResponse is a forge answer the catalog could not read.
var ErrCatalogResponse = errors.New("unreadable forge response")

// ForgejoCatalog reads a Forgejo or Gitea API for the worker catalog
// (internal/catalog) with a read-only token. It only ever sends GET.
type ForgejoCatalog struct {
	baseURL string
	token   string
	client  *http.Client
	mu      sync.Mutex
	ownerID map[string]int64 // owner name (lower case) -> forge id, read once
}

// ErrCatalogRedirect is a forge redirect the catalog would not follow.
var ErrCatalogRedirect = errors.New("forge redirect refused")

// catalogJSONLimit bounds a JSON answer the catalog decodes (2 MiB, as the
// Python catalog read).
const catalogJSONLimit = 2 << 20

// NewForgejoCatalog builds the catalog's forge reader. The client has no
// overall timeout, so a large archive is not cut off; callers bound each
// call with their context.
func NewForgejoCatalog(baseURL, token string) *ForgejoCatalog {
	client := NewHTTPClient(time.Minute)
	client.Timeout = 0
	f := &ForgejoCatalog{baseURL: strings.TrimRight(baseURL, "/"), token: strings.TrimSpace(token), client: client,
		ownerID: map[string]int64{}}
	client.CheckRedirect = f.checkRedirect
	return f
}

// checkRedirect follows a redirect only within the repository the request
// was for: the same scheme and host as the forge, and a path under
// /api/v1/repos/<owner>/<name>/ (any case). The token goes with a redirect
// on the same host, so one elsewhere, or to another repository, would
// skip the catalog's owner and archived checks.
func (f *ForgejoCatalog) checkRedirect(req *http.Request, via []*http.Request) error {
	base, err := url.Parse(f.baseURL)
	if err != nil || len(via) >= 5 || !strings.EqualFold(req.URL.Scheme, base.Scheme) || !strings.EqualFold(req.URL.Host, base.Host) {
		return ErrCatalogRedirect
	}
	prefix := strings.ToLower(strings.TrimRight(base.EscapedPath(), "/") + "/api/v1/repos/")
	from := strings.ToLower(via[0].URL.EscapedPath())
	if !strings.HasPrefix(from, prefix) {
		return ErrCatalogRedirect
	}
	parts := strings.SplitN(from[len(prefix):], "/", 3)
	if len(parts) < 2 || parts[0] == "" || parts[1] == "" {
		return ErrCatalogRedirect
	}
	if !strings.HasPrefix(strings.ToLower(req.URL.EscapedPath()), prefix+parts[0]+"/"+parts[1]+"/") {
		return ErrCatalogRedirect
	}
	return nil
}

func (f *ForgejoCatalog) get(ctx context.Context, path string, query url.Values) (*http.Response, error) {
	u := f.baseURL + "/api/v1" + path
	if len(query) > 0 {
		u += "?" + query.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/json")
	if f.token != "" {
		req.Header.Set("Authorization", "token "+f.token)
	}
	resp, err := f.client.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		resp.Body.Close()
		return nil, newStatusError("forgejo", http.MethodGet, path, resp.StatusCode, msg)
	}
	return resp, nil
}

func (f *ForgejoCatalog) getJSON(ctx context.Context, path string, query url.Values, out any) error {
	resp, err := f.get(ctx, path, query)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if json.NewDecoder(io.LimitReader(resp.Body, catalogJSONLimit)).Decode(out) != nil {
		return ErrCatalogResponse
	}
	return nil
}

// Search returns at most limit non-archived repositories of owner whose
// name or description matches text, most recently updated first. An owner
// the forge does not know has none.
func (f *ForgejoCatalog) Search(ctx context.Context, owner, text string, limit int) ([]CatalogRepo, error) {
	id, err := f.ownerIDOf(ctx, owner)
	if err != nil || id == 0 {
		return nil, err
	}
	var found struct {
		Data []CatalogRepo `json:"data"`
	}
	q := url.Values{"q": {text}, "includeDesc": {"true"}, "limit": {strconv.Itoa(limit)}, "uid": {strconv.FormatInt(id, 10)},
		"exclusive": {"true"}, "sort": {"updated"}, "order": {"desc"}, "archived": {"false"}}
	if err := f.getJSON(ctx, "/repos/search", q, &found); err != nil {
		return nil, err
	}
	return found.Data, nil
}

// ownerIDOf is the forge id of a user or organisation, read once; 0 for one
// the forge does not know.
func (f *ForgejoCatalog) ownerIDOf(ctx context.Context, owner string) (int64, error) {
	key := strings.ToLower(owner)
	f.mu.Lock()
	id, ok := f.ownerID[key]
	f.mu.Unlock()
	if ok {
		return id, nil
	}
	var who struct {
		ID int64 `json:"id"`
	}
	err := f.getJSON(ctx, "/users/"+url.PathEscape(owner), nil, &who)
	var se *StatusError
	if errors.As(err, &se) && se.Code == http.StatusNotFound {
		err = f.getJSON(ctx, "/orgs/"+url.PathEscape(owner), nil, &who)
		if errors.As(err, &se) && se.Code == http.StatusNotFound {
			who.ID, err = 0, nil
		}
	}
	if err != nil {
		return 0, err
	}
	f.mu.Lock()
	f.ownerID[key] = who.ID
	f.mu.Unlock()
	return who.ID, nil
}

// Repo reads one repository; fullName is OWNER/NAME, already validated.
func (f *ForgejoCatalog) Repo(ctx context.Context, fullName string) (CatalogRepo, error) {
	var repo CatalogRepo
	if err := f.getJSON(ctx, "/repos/"+fullName, nil, &repo); err != nil {
		return CatalogRepo{}, err
	}
	return repo, nil
}

// Contents lists the repository's top directory at ref.
func (f *ForgejoCatalog) Contents(ctx context.Context, fullName, ref string) ([]CatalogEntry, error) {
	var entries []CatalogEntry
	if err := f.getJSON(ctx, "/repos/"+fullName+"/contents", url.Values{"ref": {ref}}, &entries); err != nil {
		return nil, err
	}
	return entries, nil
}

// TreePage returns the file paths on one page of the recursive tree at ref,
// and whether the forge truncated the tree.
func (f *ForgejoCatalog) TreePage(ctx context.Context, fullName, ref string, page, perPage int) ([]string, bool, error) {
	var found struct {
		Tree []struct {
			Path string `json:"path"`
			Type string `json:"type"`
		} `json:"tree"`
		Truncated bool `json:"truncated"`
	}
	q := url.Values{"recursive": {"true"}, "per_page": {strconv.Itoa(perPage)}, "page": {strconv.Itoa(page)}}
	if err := f.getJSON(ctx, "/repos/"+fullName+"/git/trees/"+url.PathEscape(ref), q, &found); err != nil {
		return nil, false, err
	}
	var paths []string
	for _, e := range found.Tree {
		if e.Type == "blob" {
			paths = append(paths, e.Path)
		}
	}
	return paths, found.Truncated, nil
}

// Raw opens one file's content at ref.
func (f *ForgejoCatalog) Raw(ctx context.Context, fullName, path, ref string) (CatalogBody, error) {
	parts := strings.Split(path, "/")
	for i, p := range parts {
		parts[i] = url.PathEscape(p)
	}
	return f.body(ctx, "/repos/"+fullName+"/raw/"+strings.Join(parts, "/"), url.Values{"ref": {ref}})
}

// Archive opens the source at ref as .tar.gz.
func (f *ForgejoCatalog) Archive(ctx context.Context, fullName, ref string) (CatalogBody, error) {
	return f.body(ctx, "/repos/"+fullName+"/archive/"+url.PathEscape(ref)+".tar.gz", nil)
}

func (f *ForgejoCatalog) body(ctx context.Context, path string, query url.Values) (CatalogBody, error) {
	resp, err := f.get(ctx, path, query)
	if err != nil {
		return CatalogBody{}, err
	}
	return CatalogBody{ReadCloser: resp.Body, Length: resp.ContentLength}, nil
}
