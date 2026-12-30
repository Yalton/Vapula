package server

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"
)

// vap-m9dal: a mailbox read by the hour files nothing; one missed check files
// one bead and the next read notes on it. A longer silence adds one note on
// that open bead, and later passes and a restart add nothing.
func TestAMailboxNobodyReadsFilesOneFaultPerSilence(t *testing.T) {
	srv, url := standingMailboxFixture(t)
	fb := &watchBeads{}
	now := time.Date(2026, 3, 1, 8, 30, 0, 0, time.UTC)
	configure := func(s *Server) {
		s.faultBeads = fb
		s.now = func() time.Time { return now }
		s.vapulaCfg.Canary.FaultDatabase = "vap"
		s.vapulaCfg.Signals.WatchMailboxes = map[string]float64{"paperclip-supervisor": 1.5, "nobody-holds-this": 1.5}
	}
	configure(srv)
	holder := &mcpClient{t: t, url: url + "/mail-mcp", token: "tok-pc"}
	read := func() {
		t.Helper()
		if _, text, isErr := inboxOf(t, holder, nil); isErr {
			t.Fatalf("inbox: %s", text)
		}
	}
	pass := func(s *Server, d time.Duration) {
		for end := now.Add(d); now.Before(end); {
			now = now.Add(faultCheckEvery)
			s.checkMailboxes(context.Background(), now)
		}
	}

	srv.checkMailboxes(context.Background(), now)
	for range 4 { // hourly checks
		pass(srv, time.Hour)
		read()
	}
	if len(fb.created) != 0 {
		t.Fatalf("hourly reads filed %+v", fb.created)
	}

	pass(srv, 2*time.Hour) // one check is missed
	read()
	pass(srv, time.Hour)
	if len(fb.created) != 1 {
		t.Fatalf("one missed check filed %+v, want one bead", fb.created)
	}
	bead := fb.created[0]
	if bead.Title != "Nobody has read the paperclip-supervisor mailbox" || !slices.Contains(bead.Labels, "agent-fault") ||
		!strings.Contains(bead.Description, "another agent must take this") {
		t.Fatalf("bead = %+v", bead)
	}
	if notes := fb.notes["vap-w1"]; len(notes) != 1 || !strings.HasPrefix(notes[0], "Read again at ") {
		t.Fatalf("notes = %v, want one read-again note", fb.notes)
	}

	read()
	pass(srv, 3*time.Hour) // the checks stop, the bead still open
	if len(fb.created) != 1 || len(fb.notes["vap-w1"]) != 2 {
		t.Fatalf("second silence: beads %+v, notes %v; want one note on the open bead", fb.created, fb.notes)
	}

	// A restarted vapulad on the same store knows the silence was filed.
	restarted := New(srv.cfg, srv.store)
	restarted.vapulaCfg = srv.vapulaCfg
	configure(restarted)
	restarted.checkMailboxes(context.Background(), now)
	pass(restarted, 3*time.Hour)
	if len(fb.created) != 1 || len(fb.notes["vap-w1"]) != 2 {
		t.Fatalf("after a restart: beads %+v, notes %v", fb.created, fb.notes)
	}
}

// A silence that began while vapulad was down is judged only after the holder
// has had half the limit to read.
func TestAMailboxIsNotJudgedRightAfterARestart(t *testing.T) {
	srv, _ := standingMailboxFixture(t)
	fb := &watchBeads{}
	now := time.Date(2026, 3, 1, 8, 30, 0, 0, time.UTC)
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = "vap"
	srv.vapulaCfg.Signals.WatchMailboxes = map[string]float64{"paperclip-supervisor": 2}
	if err := srv.store.SetMeta(context.Background(), mailboxReadKey+"paperclip-supervisor", now.Add(-5*time.Hour).Unix()); err != nil {
		t.Fatal(err)
	}
	srv.checkMailboxes(context.Background(), now)
	srv.checkMailboxes(context.Background(), now.Add(50*time.Minute))
	if len(fb.created) != 0 {
		t.Fatalf("filed %+v within half the limit", fb.created)
	}
	srv.checkMailboxes(context.Background(), now.Add(time.Hour))
	if len(fb.created) != 1 {
		t.Fatalf("filed %+v, want one", fb.created)
	}
}
