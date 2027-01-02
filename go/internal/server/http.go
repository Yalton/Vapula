package server

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

// Server serves the Vapula HTTP/SSE API and the React Web UI bundle.
type Server struct {
	// submitMu makes a scoped client's open-job count and its submission
	// one step, so concurrent submissions cannot pass max_open_jobs.
	submitMu sync.Mutex
	// largeMu makes the large-job budget check and count one step for
	// MCP submits (large_budget.go); the REST submit holds submitMu.
	largeMu   sync.Mutex
	cfg       config.Config
	vapulaCfg hostconfig.VapulaConfig
	// loginGuesses limits wrong passwords at POST /login (login_limit.go).
	loginGuesses *loginLimiter
	coordV1      *coordV1State // the coordination principals and sessions, so Settings can revoke one
	store        *store.Store
	settings     *SettingsStore
	auth         *AuthManager
	hub          *SSEHub
	sessions     *harnesses.SessionRegistry
	jobStops     JobStopper
	releaser     ThreadReleaser
	forge        adapters.Forge
	// followUpBeads files reviewer follow-up beads (follow_ups.go); nil
	// means the bd CLI. Tests set a fake.
	followUpBeads adapters.BeadCreator
	// faultBeads files agent fault beads (agent_faults.go); nil means the
	// bd CLI. Tests set a fake.
	faultBeads faultBeads
	// faultFiling makes looking for a fault's bead and filing it one step, so
	// jobs that meet one outage together file one.
	faultFiling sync.Mutex
	// signInAlerts remembers which signed-out providers were paged
	// (signin_alerts.go).
	signInAlerts signInAlerts
	// ownerAlert pages the owner (SetOwnerAlert); nil pages nothing.
	ownerAlert OwnerAlerter
	// stopped are the background watches that panicked (watches.go).
	stopped stoppedWatches
	// faultWatch remembers which causes of waiting fault beads the owner
	// was told about (fault_watch.go).
	faultWatch  faultWatch
	computePool *computePoolState // for WatchPower
	// defaultBranch remembers, per watched repository, the head already
	// handled there — filed or noted red, or green noted (default_branch_watch.go).
	defaultBranch defaultBranchWatch
	forgeToken    string
	githubToken   string
	mux           *http.ServeMux
	// limits are the limits vapulad loaded (WithLimits); nil in tests.
	limits *config.LoadedLimits
	// broker is the credential broker's admin socket, which lists the
	// vendors' models.
	broker harnesses.BrokerAdminClient
	// coordBeads runs bd for the coordination Beads routes, in the stubs
	// under coordBeadsRoot (~/agent-fleet/beads when ""); tests set both.
	coordBeads     adapters.CLIBeadsClient
	coordBeadsRoot string
	// projectBeads runs bd for the Projects page's reads and writes; the bd
	// on PATH unless a test sets Bin.
	projectBeads adapters.CLIBeadsClient
	// usageStatus reads the providers' usage windows; the broker's status
	// op unless a test sets it.
	usageStatus func() (map[string]harnesses.BrokerProviderStatus, error)
	// usage caches usageStatus for frontier routing (frontier_usage.go).
	usage usageCache
	// refusals are the providers that refused a job for its usage limit
	// lately (provider_refusals.go).
	refusals providerRefusals
	// models is the fleet's named models that do not work and their
	// medium-tier substitutes (vap-m8ue).
	models *harnesses.ModelSubstitutes
	// agyCredits keeps Antigravity out unless the account's AI credit
	// balance reads 0 (agy_credits_gate.go); nil gates nothing.
	agyCredits *agyCreditsGate
	// agyModels is the Gemini model list Settings offers (agy_models.go).
	agyModels *agyModels
	// projectStates drops stopped projects from intake (project_states.go).
	projectStates *projectStatesCache
	// authRequired refuses anonymous requests even with no password loaded.
	authRequired bool
	// configProblems is what was wrong with config.json at start, and
	// configFaultSaid what has been filed about it (config_read.go).
	configProblems  hostconfig.ConfigProblems
	configFaultMu   sync.Mutex
	configFaultSaid map[string]bool
	// usageGuard holds the readings GET /api/v1/usage-guard answers from
	// (usage_guard.go).
	usageGuard    *usageGuard
	readingAlerts usageReadingAlerts
	// now is the server's clock; time.Now unless a test sets it.
	now func() time.Time
	// summaries are the owner's plain summaries of stopped jobs
	// (owner_summary.go).
	summaries *ownertext.Summaries
}

