package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// fakeProjectBD keeps each bead as a folder in $FAKE_BD_STATE (status, type,
// parent, assignee, one label per line in labels) and answers bd show, label
// add/remove, list and close from it.
const fakeProjectBD = `#!/bin/sh
st="$FAKE_BD_STATE"
echo "$*" >> "$st/log"
case "$1" in
show)
  d="$st/$2"
  [ -d "$d" ] || { echo '[]'; exit 0; }
  labels=$(sed 's/.*/"&"/' "$d/labels" | paste -sd, -)
  printf '[{"id":"%s","status":"%s","issue_type":"%s","parent":"%s","assignee":"%s","labels":[%s]}]\n' \
    "$2" "$(cat "$d/status")" "$(cat "$d/type")" "$(cat "$d/parent")" "$(cat "$d/assignee")" "$labels" ;;
list)
  want=open; case "$*" in *"--status closed"*) want=closed ;; esac
  for d in "$st"/*/; do
    s=$(cat "$d/status"); [ "$want" = closed ] && [ "$s" != closed ] && continue
    [ "$want" = open ] && [ "$s" = closed ] && continue
    id=$(basename "$d"); labels=$(sed 's/.*/"&"/' "$d/labels" | paste -sd, -)
    printf '{"id":"%s","status":"%s","issue_type":"%s","parent":"%s","labels":[%s]}\n' \
      "$id" "$(cat "$d/status")" "$(cat "$d/type")" "$(cat "$d/parent")" "$labels"
  done | paste -sd, - | sed 's/^/[/; s/$/]/' ;;
label)
  d="$st/$4"
  if [ "$2" = add ]; then echo "$5" >> "$d/labels"; else grep -vxF "$5" "$d/labels" > "$d/l.tmp"; mv "$d/l.tmp" "$d/labels"; fi ;;
close)
  echo closed > "$st/$2/status"; echo "$*" > "$st/$2/closed" ;;
esac
`

type projectBeadsFixture struct {
	t     *testing.T
	srv   *Server
	url   string
	state string
}

