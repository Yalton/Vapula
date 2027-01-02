package main

import (
	"fmt"
	"io"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
)

// configCommand is `vapula config check [FILE]`: it reads config.json the
// way vapulad does, so a deploy can refuse a release that would refuse this
// host's file (vap-b9dfp). It never prints a value.
func configCommand(args []string, stdout, stderr io.Writer) int {
	if len(args) < 1 || len(args) > 2 || args[0] != "check" {
		fmt.Fprintln(stderr, "usage: vapula config check [FILE]")
		return 2
	}
	path := ""
	if len(args) == 2 {
		path = args[1]
	}
	_, problems := hostconfig.ReadVapulaConfig(path)
	if problems.Unknown != nil {
		fmt.Fprintf(stderr, "vapula config: warning: %v\n", problems.Unknown)
	}
	// A refused policy file does not stop vapulad, so it does not stop a
	// deploy, which may be the one that replaces it.
	if problems.Policy != nil {
		fmt.Fprintf(stderr, "vapula config: warning: %v\n", problems.Policy)
	}
	// vapulad exits at start on a mistake in the limits section.
	if path == "" {
		path = config.DefaultVapulaConfigPath()
	}
	err := problems.File
	if err == nil {
		_, err = config.LoadLimits(path)
	}
	if err != nil {
		fmt.Fprintf(stderr, "vapula config: %v\n", err)
		return 1
	}
	fmt.Fprintln(stdout, "config.json ok")
	return 0
}