// New constructs a Server wired to cfg and st.
func New(cfg config.Config, st *store.Store, opts ...Option) *Server {
	vcfg, problems := hostconfig.ReadVapulaConfig("")
	if problems.File != nil {
		vcfg = withoutAccess(vcfg)
	}
	auth := NewAuthManager("")
	for _, c := range vcfg.APIClients {
		auth.AddBearerHash(c.TokenSHA256, c.Name)
	}
	s := &Server{
		cfg:          cfg,
		vapulaCfg:    vcfg,
		store:        st,
		settings:     NewSettingsStore(filepath.Join(cfg.StateDir, "settings.json")),
		auth:         auth,
		hub:          NewSSEHub(),
		broker:       harnesses.DefaultBrokerAdminClient(""),
		mux:          http.NewServeMux(),
		loginGuesses: newLoginLimiter(),

		configProblems: problems,
	}
	s.projectStates = newProjectStatesCache(vcfg.ProjectStates)
	s.agyCredits = newAgyCreditsGate(cfg.StateDir, cfg.WorkerImage)
	s.agyCredits.fault = s.fileAgyCreditsFault
	s.agyModels = newAgyModels(cfg.WorkerImage)
	s.usageGuard = newUsageGuard(cfg.StateDir, vcfg.UsageGuard.ReadingsFile, s.brokerStatus)
	if vcfg.UsageGuard.ReadingsFile == "" {
		s.usageGuard.source = usageSources{s.usageGuard.source, newAgyUsageSource(cfg.WorkerImage)}
	}
	for _, opt := range opts {
		opt(s)
	}
	if s.summaries == nil {
		s.summaries = s.newSummaries()
	}
	s.models = s.newModelSubstitutes()
	s.registerRoutes()
	return s
}

// Option customizes Server construction (e.g. password auth in tests/prod).
type Option func(*Server)

// WithPassword enables password-based session authentication.
func WithPassword(password string) Option {
	return func(s *Server) {
		s.auth = NewAuthManager(password)
	}
}

// WithAPIClients adds bearer-token API clients, as config.json's
// api_clients does (tests).
func WithAPIClients(clients ...hostconfig.VapulaAPIClient) Option {
	return func(s *Server) {
		for _, c := range clients {
			s.vapulaCfg.APIClients = append(s.vapulaCfg.APIClients, c)
			s.auth.AddBearerHash(c.TokenSHA256, c.Name)
		}
	}
}

// WithSessions binds a live ACP SessionRegistry for real-time steering and stop.
func WithSessions(reg *harnesses.SessionRegistry) Option {
	return func(s *Server) {
		s.sessions = reg
	}
}

// JobStopper stops a running job by its thread (the scheduler's JobStops).
type JobStopper interface {
	Stop(threadID string) bool
}

// WithJobStopper lets POST /api/threads/{id}/stop end the thread's running
// job at any stage, not only a live agent session.
func WithJobStopper(j JobStopper) Option {
	return func(s *Server) { s.jobStops = j }
}

// WithForge binds a Forgejo/Gitea adapter for repository preview and metadata queries.
func WithForge(f adapters.Forge) Option {
	return func(s *Server) {
		s.forge = f
	}
}

// WithForgeToken supplies the Forgejo token for automated maintenance enrollment PRs.
func WithForgeToken(tok string) Option {
	return func(s *Server) {
		s.forgeToken = tok
	}
}

// WithGitHubToken supplies the GitHub token for GitHub repo discovery and API access.
func WithGitHubToken(tok string) Option {
	return func(s *Server) {
		s.githubToken = strings.TrimSpace(tok)
	}
}

// WithScryptAuth enables scrypt password authentication from ~/.config/vapula/config.json.
func WithScryptAuth() Option {
	return func(s *Server) {
		// With no usable password the server stays closed, not open.
		s.authRequired = true
		if s.vapulaCfg.PasswordScrypt != "" {
			s.auth.SetPasswordScrypt(s.vapulaCfg.PasswordScrypt)
		}
	}
}

// Hub exposes the SSE hub so background workers can broadcast thread/event updates.
func (s *Server) Hub() *SSEHub {
	return s.hub
}

// Handler returns the root http.Handler wrapped with request-ID middleware.
func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reqID := strings.TrimSpace(r.Header.Get(adapters.RequestIDHeader))
		if reqID == "" {
			reqID = newRequestID()
		}
		w.Header().Set(adapters.RequestIDHeader, reqID)
		r = r.WithContext(adapters.WithRequestID(r.Context(), reqID))
		s.mux.ServeHTTP(w, r)
	})
}

