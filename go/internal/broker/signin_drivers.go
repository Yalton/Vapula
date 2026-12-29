package broker

import (
	"fmt"
	"os"
	"regexp"
)

// The vendor CLIs that handle a login are pinned: npx would otherwise fetch
// whatever is latest at login time. Claude Code matches
// controller/worker-image/Dockerfile.
const (
	ClaudeLoginCLI = "@anthropic-ai/claude-code@2.1.289"
	CodexLoginCLI  = "@openai/codex@0.160.0"
)

// WorkerHome is the worker image's home directory.
const WorkerHome = "/home/worker"

// SignInDriver is one provider's own sign-in tool, run in the worker image
// with a scratch home so the broker stays the only holder of the login.
// Another provider is one more driver in SignInDrivers.
type SignInDriver struct {
	Provider string
	// Env and Argv are the CLI's environment and command inside the
	// container; Argv[0] is the entrypoint.
	Env  []string
	Argv []string
	// NeedsCode is true when the vendor page shows a code the owner pastes
	// back; otherwise the CLI finishes by itself once the owner signs in.
	NeedsCode bool
	// Link matches the sign-in address the CLI prints. Only that address
	// reaches the page: raw CLI output never does.
	Link *regexp.Regexp
	// DeviceCode matches a one-time code the owner types on the vendor
	// page, or is nil.
	DeviceCode *regexp.Regexp
}

// SignInDrivers are the providers the page can sign in. Google Antigravity
// is not here: agy has no login command it can run without a terminal
// (vap-mcxm).
var SignInDrivers = map[string]SignInDriver{
	"claude": {
		Provider: "claude",
		Env:      []string{"CLAUDE_CONFIG_DIR=" + WorkerHome + "/.claude"},
		// --claudeai signs in with the Claude subscription. Without a
		// terminal the CLI prints the link and reads the code from stdin.
		Argv:      []string{"npx", "-y", ClaudeLoginCLI, "auth", "login", "--claudeai"},
		NeedsCode: true,
		Link:      regexp.MustCompile(`https://claude\.(?:com|ai)/[A-Za-z0-9/_-]*oauth/authorize\?[^\s"'<>]+`),
	},
	"codex": {
		Provider:   "codex",
		Env:        []string{"CODEX_HOME=" + WorkerHome + "/.codex"},
		Argv:       []string{"npx", "-y", CodexLoginCLI, "login", "--device-auth"},
		Link:       regexp.MustCompile(`https://auth\.openai\.com/codex/device\b[^\s"'<>]*`),
		DeviceCode: regexp.MustCompile(`\b[A-Z0-9]{4,5}-[A-Z0-9]{4,6}\b`),
	},
}

// DockerSignInCommand runs driver d in image as a throwaway container named
// name, its home bound to scratch. Interactive stdin, no terminal, no
// browser: the link goes to the page instead.
func DockerSignInCommand(image string) func(d SignInDriver, scratch, name string) []string {
	return func(d SignInDriver, scratch, name string) []string {
		argv := []string{"docker", "run", "-i", "--rm", "--name", name,
			"--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
			"--mount", "type=bind,src=" + scratch + ",dst=" + WorkerHome,
			"--env", "HOME=" + WorkerHome, "--env", "BROWSER=/bin/false",
			"--workdir", WorkerHome}
		for _, e := range d.Env {
			argv = append(argv, "--env", e)
		}
		argv = append(argv, "--entrypoint", d.Argv[0], image)
		return append(argv, d.Argv[1:]...)
	}
}
