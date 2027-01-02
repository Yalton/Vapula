package main

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/maintenance"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
)

// exitOn ends vapulad when a start-up step failed.
func exitOn(what string, err error) {
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad %s error: %v\n", what, err)
		os.Exit(1)
	}
}

// newServer builds the server as vapulad runs it.
func newServer(cfg config.Config, st *store.Store, limits config.LoadedLimits, sessions *harnesses.SessionRegistry,
	jobStops *scheduler.JobStops, forge adapters.Forge, forgeToken, ghToken string) *server.Server {
	srvOpts := []server.Option{
		server.WithSessions(sessions),
		server.WithJobStopper(jobStops),
		server.WithForge(forge),
		server.WithForgeToken(forgeToken),
		server.WithGitHubToken(ghToken),
		server.WithLimits(limits),
	}
	if cfg.RequireAuth {
		srvOpts = append(srvOpts, server.WithScryptAuth())
	}
	return server.New(cfg, st, srvOpts...)
}

func main() {
	cfg, err := config.LoadFromOS()
	exitOn("config", err)
	limits, err := config.LoadLimits(config.DefaultVapulaConfigPath())
	exitOn("config", err)
	lim := limits.Limits
	st, err := store.Open(cfg.DBPath)
	exitOn("store", err)
	defer st.Close()

	forge, forgeToken, ghToken := buildForges(cfg)

	sessions := harnesses.NewSessionRegistry()
	jobStops := scheduler.NewJobStops()
	srv := newServer(cfg, st, limits, sessions, jobStops, forge, forgeToken, ghToken)
	httpSrv := &http.Server{
		Addr:              cfg.ListenAddr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 15 * time.Second,
	}

	ctx, stop := shutdownContext()
	defer stop(nil)

	driver := harnesses.CLIDriver{
		Backend: harnesses.ACPBackend{
			ModelBaseURL: cfg.ModelBaseURL,
			ModelID:      cfg.ModelID,
			ModelAPIKey:  cfg.ModelAPIKey,
			Registry:     sessions,
			// The scheduler's limits are set below and by executorWithLimits.
			ModelRetryWindow:    lim.ModelRetryWindow,
			FrontierRetryWindow: lim.FrontierRetryWindow,
		},
	}
	var smokeExec runner.Executor = runner.DockerExecutor{}
	if cfg.WorkerImage != "" {
		smokeExec = fixedImageExecutor{image: cfg.WorkerImage}
	}

	_ = st.ReconcileInterruptedThreads(ctx)

	pipeline := newPipeline(cfg, srv, st, forge, forgeToken, ghToken)
	pipeline.Driver, pipeline.SmokeExecutor = driver, smokeExec
	pipeline.CatalogURL = startCatalog(ctx, cfg) // vap-y6sk
	// The release route pushes a stopped job's held work (vap-dqju.5).
	srv.SetThreadReleaser(pipeline)

	sched := &scheduler.Scheduler{
		OwnerID: "vapulad",
		Stops:   jobStops,
		Store:   st,
		Beads:   adapters.CLIBeadsClient{},
		// The bead a direct job's task names is claimed when the job runs and
		// closed when its PR merges.
		BeadsDirFor:       srv.BeadsDirFor,
		Executor:          executorWithLimits(pipeline, lim),
		AgentSlots:        map[string]int{"local": 1, "claude": 4, "codex": 4, "antigravity": 4, "*": 1},
		ResolveSlots:      srv.AgentSlots,
		UsageHolds:        srv.UsageHolds,
		PreflightLabel:    srv.HandsOnLabel,
		NextAgent:         srv.FallbackAgent,
		HeldReviewAgent:   srv.HeldReviewAgent,
		ProviderRefused:   srv.ProviderRefused,
		LeaseTTL:          lim.LeaseTTL,
		ProviderSignedOut: srv.ProviderSignedOut, // vap-m8ue
		ModelRefused:      srv.Models().Refused,
		WaitsForSignIn:    srv.WaitsForSignIn,
		WaitsForProviders: srv.WaitsForProviders,
		JobLink:           srv.JobLink,        // vap-i6ch
		FileAgentFault:    srv.FileAgentFault, // vap-i6ch
		SenderOf:          srv.StopSender,     // vap-wulp
		TellSender:        srv.TellSender,     // vap-wulp
		Signals:           startSignals(ctx, srv.SignalsConfig(), st, srv.JobSummary),
	}
	sched.MaxLaunchFailures, sched.MaxInfraRequeues = lim.MaxLaunchFailures, lim.MaxInfraRequeues
	sched.MaxStarts = lim.MaxStarts
	if prs, ok := forge.(adapters.PRReader); ok {
		sched.PRs = prs
	}
	srv.SetOwnerAlert(sched.Signals.OwnerAlert) // the page for a fault bead that cannot be filed; set before any job ends
	// Watches start after the pager: a crash's fault report reads it.
	srv.Watch(ctx, "held work pruning", pipeline.PruneHeldDaily)
	srv.Watch(ctx, "model check", srv.CheckModels)
	srv.Watch(ctx, "settings file report", srv.ReportConfigFault) // vap-b9dfp
	// Jobs the previous vapulad was running carry on; their containers are
	// spared from orphan cleanup, everything else is requeued.
	resumed, err := sched.ReattachInterrupted(ctx)
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad: reattach interrupted jobs: %v\n", err)
	}
	harnesses.CleanupOrphanWorkers("docker", pipeline.JobsDir, resumed...)
	watcher := intake.Watcher{Beads: adapters.CLIBeadsClient{}, Store: st, Now: time.Now, HandsOnLabel: srv.HandsOnLabel}
	srv.Watch(ctx, "intake", func(ctx context.Context) { runIntakeLoop(ctx, srv, watcher) })
	srv.Watch(ctx, "scheduler", func(ctx context.Context) { runSchedulerLoop(ctx, sched, lim.MaxBatch) })

	startMaintenance(ctx, cfg, st, srv, forgeToken, sched.Signals)

	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = httpSrv.Shutdown(shutCtx)
	}()

	fmt.Printf("vapulad listening on %s (ui=%s, db=%s, forge=%s, model=%s)\n",
		cfg.ListenAddr, cfg.UIDir, cfg.DBPath, cfg.ForgeURL, cfg.ModelID)
	if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		fmt.Fprintf(os.Stderr, "vapulad serve error: %v\n", err)
		os.Exit(1)
	}
	// No waiting for jobs: they keep running in their worker containers and
	// the next vapulad reattaches them.
	if n := sched.ActiveCount(); n > 0 {
		fmt.Printf("vapulad: stopping; %d job(s) keep running and are reattached on start\n", n)
	}
}

