package server

import (
	"net/http"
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
echo "$*" >> "$HOME/bd.log"
case "$*" in
  "create --silent --title="*) echo 'warning: something'; echo r-4 ;;
  "label add -- r-1 "*) ;;
  "update --append-notes="*" -- r-1") ;;
  "show r-4 --json") echo '[{"id":"r-4","title":"New one","status":"open","labels":["order:PC-7"]}]' ;;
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
		{"list_beads", map[string]any{"repo": "yalt/r"}, "may not use the beads of yalt/r"},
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

// create_bead and add_label write an enrolled repository's beads: the owner
// always, a scoped client only with may_write_beads and only in its own
// repositories (vap-9hmq).
func TestBeadToolsWriteARepositorysBeads(t *testing.T) {
	fakeBeads(t)
	srv, url, _ := scopeFixture(t)
	bdLog := func() string {
		raw, _ := os.ReadFile(filepath.Join(os.Getenv("HOME"), "bd.log"))
		return string(raw)
	}
	owner := &mcpClient{t: t, url: url + "/mcp", token: "tok-owner"}
	out, text, isErr := owner.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "New one",
		"description": "Line one\nLine two", "priority": 1, "issue_type": "bug", "labels": []any{"order:PC-7", "fleet"}, "parent": "r-e"})
	if isErr || out["id"] != "r-4" {
		t.Fatalf("owner create_bead = %v %s, want r-4", out, text)
	}
	if want := "create --silent --title=New one --description=Line one\nLine two --type=bug --priority=1 --labels=order:PC-7,fleet --parent=r-e"; !strings.Contains(bdLog(), want) {
		t.Errorf("bd calls = %q, want %q", bdLog(), want)
	}
	if out, text, isErr := owner.call("add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-1", "label": "order:PC-7"}); isErr || out["id"] != "r-1" {
		t.Errorf("owner add_label = %v %s", out, text)
	}
	if !strings.Contains(bdLog(), "label add -- r-1 order:PC-7") {
		t.Errorf("bd calls = %q, want the label added", bdLog())
	}

	// paperclip has no may_write_beads: refused before bd runs.
	pc := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	before := bdLog()
	for _, c := range []struct {
		tool string
		args map[string]any
	}{
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x"}},
		{"add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-1", "label": "x"}},
	} {
		if _, text, isErr := pc.call(c.tool, c.args); !isErr || !strings.Contains(text, "may not write beads") {
			t.Errorf("%s without may_write_beads = %q (error %v)", c.tool, text, isErr)
		}
	}
	if status := doReq(t, http.MethodPost, url+"/api/v1/beads", "tok-pc", `{"repo":"vapula-bot/r","title":"x"}`); status != http.StatusForbidden {
		t.Errorf("POST /api/v1/beads without may_write_beads = %d, want 403", status)
	}
	if bdLog() != before {
		t.Errorf("a refused write ran bd: %q", strings.TrimPrefix(bdLog(), before))
	}

	// With may_write_beads, only in its own repositories, and only clean values.
	for i := range srv.vapulaCfg.APIClients {
		if srv.vapulaCfg.APIClients[i].Name == "paperclip" {
			srv.vapulaCfg.APIClients[i].MayWriteBeads = true
		}
	}
	if out, text, isErr := pc.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "New one"}); isErr || out["id"] != "r-4" {
		t.Errorf("paperclip create_bead with may_write_beads = %v %s", out, text)
	}
	for _, c := range []struct {
		tool string
		args map[string]any
		want string
	}{
		{"create_bead", map[string]any{"repo": "yalt/r", "title": "x"}, "may not use the beads of yalt/r"},
		{"create_bead", map[string]any{"repo": "vapula-bot/none", "title": "x"}, "no beads enrolled"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "bad\x1btitle"}, "control characters"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "labels": []any{"a\nb"}}, "control characters"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "issue_type": "weird"}, "issue_type must be"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "priority": 7}, "priority must be"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": " "}, "title is required"},
		{"add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-1", "label": "bad\rlabel"}, "control characters"},
		{"add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-9", "label": "x"}, "no such bead"},
		{"add_label", map[string]any{"repo": "yalt/r", "id": "r-1", "label": "x"}, "may not use the beads of yalt/r"},
	} {
		if _, text, isErr := pc.call(c.tool, c.args); !isErr || !strings.Contains(text, c.want) {
			t.Errorf("%s %v = %q (error %v), want an error with %q", c.tool, c.args, text, isErr, c.want)
		}
	}
	if status := doReq(t, http.MethodPost, url+"/api/v1/beads/r-9/labels", "tok-pc", `{"repo":"vapula-bot/r","label":"x"}`); status != http.StatusNotFound {
		t.Errorf("label a missing bead = %d, want 404", status)
	}
}

