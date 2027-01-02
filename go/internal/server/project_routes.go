package server

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/projects"
	"vapula.dev/vapula/internal/store"
)

type projectRecord struct {
	ID              string                 `json:"id"`
	Repo            string                 `json:"repo"`
	Database        string                 `json:"database"`
	Epics           []string               `json:"epics"`
	Agent           string                 `json:"agent"`
	PastGate        string                 `json:"past_gate"`
	WeeklyBudgetPct *float64               `json:"weekly_budget_pct,omitempty"`
	DailyPacePct    *float64               `json:"daily_pace_pct,omitempty"`
	NeedsApproval   bool                   `json:"needs_approval"`
	Source          string                 `json:"source"`
	State           string                 `json:"state"`
	Labels          string                 `json:"labels"`
	LabelsFailed    []any                  `json:"labels_failed"`
	Writing         bool                   `json:"writing"`
	CreatedAt       string                 `json:"created_at"`
	UpdatedAt       string                 `json:"updated_at"`
	Brief           string                 `json:"brief,omitempty"`
	Breakdown       *projects.Breakdown    `json:"breakdown,omitempty"`
	PlanningThread  string                 `json:"planning_thread,omitempty"`
	Planning        *projects.PlanningChat `json:"planning,omitempty"`
	PlanBeads       map[string]string      `json:"plan_beads,omitempty"`
	PlanKept        []projects.PlanKept    `json:"plan_kept,omitempty"`
	PlanPending     bool                   `json:"plan_pending,omitempty"`
	Approved        bool                   `json:"approved,omitempty"`
	BeadPins        map[string]string      `json:"bead_pins,omitempty"`
}

type projectStore struct {
	path string
	mu   sync.Mutex
}

func (p *projectStore) load() []projectRecord {
	p.mu.Lock()
	defer p.mu.Unlock()
	raw, err := os.ReadFile(p.path)
	if err != nil {
		return []projectRecord{}
	}
	var out []projectRecord
	if err := json.Unmarshal(raw, &out); err != nil || out == nil {
		return []projectRecord{}
	}
	return out
}

func (p *projectStore) save(items []projectRecord) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if err := os.MkdirAll(filepath.Dir(p.path), 0o700); err != nil {
		return err
	}
	raw, err := json.MarshalIndent(items, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(p.path, append(raw, '\n'), 0o600)
}