// newPipeline is the job pipeline as vapulad runs it, without the parts that
// reach outside the process: the agent driver, the smoke check and the
// workers' catalog, which main sets.
func newPipeline(cfg config.Config, srv *server.Server, st *store.Store, forge adapters.Forge, forgeToken, ghToken string) scheduler.GitPipelineExecutor {
	return scheduler.GitPipelineExecutor{
		ForgeURL:          cfg.ForgeURL,
		ForgeToken:        forgeToken,
		GitHubToken:       ghToken,
		WorkerImage:       cfg.WorkerImage,
		DefaultModel:      cfg.ModelID,
		PrivateScan:       srv.PrivateScanConfig(),
		CoordURL:          workerCoordURL(cfg.ListenAddr),
		BrokerURL:         cfg.BrokerListen,
		ResolveAgent:      srv.ResolveAgent,
		ResolveMarked:     srv.ResolveMarkedAgent, // vap-3m4zc
		ReviewAgent:       srv.ReviewAgent,
		RepairListed:      srv.RepairListed,
		ReviewModels:      srv.ReviewModels,      // vap-52rg
		ProviderSignedOut: srv.ProviderSignedOut, // vap-tbsm
		UsageHandover:     srv.UsageHandover,     // vap-lgmp
		HeldReviewLabel:   srv.HeldReviewLabel,
		FileFollowUp:      srv.FileFollowUp,
		Forge:             forge,
		Store:             st,
		OnPublish:         srv.PublishEvent,
		JobsDir:           filepath.Join(cfg.StateDir, "jobs"),
		Models:            srv.Models(), // vap-m8ue
	}
}