func (s *Server) registerRoutes() {
	s.mux.HandleFunc("GET /healthz", s.handleHealthz)
	s.mux.HandleFunc("POST /login", s.handleLogin)
	s.mux.HandleFunc("GET /avatars/{name}", s.handleAvatar)
	s.mux.Handle("POST /api/agents/{id}/avatar", s.requireAuth(http.HandlerFunc(s.handleAvatarUpload)))

	s.mux.Handle("GET /api/contacts", s.requireAuth(http.HandlerFunc(s.handleContacts)))
	s.mux.Handle("GET /api/settings", s.requireAuth(http.HandlerFunc(s.handleGetSettings)))
	s.mux.Handle("PUT /api/settings", s.requireAuth(http.HandlerFunc(s.handlePutSettings)))
	s.mux.Handle("DELETE /api/agents/{id}", s.requireAuth(http.HandlerFunc(s.handleDeleteAgent)))
	s.mux.Handle("GET /api/alerts", s.requireAuth(http.HandlerFunc(s.handleGetAlerts)))
	s.mux.Handle("POST /api/alerts/dismiss", s.requireAuth(http.HandlerFunc(s.handleDismissAlerts)))
	s.mux.Handle("GET /api/track-record", s.requireAuth(http.HandlerFunc(s.handleTrackRecord)))
	s.mux.Handle("GET /api/models", s.requireAuth(http.HandlerFunc(s.handleModels)))
	s.mux.Handle("GET /api/model-substitutes", s.requireAuth(http.HandlerFunc(s.handleModelSubstitutes)))
	s.mux.Handle("GET /api/operator-config", s.requireAuth(http.HandlerFunc(s.handleOperatorConfig)))
	s.mux.Handle("GET /api/operator-credentials", s.requireAuth(http.HandlerFunc(s.handleOperatorCredentials)))
	s.mux.Handle("POST /api/operator-credentials", s.requireAuth(http.HandlerFunc(s.handleCredentialChange)))
	// Sign in again (vap-c4f8): the owner's web session only.
	s.mux.Handle("GET /api/provider-sign-ins", s.requireAuth(http.HandlerFunc(s.handleProviderSignIns)))
	s.mux.Handle("POST /api/provider-sign-ins/{provider}", s.requireAuth(http.HandlerFunc(s.handleSignInStart)))
	s.mux.Handle("GET /api/sign-ins/{id}", s.requireAuth(http.HandlerFunc(s.handleSignInStatus)))
	s.mux.Handle("POST /api/sign-ins/{id}/code", s.requireAuth(http.HandlerFunc(s.handleSignInCode)))
	s.mux.Handle("POST /api/sign-ins/{id}/cancel", s.requireAuth(http.HandlerFunc(s.handleSignInCancel)))
	s.mux.Handle("GET /api/v1/config/effective", s.requireAuth(http.HandlerFunc(s.handleEffectiveConfig)))
	s.mux.Handle("GET /api/coordination/beads", s.requireAuth(http.HandlerFunc(s.handleCoordBeads)))

	s.mux.Handle("GET /api/threads/{id}/events", s.requireAuth(http.HandlerFunc(s.handleThreadEvents)))
	s.mux.Handle("GET /api/threads/{id}/stream", s.requireAuth(http.HandlerFunc(s.handleThreadStream)))

	s.registerCoordRoutes()
	s.registerCoordV1Routes()
	s.registerFeatureRoutes()
	s.registerThreadControlRoutes()
	s.registerComputePoolRoutes()
	s.registerBenchRoutes()
	s.registerBeadRoutes()
	s.mux.HandleFunc("/", s.handleUI)
}

func (s *Server) handleHealthz(w http.ResponseWriter, r *http.Request) {
	if s.store != nil {
		if err := s.store.Ping(r.Context()); err != nil {
			writeError(w, r, http.StatusServiceUnavailable, "store unavailable", "", nil)
			return
		}
	}
	if names := s.stopped.list(); names != "" {
		writeError(w, r, http.StatusServiceUnavailable, "background watch stopped: "+names, "", nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":   true,
		"time": time.Now().UTC().Format(time.RFC3339),
	})
}

func (s *Server) handleUI(w http.ResponseWriter, r *http.Request) {
	if strings.HasPrefix(r.URL.Path, "/api/") {
		writeError(w, r, http.StatusNotFound, "not found", "", nil)
		return
	}
	uiDir := s.cfg.UIDir
	if uiDir == "" {
		writeError(w, r, http.StatusNotFound, "ui not configured", "", nil)
		return
	}
	clean := filepath.Clean("/" + r.URL.Path)
	target := filepath.Join(uiDir, strings.TrimPrefix(clean, "/"))
	if st, err := os.Stat(target); err == nil && !st.IsDir() {
		http.ServeFile(w, r, target)
		return
	}
	index := filepath.Join(uiDir, "index.html")
	if _, err := os.Stat(index); err == nil {
		http.ServeFile(w, r, index)
		return
	}
	writeError(w, r, http.StatusNotFound, "ui bundle not found", "", nil)
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func writeError(w http.ResponseWriter, r *http.Request, status int, msg, field string, version *int) {
	payload := map[string]any{
		"error":      msg,
		"request_id": adapters.RequestIDFromContext(r.Context()),
	}
	if field != "" {
		payload["field"] = field
	}
	if version != nil {
		payload["version"] = *version
	}
	writeJSON(w, status, payload)
}

func newRequestID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}
