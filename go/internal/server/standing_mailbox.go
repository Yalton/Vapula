package server

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"sort"
	"strings"
	"time"

	"vapula.dev/vapula/internal/coord"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// Standing mailboxes (vap-9z5x). A session's mailbox is keyed by its session
// or by its agent and repository, so an agent with no session (Paperclip's
// Supervisor, which reaches Vapula with a scoped API client token) had no
// address. A standing mailbox is a fixed name an api_clients entry grants to
// one scoped client ("mailboxes": ["paperclip-supervisor"]). That client may
// use POST /mail-mcp, held to its own mailboxes: it reads and acks only
// their mail, sends only as one of them, and sends only to the owner's
// live sessions (principals with message:any-repo), to sessions that mailed
// it (a reply, held if the session went offline), and to other standing
// mailboxes. The owner's sessions mail a standing mailbox by name
// (POST /api/v1/coordination/messages with to.mailbox); a standing mailbox
// is in no repository, so that is cross-repository mail and needs
// message:any-repo, as any other mail across repositories does.

// standingMailboxes maps each standing mailbox name to the scoped client
// that holds it. A malformed name, one an owner token names, or a second
// claim on a name is skipped (the policy file's parser refuses them).
func (s *Server) standingMailboxes() map[string]string {
	out := map[string]string{}
	for _, c := range s.vapulaCfg.APIClients {
		if !c.Scoped() {
			continue
		}
		for _, b := range c.Mailboxes {
			// "vapula" signs Vapula's own mail (stopMailSender), so no client may hold it.
			if _, taken := out[b]; !taken && hostconfig.StandingMailboxName.MatchString(b) && b != stopMailSender {
				out[b] = c.Name
			}
		}
	}
	return out
}

// standingMailboxNames is the sorted list of standing mailbox names.
func (s *Server) standingMailboxNames() []string {
	m := s.standingMailboxes()
	names := make([]string, 0, len(m))
	for n := range m {
		names = append(names, n)
	}
	sort.Strings(names)
	return names
}

// ownsMailbox reports whether c holds standing mailbox name.
func (s *Server) ownsMailbox(c *hostconfig.VapulaAPIClient, name string) bool {
	return name != "" && s.standingMailboxes()[name] == c.Name
}

// mayMailStanding is whether a session principal may mail a standing
// mailbox: it is mail across repositories, so it needs message:any-repo.
func mayMailStanding(p hostconfig.CoordPrincipalSpec) bool {
	return p.Allows(hostconfig.ScopeMessage) && p.Allows(hostconfig.ScopeMessageAny)
}

// errNoMailbox is a scoped mail call naming a mailbox the client does not
// hold.
var errNoMailbox = errors.New("this token may use only its own mailboxes")

// scopedMailMCP answers one vapula-mail MCP message from scoped client c:
// list_agents, send, inbox and ack, each held to c's standing mailboxes.
// The owner's questions (ask_owner, check_answers, mark_acted) are not
// offered.
func (s *Server) scopedMailMCP(r *http.Request, c *hostconfig.VapulaAPIClient, req coord.MCPRequest) map[string]any {
	return coord.MCPServer{
		Name: "vapula-mail", Title: "Vapula agent mail", Version: "1.0.0",
		Instructions: "Read and send Vapula agent mail as this token's standing mailbox (" + strings.Join(c.Mailboxes, ", ") +
			"): inbox reads its unread mail, ack marks a message read, send mails one of the owner's sessions " +
			"(a sessionId from list_agents or an inbox message's sender) or another standing mailbox.",
		Tools: scopedMailTools,
		Call: func(ctx context.Context, name string, args map[string]any) (any, error) {
			return s.callScopedMailTool(ctx, c, name, args)
		},
	}.Handle(r.Context(), req)
}