// note_bead appends to a bead's notes under the same rules as add_label:
// may_write_beads, the client's own repositories, an enrolled one, and a
// clean, capped text (vap-ioyc).
func TestNoteBeadAppendsToABeadsNotes(t *testing.T) {
	fakeBeads(t)
	srv, url, _ := scopeFixture(t)
	bdLog := func() string {
		raw, _ := os.ReadFile(filepath.Join(os.Getenv("HOME"), "bd.log"))
		return string(raw)
	}
	owner := &mcpClient{t: t, url: url + "/mcp", token: "tok-owner"}
	if out, text, isErr := owner.call("note_bead", map[string]any{"repo": "vapula-bot/r", "id": "r-1", "text": "--status closed\nline two"}); isErr || out["id"] != "r-1" {
		t.Fatalf("owner note_bead = %v %s", out, text)
	}
	if want := "update --append-notes=--status closed\nline two -- r-1"; !strings.Contains(bdLog(), want) {
		t.Errorf("bd calls = %q, want %q", bdLog(), want)
	}

	pc := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	before := bdLog()
	if _, text, isErr := pc.call("note_bead", map[string]any{"repo": "vapula-bot/r", "id": "r-1", "text": "x"}); !isErr || !strings.Contains(text, "may not write beads") {
		t.Errorf("note_bead without may_write_beads = %q (error %v)", text, isErr)
	}
	if status := doReq(t, http.MethodPost, url+"/api/v1/beads/r-1/notes", "tok-pc", `{"repo":"vapula-bot/r","text":"x"}`); status != http.StatusForbidden {
		t.Errorf("POST notes without may_write_beads = %d, want 403", status)
	}
	if bdLog() != before {
		t.Errorf("a refused note ran bd: %q", strings.TrimPrefix(bdLog(), before))
	}

	for i := range srv.vapulaCfg.APIClients {
		if srv.vapulaCfg.APIClients[i].Name == "paperclip" {
			srv.vapulaCfg.APIClients[i].MayWriteBeads = true
		}
	}
	if out, text, isErr := pc.call("note_bead", map[string]any{"repo": "vapula-bot/r", "id": "r-1", "text": "2026-12-13 21:30 CST desk check ok"}); isErr || out["id"] != "r-1" {
		t.Errorf("paperclip note_bead with may_write_beads = %v %s", out, text)
	}
	for _, c := range []struct {
		args map[string]any
		want string
	}{
		{map[string]any{"repo": "yalt/r", "id": "r-1", "text": "x"}, "may not use the beads of yalt/r"},
		{map[string]any{"repo": "vapula-bot/none", "id": "r-1", "text": "x"}, "no beads enrolled"},
		{map[string]any{"repo": "vapula-bot/r", "id": "r-9", "text": "x"}, "no such bead"},
		{map[string]any{"repo": "vapula-bot/r", "id": "r-1", "text": " "}, "text is required"},
		{map[string]any{"repo": "vapula-bot/r", "id": "r-1", "text": "bad\x1btext"}, "control characters"},
		{map[string]any{"repo": "vapula-bot/r", "id": "r-1", "text": strings.Repeat("x", maxBeadNote+1)}, "a note may be up to 2048"},
		{map[string]any{"repo": "vapula-bot/r", "text": "x"}, "id is required"},
	} {
		if _, text, isErr := pc.call("note_bead", c.args); !isErr || !strings.Contains(text, c.want) {
			t.Errorf("note_bead %v = %q (error %v), want an error with %q", c.args, text, isErr, c.want)
		}
	}
}
