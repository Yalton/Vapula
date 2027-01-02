package server

import (
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/hostconfig"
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
  "ready --json --limit 0") if [ -f "$HOME/ready.json" ]; then cat "$HOME/ready.json"; else echo '[{"id":"r-1","title":"Ready one","description":"Do the thing","assignee":"someone","created_at":"2026-01-02T03:04:05Z","updated_at":"2026-01-03T03:04:05Z","defer_until":"2026-01-04T03:04:05Z","status":"open","priority":1,"issue_type":"task","labels":["size:l"],"parent":"r-e"}]'; fi ;;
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

// list_beads names who holds a bead; description and dates come only with
// full, which also writes every empty one as null, assignee included. The
// default reply leaves an empty assignee out, to stay small (vap-1vo4t).
func TestListBeadsFields(t *testing.T) {
	fakeBeads(t)
	_, url, _ := scopeFixture(t)
	pc := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	rows := func(args map[string]any) []any {
		t.Helper()
		out, text, isErr := pc.call("list_beads", args)
		if isErr {
			t.Fatalf("list_beads %v = %s", args, text)
		}
		return out["beads"].([]any)
	}
	full := []string{"description", "created_at", "updated_at", "defer_until"}

	short := rows(map[string]any{"repo": "vapula-bot/r", "ready": true})[0].(map[string]any)
	if short["assignee"] != "someone" {
		t.Errorf("assignee = %v, want someone", short["assignee"])
	}
	for _, k := range full {
		if _, ok := short[k]; ok {
			t.Errorf("default reply carries %s", k)
		}
	}

	got := rows(map[string]any{"repo": "vapula-bot/r", "ready": true, "full": true})[0].(map[string]any)
	for k, want := range map[string]string{"assignee": "someone", "description": "Do the thing",
		"created_at": "2026-01-02T03:04:05Z", "updated_at": "2026-01-03T03:04:05Z", "defer_until": "2026-01-04T03:04:05Z"} {
		if got[k] != want {
			t.Errorf("full %s = %v, want %s", k, got[k], want)
		}
	}

	for _, row := range rows(map[string]any{"repo": "vapula-bot/r"}) {
		if v, ok := row.(map[string]any)["assignee"]; ok {
			t.Errorf("default reply carries an empty assignee: %v", v)
		}
	}

	// r-1 and r-2 of the full list carry none of them: null, not absent. The
	// child's id has no dot, so its parent is the only sign of the epic.
	all := rows(map[string]any{"repo": "vapula-bot/r", "full": true})
	if p := all[0].(map[string]any)["parent"]; p != "r-e" || got["parent"] != "r-e" {
		t.Errorf("parent = %v (full list), %v (full ready), want r-e", p, got["parent"])
	}
	for _, row := range all {
		for _, k := range append(full, "assignee") {
			if v, ok := row.(map[string]any)[k]; !ok || v != nil {
				t.Errorf("empty %s = %v (present %v), want null", k, v, ok)
			}
		}
	}
}