// workerCoordURL is where a worker container reaches this vapulad: the host's
// gateway at vapulad's listen port.
func workerCoordURL(listenAddr string) string {
	_, port, _ := net.SplitHostPort(listenAddr)
	if port == "" {
		port = "8800"
	}
	return "http://host.docker.internal:" + port
}

// startSignals builds the pages and feed posts config.json "signals" sets up
// (docs/signals.md). A broken set-up is logged and leaves them off, so
// vapulad still runs jobs. test_on_start sends the daily test signal.
func startSignals(ctx context.Context, cfg notify.Config, st *store.Store, summary func(context.Context, notify.JobEnd) string) *notify.Signals {
	signals, err := notify.New(cfg, st)
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad: signals off: %v\n", err)
		return nil
	}
	if signals != nil {
		signals.Summary = summary // the owner's plain summary leads each post (vap-xw46)
	}
	if signals != nil && cfg.TestOnStart {
		go signals.Test(ctx)
	}
	return signals
}

// executorWithLimits sets the pipeline limits from config.json on g.
func executorWithLimits(g scheduler.GitPipelineExecutor, lim config.Limits) scheduler.GitPipelineExecutor {
	g.MaxRepairs = lim.MaxRepairs
	g.CIPollInterval, g.CIWaitTimeout, g.CIQueueTimeout = lim.CIPollInterval, lim.CIWaitTimeout, lim.CIQueueTimeout
	g.MaxRebases = lim.MaxRebases
	g.MaxCIRepairs = lim.MaxCIRepairs
	g.MaxReviewRepairs = lim.MaxReviewRepairs
	g.ForgeRetryWindow, g.PublishRetryWindow = lim.ForgeRetryWindow, lim.PublishRetryWindow
	idle := lim.IdleTimeout
	g.IdleTimeout = &idle
	checkin := lim.CheckinInterval
	g.CheckinInterval = &checkin
	return g
}

// runIntakeLoop takes ready beads from enrolled repositories every 30 seconds, and closes
// finished fleet epics every 5 minutes (vap-ygek.14).
func runIntakeLoop(ctx context.Context, srv *server.Server, watcher intake.Watcher) {
	polls := 0
	pollOnce := func() {
		if repos := srv.EnrolledProjectRepos(); len(repos) > 0 {
			// Finished epics are closed first, so the work they held is taken in the same
			// pass; every 10th poll (5 minutes), as it reads each epic's children (vap-ygek.14).
			if polls%10 == 0 {
				closed, errs := watcher.CloseFinishedEpics(ctx, repos)
				if closed > 0 {
					fmt.Printf("intake: closed %d finished epic(s)\n", closed)
				}
				for where, err := range errs {
					fmt.Printf("intake: finished-epic check failed %s: %v\n", where, err)
				}
			}
			polls++
			rep := watcher.PollOnce(ctx, repos)
			if rep.Enqueued > 0 || len(rep.RepoErrors) > 0 {
				fmt.Printf("intake poll: repos=%d enqueued=%d errors=%d\n", len(repos), rep.Enqueued, len(rep.RepoErrors))
			}
		}
	}
	pollOnce()
	ticker := time.NewTicker(30 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			pollOnce()
		}
	}
}

