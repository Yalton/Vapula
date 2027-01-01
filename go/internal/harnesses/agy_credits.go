package harnesses

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

// Antigravity (agy) never spends paid Google AI credits (the owner,
// 2026-12-28; vap-j235). Two guards keep it so:
//
//   - every agy the fleet starts gets AgyNoCreditsSettings with --settings, a
//     session-only setting the agent cannot edit in its writable home (agy
//     writes useG1Credits with omitempty, so false never persists in
//     settings.json);
//   - the account's credit balance is read (ReadAgyCredits) and Antigravity
//     takes no job unless it is 0, because overage can only spend a balance
//     and only the account's own setting is authoritative.

// AgyNoCreditsSettings is the session setting that turns AI-credit overage off.
// agy (1.4.12 and 1.6.5) knows the key and refuses an unknown one, so a renamed key fails
// loudly instead of being ignored.
const AgyNoCreditsSettings = `{"useG1Credits":false}`

// agyCreditsTimeout bounds one balance read: the container start and agy's
// call to Google.
const agyCreditsTimeout = 90 * time.Second

// AgyAuthDir is the master Antigravity sign-in the fleet's workers mount, or ""
// when the host has none. Its home is FLEET_ANTIGRAVITY_HOME, else
// ~/agent-fleet/antigravity, as for controller/scripts/antigravity-login.sh
// and the broker's sign-in (broker.AntigravityHome).
func AgyAuthDir() string {
	base := os.Getenv("FLEET_ANTIGRAVITY_HOME")
	if base == "" {
		home, err := os.UserHomeDir()
		if err != nil || home == "" {
			return ""
		}
		base = filepath.Join(home, "agent-fleet", "antigravity")
	}
	dir := filepath.Join(base, ".gemini")
	if st, err := os.Stat(dir); err != nil || !st.IsDir() {
		return ""
	}
	return dir
}

// ReadAgyCredits reads the Google account's AI credit balance with
// `agy -p /credits` in a throwaway container of image, signed in with
// authDir, as a worker is. It is an error when there is no sign-in, agy
// fails, or its reply has no balance.
func ReadAgyCredits(ctx context.Context, dockerBin, image, authDir string) (float64, error) {
	if authDir == "" {
		return 0, ErrAgyNotSignedIn
	}
	if image == "" {
		image = "fleet-worker:latest"
	}
	ctx, cancel := context.WithTimeout(ctx, agyCreditsTimeout)
	defer cancel()
	args := []string{"run", "--rm", "--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
		"--cap-drop=ALL", "--security-opt=no-new-privileges",
		"--env", "HOME=/tmp", "--env", "AGY_CLI_DISABLE_AUTO_UPDATE=1",
		"--mount", fmt.Sprintf("type=bind,src=%s,dst=/tmp/.gemini", authDir),
		image, "agy", "-p", "/credits", "--output-format", "json", "--settings", AgyNoCreditsSettings}
	out, err := exec.CommandContext(ctx, dockerOrDefault(dockerBin), args...).CombinedOutput()
	if err != nil {
		return 0, agyCreditsError(fmt.Errorf("agy /credits failed: %v: %s", err, tail(out, 300)), out)
	}
	balance, err := ParseAgyCredits(out)
	return balance, agyCreditsError(err, out)
}

// agyCreditsError is err, marked ErrAgyNotSignedIn when agy's output asks
// for a sign-in, as ParseAgyModels reads "Please sign in".
func agyCreditsError(err error, out []byte) error {
	if err != nil && strings.Contains(strings.ToLower(string(out)), "sign in") {
		return fmt.Errorf("%w: %w", ErrAgyNotSignedIn, err)
	}
	return err
}

// ParseAgyCredits is the balance in agy's `/credits --output-format json`
// reply: command.data.remaining_credits (remainingCredits in older replies),
// read from the whole output or, failing that, its last JSON line.
func ParseAgyCredits(out []byte) (float64, error) {
	docs := [][]byte{bytes.TrimSpace(out)}
	lines := bytes.Split(bytes.TrimSpace(out), []byte("\n"))
	for i := len(lines) - 1; i >= 0; i-- {
		docs = append(docs, bytes.TrimSpace(lines[i]))
	}
	for _, doc := range docs {
		var reply struct {
			Command struct {
				Data map[string]any `json:"data"`
			} `json:"command"`
		}
		if json.Unmarshal(doc, &reply) != nil || reply.Command.Data == nil {
			continue
		}
		for _, key := range []string{"remaining_credits", "remainingCredits"} {
			if v, ok := reply.Command.Data[key].(float64); ok && v >= 0 {
				return v, nil
			}
		}
	}
	return 0, fmt.Errorf("agy /credits gave no balance: %s", tail(out, 300))
}

// tail is the last n bytes of out as one line of text.
func tail(out []byte, n int) string {
	s := strings.TrimSpace(string(out))
	if len(s) > n {
		s = s[len(s)-n:]
	}
	return strings.ReplaceAll(s, "\n", " ")
}