func (s *Server) callScopedMailTool(ctx context.Context, c *hostconfig.VapulaAPIClient, name string, args map[string]any) (any, error) {
	str := func(keys ...string) string {
		for _, k := range keys {
			if v, ok := args[k].(string); ok && strings.TrimSpace(v) != "" {
				return strings.TrimSpace(v)
			}
		}
		return ""
	}
	box := str("mailbox", "sender", "from", "recipient", "agent_id")
	if name == "send" {
		box = str("mailbox", "sender", "from")
	}
	if box == "" && len(c.Mailboxes) > 0 {
		box = c.Mailboxes[0]
	}
	if name != "list_agents" && !s.ownsMailbox(c, box) {
		return nil, errNoMailbox
	}
	key := store.StandingMailboxKey(box)
	now := time.Now()
	switch name {
	case "list_agents":
		return s.scopedMailRoster(ctx, now)
	case "inbox":
		if err := s.store.SetMeta(ctx, mailboxReadKey+box, s.refusalClock().Unix()); err != nil {
			return nil, err
		}
		msgs, err := s.store.ListInboxMail(ctx, key, 0, now)
		if err != nil {
			return nil, err
		}
		if msgs == nil {
			msgs = []store.CoordMail{}
		}
		return msgs, nil
	case "ack":
		id := str("id", "message_id")
		if id == "" {
			return nil, errors.New("id or message_id is required")
		}
		found, err := s.store.AckCoordMailFor(ctx, id, key)
		if err != nil {
			return nil, err
		}
		if !found {
			return nil, fmt.Errorf("no message %s in mailbox %s", id, box)
		}
		return map[string]any{"ok": true}, nil
	case "send":
		return s.sendFromMailbox(ctx, box, str("to", "recipient", "to_agent"), args, now)
	}
	return nil, fmt.Errorf("unknown tool %q (this token may use list_agents, send, inbox and ack)", name)
}

// sendFromMailbox stores one message from standing mailbox box to an owner's
// session or another standing mailbox.
func (s *Server) sendFromMailbox(ctx context.Context, box, to string, args map[string]any, now time.Time) (any, error) {
	body, _ := args["body"].(string)
	priority, _ := args["priority"].(string)
	clientRef, _ := args["client_ref"].(string)
	switch {
	case to == "":
		return nil, errors.New("to (or recipient) is required: a sessionId from list_agents or a standing mailbox name")
	case strings.TrimSpace(body) == "":
		return nil, errors.New("body must be a non-empty string")
	case len(body) > maxMailBody:
		return nil, fmt.Errorf("body is %d bytes; a message may be up to %d", len(body), maxMailBody)
	case priority == "":
		priority = "normal"
	case priority != "normal" && priority != "urgent":
		return nil, errors.New("priority must be normal or urgent")
	}
	key, held, err := s.mailboxRecipient(ctx, box, to, now)
	if err != nil {
		return nil, err
	}
	// mailWithinLimits counts sends per session; a mailbox has none, so its
	// hourly limit is counted here by its name.
	if n, err := s.store.MailSentByPrincipalSince(ctx, box, now.Unix()-3600); err != nil {
		return nil, err
	} else if n >= store.MailSendsPerHour {
		return nil, fmt.Errorf("%s has sent %d messages in the last hour, its limit; nothing was sent, try again later", box, n)
	}
	life := liveMailLife
	if held || strings.HasPrefix(key, "box:") {
		life = HeldMailWindow
	}
	id, created, err := s.store.SendCoordMailOnce(ctx, store.CoordMail{
		ID: "cm-" + randomMailID(), SenderPrincipal: box, RecipientKey: key, Body: body, Priority: priority,
		State: "queued", CreatedAt: now.Unix(), ExpiresAt: now.Add(life).Unix(),
	}, "s:"+to, clientRef)
	if err != nil {
		return nil, err
	}
	return map[string]any{"messageId": id, "created": created, "held": held}, nil
}

// mailboxRecipient resolves where standing mailbox box's mail to to goes:
// another standing mailbox; a live session of the owner's (its principal
// holds message:any-repo); or a session that mailed box, which may have gone
// offline since, when its mail is held in its agent's mailbox for
// HeldMailWindow.
func (s *Server) mailboxRecipient(ctx context.Context, box, to string, now time.Time) (string, bool, error) {
	if _, ok := s.standingMailboxes()[to]; ok {
		return store.StandingMailboxKey(to), false, nil
	}
	cs, endedAt, ok, err := s.store.GetCoordSession(ctx, to)
	if err != nil {
		return "", false, err
	}
	if !ok {
		return "", false, fmt.Errorf("no session or standing mailbox %s; call list_agents", to)
	}
	live := endedAt == 0 && cs.ExpiresAt > now.Unix()
	wrote, err := s.store.HasMailFromSession(ctx, to, store.StandingMailboxKey(box))
	if err != nil {
		return "", false, err
	}
	if !wrote && !(live && s.ownersLiveSession(to)) {
		return "", false, fmt.Errorf("%s is not one of the owner's live sessions (message:any-repo) and has not mailed %s; a standing mailbox mails only those", to, box)
	}
	if live {
		return to, false, nil
	}
	k := store.MailboxKey(cs.PrincipalID, cs.Repo)
	if k == "" || cs.LastHeartbeatAt <= now.Add(-HeldMailWindow).Unix() {
		return "", false, fmt.Errorf("%s went offline and its mail cannot be held", to)
	}
	return k, true, nil
}