// runApprovalSweep tells asking sessions when the owner has finished their questions,
// expires questions left unanswered for a day (vap-ygek.18), and deletes mail that
// expired a month ago (vap-ygek.9).
// startMaintenance starts the background upkeep loops: approval sweeps, the
// disk watch, the bot's repository access, the canary, and the fault and
// default-branch watches.
func startMaintenance(ctx context.Context, cfg config.Config, st *store.Store, srv *server.Server, forgeToken string, signals *notify.Signals) {
	srv.Watch(ctx, "fault", func(ctx context.Context) { srv.WatchFaults(ctx, signals.OwnerAlert) })
	srv.Watch(ctx, "usage", func(ctx context.Context) { srv.WatchUsage(ctx, signals.OwnerAlert) }) // the usage guard's answer file (vap-9dhmp)
	srv.Watch(ctx, "power", srv.WatchPower)
	srv.Watch(ctx, "default branch", srv.WatchDefaultBranches) // a red default branch files a bead (vap-5d5n)
	srv.Watch(ctx, "approval sweep", func(ctx context.Context) { runApprovalSweep(ctx, st) })
	srv.Watch(ctx, "disk", func(ctx context.Context) {
		runDiskWatch(ctx, &diskWatch{dir: cfg.StateDir, st: st, fault: srv.FileAgentFault, page: signals.OwnerAlert,
			helper: srv.SignalsConfig().Helper()})
	})
	srv.Watch(ctx, "bot access", func(ctx context.Context) { runBotAccess(ctx, cfg, forgeToken, srv.BotGrantSettings) })
	canary := maintenance.Canary{Cfg: srv.CanaryConfig(), Beads: adapters.CLIBeadsClient{}, Items: st, Now: time.Now}
	srv.Watch(ctx, "canary", func(ctx context.Context) { runCanary(ctx, canary) })
	srv.Watch(ctx, "sign-in", func(ctx context.Context) { srv.WatchSignIns(ctx, signals.OwnerAlert) }) // a nil signals still lists the alert on the page
}

func runApprovalSweep(ctx context.Context, st *store.Store) {
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if _, err := st.SweepApprovals(ctx, time.Now()); err != nil {
				fmt.Fprintf(os.Stderr, "approvals sweep: %v\n", err)
			}
			if _, err := st.PruneCoordMail(ctx, time.Now()); err != nil {
				fmt.Fprintf(os.Stderr, "mail prune: %v\n", err)
			}
		}
	}
}

func runSchedulerLoop(ctx context.Context, sched *scheduler.Scheduler, maxBatch int) {
	ticker := time.NewTicker(3 * time.Second)
	defer ticker.Stop()
	// PRs left for the owner are checked far less often than jobs are started.
	// They are also checked once on start: deploys restart vapulad often
	// enough that a check only after the first 5 minutes could keep missing.
	prTicker := time.NewTicker(5 * time.Minute)
	defer prTicker.Stop()
	followOwnerPRs(ctx, sched)
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			_, _ = sched.Tick(ctx, maxBatch)
		case <-prTicker.C:
			followOwnerPRs(ctx, sched)
		}
	}
}

func followOwnerPRs(ctx context.Context, sched *scheduler.Scheduler) {
	if n, err := sched.FollowOwnerPRs(ctx); n > 0 || err != nil {
		fmt.Printf("vapulad: owner PRs settled=%d err=%v\n", n, err)
	}
	if n, err := sched.SettleFleetPulls(ctx); n > 0 || err != nil {
		fmt.Printf("vapulad: track record: pull requests settled=%d err=%v\n", n, err)
	}
	if n, err := sched.ReviewHeldPRs(ctx); n > 0 || err != nil {
		fmt.Printf("vapulad: held local PRs queued for a frontier review=%d err=%v\n", n, err)
	}
}