func (s *Server) registerProjectRoutes() {
	ps := &projectStore{path: filepath.Join(s.cfg.StateDir, "projects.json")}
	projSvc := projects.Service{Beads: s.projectBeads}

	s.mux.Handle("GET /api/projects/repo", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		repo := strings.TrimSpace(r.URL.Query().Get("repo"))
		db := strings.TrimSpace(r.URL.Query().Get("database"))
		if db == "" && strings.Contains(repo, "/") {
			db = s.resolveBeadsDir(repo)
		}
		if db == "" && strings.Contains(repo, "/") {
			dbLabel := repoBaseName(repo)
			writeJSON(w, http.StatusOK, projects.RepoView{
				Repo:     repo,
				Database: &dbLabel,
				State:    "ok",
				View: &projects.ProjectView{
					State:         "empty",
					Epics:         []projects.ProjectEpic{},
					Beads:         []projects.ProjectBead{},
					Agents:        []string{},
					NeedsOwner:    []projects.ProjectBead{},
					Assumptions:   []projects.ProjectBead{},
					Finished:      []projects.ProjectEpic{},
					FinishedBeads: []projects.ProjectBead{},
					Totals:        map[string]int{"open": 0, "closed": 0, "deferred": 0},
					Complete:      false,
				},
			})
			return
		}
		rv := projSvc.BuildRepoView(r.Context(), repo, db)
		s.attachBeadRuns(r.Context(), rv.View)
		dropPlanOwned(rv.View, ps.load())
		writeJSON(w, http.StatusOK, rv)
	})))

	s.mux.Handle("POST /api/projects/plan", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.handlePlanProject(w, r, ps)
	})))
	s.registerProjectPlanRoutes(ps)

	s.mux.Handle("GET /api/projects", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		repo := strings.TrimSpace(r.URL.Query().Get("repo"))
		all := ps.load()
		filtered := make([]projectRecord, 0, len(all))
		for _, pr := range all {
			if repo == "" || pr.Repo == repo {
				filtered = append(filtered, pr)
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{"projects": filtered})
	})))

	s.mux.Handle("POST /api/projects", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Repo     string   `json:"repo"`
			Epics    []string `json:"epics"`
			Agent    string   `json:"agent"`
			PastGate string   `json:"past_usage_gate"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Repo == "" {
			writeError(w, r, http.StatusBadRequest, "repo is required", "repo", nil)
			return
		}
		if c := requestClient(r); c.scoped() {
			agent := body.Agent
			if agent == "" {
				agent = "local"
			}
			if !c.allowsRepo(body.Repo) || !c.allowsContact(agent) {
				writeError(w, r, http.StatusForbidden, "this token may not hand off "+body.Repo+" to agent "+agent, "repo", nil)
				return
			}
		}
		if !ownerOnlyFields(w, r, requestClient(r), &body.PastGate, "") {
			return
		}
		if body.Epics == nil {
			body.Epics = []string{}
		}
		db := s.resolveBeadsDir(body.Repo)
		if db == "" {
			if err := s.missingServerFolder(body.Repo); err != nil {
				writeError(w, r, http.StatusBadGateway, err.Error(), "repo", nil)
				return
			}
			db = repoBaseName(body.Repo)
		}
		now := time.Now().UTC().Format(time.RFC3339)
		buf := make([]byte, 5)
		_, _ = rand.Read(buf)
		pr := projectRecord{
			ID:           "proj-" + hex.EncodeToString(buf),
			Repo:         body.Repo,
			Database:     db,
			Epics:        body.Epics,
			Agent:        body.Agent,
			PastGate:     body.PastGate,
			Source:       "epics",
			State:        "active",
			Labels:       "applied",
			LabelsFailed: []any{},
			CreatedAt:    now,
			UpdatedAt:    now,
		}
		items := append(ps.load(), pr)
		if err := ps.save(items); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"project": pr})
	})))

	s.mux.Handle("POST /api/projects/{id}/release", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.updateProject(w, r, ps, func(pr *projectRecord) { pr.State = "released" })
	})))

	s.mux.Handle("POST /api/projects/{id}/handoff", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Agent string `json:"agent"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		s.updateProject(w, r, ps, func(pr *projectRecord) { pr.Agent = body.Agent })
	})))

	s.registerProjectBeadRoutes(ps)

	s.mux.Handle("PUT /api/projects/{id}/usage-gate", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			PastGate string `json:"past_usage_gate"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		s.updateProject(w, r, ps, func(pr *projectRecord) { pr.PastGate = body.PastGate })
	})))

	s.mux.Handle("DELETE /api/projects/{id}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		all := ps.load()
		next := make([]projectRecord, 0, len(all))
		for _, pr := range all {
			if pr.ID != id {
				next = append(next, pr)
			}
		}
		_ = ps.save(next)
		writeJSON(w, http.StatusOK, map[string]any{})
	})))
}

func (s *Server) handlePlanProject(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	var body struct {
		Repo     string `json:"repo"`
		Agent    string `json:"agent"`
		Kind     string `json:"kind"`
		Text     string `json:"text"`
		PastGate string `json:"past_usage_gate"`
		Approval bool   `json:"approval"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || strings.TrimSpace(body.Text) == "" {
		writeError(w, r, http.StatusBadRequest, "text is required", "text", nil)
		return
	}
	if body.PastGate == "" {
		body.PastGate = "inherit"
	}
	if body.Kind == "" {
		body.Kind = "spec"
	}
	repoName := strings.TrimSpace(body.Repo)
	if repoName == "" || !strings.Contains(repoName, "/") || s.forge != nil {
		if resolvedRepo, _, err := s.ensureRepo(r.Context(), repoName, body.Text); err == nil && resolvedRepo != "" {
			repoName = resolvedRepo
		} else if repoName == "" {
			writeError(w, r, http.StatusBadGateway, "create repository failed: "+err.Error(), "repo", nil)
			return
		}
	}
	db := s.resolveBeadsDir(repoName)
	if db == "" {
		if initDir, err := s.ensureBeadsWorkspace(r.Context(), repoName); err == nil {
			db = initDir
		} else if s.missingServerFolder(repoName) != nil {
			writeError(w, r, http.StatusBadGateway, err.Error(), "repo", nil)
			return
		} else {
			db = repoBaseName(repoName)
		}
	}
	body.Repo = repoName
	now := time.Now().UTC().Format(time.RFC3339)
	buf := make([]byte, 5)
	_, _ = rand.Read(buf)
	projID := "proj-" + hex.EncodeToString(buf)
	planThread := "plan-" + projID
	brief := strings.TrimSpace(body.Text)
	pr := projectRecord{
		ID:             projID,
		Repo:           body.Repo,
		Database:       db,
		Epics:          []string{},
		Agent:          body.Agent,
		PastGate:       body.PastGate,
		NeedsApproval:  body.Approval,
		Source:         body.Kind,
		State:          "planning",
		Labels:         "pending",
		LabelsFailed:   []any{},
		CreatedAt:      now,
		UpdatedAt:      now,
		Brief:          brief,
		PlanningThread: planThread,
		Planning: &projects.PlanningChat{
			ThreadID: planThread,
			State:    "planning",
			Messages: []projects.PlanningMessage{
				{Role: "owner", Text: brief, At: now},
			},
		},
	}
	items := append(ps.load(), pr)
	_ = ps.save(items)
	go s.runProjectPlanTurn(ps, projID)
	writeJSON(w, http.StatusOK, map[string]any{"project": pr})
}