func newProjectBeadsFixture(t *testing.T) *projectBeadsFixture {
	t.Helper()
	srv, url, _ := scopeFixture(t)
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := os.MkdirAll(filepath.Join(home, "agent-fleet", "beads", "server-lab", ".beads"), 0o700); err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	if err := os.WriteFile(filepath.Join(bin, "bd"), []byte(fakeProjectBD), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
	state := t.TempDir()
	t.Setenv("FAKE_BD_STATE", state)
	settings := `{"version":1,"agents":[{"id":"anvil","name":"Anvil","engine":{"runtime":"opencode","provider":"local","model":"deep"},"modes":["direct"]},{"id":"forge","name":"Forge","engine":{"runtime":"opencode","provider":"local","model":"deep"},"modes":["direct"]}]}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	projects := `[{"id":"p1","repo":"agents/lab","database":"lab","epics":["lab-1"],"agent":"anvil","state":"active"},
{"id":"p2","repo":"agents/lab","database":"lab","epics":["lab-9"],"agent":"anvil","state":"planning","plan_beads":{"k":"lab-9.1"}}]`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "projects.json"), []byte(projects), 0o600); err != nil {
		t.Fatal(err)
	}
	return &projectBeadsFixture{t: t, srv: srv, url: url, state: state}
}

func (f *projectBeadsFixture) bead(id, status, kind, parent, assignee string, labels ...string) {
	f.t.Helper()
	d := filepath.Join(f.state, id)
	if err := os.MkdirAll(d, 0o700); err != nil {
		f.t.Fatal(err)
	}
	text := ""
	for _, l := range labels {
		text += l + "\n"
	}
	for name, v := range map[string]string{"status": status, "type": kind, "parent": parent, "assignee": assignee, "labels": text} {
		if err := os.WriteFile(filepath.Join(d, name), []byte(v), 0o600); err != nil {
			f.t.Fatal(err)
		}
	}
}

func (f *projectBeadsFixture) labels(id string) []string {
	f.t.Helper()
	raw, err := os.ReadFile(filepath.Join(f.state, id, "labels"))
	if err != nil {
		f.t.Fatal(err)
	}
	return strings.Fields(string(raw))
}

func (f *projectBeadsFixture) status(id string) string {
	raw, _ := os.ReadFile(filepath.Join(f.state, id, "status"))
	return strings.TrimSpace(string(raw))
}

// vap-dqju.3: the Projects page lists plan:pending beads no planning chat
// owns; approve takes the label off, dismiss closes the bead, and a bead that
// is not pending or belongs to a planning project is refused.
func TestAPendingBeadIsListedApprovedAndDismissed(t *testing.T) {
	f := newProjectBeadsFixture(t)
	f.bead("lab-5", "open", "task", "", "", "plan:pending", "review")
	f.bead("lab-6", "open", "task", "", "", "plan:pending")
	f.bead("lab-7", "open", "task", "", "")
	f.bead("lab-9.1", "open", "task", "lab-9", "", "plan:pending")

	code, out := call(t, "GET", f.url+"/api/projects/repo?repo=agents/lab", "tok-owner", "")
	view, _ := out["view"].(map[string]any)
	var listed []string
	if view != nil {
		pending, _ := view["pending_approval"].([]any)
		for _, b := range pending {
			listed = append(listed, b.(map[string]any)["id"].(string))
		}
	}
	slices.Sort(listed)
	if code != http.StatusOK || !slices.Equal(listed, []string{"lab-5", "lab-6"}) {
		t.Fatalf("repo view = %d pending %v (%v)", code, listed, out)
	}

	pending := func(action, bead string) (int, map[string]any) {
		body, _ := json.Marshal(map[string]string{"repo": "agents/lab", "bead": bead})
		return call(t, "POST", f.url+"/api/projects/pending/"+action, "tok-owner", string(body))
	}
	if code, out := pending("approve", "lab-5"); code != http.StatusOK || out["state"] != "approved" {
		t.Fatalf("approve = %d %v", code, out)
	}
	if got := f.labels("lab-5"); !slices.Equal(got, []string{"review"}) {
		t.Fatalf("lab-5 labels after approve = %v", got)
	}
	if code, out := pending("dismiss", "lab-6"); code != http.StatusOK || out["state"] != "dismissed" || f.status("lab-6") != "closed" {
		t.Fatalf("dismiss = %d %v, status %s", code, out, f.status("lab-6"))
	}
	for _, bead := range []string{"lab-7", "lab-9.1", "lab-404", "lab-6"} {
		if code, _ := pending("approve", bead); code != http.StatusConflict {
			t.Fatalf("approve %s = %d, want 409", bead, code)
		}
	}
	if code, _ := pending("approve", "--force"); code != http.StatusBadRequest {
		t.Fatalf("approve of a flag = %d, want 400", code)
	}
	if code, _ := pending("approve", "lab-5"); code == http.StatusOK {
		t.Fatal("an approved bead was approved again")
	}
	if code, _ := call(t, "POST", f.url+"/api/projects/pending/approve", "tok-pc", `{"repo":"agents/lab","bead":"lab-5"}`); code == http.StatusOK {
		t.Fatal("a scoped API client approved a bead")
	}
}

// vap-dqju.3: a bead under a running project's epic is pinned to an agent
// with an agent: label and recorded on the project; null takes the pin off. A
// bead the fleet gave up on is retried; a running, held or foreign bead is
// refused.
func TestABeadUnderARunningProjectIsPinnedToAnAgent(t *testing.T) {
	f := newProjectBeadsFixture(t)
	f.bead("lab-1", "open", "epic", "", "", "agent:anvil")
	f.bead("lab-1.1", "open", "task", "lab-1", "")
	f.bead("lab-1.2", "open", "task", "lab-1", "", "agent:anvil", "fleet:failed", "human")
	f.bead("lab-1.3", "in_progress", "task", "lab-1", "someone")
	f.bead("lab-1.4", "open", "task", "lab-1", "", "fleet:held")
	f.bead("lab-1.5", "open", "task", "lab-1", "", "human")
	f.bead("lab-2.1", "open", "task", "lab-2", "")
	pin := func(project, bead, agent string) (int, map[string]any) {
		return call(t, "POST", f.url+"/api/projects/"+project+"/beads/"+bead+"/agent", "tok-owner", `{"agent":`+agent+`}`)
	}

	code, out := pin("p1", "lab-1.1", `"forge"`)
	project, _ := out["project"].(map[string]any)
	pins, _ := project["bead_pins"].(map[string]any)
	if code != http.StatusOK || out["agent"] != "forge" || out["before"] != nil || pins["lab-1.1"] != "forge" {
		t.Fatalf("pin = %d %v", code, out)
	}
	if got := f.labels("lab-1.1"); !slices.Equal(got, []string{"agent:forge"}) {
		t.Fatalf("lab-1.1 labels = %v", got)
	}
	code, out = pin("p1", "lab-1.1", `null`)
	project, _ = out["project"].(map[string]any)
	pins, _ = project["bead_pins"].(map[string]any)
	if code != http.StatusOK || out["before"] != "forge" || pins["lab-1.1"] != nil || len(f.labels("lab-1.1")) != 0 {
		t.Fatalf("unpin = %d %v, labels %v", code, out, f.labels("lab-1.1"))
	}

	code, out = pin("p1", "lab-1.2", `"forge"`)
	if got := f.labels("lab-1.2"); code != http.StatusOK || out["retried"] != true || !slices.Equal(got, []string{"agent:forge"}) {
		t.Fatalf("retry pin = %d %v, labels %v", code, out, got)
	}

	// A bead waiting on the owner stays held: the pin only names its agent.
	code, out = pin("p1", "lab-1.5", `"forge"`)
	if got := f.labels("lab-1.5"); code != http.StatusOK || out["retried"] != false || !slices.Equal(got, []string{"human", "agent:forge"}) {
		t.Fatalf("human pin = %d %v, labels %v", code, out, got)
	}

	for _, c := range []struct{ project, bead, agent string }{
		{"p1", "lab-1.3", `"forge"`}, // being worked
		{"p1", "lab-1.4", `"forge"`}, // held
		{"p1", "lab-1", `"forge"`},   // the epic itself
		{"p1", "lab-2.1", `"forge"`}, // another epic's bead
		{"p2", "lab-9.1", `"forge"`}, // project not running
	} {
		if code, out := pin(c.project, c.bead, c.agent); code != http.StatusConflict {
			t.Fatalf("pin %s/%s = %d %v, want 409", c.project, c.bead, code, out)
		}
	}
	if code, _ := pin("p1", "lab-1.1", `"ghost"`); code != http.StatusBadRequest {
		t.Fatalf("pin to an unknown agent = %d, want 400", code)
	}
	if code, _ := call(t, "POST", f.url+"/api/projects/p1/beads/lab-1.1/agent", "tok-owner", `{}`); code != http.StatusBadRequest {
		t.Fatalf("pin without agent = %d, want 400", code)
	}
	if code, _ := pin("nope", "lab-1.1", `"forge"`); code != http.StatusNotFound {
		t.Fatalf("pin on a missing project = %d, want 404", code)
	}
}
