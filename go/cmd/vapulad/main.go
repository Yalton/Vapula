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
	"sync/atomic"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/verify"
)

func main() {
	cfg, err := config.LoadFromOS()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad config error: %v\n", err)
		os.Exit(1)
	}
	st, err := store.Open(cfg.DBPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad store error: %v\n", err)
		os.Exit(1)
	}
	defer st.Close()

	forge, forgeToken, ghToken := buildForges(cfg)

	sessions := harnesses.NewSessionRegistry()
	srvOpts := []server.Option{
		server.WithSessions(sessions),
		server.WithForge(forge),
		server.WithForgeToken(forgeToken),
		server.WithGitHubToken(ghToken),
	}
	if cfg.RequireAuth {
		srvOpts = append(srvOpts, server.WithScryptAuth())
	}
	srv := server.New(cfg, st, srvOpts...)
	httpSrv := &http.Server{
		Addr:              cfg.ListenAddr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 15 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	driver := harnesses.ClaudeDriver{
		Backend: harnesses.ACPBackend{
			ModelBaseURL: cfg.ModelBaseURL,
			ModelID:      cfg.ModelID,
			ModelAPIKey:  cfg.ModelAPIKey,
			Registry:     sessions,
		},
	}
	var verifyExec runner.Executor = runner.DockerExecutor{}
	if cfg.WorkerImage != "" {
		verifyExec = fixedImageExecutor{image: cfg.WorkerImage}
	}

	harnesses.CleanupOrphanWorkers("docker")
	_ = st.ReconcileInterruptedThreads(ctx)
	_, _ = st.ReconcileInterruptedWorkItems(ctx, "vapulad", time.Now())

	_, listenPort, _ := net.SplitHostPort(cfg.ListenAddr)
	if listenPort == "" {
		listenPort = "8800"
	}
	coordURL := "http://host.docker.internal:" + listenPort

	sched := &scheduler.Scheduler{
		OwnerID: "vapulad",
		Store:   st,
		Beads:   adapters.CLIBeadsClient{},
		Executor: scheduler.GitPipelineExecutor{
			ForgeURL:     cfg.ForgeURL,
			ForgeToken:   forgeToken,
			GitHubToken:  ghToken,
			WorkerImage:  cfg.WorkerImage,
			DefaultModel: cfg.ModelID,
			CoordURL:     coordURL,
			BrokerURL:    cfg.BrokerListen,
			ResolveAgent: srv.ResolveAgent,
			Driver:       driver,
			Verifier:     verify.Verifier{Executor: verifyExec, Store: st, EnvCacheRoot: filepath.Join(cfg.StateDir, "verify-envs")},
			Forge:        forge,
			Store:        st,
			OnPublish:    srv.Hub().Publish,
		},
		AgentSlots:   map[string]int{"local": 1, "claude": 4, "codex": 4, "antigravity": 4, "*": 1},
		ResolveSlots: srv.AgentSlots,
		LeaseTTL:     5 * time.Minute,
	}
	watcher := intake.Watcher{Beads: adapters.CLIBeadsClient{}, Store: st, Now: time.Now}
	pollOnce := func() {
		if repos := srv.EnrolledProjectRepos(); len(repos) > 0 {
			rep := watcher.PollOnce(ctx, repos)
			if rep.Enqueued > 0 || len(rep.RepoErrors) > 0 {
				fmt.Printf("intake poll: repos=%d enqueued=%d errors=%d\n", len(repos), rep.Enqueued, len(rep.RepoErrors))
			}
		}
	}
	go func() {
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
	}()

	exePath, _ := os.Executable()
	binWatcher := scheduler.NewStagedBinaryWatcher(exePath)
	var restartForUpgrade atomic.Bool
	go runSchedulerLoop(ctx, stop, sched, binWatcher, &restartForUpgrade)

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
	sched.Wait()
	if restartForUpgrade.Load() {
		fmt.Println("vapulad: exiting with code 75 so systemd restarts onto staged binary")
		os.Exit(75)
	}
}

func runSchedulerLoop(ctx context.Context, stop context.CancelFunc, sched *scheduler.Scheduler, watcher *scheduler.StagedBinaryWatcher, restartFlag *atomic.Bool) {
	ticker := time.NewTicker(3 * time.Second)
	defer ticker.Stop()
	draining := false
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if !draining && watcher.HasNewerBinary() {
				draining = true
				fmt.Printf("vapulad: newer binary staged; draining %d active worker(s) before restart\n", sched.ActiveCount())
			}
			if draining {
				if sched.ActiveCount() == 0 {
					restartFlag.Store(true)
					stop()
					return
				}
				continue
			}
			_, _ = sched.Tick(ctx, 4)
		}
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