func (s *Server) updateProject(w http.ResponseWriter, r *http.Request, ps *projectStore, mutate func(*projectRecord)) {
	id := r.PathValue("id")
	all := ps.load()
	for i := range all {
		if all[i].ID == id {
			mutate(&all[i])
			all[i].UpdatedAt = time.Now().UTC().Format(time.RFC3339)
			_ = ps.save(all)
			writeJSON(w, http.StatusOK, map[string]any{"project": all[i]})
			return
		}
	}
	writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
}

// EnrolledProjectRepos returns active project repos plus auto-discovered Forgejo
// beads workspaces (MarkedOnly=true) for the direct intake.Watcher loop.
func (s *Server) EnrolledProjectRepos() []intake.EnrolledRepo {
	ps := &projectStore{path: filepath.Join(s.cfg.StateDir, "projects.json")}
	all := ps.load()
	seen := make(map[string]bool, len(all))
	out := make([]intake.EnrolledRepo, 0, len(all)+16)
	for _, pr := range all {
		if pr.State != "active" || pr.Repo == "" {
			continue
		}
		agent := pr.Agent
		if agent == "" {
			agent = "local"
		}
		db := pr.Database
		if db == "" || !filepath.IsAbs(db) {
			if resolved := s.resolveBeadsDir(pr.Repo); resolved != "" {
				db = resolved
			}
		}
		if len(pr.Epics) == 0 {
			seen[strings.ToLower(pr.Repo)] = true
		}
		fleet := s.declaredFleet(pr.Repo)
		out = append(out, intake.EnrolledRepo{
			Repo:          pr.Repo,
			Database:      db,
			DefaultAgent:  agent,
			Epics:         pr.Epics,
			NoJourneyWalk: fleet.noWalk,
			FleetUnread:   fleet.unread,
		})
	}
	for _, disc := range discoverBeadsRepos(s.cfg.ForgeURL, s.forgeToken, s.githubToken) {
		if seen[strings.ToLower(disc.Repo)] {
			continue
		}
		disc.DefaultAgent = s.configuredAgent(disc.DefaultAgent)
		seen[strings.ToLower(disc.Repo)] = true
		out = append(out, disc)
	}
	return s.projectStates.filter(out)
}