// The default reply keeps at most 100 ready beads and says how many it left
// out; full lists them all (vap-1vo4t).
func TestListBeadsSaysWhenReadyBeadsAreLeftOut(t *testing.T) {
	fakeBeads(t)
	var many []string
	for i := range 101 {
		many = append(many, fmt.Sprintf(`{"id":"r-%d","title":"t","status":"open"}`, i))
	}
	if err := os.WriteFile(filepath.Join(os.Getenv("HOME"), "ready.json"), []byte("["+strings.Join(many, ",")+"]"), 0o644); err != nil {
		t.Fatal(err)
	}
	_, url, _ := scopeFixture(t)
	pc := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	for _, c := range []struct {
		full      bool
		rows      int
		truncated any
	}{
		{false, 100, "100 of 101 beads shown; full: true lists them all"},
		{true, 101, nil},
	} {
		out, text, isErr := pc.call("list_beads", map[string]any{"repo": "vapula-bot/r", "ready": true, "full": c.full})
		if isErr {
			t.Fatalf("list_beads = %s", text)
		}
		if n := len(out["beads"].([]any)); n != c.rows || out["truncated"] != c.truncated {
			t.Errorf("full %v: %d beads, truncated %v; want %d, %v", c.full, n, out["truncated"], c.rows, c.truncated)
		}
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

// fakeInheritingBeads puts a bd on PATH that emulates bd --parent's label
// inheritance for one enrolled repository: a child of p-1 (labels fleet,
// agent:x and order:PC-7) is created with the parent's labels plus any the
// request names, in $HOME/child_labels one per line; show r-c reads that file
// back, so label remove takes its lines out.
func fakeInheritingBeads(t *testing.T) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := os.MkdirAll(filepath.Join(home, "agent-fleet", "beads", "server-r", ".beads"), 0o755); err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	script := `#!/bin/sh
echo "$*" >> "$HOME/bd.log"
lf="$HOME/child_labels"
case "$*" in
  "show p-1 --json")
    echo '[{"id":"p-1","title":"Fleet epic","status":"open","issue_type":"epic","labels":["fleet","agent:x","order:PC-7"]}]' ;;
  "create --silent --title="*)
    : > "$lf"
    parent="" explicit=""
    for a in "$@"; do
      case "$a" in
        --parent=*) parent=${a#--parent=} ;;
        --labels=*) explicit=${a#--labels=} ;;
      esac
    done
    if [ -n "$parent" ] && [ "$parent" != "p-1" ]; then echo "no such bead: $parent" >&2; exit 1; fi
    if [ "$parent" = "p-1" ]; then
      printf '%s\n' fleet agent:x order:PC-7 >> "$lf"
    fi
    if [ -n "$explicit" ]; then
      oifs=$IFS IFS=','
      for l in $explicit; do [ -n "$l" ] && printf '%s\n' "$l" >> "$lf"; done
      IFS=$oifs
    fi
    awk '!seen[$0]++' "$lf" > "$lf.tmp" && mv "$lf.tmp" "$lf"
    echo r-c ;;
  "label add -- r-c "*)
    printf '%s\n' "$5" >> "$lf"
    awk '!seen[$0]++' "$lf" > "$lf.tmp" && mv "$lf.tmp" "$lf" ;;
  "label remove -- r-c "*)
    awk -v drop="$5" '$0 != drop' "$lf" > "$lf.tmp" && mv "$lf.tmp" "$lf" ;;
  "show r-c --json")
    labels=""
    if [ -f "$lf" ]; then labels=$(awk '{printf "%s\"%s\"", (NR>1 ? "," : ""), $0}' "$lf"); fi
    echo "[{\"id\":\"r-c\",\"title\":\"Child one\",\"status\":\"open\",\"issue_type\":\"task\",\"parent\":\"p-1\",\"labels\":[$labels]}]" ;;
  *) echo "no such bead" >&2; exit 1 ;;
esac
`
	if err := os.WriteFile(filepath.Join(bin, "bd"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
}

// Fleet marks may not come from a token that may not submit jobs (vap-fhkk,
// Paperclip CIT-544): create_bead refuses them among the labels it names and
// takes off whatever the child inherits from its parent through bd --parent;
// add_label refuses them. A token that may submit jobs, and the owner, keep
// today's behaviour.
func TestFleetMarksNeedSubmitPermission(t *testing.T) {
	fakeInheritingBeads(t)
	srv, url, _ := scopeFixture(t)
	bdLog := func() string {
		raw, _ := os.ReadFile(filepath.Join(os.Getenv("HOME"), "bd.log"))
		return string(raw)
	}
	no := false
	for i := range srv.vapulaCfg.APIClients {
		switch srv.vapulaCfg.APIClients[i].Name {
		case "paperclip": // writes beads, may not submit jobs
			srv.vapulaCfg.APIClients[i].MayWriteBeads = true
			srv.vapulaCfg.APIClients[i].MaySubmitJobs = &no
		case "other": // writes beads, submits (may_submit_jobs absent)
			srv.vapulaCfg.APIClients[i].MayWriteBeads = true
		}
	}
	labelsOf := func(out map[string]any) []string {
		raw, _ := out["labels"].([]any)
		var got []string
		for _, l := range raw {
			got = append(got, l.(string))
		}
		return got
	}
	has := func(labels []string, want string) bool {
		for _, l := range labels {
			if l == want {
				return true
			}
		}
		return false
	}

	// A token that may submit jobs: the child keeps the fleet marks it
	// inherits from its parent, and nothing is taken off.
	sub := &mcpClient{t: t, url: url + "/mcp", token: "tok-other"}
	out, text, isErr := sub.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "Child one",
		"parent": "p-1", "labels": []any{"order:9"}})
	if isErr || out["id"] != "r-c" {
		t.Fatalf("creating client create_bead = %v %s, want r-c", out, text)
	}
	for _, want := range []string{"fleet", "agent:x", "order:PC-7", "order:9"} {
		if !has(labelsOf(out), want) {
			t.Errorf("creating client's child labels = %v, want %q kept", labelsOf(out), want)
		}
	}
	if strings.Contains(bdLog(), "label remove") {
		t.Errorf("a token that may submit jobs had marks taken off: %q", bdLog())
	}

	// A token that may not: the child comes back without the fleet marks it
	// inherited, and without them on file; the labels it named that are not
	// marks (fleet:held holds the fleet off) stay.
	pcn := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	out, text, isErr = pcn.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "Child one",
		"parent": "p-1", "labels": []any{"order:9", "fleet:held"}})
	if isErr || out["id"] != "r-c" {
		t.Fatalf("restricted create_bead = %v %s, want r-c", out, text)
	}
	got := labelsOf(out)
	for _, want := range []string{"order:9", "order:PC-7", "fleet:held"} {
		if !has(got, want) {
			t.Errorf("restricted child labels = %v, want %q kept", got, want)
		}
	}
	for _, unwanted := range []string{"fleet", "agent:x"} {
		if has(got, unwanted) {
			t.Errorf("restricted child labels = %v, want the inherited %q taken off", got, unwanted)
		}
	}
	for _, l := range []string{"label remove -- r-c fleet\n", "label remove -- r-c agent:x\n"} {
		if !strings.Contains(bdLog(), l) {
			t.Errorf("bd calls = %q, want %q", bdLog(), l)
		}
	}

	// The marks it names are refused before bd runs, over MCP and REST, in
	// create_bead and add_label; case variants, older agent marks, and
	// comma-smuggled marks count too.
	before := bdLog()
	for _, c := range []struct {
		tool string
		args map[string]any
		want string
	}{
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "labels": []any{"order:1", "agent:y"}}, "fleet mark agent:y"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "labels": []any{"AGENT:y"}}, "fleet mark AGENT:y"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "labels": []any{"order:1,fleet"}}, "fleet mark fleet"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "labels": []any{"order:1, agent:y"}}, "fleet mark agent:y"},
		{"create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "parent": "p-1", "labels": []any{"tier:local"}}, "fleet mark tier:local"},
		{"add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-c", "label": "fleet"}, "fleet mark fleet"},
		{"add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-c", "label": "FLEET"}, "fleet mark FLEET"},
		{"add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-c", "label": "Agent:local"}, "fleet mark Agent:local"},
		{"add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-c", "label": "order:1,fleet"}, "fleet mark fleet"},
	} {
		if _, text, isErr := pcn.call(c.tool, c.args); !isErr || !strings.Contains(text, "may not submit jobs") || !strings.Contains(text, c.want) {
			t.Errorf("%s %v = %q (error %v), want a refusal naming the mark", c.tool, c.args, text, isErr)
		}
	}
	if status := doReq(t, http.MethodPost, url+"/api/v1/beads", "tok-pc", `{"repo":"vapula-bot/r","title":"x","parent":"p-1","labels":["fleet"]}`); status != http.StatusForbidden {
		t.Errorf("REST create_bead with a fleet mark = %d, want 403", status)
	}
	if status := doReq(t, http.MethodPost, url+"/api/v1/beads", "tok-pc", `{"repo":"vapula-bot/r","title":"x","labels":["order:1,fleet"]}`); status != http.StatusForbidden {
		t.Errorf("REST create_bead with a comma-smuggled fleet mark = %d, want 403", status)
	}
	if bdLog() != before {
		t.Errorf("a refused label ran bd: %q", strings.TrimPrefix(bdLog(), before))
	}

	// A scoped client with no contacts cannot submit jobs even when
	// may_submit_jobs is absent, so it also gets no fleet marks.
	srv.vapulaCfg.APIClients = append(srv.vapulaCfg.APIClients, hostconfig.VapulaAPIClient{
		Name: "beads-only", TokenSHA256: tokenHash("tok-beads-only"),
		Repos: []string{"vapula-bot/*"}, MayWriteBeads: true,
	})
	srv.auth.tokenHashes[tokenHash("tok-beads-only")] = "beads-only"
	beadsOnly := &mcpClient{t: t, url: url + "/mcp", token: "tok-beads-only"}
	out, text, isErr = beadsOnly.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "Child two", "parent": "p-1"})
	if isErr || out["id"] != "r-c" {
		t.Fatalf("beads-only create_bead = %v %s, want r-c", out, text)
	}
	if has(labelsOf(out), "fleet") || has(labelsOf(out), "agent:x") || !has(labelsOf(out), "order:PC-7") {
		t.Errorf("beads-only child labels = %v, want fleet/agent:x stripped and order:PC-7 kept", labelsOf(out))
	}
	if _, text, isErr := beadsOnly.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "x", "labels": []any{"fleet"}}); !isErr || !strings.Contains(text, "may not submit jobs") {
		t.Errorf("beads-only explicit fleet label = %q (error %v), want refusal", text, isErr)
	}

	// A token that may submit jobs still labels; the owner is untouched.
	if out, text, isErr := sub.call("add_label", map[string]any{"repo": "vapula-bot/r", "id": "r-c", "label": "fleet"}); isErr || out["id"] != "r-c" {
		t.Errorf("creating client add_label = %v %s", out, text)
	}
	owner := &mcpClient{t: t, url: url + "/mcp", token: "tok-owner"}
	if out, text, isErr := owner.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "Child one", "parent": "p-1"}); isErr || !has(labelsOf(out), "fleet") {
		t.Errorf("owner create_bead under a fleet parent = %v %s, want the marks inherited", out, text)
	}
}

