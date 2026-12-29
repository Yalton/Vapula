package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"testing"

	"vapula.dev/vapula/internal/runner"
)

const fourteenGiB = 14 << 30

// slotBeat is a heartbeat of an idle runner that lists the tree's slot, free or held.
func slotBeat(key string, free bool) string {
	b, _ := json.Marshal(map[string]any{"running_runs": []string{}, "slots": []any{map[string]any{"key": key, "free": free}}})
	return string(b)
}

// A run goes to the host that holds its tree's kept build directory, over one with more free
// cores; before any host holds it, to one whose own configuration lets the repository keep as
// much as it asks for. It never waits for either (vap-d0k7).
func TestARunGoesWhereItsKeptBuildDirectoryIs(t *testing.T) {
	call := poolTestServer(t, "big", "keeper", "holder")
	register := func(name string, cores int, more string) {
		t.Helper()
		body := fmt.Sprintf(`{"data_url":"http://%s:8787","labels":["rust"],"cores":%d,"max_runs":1,"warm_slots":true%s}`, name, cores, more)
		if code, _, answer := call("/api/v1/compute/hosts/register", name+"-tok", body); code != http.StatusOK {
			t.Fatalf("register %s: %d %v", name, code, answer)
		}
	}
	beat := func(name, body string) {
		t.Helper()
		if code, _, answer := call("/api/v1/compute/hosts/heartbeat", name+"-tok", body); code != http.StatusOK {
			t.Fatalf("heartbeat %s: %d %v", name, code, answer)
		}
	}
	register("big", 16, "")
	register("keeper", 8, fmt.Sprintf(`,"warm_repository_max_bytes":{"Games/Demo":%d}`, fourteenGiB))
	register("holder", 4, "")

	choose := func(repo, tree string, maxBytes int64) any {
		t.Helper()
		warm := map[string]any{"paths": []string{"target"}, "repo": repo, "tree": tree}
		if maxBytes > 0 {
			warm["max_bytes"] = maxBytes
		}
		body, _ := json.Marshal(map[string]any{"request": map[string]any{"cpus": 4, "warm": warm}, "requires": []string{"rust"}, "dry_run": true})
		code, _, answer := call("/api/v1/compute/runs", "client-tok", string(body))
		if code != http.StatusCreated {
			t.Fatalf("run for %s %s: %d %v", repo, tree, code, answer)
		}
		return answer["host"]
	}
	want := func(why, host string, got any) {
		t.Helper()
		if got != host {
			t.Fatalf("%s: went to %v, want %s", why, got, host)
		}
	}
	want("no slot anywhere", "big", choose("games/demo", "t1", 0))
	want("asks for the most keeper allows", "keeper", choose("games/demo", "t1", fourteenGiB))
	want("asks for one byte more than any host allows", "big", choose("games/demo", "t1", fourteenGiB+1))
	want("another repository asks for as much", "big", choose("games/other", "t1", fourteenGiB))

	key := runner.SlotKey("cli", "games/demo", "t1")
	beat("holder", slotBeat(key, true))
	want("holder has the slot", "holder", choose("games/demo", "t1", 0))
	want("the slot comes before room for a new one", "holder", choose("games/demo", "t1", fourteenGiB))
	want("another tree", "big", choose("games/demo", "t2", 0))
	register("holder", 4, "")
	want("registered again", "holder", choose("games/demo", "t1", 0))

	// What bin/vapula's --dry-run reads.
	asked := url.Values{"repo": {"games/demo"}, "tree": {"t1"}, "max_bytes": {fmt.Sprint(fourteenGiB)}}
	_, _, pool := call("/api/v1/compute/pool?"+asked.Encode(), "client-tok", "")
	for _, h := range pool["hosts"].([]any) {
		m := h.(map[string]any)
		if m["slot"] != (m["name"] == "holder") || m["slot_room"] != (m["name"] == "keeper") || m["warm_slots"] != true {
			t.Fatalf("pool lists %v", m)
		}
	}

	beat("holder", slotBeat(key, false))
	want("a run holds the slot", "big", choose("games/demo", "t1", 0))
	beat("holder", slotBeat(key, true))
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":4},"requires":["rust"],"host":"holder"}`); code != http.StatusCreated {
		t.Fatalf("filling holder: %d %v", code, answer)
	}
	want("holder is full: the run does not wait", "big", choose("games/demo", "t1", 0))
	beat("big", slotBeat(key, true))
	beat("big", `{"running_runs":[],"slots":[]}`)
	want("big's slot was deleted", "keeper", choose("games/demo", "t1", fourteenGiB))
}
