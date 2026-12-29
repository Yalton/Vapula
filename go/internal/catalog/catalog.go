// Package catalog is the workers' read-only view of the owner's forge
// repositories (vap-y6sk; a port of the retired Python catalog/server.py).
//
// Workers hold no credentials, so they cannot search the forge for reusable
// code themselves. vapulad holds a read-only token and answers a fixed set
// of GET routes, each mapped to one read-only forge call (Source). Nothing a
// worker sends is forwarded as a path, header or method, and neither the
// token nor an upstream error text appears in a response.
//
// Only repositories of the configured owners are served, and archived
// (retired) repositories are left out: /search drops them and every other
// route answers them exactly like a missing repository.
package catalog

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"vapula.dev/vapula/internal/adapters"
)

// Source is the forge the catalog reads; adapters.ForgejoCatalog is the
// Forgejo/Gitea one. Every method is a read.
type Source interface {
	// Search lists one owner's non-archived matches, newest first.
	Search(ctx context.Context, owner, text string, limit int) ([]adapters.CatalogRepo, error)
	Repo(ctx context.Context, fullName string) (adapters.CatalogRepo, error)
	Contents(ctx context.Context, fullName, ref string) ([]adapters.CatalogEntry, error)
	TreePage(ctx context.Context, fullName, ref string, page, perPage int) ([]string, bool, error)
	Raw(ctx context.Context, fullName, path, ref string) (adapters.CatalogBody, error)
	Archive(ctx context.Context, fullName, ref string) (adapters.CatalogBody, error)
}

var (
	repoPattern = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
	refPattern  = regexp.MustCompile(`^[A-Za-z0-9_./-]{1,200}$`)
)

// Limits are the catalog's size limits; DefaultLimits are the Python ones.
type Limits struct {
	Search  int   // repositories asked of the forge per search
	Tree    int   // paths a /tree answer lists
	File    int64 // bytes of a /file or /readme answer
	Archive int64 // bytes of an /archive answer
}

// DefaultLimits are the limits the Python catalog had.
func DefaultLimits() Limits {
	return Limits{Search: 20, Tree: 5000, File: 2 << 20, Archive: 100 << 20}
}

const (
	treePerPage = 1000
	// upstreamTimeout bounds one JSON read of the forge.
	upstreamTimeout = 60 * time.Second
	// archiveSlots is how many archives are fetched at once.
	archiveSlots = 2
)

// requestTimeout bounds a whole request; archiveTimeout an /archive one.
var (
	requestTimeout = 2 * time.Minute
	archiveTimeout = 10 * time.Minute
)

// Usage is the text GET / and GET /help answer.
const Usage = `Read-only catalog of the Gitea repositories the fleet can reuse.
GET /search?q=TEXT                     repositories matching TEXT in name or description
GET /readme?repo=OWNER/NAME            the repository's README
GET /tree?repo=OWNER/NAME[&ref=REF]    every file path at REF (default branch if omitted)
GET /file?repo=OWNER/NAME&path=P[&ref=REF]   one file's raw content
GET /archive?repo=OWNER/NAME[&ref=REF] the source as .tar.gz
`

// Handler serves the catalog routes.
type Handler struct {
	source     Source
	owners     map[string]bool
	ownerNames []string // sorted, lower case
	limits     Limits
	archives   chan struct{}
	// ArchiveWait is how long an /archive request waits for one of the
	// archiveSlots before it gets 503.
	ArchiveWait time.Duration
	// SpoolDir holds an archive while its size is checked ("" is the
	// system temp directory), so a large one is not kept in memory.
	SpoolDir string
	// Log receives one line per request; nil logs nothing.
	Log func(string)
}

// New builds the handler. With no owners there is no catalog: an empty list
// never means every repository the token can read.
func New(source Source, owners []string, limits Limits) (*Handler, error) {
	set := map[string]bool{}
	for _, o := range owners {
		if o = strings.ToLower(strings.TrimSpace(o)); o != "" {
			set[o] = true
		}
	}
	if len(set) == 0 {
		return nil, errors.New("catalog: no owners configured")
	}
	if source == nil {
		return nil, errors.New("catalog: no forge")
	}
	names := make([]string, 0, len(set))
	for o := range set {
		names = append(names, o)
	}
	sort.Strings(names)
	return &Handler{source: source, owners: set, ownerNames: names, limits: limits,
		archives: make(chan struct{}, archiveSlots), ArchiveWait: 5 * time.Second}, nil
}

type requestError struct {
	status int
	msg    string
}

func (e requestError) Error() string { return e.msg }

func badRequest(msg string) error { return requestError{http.StatusBadRequest, msg} }

// errNotServed is a repository outside the catalog, answered like a missing one.
var errNotServed = requestError{http.StatusNotFound, "not found"}

