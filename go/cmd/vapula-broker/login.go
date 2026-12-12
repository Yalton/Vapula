package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"

	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/config"
)

// The vendor CLIs that handle a login are pinned: npx would otherwise fetch
// whatever is latest at login time. Claude Code matches
// controller/worker-image/Dockerfile.
const (
	claudeLoginCLI = "@anthropic-ai/claude-code@2.1.289"
	codexLoginCLI  = "@openai/codex@0.160.0"
)

// workerHome is the worker image's home directory.
const workerHome = "/home/worker"

// loginCommand runs the vendor CLI interactively in a throwaway worker-image
// container whose home is scratch, so the broker is the only holder and
// refresher of the login.
func loginCommand(provider, scratch, image string) []string {
	base := []string{"docker", "run", "-it", "--rm", "--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
		"--mount", "type=bind,src=" + scratch + ",dst=" + workerHome,
		"--env", "HOME=" + workerHome, "--workdir", workerHome}
	if provider == "claude" {
		// Interactive session: run /login, finish it in a browser, then /exit.
		return append(base, "--env", "CLAUDE_CONFIG_DIR="+workerHome+"/.claude", "--entrypoint", "npx", image, "-y", claudeLoginCLI)
	}
	return append(base, "--env", "CODEX_HOME="+workerHome+"/.codex", "--entrypoint", "npx", image, "-y", codexLoginCLI, "login", "--device-auth")
}

// runLogin is `vapula-broker login claude|codex`: it logs the provider in
// straight into the broker's store. The broker reads the login on its next
// request, so no restart is needed.
func runLogin(args []string, cfg config.Config, run func(argv []string) error) int {
	if len(args) != 1 || broker.LoginSources[args[0]] == "" {
		fmt.Fprintln(os.Stderr, "usage: vapula-broker login claude|codex")
		return 2
	}
	provider := args[0]
	if err := os.MkdirAll(cfg.BrokerLoginHome, 0o700); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker login: %v\n", err)
		return 1
	}
	scratch, err := os.MkdirTemp(cfg.BrokerLoginHome, "login-"+provider+"-")
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker login: %v\n", err)
		return 1
	}
	defer func() {
		if err := os.RemoveAll(scratch); err != nil {
			fmt.Fprintf(os.Stderr, "warning: could not fully remove %s; delete it by hand (it may hold login state)\n", scratch)
		}
	}()
	// The vendor CLI expects its config dir to exist; Codex refuses to start
	// when CODEX_HOME is missing.
	if err := os.Mkdir(filepath.Join(scratch, filepath.Dir(broker.LoginSources[provider])), 0o700); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker login: %v\n", err)
		return 1
	}
	if provider == "claude" {
		fmt.Println("In the Claude session: run /login, finish it in your browser, then /exit.")
	}
	_ = run(loginCommand(provider, scratch, cfg.WorkerImage)) // the CLI's exit status says nothing; the file does
	target, err := broker.InstallLogin(provider, scratch, filepath.Join(cfg.BrokerLoginHome, "credentials"))
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker login: %v\n", err)
		return 1
	}
	fmt.Printf("%s login stored at %s. Restart is not needed.\n", provider, target)
	return 0
}

// runInteractive runs argv attached to this terminal.
func runInteractive(argv []string) error {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	return cmd.Run()
}
