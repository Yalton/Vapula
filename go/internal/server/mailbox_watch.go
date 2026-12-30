package server

import (
	"context"
	"fmt"
	"os"
	"time"

	"vapula.dev/vapula/internal/scheduler"
)

// A watched standing mailbox nobody reads (vap-m9dal). Its holder reads it
// on a schedule, so silence past the limit in signals.watch_mailboxes means
// that schedule stopped, which the holder cannot report itself. vapulad
// files one agent fault per silence and notes on it when the mailbox is read
// again. The last read and the silence already filed are stored, so a
// restart neither restarts the clock nor files a second time.

const (
	mailboxUnreadPhase = "mailbox_unread"
	mailboxReadKey     = "mailbox_read:"   // + mailbox: when its holder last called inbox
	mailboxSilentKey   = "mailbox_silent:" // + mailbox: the last read a fault was filed for, 0 none
)

// checkMailboxes runs one pass over the watched mailboxes. Only the
// WatchFaults loop calls it.
func (s *Server) checkMailboxes(ctx context.Context, now time.Time) {
	if s.faultWatch.mailboxSince.IsZero() {
		s.faultWatch.mailboxSince = now
	}
	held := s.standingMailboxes()
	for box, hours := range s.SignalsConfig().WatchMailboxes {
		limit := time.Duration(hours * float64(time.Hour))
		if _, ok := held[box]; !ok || limit <= 0 {
			continue
		}
		if err := s.checkMailbox(ctx, box, limit, now); err != nil {
			fmt.Fprintf(os.Stderr, "mailbox watch %s: %v\n", box, err)
		}
	}
}

func (s *Server) checkMailbox(ctx context.Context, box string, limit time.Duration, now time.Time) error {
	read, err := s.store.Meta(ctx, mailboxReadKey+box)
	if err != nil {
		return err
	}
	if read == 0 { // never read: count from the first check
		read = now.Unix()
		if err := s.store.SetMeta(ctx, mailboxReadKey+box, read); err != nil {
			return err
		}
	}
	filed, err := s.store.Meta(ctx, mailboxSilentKey+box)
	if err != nil {
		return err
	}
	title := "Nobody has read the " + box + " mailbox"
	if filed != 0 && read > filed {
		if err := s.noteMailboxRead(ctx, title, time.Unix(read, 0)); err != nil {
			return err
		}
		filed = 0
		if err := s.store.SetMeta(ctx, mailboxSilentKey+box, filed); err != nil {
			return err
		}
	}
	// Half the limit after the first check: a holder that could not reach
	// vapulad while it was down gets to read before it is judged.
	if filed != 0 || now.Unix()-read <= int64(limit.Seconds()) || now.Sub(s.faultWatch.mailboxSince) < limit/2 {
		return nil
	}
	if err := s.FileAgentFault(ctx, scheduler.AgentFault{Title: title, Phase: mailboxUnreadPhase,
		Detail: fmt.Sprintf("Mailbox %s was last read at %s, more than %s ago.", box, time.Unix(read, 0).UTC().Format(time.RFC3339), limit),
	}); err != nil {
		return err
	}
	return s.store.SetMeta(ctx, mailboxSilentKey+box, read)
}

// noteMailboxRead adds "read again" to the open fault bead titled title; a
// bead already closed gets nothing.
func (s *Server) noteMailboxRead(ctx context.Context, title string, at time.Time) error {
	db, beads := s.faultStore()
	open, err := beads.WithLabel(ctx, db, agentFaultLabel+":"+mailboxUnreadPhase, false)
	if err != nil {
		return err
	}
	for _, b := range open {
		if b.Title == title {
			return beads.Note(ctx, db, b.ID, "Read again at "+at.UTC().Format(time.RFC3339)+".")
		}
	}
	return nil
}
