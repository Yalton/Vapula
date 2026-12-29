package harnesses

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"time"
)

// AgyKnownModels are the Gemini models Settings always offers for
// Antigravity, whether or not `agy models` can be read or lists them. agy
// runs some models its catalogue does not list: gemini-3.8-flash-medium is
// the model agreed for Nova and the one Gem's jobs finish on, yet agy 1.4.12
// and 1.5.29 leave it out of `agy models`. Add a model here only when agy
// is known to run it.
var AgyKnownModels = []ModelInfo{
	{ID: "gemini-3.8-flash-medium", Name: "Gemini 3.8 Flash (Medium)"},
}

// agyModelsTimeout bounds one model list read: the container start and
// agy's call to Google.
const agyModelsTimeout = 90 * time.Second

// ListAgyModels lists the Gemini models the Antigravity sign-in may use, with
// `agy models` in a throwaway container of image signed in with authDir, as
// ReadAgyCredits reads the balance. Listing spends neither quota nor AI
// credits, and agy still gets AgyNoCreditsSettings, as every agy the fleet
// starts does. It is an error when there is no sign-in, agy fails, or it
// lists no Gemini model.
func ListAgyModels(ctx context.Context, dockerBin, image, authDir string) ([]ModelInfo, error) {
	if authDir == "" {
		return nil, errors.New("no Antigravity sign-in on this host")
	}
	if image == "" {
		image = "fleet-worker:latest"
	}
	ctx, cancel := context.WithTimeout(ctx, agyModelsTimeout)
	defer cancel()
	args := []string{"run", "--rm", "--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
		"--cap-drop=ALL", "--security-opt=no-new-privileges",
		"--env", "HOME=/tmp", "--env", "AGY_CLI_DISABLE_AUTO_UPDATE=1",
		// agy writes its logs and refreshes the sign-in there, so it is not read-only.
		"--mount", fmt.Sprintf("type=bind,src=%s,dst=/tmp/.gemini", authDir),
		image, "agy", "--settings", AgyNoCreditsSettings, "models"}
	var stdout, stderr bytes.Buffer
	cmd := exec.CommandContext(ctx, dockerOrDefault(dockerBin), args...)
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("agy models failed: %v: %s", err, tail(append(stdout.Bytes(), stderr.Bytes()...), 300))
	}
	return ParseAgyModels(stdout.Bytes())
}

// ParseAgyModels reads `agy models` output: one "id<TAB>name" line per
// model, after a "Fetching available models..." line. Only Gemini models are
// kept; agy also lists other vendors' models, which the fleet runs through
// their own providers. An "Error:" line (agy says "Please sign in" that way)
// or a list with no Gemini model is an error.
func ParseAgyModels(out []byte) ([]ModelInfo, error) {
	var models []ModelInfo
	for _, line := range strings.Split(string(out), "\n") {
		line = strings.TrimSpace(line)
		if rest, ok := strings.CutPrefix(line, "Error:"); ok {
			return nil, fmt.Errorf("agy models: %s", strings.TrimSpace(rest))
		}
		id, name, ok := strings.Cut(line, "\t")
		id, name = strings.TrimSpace(id), strings.TrimSpace(name)
		if !ok || !strings.HasPrefix(id, "gemini-") || strings.ContainsAny(id, " \t") {
			continue
		}
		if name == "" {
			name = id
		}
		models = append(models, ModelInfo{ID: id, Name: name})
	}
	if len(models) == 0 {
		return nil, fmt.Errorf("agy models listed no Gemini model: %s", tail(out, 300))
	}
	return models, nil
}

// WithAgyKnownModels is models followed by each AgyKnownModels entry it does
// not already hold.
func WithAgyKnownModels(models []ModelInfo) []ModelInfo {
	out := append([]ModelInfo(nil), models...)
	for _, known := range AgyKnownModels {
		held := false
		for _, m := range models {
			held = held || m.ID == known.ID
		}
		if !held {
			out = append(out, known)
		}
	}
	return out
}
