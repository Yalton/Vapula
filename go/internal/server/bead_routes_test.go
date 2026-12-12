package server

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// fakeBeads puts a bd on PATH that answers for one enrolled repository,
// vapula-bot/r, under a fresh HOME.
func fakeBeads(t *testing.T) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := os.MkdirAll(filepath.Join(home, "agent-fleet", "beads", "server-r", ".beads"), 0o755); err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	script := `#!/bin/sh
case "$*" in
  "ready --json") echo '[{"id":"r-1","title":"Ready one","status":"open","priority":1,"issue_type":"task","labels":["size:l"],"parent":"r-e"}]' ;;
  "list --json --status closed --limit 0") echo '[{"id":"r-3","title":"Done","status":"closed","priority":2}]' ;;
  "list --json --limit 0") echo '[{"id":"r-1","title":"Ready one","status":"open","priority":1,"parent":"r-e"},{"id":"r-2","title":"Blocked","status":"blocked","priority":2}]' ;;
  "show r-1 --json") echo '[{"id":"r-1","title":"Ready one","description":"Do the thing","status":"open","dependencies":[{"issue_id":"r-1","depends_on_id":"r-e","type":"parent-child"}]}]' ;;
  *) echo "no such bead" >&2; exit 1 ;;
esac
`
	if err := os.WriteFile(filepath.Join(bin, "bd"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
}

// list_beads and show_bead read an enrolled repository's beads, and a
// scoped client reads only its own repositories (vap-gl41).
func TestBeadToolsReadARepositorysBeads(t *testing.T) {
	fakeBeads(t)
	_, url, _ := scopeFixture(t)
	pc := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	ids := func(out map[string]any) string {
		var got []string
		for _, b := range out["beads"].([]any) {
			got = append(got, b.(map[string]any)["id"].(string))
		}
		return strings.Join(got, ",")
	}
	for _, c := range []struct {
		args map[string]any
		want string
	}{
		{map[string]any{"repo": "vapula-bot/r"}, "r-1,r-2"},
		{map[string]any{"repo": "vapula-bot/r", "ready": true}, "r-1"},
		{map[string]any{"repo": "vapula-bot/r", "status": "closed"}, "r-3"},
	} {
		out, text, isErr := pc.call("list_beads", c.args)
		if isErr || ids(out) != c.want {
			t.Errorf("list_beads %v = %s %s, want %s", c.args, ids(out), text, c.want)
		}
	}
	out, text, isErr := pc.call("show_bead", map[string]any{"repo": "vapula-bot/r", "id": "r-1"})
	if isErr || out["description"] != "Do the thing" || len(out["dependencies"].([]any)) != 1 {
		t.Errorf("show_bead = %v %s", out, text)
	}
	for _, c := range []struct {
		tool string
		args map[string]any
		want string
	}{
		{"list_beads", map[string]any{"repo": "yalt/r"}, "may not read the beads of yalt/r"},
		{"list_beads", map[string]any{"repo": "vapula-bot/none"}, "no beads enrolled"},
		{"list_beads", map[string]any{"repo": "r"}, "owner/name"},
		{"show_bead", map[string]any{"repo": "vapula-bot/r", "id": "r-9"}, "no such bead"},
	} {
		if _, text, isErr := pc.call(c.tool, c.args); !isErr || !strings.Contains(text, c.want) {
			t.Errorf("%s %v = %q (error %v), want an error with %q", c.tool, c.args, text, isErr, c.want)
		}
	}
	owner := &mcpClient{t: t, url: url + "/mcp", token: "tok-owner"}
	if _, text, isErr := owner.call("list_beads", map[string]any{"repo": "yalt/r"}); isErr {
		t.Errorf("owner list_beads yalt/r = %s, want the beads", text)
	}
}