func discoverBeadsRepos(forgeURL, forgeToken, githubToken string) []intake.EnrolledRepo {
	if (forgeURL == "" || forgeToken == "") && githubToken == "" {
		return nil
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return nil
	}
	root := filepath.Join(home, "agent-fleet", "beads")
	entries, err := os.ReadDir(root)
	if err != nil {
		return nil
	}
	byNorm := make(map[string]string)
	byDatabase := make(map[string]string) // dolt_database -> stub dir
	for _, e := range entries {
		if !e.IsDir() || !strings.HasPrefix(e.Name(), "server-") {
			continue
		}
		dir := filepath.Join(root, e.Name())
		if st, err := os.Stat(filepath.Join(dir, ".beads")); err != nil || !st.IsDir() {
			continue
		}
		key := normRepoKey(strings.TrimPrefix(e.Name(), "server-"))
		byNorm[key] = dir
		if db := stubDatabase(dir); db != "" {
			byDatabase[db] = dir
		}
	}
	if len(byNorm) == 0 {
		return nil
	}
	client := &http.Client{Timeout: 8 * time.Second}
	var out []intake.EnrolledRepo
	matched := make(map[string]bool)
	if forgeURL != "" && forgeToken != "" {
		for page := 1; page <= 20; page++ {
			u := fmt.Sprintf("%s/api/v1/repos/search?limit=50&page=%d", strings.TrimRight(forgeURL, "/"), page)
			req, err := http.NewRequest(http.MethodGet, u, nil)
			if err != nil {
				break
			}
			req.Header.Set("Authorization", "token "+forgeToken)
			resp, err := client.Do(req)
			if err != nil || resp.StatusCode != http.StatusOK {
				if resp != nil {
					resp.Body.Close()
				}
				break
			}
			var payload struct {
				Data []struct {
					FullName      string `json:"full_name"`
					Name          string `json:"name"`
					Archived      bool   `json:"archived"`
					UpdatedAt     string `json:"updated_at"`
					DefaultBranch string `json:"default_branch"`
				} `json:"data"`
			}
			err = json.NewDecoder(resp.Body).Decode(&payload)
			resp.Body.Close()
			if err != nil || len(payload.Data) == 0 {
				break
			}
			for _, r := range payload.Data {
				if r.Archived || strings.HasPrefix(strings.ToLower(r.FullName), "archive/") {
					continue
				}
				key := normRepoKey(r.Name)
				info := forgeRepoInfos.get(client, forgeURL, forgeToken, r.FullName, r.DefaultBranch, r.UpdatedAt)
				// .fleet.json beads.database names the database (docs/beads.md
				// step 6); the repo-name match is the fallback for repos
				// without one.
				dir, ok := byDatabase[info.database]
				if !ok && info.database != "" {
					// A declared database with no stub yet gets one, so a repository
					// needs no hand-made folder on the host (vap-yk2y.1). It wins
					// over a stub that only matches the repository's name.
					if made := beadsDirForDatabase(root, info.database, info.database); made != "" && stubDatabase(made) == info.database {
						dir, ok = made, true
						byDatabase[info.database] = made
						if normRepoKey(info.database) == key {
							byNorm[key] = made
						}
					}
				}
				if !ok {
					dir, ok = byNorm[key]
				}
				if ok {
					matched[key] = true
					out = append(out, intake.EnrolledRepo{
						Repo:          r.FullName,
						Database:      dir,
						DefaultAgent:  fleetTierAgent(info.fleet),
						Ladder:        fleetLadder(info.fleet),
						NoJourneyWalk: fleetNoJourneyWalk(info.fleet),
						FleetUnread:   info.unread,
						MarkedOnly:    true,
						RootEntries:   info.roots,
						OwnsDatabase:  byNorm[key] == dir,
					})
				}
			}
			if len(payload.Data) < 50 {
				break
			}
		}
	}
	if githubToken != "" {
		out = append(out, discoverGitHubBeadsRepos(client, githubToken, byNorm, matched)...)
	}
	return out
}

func discoverGitHubBeadsRepos(client *http.Client, githubToken string, byNorm map[string]string, matched map[string]bool) []intake.EnrolledRepo {
	var out []intake.EnrolledRepo
	for page := 1; page <= 10; page++ {
		u := fmt.Sprintf("https://api.github.com/user/repos?per_page=100&page=%d", page)
		req, err := http.NewRequest(http.MethodGet, u, nil)
		if err != nil {
			break
		}
		req.Header.Set("Accept", "application/vnd.github+json")
		req.Header.Set("Authorization", "Bearer "+githubToken)
		resp, err := client.Do(req)
		if err != nil || resp.StatusCode != http.StatusOK {
			if resp != nil {
				resp.Body.Close()
			}
			break
		}
		var repos []struct {
			FullName string `json:"full_name"`
			Name     string `json:"name"`
			Archived bool   `json:"archived"`
		}
		err = json.NewDecoder(resp.Body).Decode(&repos)
		resp.Body.Close()
		if err != nil || len(repos) == 0 {
			break
		}
		for _, r := range repos {
			if r.Archived {
				continue
			}
			key := normRepoKey(r.Name)
			if matched[key] {
				continue
			}
			if dir, ok := byNorm[key]; ok {
				matched[key] = true
				out = append(out, intake.EnrolledRepo{
					Repo:       "github.com/" + r.FullName,
					Database:   dir,
					MarkedOnly: true,
				})
			}
		}
		if len(repos) < 100 {
			break
		}
	}
	return out
}

func repoBaseName(repo string) string {
	trimmed := strings.Trim(strings.TrimSpace(repo), "/")
	if idx := strings.LastIndex(trimmed, "/"); idx >= 0 {
		return trimmed[idx+1:]
	}
	return trimmed
}

