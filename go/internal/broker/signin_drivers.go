package broker

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
)

// The vendor CLIs that handle a login are pinned: npx would otherwise fetch
// whatever is latest at login time. Claude Code matches
// controller/worker-image/Dockerfile.
const (
	ClaudeLoginCLI = "@anthropic-ai/claude-code@2.1.289"
	CodexLoginCLI  = "@openai/codex@0.160.0"
)

// AgyHomeMount is where an Antigravity sign-in container sees the fleet's
// Antigravity home.
const AgyHomeMount = "/fleet-agy"

// SignInSaved and SignInUnusable are what a driver that saves its own login
// prints when it saved one, or when the jobs' tool could not use the new
// one and the old was kept.
const (
	SignInSaved    = "VAPULA-SIGNIN-SAVED"
	SignInUnusable = "VAPULA-SIGNIN-UNUSABLE"
	// SignInExchanged: the provider took the code; SignInNoFile: its tool
	// then wrote no sign-in file where the fleet's tool reads it.
	SignInExchanged = "VAPULA-SIGNIN-EXCHANGED"
	SignInNoFile    = "VAPULA-SIGNIN-NOFILE"
)

// agyLoginScript signs in with agy's own login in a scratch home, has agy
// read the new sign-in, and only then moves it into the fleet's Antigravity
// home, which every worker mounts. agy writes a sign-in as two files, the
// token and an empty session marker, and reads the token only when the
// marker is beside it; the token goes in first, so a job that starts in
// between still finds the old sign-in. An older sign-in in the legacy file
// is left in place. Only agy uses or refreshes the token; the broker sees
// neither the token nor this script's output beyond the link and the
// markers (docs/design.md, "Antigravity"). Paid AI credits stay off: each
// run passes useG1Credits false itself.
const agyLoginScript = `set -u
tok=.gemini/antigravity-cli/antigravity-oauth-token-unified
agy login --no-browser || exit 1
echo ` + SignInExchanged + `
[ -s "$HOME/$tok" ] && [ -e "$HOME/$tok-session" ] || { echo ` + SignInNoFile + `; exit 4; }
if ! agy -p /credits --output-format json --settings '{"useG1Credits":false}' </dev/null >/dev/null 2>&1; then
  echo ` + SignInUnusable + `
  exit 3
fi
mkdir -p "$FLEET_AGY_HOME/.gemini/antigravity-cli" || exit 1
install -m 600 "$HOME/$tok" "$FLEET_AGY_HOME/$tok.new" || exit 1
install -m 600 "$HOME/$tok-session" "$FLEET_AGY_HOME/$tok-session.new" || exit 1
mv -f "$FLEET_AGY_HOME/$tok.new" "$FLEET_AGY_HOME/$tok" || exit 1
mv -f "$FLEET_AGY_HOME/$tok-session.new" "$FLEET_AGY_HOME/$tok-session" || exit 1
echo ` + SignInSaved + `
`

// AntigravityHome is the fleet's Antigravity home (the master home workers
// copy their sign-in from): FLEET_ANTIGRAVITY_HOME, else
// ~/agent-fleet/antigravity. It is "" when it does not exist; it is made by
// the first sign-in in a terminal (controller/scripts/antigravity-login.sh).
func AntigravityHome() string {
	dir := os.Getenv("FLEET_ANTIGRAVITY_HOME")
	if dir == "" {
		home, err := os.UserHomeDir()
		if err != nil || home == "" {
			return ""
		}
		dir = filepath.Join(home, "agent-fleet", "antigravity")
	}
	if st, err := os.Stat(dir); err != nil || !st.IsDir() {
		return ""
	}
	return dir
}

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
	// CodeHint, if set, is what the page asks the owner to paste.
	CodeHint string
	// SavesItself is true for a driver that puts its login in place itself
	// and prints SignInSaved: the broker never reads that login. Home is
	// then the directory it saves into, mounted at AgyHomeMount; "" means
	// this computer has none and the provider cannot be signed in here.
	SavesItself bool
	Home        func() string
}

// SignInDrivers are the providers the page can sign in.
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
	// Google Antigravity (vap-mcxm): agy prints a Google sign-in link; the
	// page Google ends on shows a code, and agy takes that code or the
	// page's full address.
	"antigravity": {
		Provider:    "antigravity",
		Env:         []string{"AGY_CLI_DISABLE_AUTO_UPDATE=1", "FLEET_AGY_HOME=" + AgyHomeMount},
		Argv:        []string{"sh", "-c", agyLoginScript},
		NeedsCode:   true,
		Link:        regexp.MustCompile(`https://accounts\.google\.com/o/oauth2/(?:v2/)?auth\?[^\s"'<>]+`),
		CodeHint:    "Paste the code the sign-in page shows, or the full address of the page it ends on:",
		SavesItself: true,
		Home:        AntigravityHome,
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
		if d.SavesItself && d.Home != nil {
			argv = append(argv, "--mount", "type=bind,src="+d.Home()+",dst="+AgyHomeMount)
		}
		for _, e := range d.Env {
			argv = append(argv, "--env", e)
		}
		argv = append(argv, "--entrypoint", d.Argv[0], image)
		return append(argv, d.Argv[1:]...)
	}
}
