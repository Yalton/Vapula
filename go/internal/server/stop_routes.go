package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

// Blocked jobs go back to the program that sent them (vap-wulp,
// notify.StopRouteOf). A job's thread records its API client only when a
// scoped client sent it (clientName); StopSender checks the client is still
// one when the job ends, so a client since made an owner token, or removed,
// leaves the stop with the owner.

// stopMailSender is the sender a stop mail to a standing mailbox carries:
// vapulad itself, which has no session to reply to.
const stopMailSender = "vapula"

// StopSender is client when it is a scoped API client in the configuration
// now, else "" (scheduler.Scheduler.SenderOf).
// A client with no token_sha256 cannot sign in, so cannot read the job,
// and is no sender either.
func (s *Server) StopSender(client string) string {
	if c := s.apiClient(client); c.scoped() && c.TokenSHA256 != "" {
		return c.Name
	}
	return ""
}

// routedNow is store.RoutedNow, and for a stop sent back to its sender,
// that the sender is still one: a client removed or revoked since cannot
// read the job, so the owner has it again.
func (s *Server) routedNow(r *store.ThreadStopRoute, th store.Thread) bool {
	if !store.RoutedNow(r, th) {
		return false
	}
	return r.Route != notify.RouteSender || s.StopSender(r.Target) != ""
}

// TellSender mails sender's first standing mailbox about its blocked job,
// once per job and report (scheduler.Scheduler.TellSender): a rerun resets
// the job's attempts, so the key is the report itself, and a rerun that
// stops with the same report is not mailed twice. A sender with no
// standing mailbox reads the job through the API, and is sent nothing.
func (s *Server) TellSender(ctx context.Context, sender string, e notify.JobEnd) error {
	c := s.apiClient(sender)
	if !c.scoped() || len(c.Mailboxes) == 0 || s.store == nil {
		return nil
	}
	// The first mailbox this client holds: a name another client claimed
	// first is that client's, and is never sent this job's report.
	held := s.standingMailboxes()
	box := ""
	for _, b := range c.Mailboxes {
		if held[b] == c.Name {
			box = b
			break
		}
	}
	if box == "" {
		return nil
	}
	now := time.Now()
	jobID := e.ExternalID
	if jobID == "" {
		jobID = e.ItemID
	}
	body := stopMailBody(e, jobID)
	sum := sha256.Sum256([]byte(body))
	_, _, err := s.store.SendCoordMailOnce(ctx, store.CoordMail{
		ID: "cm-" + randomMailID(), SenderPrincipal: stopMailSender, RecipientKey: store.StandingMailboxKey(box),
		Body: body, Priority: "normal", State: "queued", CreatedAt: now.Unix(),
		ExpiresAt: now.Add(HeldMailWindow).Unix(),
	}, box, fmt.Sprintf("stop:%s:%d:%s", e.ItemID, e.EndedAt, hex.EncodeToString(sum[:8])))
	return err
}

// stopMailBody tells a sender its job ended blocked: which job, what it
// reported, and where to read it. vapulad has no session to reply to.
func stopMailBody(e notify.JobEnd, jobID string) string {
	var b strings.Builder
	title := strings.Join(strings.Fields(e.Title), " ")
	if title == "" {
		title = jobID
	}
	fmt.Fprintf(&b, "Your job %q (%s) in %s ended blocked, with no commit and no pull request.\n", title, jobID, e.Repo)
	f := ownertext.Facts{Repo: e.Repo, Title: e.Title, State: e.FinalState, Phase: e.Phase, ErrorKind: e.ErrorKind, Detail: e.ErrorDetail}
	if lack := ownertext.JoinLacking(ownertext.Lacking(f)); lack != "" {
		fmt.Fprintf(&b, "It is missing %s.\n", lack)
	}
	fmt.Fprintf(&b, "\nIts report:\n%s\n", store.CleanDetailText(e.ErrorDetail, maxFaultDetail))
	fmt.Fprintf(&b, "\nRead it with job_status (job %s) or GET /api/v1/jobs; send_message runs it again with what you add. ", jobID)
	b.WriteString("It is not in the owner's Inbox: you sent it, so it is yours to act on. This mail is from Vapula and takes no reply.")
	return b.String()
}

// stopRouteUI is where th's end went instead of the owner's Inbox, for the
// job page ({route, to, line}); nil when it stayed with the owner.
func (s *Server) stopRouteUI(ctx context.Context, th store.Thread) map[string]any {
	if s.store == nil {
		return nil
	}
	r, err := s.store.ThreadStopRouteOf(ctx, th.ID)
	if err != nil || !s.routedNow(r, th) {
		return nil
	}
	return map[string]any{"route": r.Route, "to": r.Target, "line": notify.RouteLine(r.Route, r.Target, r.Lacking)}
}