// ownersLiveSession reports whether live session id registered with a
// principal that holds message:any-repo.
func (s *Server) ownersLiveSession(id string) bool {
	cv := s.coordV1
	if cv == nil {
		return false
	}
	cv.mu.RLock()
	sess := cv.sessionsByID[id]
	cv.mu.RUnlock()
	if sess == nil {
		return false
	}
	p, ok := cv.principalOf(sess)
	return ok && mayMailStanding(p)
}

// scopedMailRoster is what a standing mailbox may mail: the owner's live
// sessions and the standing mailboxes.
func (s *Server) scopedMailRoster(ctx context.Context, now time.Time) (any, error) {
	rows, err := s.store.ListLiveCoordSessions(ctx, now)
	if err != nil {
		return nil, err
	}
	agents := make([]map[string]any, 0, len(rows))
	for _, a := range rows {
		if !s.ownersLiveSession(a.ID) {
			continue
		}
		agents = append(agents, map[string]any{
			"sessionId": a.ID, "agentId": a.PrincipalID, "runtime": a.Runtime,
			"repository": a.Repo, "status": a.Status, "beadId": a.BeadID,
		})
	}
	return map[string]any{"agents": agents, "mailboxes": s.standingMailboxNames()}, nil
}

// scopedMailTools are the vapula-mail tools a standing mailbox's token sees.
func scopedMailTools() []map[string]any {
	str := func(d string) map[string]any { return map[string]any{"type": "string", "description": d} }
	box := str("Your standing mailbox (default: the first this token holds)")
	return []map[string]any{
		{"name": "list_agents", "description": "The owner's live sessions and the standing mailboxes you can mail",
			"inputSchema": map[string]any{"type": "object", "properties": map[string]any{}}},
		{"name": "inbox", "description": "Unread mail in your standing mailbox",
			"inputSchema": map[string]any{"type": "object", "properties": map[string]any{"mailbox": box}}},
		{"name": "ack", "description": "Mark one message in your mailbox read",
			"inputSchema": map[string]any{"type": "object", "properties": map[string]any{
				"message_id": str("Message id from inbox"), "id": str("Alias for message_id"), "mailbox": box}}},
		{"name": "send", "description": "Mail one of the owner's sessions (a sessionId) or a standing mailbox, as your mailbox",
			"inputSchema": map[string]any{"type": "object", "properties": map[string]any{
				"to":         str("A sessionId from list_agents or an inbox message's sender, or a standing mailbox name"),
				"recipient":  str("Alias for to"),
				"body":       str("Message text, up to 16 KB"),
				"priority":   str("normal (default) or urgent"),
				"client_ref": str("Optional id that makes a retry return the first send instead of a second copy"),
				"mailbox":    box,
			}, "required": []string{"to", "body"}}},
	}
}

// randomMailID is the hex part of a coordination message id, as coordV1Send
// makes it.
func randomMailID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

// handleStandingMailboxes is GET /api/v1/coordination/mailboxes: the
// standing mailboxes the calling session (or principal) may mail by name.
// A caller without message:any-repo gets an empty list.
func (s *Server) handleStandingMailboxes(cv *coordV1State) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var p hostconfig.CoordPrincipalSpec
		if sess, ok := cv.authSession(r); ok {
			p, _ = cv.principalOf(sess)
		} else if p, ok = cv.authPrincipal(r); !ok {
			writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
			return
		}
		if !p.Allows(hostconfig.ScopeDiscover) {
			writeScopeError(w, r, hostconfig.ScopeDiscover)
			return
		}
		out := make([]map[string]any, 0)
		if mayMailStanding(p) {
			for _, n := range s.standingMailboxNames() {
				out = append(out, map[string]any{"name": n, "mailable": true})
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{"mailboxes": out})
	}
}

// ownerMailArgs rewrites a standing mailbox name in an owner's /mail-mcp
// send or inbox to the mailbox's key, so the owner's tools reach the same
// mailbox the scoped client and the sessions use; any other call is
// unchanged.
func (s *Server) ownerMailArgs(req coord.MCPRequest) coord.MCPRequest {
	if req.Method != "tools/call" || req.Params == nil {
		return req
	}
	name, _ := req.Params["name"].(string)
	args, _ := req.Params["arguments"].(map[string]any)
	if (name != "send" && name != "inbox") || args == nil {
		return req
	}
	boxes := s.standingMailboxes()
	for _, k := range []string{"recipient", "to", "to_agent", "agent_id"} {
		if v, ok := args[k].(string); ok {
			if _, standing := boxes[strings.TrimSpace(v)]; standing {
				args[k] = store.StandingMailboxKey(strings.TrimSpace(v))
			}
		}
	}
	return req
}
