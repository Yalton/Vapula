package main

import (
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"vapula.dev/vapula/internal/server"
)

type listFlag []string

func (l *listFlag) String() string     { return fmt.Sprint(*l) }
func (l *listFlag) Set(v string) error { *l = append(*l, v); return nil }

// coordPrincipalCommand is `vapula coord-principal NAME [flags]`: it adds,
// changes or revokes a coordination principal in config.json and prints its
// new token once (vap-d4uo).
func coordPrincipalCommand(args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("vapula coord-principal", flag.ContinueOnError)
	fs.SetOutput(stderr)
	var repos, scopes listFlag
	fs.Var(&repos, "repo", "owner/name glob the principal may use; repeatable (a new principal needs one)")
	fs.Var(&scopes, "scope", "allowed operation, replacing the list; repeatable (default register, discover)")
	actor := fs.String("beads-actor", "", "Beads assignee for claims and delegation; unique per principal")
	revoke := fs.Bool("revoke", false, "remove the principal")
	enable := fs.Bool("enable", false, "turn coordination on")
	path := fs.String("config", "", "config.json to edit (default ~/.config/vapula/config.json)")
	fs.Usage = func() {
		fmt.Fprintln(stderr, "usage: vapula coord-principal NAME [--repo owner/name]... [--scope S]... [--beads-actor A] [--revoke] [--enable] [--config PATH]")
		fs.PrintDefaults()
	}
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" {
		fs.Usage()
		return 2
	}
	name := args[0]
	if err := fs.Parse(args[1:]); err != nil {
		return 2
	}
	if fs.NArg() > 0 {
		fs.Usage()
		return 2
	}
	if *path == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			fmt.Fprintf(stderr, "vapula coord-principal: %v\n", err)
			return 1
		}
		*path = filepath.Join(home, ".config", "vapula", "config.json")
	}
	edit := server.CoordPrincipalEdit{ID: name, BeadsActor: *actor, Revoke: *revoke, Enable: *enable}
	if len(repos) > 0 {
		edit.Repos = repos
	}
	if len(scopes) > 0 {
		edit.Scopes = scopes
	}
	token, err := server.EditCoordPrincipal(*path, edit)
	if err != nil {
		fmt.Fprintf(stderr, "vapula coord-principal: %v\n", err)
		return 1
	}
	fmt.Fprintf(stderr, "updated %s in %s; restart vapula.service to apply\n", name, *path)
	if token != "" {
		fmt.Fprintln(stderr, "token (shown once; send it as Authorization: Bearer <token>):")
		fmt.Fprintln(stdout, token)
	}
	return 0
}
