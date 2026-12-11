package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"

	"vapula.dev/vapula/internal/cli"
	"vapula.dev/vapula/internal/config"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: vapula <run|submit|status|stop|bench> [flags]")
		os.Exit(2)
	}
	cfg, err := config.LoadFromOS()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula config error: %v\n", err)
		os.Exit(1)
	}
	baseURL := cfg.PublicURL
	if baseURL == "" {
		baseURL = "http://" + cfg.ListenAddr
	}
	ctx := context.Background()

	switch os.Args[1] {
	case "run":
		fs := flag.NewFlagSet("run", flag.ExitOnError)
		wait := fs.Int("wait", 0, "max seconds to wait for a free pool host")
		dryRun := fs.Bool("dry-run", false, "show host chosen without executing")
		requires := fs.String("requires", "", "image preset (python, dotnet8, go, node)")
		repo := fs.String("repo", "", "repository name for cache scoping")
		_ = fs.Parse(os.Args[2:])
		wd, _ := os.Getwd()
		code := cli.RunOffload(ctx, cli.RunOptions{
			ControllerURL: baseURL,
			WorkDir:       wd,
			Repo:          *repo,
			Requires:      *requires,
			WaitSeconds:   *wait,
			DryRun:        *dryRun,
			Command:       fs.Args(),
		})
		os.Exit(code)
	case "status":
		if len(os.Args) < 3 {
			fmt.Fprintln(os.Stderr, "usage: vapula status <thread-id>")
			os.Exit(2)
		}
		out, err := cli.NewJobClient(baseURL, "").Status(ctx, os.Args[2])
		printJSONOrDie(out, err)
	case "stop":
		if len(os.Args) < 3 {
			fmt.Fprintln(os.Stderr, "usage: vapula stop <thread-id>")
			os.Exit(2)
		}
		out, err := cli.NewJobClient(baseURL, "").Stop(ctx, os.Args[2])
		printJSONOrDie(out, err)
	case "bench":
		os.Exit(benchCommand(ctx, cfg.ForgeURL, os.Args[2:]))
	default:
		fmt.Fprintf(os.Stderr, "unknown subcommand %q\n", os.Args[1])
		os.Exit(2)
	}
}

func printJSONOrDie(out map[string]any, err error) {
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula: %v\n", err)
		os.Exit(1)
	}
	_ = json.NewEncoder(os.Stdout).Encode(out)
}