// When a restricted token creates a child under a parent and bd fails while
// inspecting or stripping inherited fleet marks, create_bead must fail loudly
// (502) rather than silently returning 201 with fleet marks left on the bead.
func TestFleetMarkStripFailuresAreReported(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := os.MkdirAll(filepath.Join(home, "agent-fleet", "beads", "server-r", ".beads"), 0o755); err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	script := `#!/bin/sh
echo "$*" >> "$HOME/bd.log"
case "$*" in
  "create --silent --title="*)
    if [ -f "$HOME/fail_show" ]; then echo r-noshow; else echo r-norem; fi ;;
  "show r-noshow --json")
    echo "dolt timeout" >&2; exit 1 ;;
  "show r-norem --json")
    echo '[{"id":"r-norem","title":"Child","status":"open","parent":"p-1","labels":["fleet","agent:x","order:PC-7"]}]' ;;
  "label remove -- r-norem fleet")
    echo "remove failed" >&2; exit 1 ;;
  "label remove -- r-norem agent:x")
    exit 0 ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
`
	if err := os.WriteFile(filepath.Join(bin, "bd"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))

	srv, url, _ := scopeFixture(t)
	no := false
	for i := range srv.vapulaCfg.APIClients {
		if srv.vapulaCfg.APIClients[i].Name == "paperclip" {
			srv.vapulaCfg.APIClients[i].MayWriteBeads = true
			srv.vapulaCfg.APIClients[i].MaySubmitJobs = &no
		}
	}
	pcn := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}

	// 1. bd show fails right after create with parent -> must return error (not 201).
	if err := os.WriteFile(filepath.Join(home, "fail_show"), []byte("1"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, text, isErr := pcn.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "Child", "parent": "p-1"}); !isErr || !strings.Contains(text, "inherited labels could not be checked") {
		t.Errorf("create_bead when post-create show fails = %q (error %v), want inherited-label error", text, isErr)
	}
	if status := doReq(t, http.MethodPost, url+"/api/v1/beads", "tok-pc", `{"repo":"vapula-bot/r","title":"Child","parent":"p-1"}`); status != http.StatusBadGateway {
		t.Errorf("REST create_bead when post-create show fails = %d, want 502", status)
	}

	// 2. bd label remove fails for fleet -> still attempts to remove agent:x and returns 502.
	_ = os.Remove(filepath.Join(home, "fail_show"))
	if _, text, isErr := pcn.call("create_bead", map[string]any{"repo": "vapula-bot/r", "title": "Child", "parent": "p-1"}); !isErr || !strings.Contains(text, "inherited label fleet") {
		t.Errorf("create_bead when remove fails = %q (error %v), want remove error naming fleet", text, isErr)
	}
	raw, _ := os.ReadFile(filepath.Join(home, "bd.log"))
	if !strings.Contains(string(raw), "label remove -- r-norem agent:x\n") {
		t.Errorf("bd.log = %q, want agent:x removal attempted even after fleet removal failed", string(raw))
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
