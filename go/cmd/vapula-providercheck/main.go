// Command vapula-providercheck runs the real provider programs with a new
// build before it goes live (controller/deploy.sh). It is not vapulad, which
// ignores its arguments and would start as a daemon.
//
// It exits 10 when the new build must not go live, 11 when the day's checks
// are used up, and 0 otherwise.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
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
	oldImage := flag.String("old-image", "fleet-worker:latest", "the live worker image")
	build := flag.String("build", "", "the new build's identity; a failed one is not checked again")
	probe := flag.String("probe", "", "run one turn on this provider/model, print it as JSON and exit")
	flag.Parse()

	cfg, err := config.LoadFromOS()
	exitOn(err)
	runner, models := newRunner(cfg, *image)
	ctx, cancel := context.WithTimeout(context.Background(), providercheck.Deadline)
	defer cancel()
	if *probe != "" {
		exitOn(json.NewEncoder(os.Stdout).Encode(runner.Turn(ctx, *probe)))
		return
	}

	var paths []string
	if *changed != "" {
		paths = strings.Split(*changed, ",")
	}
	providers := providercheck.Providers(paths, *imageChanged)
	if len(providers) == 0 {
		fmt.Println("provider check: nothing this change touches")
		return
	}
	statePath := filepath.Join(cfg.StateDir, "provider-check.json")
	state, err := providercheck.LoadState(statePath)
	exitOn(err)
	for _, b := range state.Failed {
		if b == *build && b != "" {
			fmt.Println("provider check: this build already failed; not checked again, the old version stays")
			os.Exit(exitBlocked)
		}
	}
	now := time.Now()
	if providercheck.HasPaid(providers) {
		if state.OverCap(now) {
			fmt.Printf("provider check: SKIPPED, %d checks ran in the last 24 hours\n", providercheck.DailyChecks)
			os.Exit(exitOverCap) // deploys, and leaves the change to be checked
		}
		state.Checks = append(state.Checks, now)
		exitOn(state.Save(statePath)) // counted even when this run is killed
	}

	var old providercheck.RunFunc
	if *oldBin != "" {
		if _, err := os.Stat(*oldBin); err == nil {
			old = oldBuild(*oldBin, *oldImage)
		}
	}
	before := windows(runner.Broker)
	results := providercheck.Compare(ctx, providercheck.Targets(providers, models), runner.Turn, old)
	report, err := json.MarshalIndent(map[string]any{
		"seconds": int(time.Since(now).Seconds()), "results": results,
		"usage_before": before, "usage_after": windows(runner.Broker),
	}, "", " ")
	exitOn(err)
	fmt.Println(string(report))

	blocked := providercheck.Blocks(results)
	state.Record(*build, blocked)
	exitOn(state.Save(statePath))
	if faults := providercheck.Faults(results); faults != "" {
		fileFault(blocked, faults)
	}
	if blocked {
		os.Exit(exitBlocked)
	}
}

func exitOn(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "provider check:", err)
		os.Exit(1)
	}
}

// newRunner builds the run code as vapulad does, and lists the models the
// fleet's agents name.
func newRunner(cfg config.Config, image string) (providercheck.Runner, map[string][]string) {
	models := server.AgentModels(cfg)
	models[providercheck.Local] = []string{cfg.ModelID}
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

// oldBuild runs a turn with the live build and image.
func oldBuild(bin, image string) providercheck.RunFunc {
	return func(ctx context.Context, provider string) providercheck.Turn {
		var t providercheck.Turn
		out, err := exec.CommandContext(ctx, bin, "-probe", provider, "-image", image).Output()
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

// windows is each metered provider's usage window, as the broker reports it.
func windows(broker harnesses.BrokerAdminClient) map[string]any {
	out := map[string]any{}
	status, err := broker.Status()
	if err != nil {
		return out
	}
	for name, s := range status {
		out[name] = s.Window
	}
	return out
}

// fileFault hands the failure to an agent: a bead in the fault database.
func fileFault(blocked bool, faults string) {
	title := "Provider check: a provider program failed before a deploy"
	what := "The deploy went ahead."
	if blocked {
		title = "Provider check: a new build was kept from going live"
		what = "The old version is still live. Fix the fault and merge; the same build is not checked again."
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	err := server.FileFaultBead(ctx, config.DefaultVapulaConfigPath(), adapters.CLIBeadsClient{},
		scheduler.AgentFault{Title: title, Phase: "provider_check", Detail: what + "\n" + faults})
	if err != nil {
		fmt.Fprintln(io.Writer(os.Stderr), "provider check: could not file the fault:", err)
	}
}
