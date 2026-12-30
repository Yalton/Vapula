package main

import (
	"fmt"
	"io"
	"os"

	"vapula.dev/vapula/internal/hostconfig"
)

// apiClientsCommand is `vapula api-clients check FILE`: it parses an
// api-clients.json the way vapulad does and refuses it on any error, so
// deploy.sh never ships a file vapulad would ignore (vap-g8kk). It prints
// the client names only, never a token or hash.
func apiClientsCommand(args []string, stdout, stderr io.Writer) int {
	if len(args) != 2 || args[0] != "check" {
		fmt.Fprintln(stderr, "usage: vapula api-clients check FILE")
		return 2
	}
	raw, err := os.ReadFile(args[1])
	if err != nil {
		fmt.Fprintf(stderr, "vapula api-clients: %v\n", err)
		return 1
	}
	clients, err := hostconfig.ParseAPIClientPolicy(raw)
	if err != nil {
		fmt.Fprintf(stderr, "vapula api-clients: %s: %v\n", args[1], err)
		return 1
	}
	fmt.Fprintf(stdout, "%s: %d clients ok:", args[1], len(clients))
	for _, c := range clients {
		fmt.Fprintf(stdout, " %s", c.Name)
	}
	fmt.Fprintln(stdout)
	return 0
}