func normRepoKey(s string) string {
	s = strings.ToLower(strings.TrimSpace(s))
	s = strings.ReplaceAll(s, "-", "_")
	return s
}

// BeadsDirFor is the beads database enrolled with Vapula for repo ("" when
// none), following the database the repository's .fleet.json names, as the
// project routes do. The scheduler settles and claims a direct job's named
// bead there: a repository whose database is not named after it (agents/Vapula
// uses server-vap) is found too.
func (s *Server) BeadsDirFor(repo string) string { return s.resolveBeadsDir(repo) }

func resolveBeadsDir(repo string) string {
	return resolveBeadsDirDeclared(repo, nil)
}

// resolveBeadsDir is resolveBeadsDir that also follows the database a repository's
// .fleet.json names (vap-1y7r).
func (s *Server) resolveBeadsDir(repo string) string {
	return resolveBeadsDirDeclared(repo, s.declaredBeadsDatabase)
}

// resolveBeadsDirDeclared finds repo's beads stub. declared, when not nil, returns the
// database the repository's .fleet.json names (beads.database), or "". A declared
// database is resolved first; the stubs named after the repository count only when
// nothing is declared, so a repository whose database is not named after it is found
// without a stub made by hand, and a stale name-based stub never shadows it.
func resolveBeadsDirDeclared(repo string, declared func(repo string) string) string {
	trimmed := strings.TrimSpace(repo)
	if strings.HasPrefix(strings.ToLower(trimmed), "github.com/") {
		trimmed = trimmed[len("github.com/"):]
	}
	owner, name, ok := strings.Cut(trimmed, "/")
	if !ok || name == "" {
		return ""
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return name
	}
	root := filepath.Join(home, "agent-fleet", "beads")
	// The declared database wins over a stub named after the repository: a
	// leftover <owner>-<name> stub would otherwise take beads intake never
	// reads (vap-aabg).
	if declared != nil && !strings.HasPrefix(strings.ToLower(strings.TrimSpace(repo)), "github.com/") {
		if db := declared(owner + "/" + name); db != "" {
			if dir := stubForDatabase(root, db); dir != "" {
				return dir
			}
			if dir := beadsDirForDatabase(root, name, db); dir != "" {
				return dir
			}
		}
	}
	candidates := []string{
		owner + "-" + name,
		"server-" + name,
		"server-" + strings.ReplaceAll(name, "-", "_"),
	}
	for _, c := range candidates {
		p := filepath.Join(root, c)
		if st, err := os.Stat(filepath.Join(p, ".beads")); err == nil && st.IsDir() {
			return p
		}
	}
	want := normRepoKey(name)
	if entries, err := os.ReadDir(root); err == nil {
		for _, e := range entries {
			if !e.IsDir() {
				continue
			}
			n := strings.TrimPrefix(e.Name(), "server-")
			if normRepoKey(n) == want {
				p := filepath.Join(root, e.Name())
				if st, err := os.Stat(filepath.Join(p, ".beads")); err == nil && st.IsDir() {
					return p
				}
			}
		}
	}
	return beadsDirFromServer(root, name)
}

// attachBeadRuns gives each bead that has run its thread, so clicking the
// bead in Projects opens its agent chat (vap-ziio). The shape matches
// ProjectBead.ticket in controller/vapula-ui/src/api.ts; live is set while
// the run is going.
func (s *Server) attachBeadRuns(ctx context.Context, view *projects.ProjectView) {
	if view == nil {
		return
	}
	for _, list := range [][]projects.ProjectBead{view.Beads, view.NeedsOwner, view.Assumptions, view.FinishedBeads} {
		for i := range list {
			th, err := s.store.GetThread(ctx, store.BeadThreadID(list[i].ID))
			if err != nil || th == nil {
				continue
			}
			ticket := map[string]any{"thread_id": th.ID, "contact": th.Contact, "state": th.State, "live": nil}
			if th.State == "running" {
				ticket["live"] = map[string]any{"thread_id": th.ID, "contact": th.Contact}
			}
			list[i].Ticket = ticket
		}
	}
}

// configuredAgent returns id when settings has an agent with that ID that is
// not archived, and "" (the local agent) otherwise, so a repository's tier
// never sends work to an agent that does not exist.
func (s *Server) configuredAgent(id string) string {
	if id == "" {
		return ""
	}
	cfg, err := s.settings.Load()
	if err != nil {
		return ""
	}
	for _, a := range cfg.Agents {
		if a.ID == id && !a.Archived {
			return id
		}
	}
	return ""
}
