package server

import (
	"reflect"
	"testing"
)

func TestFleetLadderMapsTiersToAgents(t *testing.T) {
	for raw, want := range map[string][]string{
		`{"ladder":["local","local-coder","frontier"]}`: {"local", "frontier"},
		`{"ladder":["local-coder","local"]}`:            {"local"},
		`{"ladder":["claude","mystery"]}`:               {"frontier"},
		`{"tier":"local"}`:                              nil,
	} {
		if got := fleetLadder([]byte(raw)); !reflect.DeepEqual(got, want) {
			t.Fatalf("fleetLadder(%s) = %v, want %v", raw, got, want)
		}
	}
}