func (h *Handler) served(fullName string) bool {
	owner, _, _ := strings.Cut(fullName, "/")
	return h.owners[strings.ToLower(owner)]
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
	defer func() {
		if h.Log != nil {
			h.Log(fmt.Sprintf("catalog: %s %s %s %d", remoteHost(r.RemoteAddr), r.Method, r.URL.RequestURI(), rec.status))
		}
	}()
	if r.Method != http.MethodGet {
		rec.Header().Set("Allow", http.MethodGet)
		writeJSON(rec, http.StatusMethodNotAllowed, map[string]string{"error": "read-only: GET only"})
		return
	}
	limit := requestTimeout
	if r.URL.Path == "/archive" {
		limit = archiveTimeout
	}
	ctx, cancel := context.WithTimeout(r.Context(), limit)
	defer cancel()
	if err := h.route(rec, r.WithContext(ctx)); err != nil {
		writeError(rec, err)
	}
}

func (h *Handler) route(w http.ResponseWriter, r *http.Request) error {
	q := r.URL.Query()
	switch r.URL.Path {
	case "/", "/help":
		writeBody(w, http.StatusOK, []byte(Usage), "text/plain; charset=utf-8")
	case "/health":
		writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
	case "/search":
		found, err := h.search(r.Context(), q)
		if err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, found)
	case "/tree":
		repo, ref, err := h.repoRef(r.Context(), q)
		if err != nil {
			return err
		}
		t, err := h.tree(r.Context(), repo, ref)
		if err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, t)
	case "/readme", "/file":
		return h.file(w, r, q)
	case "/archive":
		repo, ref, err := h.repoRef(r.Context(), q)
		if err != nil {
			return err
		}
		release, err := h.archiveSlot(r.Context())
		if err != nil {
			return err
		}
		defer release()
		body, err := h.source.Archive(r.Context(), repo, ref)
		if err != nil {
			return err
		}
		return h.relay(w, body, h.limits.Archive, "application/gzip")
	default:
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "unknown route; GET / for usage"})
	}
	return nil
}

func (h *Handler) file(w http.ResponseWriter, r *http.Request, q url.Values) error {
	var path string
	if r.URL.Path == "/file" {
		p, err := filePath(q)
		if err != nil {
			return err
		}
		path = p
	}
	repo, ref, err := h.repoRef(r.Context(), q)
	if err != nil {
		return err
	}
	if path == "" {
		if path, err = h.readmePath(r.Context(), repo, ref); err != nil {
			return err
		}
	}
	body, err := h.source.Raw(r.Context(), repo, path, ref)
	if err != nil {
		return err
	}
	return h.relay(w, body, h.limits.File, "text/plain; charset=utf-8")
}

// repoRef checks the repo and ref parameters, then reads the repository: one
// outside the owners, archived, or now living under another owner is not
// served. An omitted ref is the default branch.
func (h *Handler) repoRef(ctx context.Context, q url.Values) (string, string, error) {
	repo := q.Get("repo")
	if !repoPattern.MatchString(repo) || strings.Contains(repo, "..") {
		return "", "", badRequest("repo must be OWNER/NAME")
	}
	ref := q.Get("ref")
	if ref != "" && (!refPattern.MatchString(ref) || strings.Contains(ref, "..")) {
		return "", "", badRequest("invalid ref")
	}
	if !h.served(repo) {
		return "", "", errNotServed
	}
	ctx, cancel := context.WithTimeout(ctx, upstreamTimeout)
	defer cancel()
	meta, err := h.source.Repo(ctx, repo)
	if err != nil {
		return "", "", err
	}
	if meta.Archived || (meta.FullName != "" && !h.served(meta.FullName)) {
		return "", "", errNotServed
	}
	if ref == "" {
		if ref = meta.DefaultBranch; ref == "" {
			return "", "", adapters.ErrCatalogResponse
		}
	}
	return repo, ref, nil
}

