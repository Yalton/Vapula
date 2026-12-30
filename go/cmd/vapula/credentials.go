package main

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"golang.org/x/term"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
)

// Secrets are changed here, on the host, and never through the web UI,
// which is plain HTTP on the LAN (vap-dqju.7). Each command edits a file
// and needs no running vapulad; restart it to apply.

// defaultConfigPath is ~/.config/vapula/config.json.
func defaultConfigPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".config", "vapula", "config.json"), nil
}

// readSecret reads one secret: from the terminal without echo, or the first
// line of stdin when it is piped.
func readSecret(prompt string, stdin *os.File, stderr io.Writer) (string, error) {
	if term.IsTerminal(int(stdin.Fd())) {
		fmt.Fprint(stderr, prompt)
		b, err := term.ReadPassword(int(stdin.Fd()))
		fmt.Fprintln(stderr)
		return string(b), err
	}
	line, err := bufio.NewReader(stdin).ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return "", err
	}
	return strings.TrimRight(line, "\r\n"), nil
}

// passwordCommand is `vapula password [--config PATH]`: it sets the owner
// password for the web UI.
func passwordCommand(args []string, stdin *os.File, stderr io.Writer) int {
	fs := flag.NewFlagSet("vapula password", flag.ContinueOnError)
	fs.SetOutput(stderr)
	path := fs.String("config", "", "config.json to edit (default ~/.config/vapula/config.json)")
	fs.Usage = func() {
		fmt.Fprintln(stderr, "usage: vapula password [--config PATH]   (reads the new password from the terminal, or one line of stdin)")
		fs.PrintDefaults()
	}
	if err := fs.Parse(args); err != nil || fs.NArg() > 0 {
		fs.Usage()
		return 2
	}
	if *path == "" {
		p, err := defaultConfigPath()
		if err != nil {
			fmt.Fprintf(stderr, "vapula password: %v\n", err)
			return 1
		}
		*path = p
	}
	password, err := readSecret("New owner password: ", stdin, stderr)
	if err == nil && term.IsTerminal(int(stdin.Fd())) {
		var again string
		if again, err = readSecret("Again: ", stdin, stderr); err == nil && again != password {
			err = errors.New("the passwords differ; nothing changed")
		}
	}
	if err == nil {
		err = hostconfig.SetOwnerPassword(*path, password)
	}
	if err != nil {
		fmt.Fprintf(stderr, "vapula password: %v\n", err)
		return 1
	}
	fmt.Fprintf(stderr, "owner password set in %s; restart vapula.service to apply\n", *path)
	return 0
}

// clientTokenCommand is `vapula client-token NAME [flags]`: it adds, rotates or
// revokes an API client and prints its new token once.
func clientTokenCommand(args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("vapula client-token", flag.ContinueOnError)
	fs.SetOutput(stderr)
	var repos, contacts listFlag
	fs.Var(&repos, "repo", "owner/name glob the client may work in; repeatable")
	fs.Var(&contacts, "contact", "agent id the client may submit to; repeatable")
	owner := fs.Bool("owner", false, "the token acts as the owner: every job, no limits")
	revoke := fs.Bool("revoke", false, "remove the client")
	path := fs.String("config", "", "config.json to edit (default ~/.config/vapula/config.json)")
	fs.Usage = func() {
		fmt.Fprintln(stderr, "usage: vapula client-token NAME [--owner] [--repo owner/name]... [--contact AGENT]... [--revoke] [--config PATH]")
		fs.PrintDefaults()
	}
	if len(args) == 0 || strings.HasPrefix(args[0], "-") {
		fs.Usage()
		return 2
	}
	name := args[0]
	if err := fs.Parse(args[1:]); err != nil || fs.NArg() > 0 {
		fs.Usage()
		return 2
	}
	if *path == "" {
		p, err := defaultConfigPath()
		if err != nil {
			fmt.Fprintf(stderr, "vapula client-token: %v\n", err)
			return 1
		}
		*path = p
	}
	edit := hostconfig.APIClientEdit{Name: name, Owner: *owner, Revoke: *revoke}
	if len(repos) > 0 {
		edit.Repos = repos
	}
	if len(contacts) > 0 {
		edit.Contacts = contacts
	}
	token, err := hostconfig.EditAPIClient(*path, edit)
	if err != nil {
		fmt.Fprintf(stderr, "vapula client-token: %v\n", err)
		return 1
	}
	fmt.Fprintf(stderr, "updated %s in %s; restart vapula.service to apply\n", name, *path)
	if *owner || len(repos) > 0 || len(contacts) > 0 {
		if cfg, ok := hostconfig.LoadVapulaConfig(*path); ok {
			for _, c := range cfg.APIClients {
				if c.Name == name && c.FromPolicyFile {
					fmt.Fprintf(stderr, "note: the deployed api-clients.json sets what %s may do, so it overrides --owner, --repo and --contact; only the new token takes effect\n", name)
				}
			}
		}
	}
	if token != "" {
		fmt.Fprintln(stderr, "token (shown once; send it as Authorization: Bearer <token>):")
		fmt.Fprintln(stdout, token)
	}
	return 0
}

// forgeTokenCommand is `vapula forge-token --file PATH [--forge-url URL]`:
// it stores a Gitea/Forgejo token, after checking it with the forge when a
// forge URL is known.
func forgeTokenCommand(args []string, stdin *os.File, stderr io.Writer) int {
	fs := flag.NewFlagSet("vapula forge-token", flag.ContinueOnError)
	fs.SetOutput(stderr)
	cfg, _ := config.LoadFromOS() // defaults only; a bad environment leaves them empty
	file := fs.String("file", cfg.ForgeTokenFile, "token file to replace: vapulad's VAPULA_FORGE_TOKEN_FILE or VAPULA_OWNER_FORGE_TOKEN_FILE")
	forgeURL := fs.String("forge-url", cfg.ForgeURL, "forge to check the token against first (VAPULA_FORGE_URL)")
	fs.Usage = func() {
		fmt.Fprintln(stderr, "usage: vapula forge-token --file PATH [--forge-url URL]   (reads the token from the terminal, or one line of stdin)")
		fs.PrintDefaults()
	}
	if err := fs.Parse(args); err != nil || fs.NArg() > 0 || *file == "" {
		fs.Usage()
		return 2
	}
	token, err := readSecret("Forge token: ", stdin, stderr)
	if err != nil {
		fmt.Fprintf(stderr, "vapula forge-token: %v\n", err)
		return 1
	}
	token = strings.TrimSpace(token)
	if *forgeURL != "" && token != "" {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		login, err := adapters.NewForgejoClient(*forgeURL, token, 20*time.Second).CurrentLogin(ctx)
		cancel()
		if err != nil {
			fmt.Fprintf(stderr, "vapula forge-token: %s refused the token, nothing changed: %v\n", *forgeURL, err)
			return 1
		}
		fmt.Fprintf(stderr, "the token belongs to %s on %s\n", login, *forgeURL)
	} else if token != "" {
		fmt.Fprintln(stderr, "no forge URL given; the token was not checked")
	}
	if err := hostconfig.WriteTokenFile(*file, token); err != nil {
		fmt.Fprintf(stderr, "vapula forge-token: %v\n", err)
		return 1
	}
	fmt.Fprintf(stderr, "token stored in %s; restart vapula.service to apply\n", *file)
	return 0
}
