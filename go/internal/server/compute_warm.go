package server

import (
	"encoding/json"
	"net/url"
	"strconv"
	"strings"

	"vapula.dev/vapula/internal/runner"
)

// Kept build directories in the choice of a host: docs/compute-offload.md, "Choosing a host",
// step 6. A runner lists the slots it holds in every heartbeat, by key; the same key is computed
// here for the run being placed, and a host that lists it free is preferred, since the build
// starts warm there and nowhere else.

// computeTicketClient is the client every run ticket is signed for; a slot's key is made of it.
const computeTicketClient = "cli"

// heldSlot is one slot of a heartbeat.
type heldSlot struct {
	Key  string `json:"key"`
	Free bool   `json:"free"`
}

// freeSlots is the keys of the slots no run holds.
func freeSlots(slots []heldSlot) map[string]bool {
	out := make(map[string]bool, len(slots))
	for _, s := range slots {
		if s.Free {
			out[s.Key] = true
		}
	}
	return out
}

// slotWant is the kept build directory a run asks for; the zero value asks for none.
type slotWant struct {
	repo, key string
	maxBytes  int64 // what the repository asks to keep; 0: the host's usual limit
}

func newSlotWant(repo, tree string, maxBytes int64) slotWant {
	if repo == "" || tree == "" {
		return slotWant{}
	}
	return slotWant{repo: strings.ToLower(repo), key: runner.SlotKey(computeTicketClient, repo, tree), maxBytes: maxBytes}
}

// slotWanted reads the warm object of a run request. One that cannot be read asks for none:
// the runner is the one that refuses it.
func slotWanted(request json.RawMessage) slotWant {
	var req struct {
		Warm struct {
			Repo     string `json:"repo"`
			Tree     string `json:"tree"`
			MaxBytes int64  `json:"max_bytes"`
		} `json:"warm"`
	}
	if json.Unmarshal(request, &req) != nil {
		return slotWant{}
	}
	return newSlotWant(req.Warm.Repo, req.Warm.Tree, req.Warm.MaxBytes)
}

// slotAsked reads the same from the query of a pool listing (bin/vapula run --dry-run).
func slotAsked(q url.Values) slotWant {
	maxBytes, _ := strconv.ParseInt(q.Get("max_bytes"), 10, 64)
	return newSlotWant(q.Get("repo"), q.Get("tree"), maxBytes)
}

// heldBy says whether h holds the slot and no run is using it.
func (s slotWant) heldBy(h *computeHostState) bool { return s.key != "" && h.freeSlots[s.key] }

// roomOn says whether h's own configuration lets the repository keep as much as it asks for.
func (s slotWant) roomOn(h *computeHostState) bool {
	return s.maxBytes > 0 && h.repoMaxBytes[s.repo] >= s.maxBytes
}

// rank orders the hosts that can take the run now: first one that holds its slot, then one that
// would keep a slot as large as it asks for, then any other.
func (s slotWant) rank(h *computeHostState) int {
	switch {
	case s.heldBy(h):
		return 2
	case s.roomOn(h):
		return 1
	}
	return 0
}

// lowerNames is m with its repository names in lower case, as slotWant has them.
func lowerNames(m map[string]int64) map[string]int64 {
	out := make(map[string]int64, len(m))
	for name, n := range m {
		out[strings.ToLower(name)] = n
	}
	return out
}