func filePath(q url.Values) (string, error) {
	path := strings.Trim(q.Get("path"), "/")
	if path == "" || len(path) > 500 || strings.Contains(path, `\`) {
		return "", badRequest("invalid path")
	}
	for _, part := range strings.Split(path, "/") {
		if part == ".." {
			return "", badRequest("invalid path")
		}
	}
	return path, nil
}

// SearchResult is one repository /search lists.
type SearchResult struct {
	Repo          string   `json:"repo"`
	Description   string   `json:"description"`
	Language      string   `json:"language"`
	Topics        []string `json:"topics"`
	Updated       string   `json:"updated"`
	DefaultBranch string   `json:"default_branch"`
	Archived      bool     `json:"archived"`
}

func (h *Handler) search(ctx context.Context, q url.Values) ([]SearchResult, error) {
	text := strings.TrimSpace(q.Get("q"))
	if text == "" || utf8.RuneCountInString(text) > 100 {
		return nil, badRequest("q is required (at most 100 characters)")
	}
	// Each owner is asked on its own, so other owners' matches cannot fill
	// the limit and hide the served ones.
	var found []adapters.CatalogRepo
	for _, owner := range h.ownerNames {
		octx, cancel := context.WithTimeout(ctx, upstreamTimeout)
		repos, err := h.source.Search(octx, owner, text, h.limits.Search)
		cancel()
		if err != nil {
			return nil, err
		}
		found = append(found, repos...)
	}
	sort.SliceStable(found, func(i, j int) bool { return newer(found[i].Updated, found[j].Updated) })
	out := []SearchResult{}
	for _, r := range found {
		if r.Archived || !h.served(r.FullName) {
			continue
		}
		if len(out) == h.limits.Search {
			break
		}
		topics := r.Topics
		if topics == nil {
			topics = []string{}
		}
		out = append(out, SearchResult{Repo: r.FullName, Description: r.Description, Language: r.Language,
			Topics: topics, Updated: r.Updated, DefaultBranch: r.DefaultBranch})
	}
	return out, nil
}

// newer reports whether forge time a is after b; unreadable times sort last.
func newer(a, b string) bool {
	ta, errA := time.Parse(time.RFC3339, a)
	tb, errB := time.Parse(time.RFC3339, b)
	if errA != nil || errB != nil {
		return errA == nil && errB != nil
	}
	return ta.After(tb)
}

// archiveSlot takes one of the archive slots, waiting at most ArchiveWait.
func (h *Handler) archiveSlot(ctx context.Context) (func(), error) {
	wait := time.NewTimer(h.ArchiveWait)
	defer wait.Stop()
	select {
	case h.archives <- struct{}{}:
		return func() { <-h.archives }, nil
	case <-wait.C:
		return nil, requestError{http.StatusServiceUnavailable, "busy: too many archives at once; try again"}
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (h *Handler) readmePath(ctx context.Context, repo, ref string) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, upstreamTimeout)
	defer cancel()
	entries, err := h.source.Contents(ctx, repo, ref)
	if err != nil {
		return "", err
	}
	var names []string
	for _, e := range entries {
		if e.Type == "file" && strings.HasPrefix(strings.ToLower(e.Name), "readme") {
			names = append(names, e.Name)
		}
	}
	if len(names) == 0 {
		return "", requestError{http.StatusNotFound, "no README"}
	}
	// README.md (any case) first, then by name.
	sort.Slice(names, func(i, j int) bool {
		ai, aj := strings.ToLower(names[i]) == "readme.md", strings.ToLower(names[j]) == "readme.md"
		if ai != aj {
			return ai
		}
		return names[i] < names[j]
	})
	return names[0], nil
}

// Tree is the /tree answer.
type Tree struct {
	Repo      string   `json:"repo"`
	Ref       string   `json:"ref"`
	Paths     []string `json:"paths"`
	Truncated bool     `json:"truncated"`
}

func (h *Handler) tree(ctx context.Context, repo, ref string) (Tree, error) {
	paths := []string{}
	lastTruncated := false
	for page := 1; len(paths) < h.limits.Tree; page++ {
		pctx, cancel := context.WithTimeout(ctx, upstreamTimeout)
		batch, truncated, err := h.source.TreePage(pctx, repo, ref, page, treePerPage)
		cancel()
		if err != nil {
			return Tree{}, err
		}
		paths = append(paths, batch...)
		lastTruncated = truncated && len(batch) > 0
		if !truncated || len(batch) == 0 {
			break
		}
	}
	// Stopping at the limit while the forge had more is truncated too.
	more := len(paths) > h.limits.Tree || (len(paths) >= h.limits.Tree && lastTruncated)
	if more {
		paths = paths[:h.limits.Tree]
	}
	return Tree{Repo: repo, Ref: ref, Paths: paths, Truncated: more}, nil
}

// writeError answers err with a fixed message: never an upstream body.
func writeError(w http.ResponseWriter, err error) {
	var re requestError
	var se *adapters.StatusError
	switch {
	case errors.As(err, &re):
		writeJSON(w, re.status, map[string]string{"error": re.msg})
	case errors.As(err, &se):
		// A repository the token cannot read looks the same as a missing one.
		if se.Code == http.StatusUnauthorized || se.Code == http.StatusForbidden || se.Code == http.StatusNotFound {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": "not found"})
			return
		}
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": fmt.Sprintf("gitea returned %d", se.Code)})
	default:
		writeJSON(w, http.StatusBadGateway, map[string]string{"error": "gitea unavailable (" + failureKind(err) + ")"})
	}
}

func failureKind(err error) string {
	var ne net.Error
	switch {
	case errors.Is(err, adapters.ErrCatalogResponse):
		return "bad response"
	case errors.Is(err, adapters.ErrCatalogRedirect):
		return "redirect refused"
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &ne) && ne.Timeout():
		return "timeout"
	default:
		return "connection"
	}
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", " ")
	_ = enc.Encode(v)
	writeBody(w, status, buf.Bytes(), "application/json")
}

func writeBody(w http.ResponseWriter, status int, body []byte, contentType string) {
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Length", fmt.Sprint(len(body)))
	w.WriteHeader(status)
	_, _ = w.Write(body)
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (s *statusRecorder) WriteHeader(code int) {
	s.status = code
	s.ResponseWriter.WriteHeader(code)
}

func remoteHost(addr string) string {
	if host, _, err := net.SplitHostPort(addr); err == nil {
		return host
	}
	return addr
}
