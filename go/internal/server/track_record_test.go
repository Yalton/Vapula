package server

import (
	"context"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// vap-dqju.10: GET /api/track-record counts the settled fleet pull requests
// per risk, tier and model, as the Settings track record reads them.
func TestTheTrackRecordCountsHowTheOwnerTreatedFleetPRs(t *testing.T) {
	_, url, st := scopeFixture(t)
	ctx := context.Background()
	opened := time.Date(2026, 12, 12, 10, 0, 0, 0, time.UTC)
	note := func(n int, model, tier string, lines int, evidence bool) {
		t.Helper()
		if err := st.NoteFleetPull(ctx, store.FleetPull{Repo: "org/r", Number: n, Source: "vapula-direct", WorkRef: "w",
			Agent: "a", Model: model, Tier: tier, LinesChanged: lines, Evidence: evidence, FleetSHA: "x"}, opened); err != nil {
			t.Fatal(err)
		}
	}
	note(1, "opus", "frontier", 10, true)
	note(2, "opus", "frontier", 30, false)
	note(3, "deep", "local", 20, false)
	note(4, "deep", "local", -1, false) // stays open
	secs := func(v int64) *int64 { return &v }
	for _, s := range []struct {
		n       int
		outcome string
		secs    *int64
	}{{1, "merged_unchanged", secs(600)}, {2, "merged_owner_commits", secs(1800)}, {3, "closed_unmerged", nil}} {
		if _, err := st.SettleFleetPull(ctx, "org/r", s.n, s.outcome, s.secs, opened.Add(time.Hour)); err != nil {
			t.Fatal(err)
		}
	}
	code, out := call(t, "GET", url+"/api/track-record", "tok-owner", "")
	if code != 200 || out["settled"] != 3.0 || out["open"] != 1.0 || out["since"] != "2026-12-12T10:00:00Z" {
		t.Fatalf("track record = %d %v", code, out)
	}
	group := func(list, key string) map[string]any {
		for _, g := range out[list].([]any) {
			if m := g.(map[string]any); m["key"] == key {
				return m
			}
		}
		t.Fatalf("%s has no %s: %v", list, key, out[list])
		return nil
	}
	opus := group("by_model", "opus")
	if opus["total"] != 2.0 || opus["merged_unchanged"] != 1.0 || opus["merged_owner_commits"] != 1.0 ||
		opus["unchanged_rate"] != 0.5 || opus["evidence_rate"] != 0.5 || opus["median_merge_seconds"] != 1200.0 || opus["median_lines"] != 20.0 {
		t.Fatalf("opus = %v", opus)
	}
	local := group("by_tier", "local")
	if local["total"] != 1.0 || local["closed_unmerged"] != 1.0 || local["unchanged_rate"] != 0.0 || local["median_merge_seconds"] != nil {
		t.Fatalf("local = %v", local)
	}
	if unrated := group("by_risk", "unrated"); unrated["total"] != 3.0 {
		t.Fatalf("unrated = %v", unrated)
	}
}