func buildForges(cfg config.Config) (adapters.Forge, string, string) {
	forgeToken := ""
	if cfg.ForgeTokenFile != "" {
		if raw, err := os.ReadFile(cfg.ForgeTokenFile); err == nil {
			forgeToken = strings.TrimSpace(string(raw))
		}
	}
	ghToken := cfg.GitHubToken
	if ghToken == "" && cfg.GitHubTokenFile != "" {
		if raw, err := os.ReadFile(cfg.GitHubTokenFile); err == nil {
			ghToken = strings.TrimSpace(string(raw))
		}
	}
	var forgejoForge, githubForge adapters.Forge
	if cfg.ForgeURL != "" {
		forgejoForge = adapters.NewForgejoClient(cfg.ForgeURL, forgeToken, 30*time.Second)
	}
	if ghToken != "" {
		githubForge = adapters.NewGitHubClient("", ghToken, 30*time.Second)
	}
	if forgejoForge == nil && githubForge == nil {
		return nil, forgeToken, ghToken
	}
	return adapters.NewForgeRouter(forgejoForge, githubForge), forgeToken, ghToken
}

type fixedImageExecutor struct {
	image string
}

func (f fixedImageExecutor) Execute(ctx context.Context, spec runner.ExecSpec, stdout, stderr io.Writer) runner.ExecResult {
	spec.Config.Image = f.image
	return (runner.DockerExecutor{}).Execute(ctx, spec, stdout, stderr)
}

// runBotAccess gives the bot write access on the owner's new repositories
// on start and every 10 minutes, so a job on a repository made since the
// last pass can push its branch (vap-ygek.24). It reads the owner token each
// pass, so a replaced token needs no restart.
func runBotAccess(ctx context.Context, cfg config.Config, botToken string, settings func() server.BotGrantConfig) {
	if cfg.ForgeURL == "" || botToken == "" || cfg.OwnerForgeTokenFile == "" {
		return
	}
	lastProblem := ""
	report := func(problem string) {
		if problem != lastProblem && problem != "" {
			fmt.Fprintf(os.Stderr, "bot access: %s; grants skipped\n", problem)
		}
		lastProblem = problem
	}
	pass := func() {
		raw, err := os.ReadFile(cfg.OwnerForgeTokenFile)
		if err != nil || strings.TrimSpace(string(raw)) == "" {
			report("no owner forge token at " + cfg.OwnerForgeTokenFile)
			return
		}
		bot, err := adapters.NewForgejoClient(cfg.ForgeURL, botToken, 30*time.Second).CurrentLogin(ctx)
		if err != nil {
			report("bot login not read: " + err.Error())
			return
		}
		set := settings()
		if set.Skip == nil {
			set.Skip = maintenance.DefaultBotGrantSkip
		}
		grant := maintenance.BotAccess{
			Owner: adapters.NewForgejoClient(cfg.ForgeURL, strings.TrimSpace(string(raw)), 30*time.Second),
			Bot:   bot, Skip: set.Skip, Extra: set.Extra,
		}
		rep, err := grant.Grant(ctx, set.OrgOwners)
		for _, g := range rep.Granted {
			fmt.Printf("bot access: gave %s %s on %s\n", g.Login, g.Permission, g.Repo)
		}
		for what, why := range rep.Failed {
			fmt.Fprintf(os.Stderr, "bot access: %s not granted: %s\n", what, why)
		}
		if err != nil {
			report(err.Error())
			return
		}
		report("")
	}
	pass()
	ticker := time.NewTicker(10 * time.Minute)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			pass()
		}
	}
}

// shutdownContext is cancelled by a stop signal with harnesses.ErrShutdown as
// the cause, so a job's verify run is left going for the next vapulad
// instead of being killed (vap-yvf0).
func shutdownContext() (context.Context, context.CancelCauseFunc) {
	ctx, stop := context.WithCancelCause(context.Background())
	sigs := make(chan os.Signal, 1)
	signal.Notify(sigs, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		<-sigs
		stop(harnesses.ErrShutdown)
	}()
	return ctx, stop
}
