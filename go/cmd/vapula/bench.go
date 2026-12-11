package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"strings"

	"vapula.dev/vapula/internal/bench"
)

const benchUsage = `usage:
  vapula bench list                 list the shipped suites
  vapula bench check SUITE [TASK]   check that each task is fair: its
                                    fail_to_pass tests fail at base_sha and
                                    pass at reference_sha (runs the tests
                                    on this machine)`

// benchCommand runs `vapula bench ...` and returns the exit code.
func benchCommand(ctx context.Context, forgeURL string, args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, benchUsage)
		return 2
	}
	switch args[0] {
	case "list":
		names, err := bench.SuiteNames(bench.Suites, ".")
		if err != nil {
			fmt.Fprintln(os.Stderr, "vapula bench:", err)
			return 1
		}
		for _, n := range names {
			s, tasks, err := bench.LoadSuite(bench.Suites, n)
			if err != nil {
				fmt.Printf("%s\tINVALID: %v\n", n, err)
				continue
			}
			fmt.Printf("%s\t%d tasks, %d configurations\t%s\n", n, len(tasks), len(s.Configurations), s.Description)
		}
		return 0
	case "check":
		fs := flag.NewFlagSet("bench check", flag.ExitOnError)
		forge := fs.String("forge", forgeURL, "forge the task repos are cloned from: a base URL, or an SSH prefix such as git@host:")
		keep := fs.Bool("keep", false, "keep the checkouts")
		_ = fs.Parse(args[1:])
		if fs.NArg() < 1 || *forge == "" {
			fmt.Fprintln(os.Stderr, benchUsage, "\n(set VAPULA_FORGE_URL or pass -forge)")
			return 2
		}
		return benchCheck(ctx, strings.TrimRight(*forge, "/"), fs.Arg(0), fs.Arg(1), *keep)
	default:
		fmt.Fprintln(os.Stderr, benchUsage)
		return 2
	}
}

func benchCheck(ctx context.Context, forge, suite, only string, keep bool) int {
	_, tasks, err := bench.LoadSuite(bench.Suites, suite)
	if err != nil {
		fmt.Fprintf(os.Stderr, "suite %s is invalid:\n%v\n", suite, err)
		return 1
	}
	failed := 0
	for _, t := range tasks {
		if only != "" && t.ID != only {
			continue
		}
		dir, err := os.MkdirTemp("", "vapula-bench-"+t.ID+"-")
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			return 1
		}
		res, err := bench.CheckTask(ctx, bench.Git{}, bench.ShellRunner, repoURL(forge, t.Repo), t, dir)
		switch {
		case err != nil:
			failed++
			fmt.Printf("%s\tERROR\t%v\n", t.ID, err)
		case res.OK():
			fmt.Printf("%s\tOK\tfails at base, passes at reference\n", t.ID)
		default:
			failed++
			fmt.Printf("%s\tUNFAIR\n%s\n", t.ID, res.Output)
		}
		if keep {
			fmt.Printf("\tcheckouts kept in %s\n", dir)
		} else {
			_ = os.RemoveAll(dir)
		}
	}
	if failed > 0 {
		return 1
	}
	return 0
}

// repoURL joins a forge base (https://host or an SSH prefix git@host:) and
// owner/name into a clone URL.
func repoURL(forge, repo string) string {
	if strings.HasSuffix(forge, ":") {
		return forge + repo + ".git"
	}
	return forge + "/" + repo + ".git"
}
