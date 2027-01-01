package server

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

func (s *Server) registerRepoResolveRoute() {
	s.mux.Handle("GET /api/repositories/resolve", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := strings.TrimSpace(r.URL.Query().Get("q"))
		if q == "" {
			writeJSON(w, http.StatusOK, map[string]any{"matches": []string{}, "create_target": nil})
			return
		}
		var matches []string
		for _, er := range s.EnrolledProjectRepos() {
			if strings.Contains(strings.ToLower(er.Repo), strings.ToLower(q)) {
				matches = append(matches, er.Repo)
			}
		}
		if matches == nil {
			matches = []string{}
		}
		var createTarget any
		if len(matches) == 0 {
			if slug := slugifyRepoName(q); slug != "" {
				createTarget = slug
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"matches":       matches,
			"create_target": createTarget,
		})
	})))
}

// ensureRepo resolves repoInput ("owner/name", "name", or "" for greenfield)
// and creates a private Forgejo repository when it does not already exist.
func (s *Server) ensureRepo(ctx context.Context, repoInput, description string) (string, bool, error) {
	trimmed := strings.TrimSpace(repoInput)
	var owner, name string
	if trimmed == "" {
		name = slugifyRepoName(description)
		if name == "" {
			name = "project-" + time.Now().UTC().Format("20060102-1504")
		}
	} else if strings.Contains(trimmed, "/") {
		o, n, _ := strings.Cut(trimmed, "/")
		owner, name = strings.TrimSpace(o), strings.TrimSpace(n)
	} else {
		name = slugifyRepoName(trimmed)
	}
	if name == "" {
		return "", false, fmt.Errorf("could not derive repository name")
	}

	if s.forge != nil && owner != "" {
		if meta, err := s.forge.GetRepo(ctx, owner, name); err == nil && meta.FullName != "" {
			return meta.FullName, false, nil
		}
	}
	if s.forge == nil {
		if owner != "" {
			return owner + "/" + name, false, nil
		}
		return "", false, fmt.Errorf("forge not configured")
	}
	creator, ok := s.forge.(adapters.RepoCreator)
	if !ok {
		if owner != "" {
			return owner + "/" + name, false, nil
		}
		return "", false, fmt.Errorf("configured forge does not support creating repositories")
	}
	shortDesc := strings.TrimSpace(strings.Split(description, "\n")[0])
	if len(shortDesc) > 120 {
		shortDesc = shortDesc[:120]
	}
	meta, err := creator.CreateRepo(ctx, owner, name, shortDesc, true)
	if err != nil {
		return "", false, err
	}
	return meta.FullName, true, nil
}

// ensureBeadsWorkspace returns the beads directory for fullRepo, initializing
// ~/agent-fleet/beads/server-<name> via `bd init` if it does not exist yet,
// unless the shared server should hold it (missingServerFolder).
func (s *Server) ensureBeadsWorkspace(ctx context.Context, fullRepo string) (string, error) {
	if existing := s.resolveBeadsDir(fullRepo); existing != "" {
		return existing, nil
	}
	if err := s.missingServerFolder(fullRepo); err != nil {
		return "", err
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return "", fmt.Errorf("cannot resolve home directory for beads workspace")
	}
	name := repoBaseName(fullRepo)
	if name == "" {
		return "", fmt.Errorf("invalid repository %q", fullRepo)
	}
	dir := filepath.Join(home, "agent-fleet", "beads", "server-"+name)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", fmt.Errorf("create beads dir: %w", err)
	}
	if st, err := os.Stat(filepath.Join(dir, ".beads")); err == nil && st.IsDir() {
		return dir, nil
	}
	prefix := slugifyRepoName(name)
	if len(prefix) > 16 {
		prefix = prefix[:16]
	}
	cmd := adapters.BDCommand(ctx, "", dir, "init", "--prefix", prefix, "--quiet")
	if out, err := cmd.CombinedOutput(); err != nil {
		return "", fmt.Errorf("bd init in %s: %w: %s", dir, err, strings.TrimSpace(string(out)))
	}
	return dir, nil
}

// missingServerFolder is why a repository with no beads folder must not get a
// local database: the configured shared server has a database for it, or that
// could not be found out. nil without a server, or with no database for it.
func (s *Server) missingServerFolder(repo string) error {
	home, err := os.UserHomeDir()
	if err != nil || adapters.BeadsServerHost() == "" {
		return nil
	}
	var dbs []string // a server that answers lists its system databases
	if template := serverStubTemplate(filepath.Join(home, "agent-fleet", "beads")); template != "" {
		dbs = serverDatabases(template)
	}
	declared := s.declaredFleet(repo)
	if len(dbs) == 0 || declared.unread {
		return fmt.Errorf("no beads folder for %s, and the shared beads server's databases "+
			"or the repository's .fleet.json could not be read", repo)
	}
	for _, db := range dbs {
		if db == declared.db || normRepoKey(db) == normRepoKey(repoBaseName(repo)) {
			return fmt.Errorf("no beads folder for %s: the shared beads server has database %s, "+
				"but its folder could not be made (see the log)", repo, db)
		}
	}
	return nil
}

func slugifyRepoName(text string) string {
	firstLine := strings.TrimSpace(strings.Split(text, "\n")[0])
	var b strings.Builder
	lastDash := false
	for _, r := range strings.ToLower(firstLine) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
			lastDash = false
		} else if !lastDash && b.Len() > 0 {
			b.WriteByte('-')
			lastDash = true
		}
		if b.Len() >= 36 {
			break
		}
	}
	return strings.Trim(b.String(), "-")
}
