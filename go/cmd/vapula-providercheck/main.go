// Command vapula-providercheck runs the real provider programs with a new
// build before it goes live (controller/deploy.sh). It is not vapulad, which
// ignores its arguments and would start as a daemon.
//
// It exits 10 when the new build must not go live, 11 when a provider could
// not be checked so the next deploy tries again, and 0 otherwise.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/providercheck"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/server"
)

const (
	exitBlocked = 10
	exitOverCap = 11
)

func main() {
	changed := flag.String("changed", "", "comma-separated repository paths the new build changes")
	imageChanged := flag.Bool("image-changed", false, "the worker image was rebuilt")
	image := flag.String("image", "fleet-worker:latest", "the worker image to check")
	oldBin := flag.String("old-bin", "", "the live build's vapula-providercheck, to compare a failure with")
	build := flag.String("build", "", "the new build's identity; a failed one is not checked again")
	probe := flag.String("probe", "", "run one turn on this provider/model, print it as JSON and exit")
	flag.Parse()

	cfg, err := config.LoadFromOS()
	exitOn(err)
	runner, models := newRunner(cfg, *image)
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	ctx, cancel := context.WithTimeout(ctx, providercheck.Deadline)
	defer cancel()
	if *probe != "" {
		if strings.HasPrefix(*probe, "antigravity/") {
			exitOn(providercheck.NoPaidCredits(ctx, runner.ReadCredits, "fleet-worker:latest", *image))
		}
		exitOn(json.NewEncoder(os.Stdout).Encode(runner.Turn(ctx, *probe)))
		return
	}

	var paths []string
	if *changed != "" {
		paths = strings.Split(*changed, ",")
	}
	providers := runner.SignedIn(providercheck.Providers(paths, *imageChanged))
	if len(providers) == 0 {
		fmt.Println("provider check: nothing this change touches")
		return
	}
	statePath := filepath.Join(cfg.StateDir, "provider-check.json")
	state, err := providercheck.LoadState(statePath)
	if err != nil {
		fileFault("Provider check: its record could not be read",
			"The check ran with an empty record: today's checks and the failed builds are forgotten.\n"+err.Error())
	}
	if *build != "" && slices.Contains(state.Failed, *build) {
		fmt.Println("provider check: this build already failed; not checked again, the old version stays")
		os.Exit(exitBlocked)
	}
	var creditFault string
	if slices.Contains(providers, "antigravity") {
		if err := providercheck.NoPaidCredits(ctx, runner.ReadCredits, "fleet-worker:latest", *image); err != nil {
			providers = slices.DeleteFunc(providers, func(p string) bool { return p == "antigravity" })
			if !errors.Is(err, harnesses.ErrAgyNotSignedIn) {
				fmt.Println("provider check: antigravity SKIPPED,", err)
				creditFault = "antigravity skipped: " + err.Error()
			}
		}
	}
	now := time.Now()
	if providercheck.HasPaid(providers) {
		if state.OverCap(now) {
			fmt.Printf("provider check: SKIPPED, %d checks ran in the last 24 hours\n", providercheck.DailyChecks)
			if state.AlertCap(now) {
				exitOn(state.Save(statePath))
				fileFault("Provider check: skipped over the daily cap",
					"A change was deployed without the check; a later deploy checks it. See what is deploying this often.")
			}
			os.Exit(exitOverCap) // deploys, and leaves the change to be checked
		}
		state.Checks = append(state.Checks, now)
		exitOn(state.Save(statePath)) // counted even when this run is killed
	}

	var old providercheck.RunFunc
	if *oldBin != "" {
		old = oldBuild(*oldBin)
	}
	results := providercheck.Compare(ctx, providercheck.Targets(providers, models), runner.Turn, old)
	report, err := json.MarshalIndent(map[string]any{
		"seconds": int(time.Since(now).Seconds()), "results": results,
	}, "", " ")
	exitOn(err)
	fmt.Println(string(report))

	blocked := providercheck.Blocks(results)
	if blocked {
		state.Failed = append(state.Failed, *build)
		exitOn(state.Save(statePath))
	}
	if faults := strings.TrimSpace(creditFault + "\n" + providercheck.Faults(results)); faults != "" {
		title, what := "Provider check: a provider program failed before a deploy", "The deploy went ahead."
		if blocked {
			title = "Provider check: a new build was kept from going live"
			what = "The old version is still live. Fix the fault and merge; the same build is not checked again."
		}
		fileFault(title, what+"\n"+faults)
	}
	if blocked {
		os.Exit(exitBlocked)
	}
	if creditFault != "" || providercheck.Incomplete(results) {
		os.Exit(exitOverCap)
	}
}

func exitOn(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "provider check:", err)
		if flag.Lookup("probe").Value.String() == "" {
			fileFault("Provider check: it could not run", "The deploy went ahead unchecked.\n"+err.Error())
		}
		os.Exit(1)
	}
}

// newRunner builds the run code as vapulad does, and picks each provider's
// model.
func newRunner(cfg config.Config, image string) (providercheck.Runner, map[string]string) {
	models := server.AgentModels(cfg)
	if cfg.ModelBaseURL != "" {
		models[providercheck.Local] = cfg.ModelID
	}
	return providercheck.Runner{
		Driver: harnesses.CLIDriver{Backend: harnesses.ACPBackend{
			ModelBaseURL: cfg.ModelBaseURL, ModelID: cfg.ModelID, ModelAPIKey: cfg.ModelAPIKey,
			Registry:            harnesses.NewSessionRegistry(),
			ModelRetryWindow:    time.Minute,
			FrontierRetryWindow: time.Minute,
		}},
		Broker: harnesses.DefaultBrokerAdminClient(""), Image: image,
		Dir: filepath.Join(cfg.StateDir, "provider-check"), AgyAuthDir: harnesses.AgyAuthDir(),
	}, models
}

// oldBuild runs a turn with the live build and the live image.
func oldBuild(bin string) providercheck.RunFunc {
	return func(ctx context.Context, provider string) providercheck.Turn {
		var t providercheck.Turn
		out, err := exec.CommandContext(ctx, bin, "-probe", provider, "-image", "fleet-worker:latest").Output()
		if err == nil {
			err = json.Unmarshal(out, &t)
		}
		if err != nil {
			fmt.Fprintf(os.Stderr, "provider check: the old build could not be run: %v\n", err)
			return providercheck.Turn{} // no outcome: inconclusive
		}
		return t
	}
}

// fileFault hands the failure to an agent: a bead in the fault database.
func fileFault(title, detail string) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	err := server.FileFaultBead(ctx, config.DefaultVapulaConfigPath(), adapters.CLIBeadsClient{},
		scheduler.AgentFault{Title: title, Phase: "provider_check", Detail: broker.Redact(detail)})
	if err != nil {
		fmt.Fprintln(os.Stderr, "provider check: could not file the fault:", err)
	}
}
