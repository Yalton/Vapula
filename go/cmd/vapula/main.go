package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"

	"vapula.dev/vapula/internal/cli"
	"vapula.dev/vapula/internal/config"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: vapula <status|stop|bench|coord-principal|api-clients|config|client-token|password|forge-token> [flags]")
		os.Exit(2)
	}
	if os.Args[1] == "coord-principal" {
		// Edits config.json on this host; it needs no running vapulad.
		os.Exit(coordPrincipalCommand(os.Args[2:], os.Stdout, os.Stderr))
	}
	if os.Args[1] == "api-clients" {
		// Checks a file before deploy.sh ships it; it needs no running vapulad.
		os.Exit(apiClientsCommand(os.Args[2:], os.Stdout, os.Stderr))
	}
	if os.Args[1] == "config" {
		// Reads config.json as vapulad would; it needs no running vapulad.
		os.Exit(configCommand(os.Args[2:], os.Stdout, os.Stderr))
	}
	// Secrets are set on the host (vap-dqju.7).
	switch os.Args[1] {
	case "client-token":
		os.Exit(clientTokenCommand(os.Args[2:], os.Stdout, os.Stderr))
	case "password":
		os.Exit(passwordCommand(os.Args[2:], os.Stdin, os.Stderr))
	case "forge-token":
		os.Exit(forgeTokenCommand(os.Args[2:], os.Stdin, os.Stderr))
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
		// Compute offload is bin/vapula (Python), which uses POST
		// /api/v1/compute/runs. The Go client's lease route never had hosts
		// and was removed (vap-ilgw).
		fmt.Fprintln(os.Stderr, "vapula run: use bin/vapula run from the Vapula repository (docs/compute-offload.md)")
		os.Exit(2)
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
