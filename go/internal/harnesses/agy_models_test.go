package harnesses

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// vap-xkla: agy 1.4.12's `agy models` output (stdout), read as Gemini models
// only; other vendors' models run through their own providers.
func TestParseAgyModels(t *testing.T) {
	out := "Fetching available models...\n" +
		"gemini-4-neon-high\tGemini Neon (High)\n" +
		"gemini-4-neon-medium\tGemini Neon (Medium)\n" +
		"gemini-helium-low\tGemini Helium (Low)\n" +
		"claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
	got, err := ParseAgyModels([]byte(out))
	if err != nil {
		t.Fatal(err)
	}
	var ids []string
	for _, m := range got {
		ids = append(ids, m.ID+"="+m.Name)
	}
	if want := "gemini-4-neon-high=gemini-4-neon-high,gemini-4-neon-medium=gemini-4-neon-medium,gemini-helium-low=gemini-helium-low"; strings.Join(ids, ",") != want {
		t.Fatalf("ParseAgyModels = %q; want %q", strings.Join(ids, ","), want)
	}
	for name, out := range map[string]string{
		"signed out":   "Fetching available models...\nError: Please sign in to view available models. Launch the CLI without arguments to sign in.\n",
		"no gemini":    "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\n",
		"nothing":      "",
		"only a title": "Fetching available models...\n",
	} {
		if got, err := ParseAgyModels([]byte(out)); err == nil {
			t.Errorf("%s: ParseAgyModels = %v, nil; want an error", name, got)
		} else if (name == "signed out") != errors.Is(err, ErrAgyNotSignedIn) {
			t.Errorf("%s: err = %v; ErrAgyNotSignedIn only for the sign-in", name, err)
		}
	}
}

// The known models follow agy's list once each.
func TestWithAgyKnownModels(t *testing.T) {
	if got := WithAgyKnownModels(nil); len(got) != 1 || got[0].ID != "gemini-3.8-flash-medium" {
		t.Fatalf("no list: %v; want gemini-3.8-flash-medium", got)
	}
	listed := []ModelInfo{{ID: "gemini-3.8-flash-medium", Name: "Listed"}, {ID: "gemini-4-neon-low", Name: "Neon"}}
	if got := WithAgyKnownModels(listed); len(got) != 2 || got[0].Name != "Listed" {
		t.Fatalf("listed already: %v; want agy's own entry kept, nothing added", got)
	}
}

// ListAgyModels runs `agy --settings {"useG1Credits":false} models` in a
// worker container with the sign-in mounted, and reads only its stdout (agy
// 1.4.12 logs to stderr); without a sign-in it runs nothing.
func TestListAgyModelsRunsAgyWithCreditsOff(t *testing.T) {
	if _, err := ListAgyModels(t.Context(), "/nonexistent/docker", "img", ""); !errors.Is(err, ErrAgyNotSignedIn) {
		t.Fatalf("no sign-in: err = %v", err)
	}
	dir := t.TempDir()
	argsFile := filepath.Join(dir, "args")
	docker := filepath.Join(dir, "docker")
	script := "#!/bin/sh\nprintf '%s\\n' \"$@\" > " + argsFile + "\necho 'I1229 log line' >&2\nprintf 'Fetching available models...\\ngemini-4-neon-low\\tGemini Neon (Low)\\n'\n"
	if err := os.WriteFile(docker, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	got, err := ListAgyModels(t.Context(), docker, "img", "/auth/.gemini")
	if err != nil || len(got) != 1 || got[0].ID != "gemini-4-neon-low" {
		t.Fatalf("ListAgyModels = %v, %v", got, err)
	}
	raw, _ := os.ReadFile(argsFile)
	args := strings.Join(strings.Split(strings.TrimSpace(string(raw)), "\n"), " ")
	for _, want := range []string{"type=bind,src=/auth/.gemini,dst=/tmp/.gemini", "img agy --settings " + AgyNoCreditsSettings + " models", "AGY_CLI_DISABLE_AUTO_UPDATE=1"} {
		if !strings.Contains(args, want) {
			t.Errorf("docker args %q; want %q", args, want)
		}
	}
}
