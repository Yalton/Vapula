package main

import (
	"fmt"
	"io"

	"vapula.dev/vapula/internal/server"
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
	_, problems := server.ReadVapulaConfig(path)
	if problems.Unknown != nil {
		fmt.Fprintf(stderr, "vapula config: warning: %v\n", problems.Unknown)
	}
	// The policy file is checked by `vapula api-clients check`, which a
	// deploy runs on the replacement before it installs it.
	if problems.File != nil {
		fmt.Fprintf(stderr, "vapula config: %v\n", problems.File)
		return 1
	}
	fmt.Fprintln(stdout, "config.json ok")
	return 0
}
