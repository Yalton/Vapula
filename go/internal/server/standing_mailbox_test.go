package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// standingMailboxFixture is a vapulad with two coordination principals (the
// owner's desk, with message:any-repo, and a repository-bound one without)
// and three API clients: paperclip holds the standing mailbox
// paperclip-supervisor, picker holds none, and other holds other-box.
func standingMailboxFixture(t *testing.T) (*Server, string) {
	t.Helper()
	srv, ts, _ := newTestServer(t, WithPassword("s3cr3t"), func(s *Server) {
		s.vapulaCfg.Coordination = hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			{ID: "desk", TokenSHA256: tokenHash("desk-tok"), Scopes: ownerCoordScopes},
			{ID: "bound", TokenSHA256: tokenHash("bound-tok"), Scopes: []string{hostconfig.ScopeRegister, hostconfig.ScopeDiscover, hostconfig.ScopeMessage},
				Repos: []string{"agents/Vapula"}},
		}}
	}, WithAPIClients(
		hostconfig.VapulaAPIClient{Name: "paperclip", TokenSHA256: tokenHash("tok-pc"), Repos: []string{"yalt/*"},
			Mailboxes: []string{"paperclip-supervisor"}},
		hostconfig.VapulaAPIClient{Name: "picker", TokenSHA256: tokenHash("tok-picker"), Repos: []string{"yalt/*"}},
		hostconfig.VapulaAPIClient{Name: "other", TokenSHA256: tokenHash("tok-other"), Mailboxes: []string{"other-box"}},
	))
	return srv, ts.URL
}

func coordCall(t *testing.T, method, url, token, body string) (int, map[string]any) {
	t.Helper()
	req, _ := http.NewRequest(method, url, bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var out map[string]any
	_ = json.Unmarshal(raw, &out)
	return resp.StatusCode, out
}

func registerSession(t *testing.T, url, principalTok, agent, repo string) (string, string) {
	t.Helper()
	code, out := coordCall(t, "POST", url+"/api/v1/coordination/sessions", principalTok,
		`{"agentId":"`+agent+`","runtime":"claude-code","repository":"`+repo+`","instanceId":"`+agent+`:1"}`)
	if code != http.StatusCreated {
		t.Fatalf("register %s: %d %v", agent, code, out)
	}
	return out["sessionId"].(string), out["sessionToken"].(string)
}

// inboxOf reads a mailbox through the scoped /mail-mcp and returns the
// messages, or the error text.
func inboxOf(t *testing.T, c *mcpClient, args map[string]any) ([]map[string]any, string, bool) {
	t.Helper()
	_, text, isErr := c.call("inbox", args)
	var msgs []map[string]any
	_ = json.Unmarshal([]byte(text), &msgs)
	return msgs, text, isErr
}

// An owner's session mails the standing mailbox paperclip-supervisor by
// name; the API client that holds it reads and acks it on /mail-mcp and
// replies; nobody else reads, acks or sends as it (vap-9z5x).
func TestStandingMailboxCarriesMailBetweenASessionAndAScopedClient(t *testing.T) {
	_, url := standingMailboxFixture(t)
	deskID, deskTok := registerSession(t, url, "desk-tok", "claude-desk", "yalt/map")
	_, boundTok := registerSession(t, url, "bound-tok", "codex-bound", "agents/Vapula")

	// The desk sees the mailbox and mails it.
	if code, out := coordCall(t, "GET", url+"/api/v1/coordination/mailboxes", deskTok, ""); code != http.StatusOK ||
		len(out["mailboxes"].([]any)) != 2 {
		t.Fatalf("desk mailboxes = %d %v, want both standing mailboxes", code, out)
	}
	code, sent := coordCall(t, "POST", url+"/api/v1/coordination/messages", deskTok,
		`{"to":{"mailbox":"paperclip-supervisor"},"body":"desk check: look at PR 860","clientRef":"r1"}`)
	if code != http.StatusCreated {
		t.Fatalf("desk send to paperclip-supervisor = %d %v", code, sent)
	}
	msgID := sent["messageId"].(string)

	// A principal without message:any-repo neither sees nor mails it; an
	// unknown name is 404.
	if _, out := coordCall(t, "GET", url+"/api/v1/coordination/mailboxes", boundTok, ""); len(out["mailboxes"].([]any)) != 0 {
		t.Errorf("bound principal sees mailboxes %v, want none", out)
	}
	if code, _ := coordCall(t, "POST", url+"/api/v1/coordination/messages", boundTok,
		`{"to":{"mailbox":"paperclip-supervisor"},"body":"x"}`); code != http.StatusForbidden {
		t.Errorf("bound send to a standing mailbox = %d, want 403", code)
	}
	if code, _ := coordCall(t, "POST", url+"/api/v1/coordination/messages", deskTok,
		`{"to":{"mailbox":"nobody-here"},"body":"x"}`); code != http.StatusNotFound {
		t.Errorf("send to an unknown mailbox = %d, want 404", code)
	}

	// The holder reads it, by default mailbox or by name.
	pc := &mcpClient{t: t, url: url + "/mail-mcp", token: "tok-pc"}
	for _, args := range []map[string]any{{}, {"recipient": "paperclip-supervisor"}} {
		msgs, text, isErr := inboxOf(t, pc, args)
		if isErr || len(msgs) != 1 || msgs[0]["id"] != msgID || msgs[0]["body"] != "desk check: look at PR 860" {
			t.Fatalf("paperclip inbox %v = %s", args, text)
		}
	}

	// Another client is refused on /mail-mcp outright (no mailbox), or held
	// to its own (other-box).
	if code := doReq(t, http.MethodPost, url+"/mail-mcp", "tok-picker",
		`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"inbox","arguments":{"recipient":"paperclip-supervisor"}}}`); code != http.StatusForbidden {
		t.Errorf("picker /mail-mcp = %d, want 403", code)
	}
	other := &mcpClient{t: t, url: url + "/mail-mcp", token: "tok-other"}
	for _, c := range []struct {
		tool string
		args map[string]any
	}{
		{"inbox", map[string]any{"recipient": "paperclip-supervisor"}},
		{"ack", map[string]any{"message_id": msgID, "mailbox": "paperclip-supervisor"}},
		{"send", map[string]any{"from": "paperclip-supervisor", "to": deskID, "body": "spoof"}},
	} {
		if _, text, isErr := other.call(c.tool, c.args); !isErr || !strings.Contains(text, "only its own mailboxes") {
			t.Errorf("other %s %v = %q (error %v), want refused", c.tool, c.args, text, isErr)
		}
	}
	if _, text, isErr := other.call("ack", map[string]any{"message_id": msgID}); !isErr || !strings.Contains(text, "no message") {
		t.Errorf("other ack of paperclip's mail in its own box = %q (error %v), want no message", text, isErr)
	}
	for _, tool := range []string{"ask_owner", "check_answers", "mark_acted"} {
		if _, text, isErr := pc.call(tool, map[string]any{}); !isErr || !strings.Contains(text, "unknown tool") {
			t.Errorf("paperclip %s = %q (error %v), want refused", tool, text, isErr)
		}
	}

	// The holder acks it, then it is gone.
	if _, text, isErr := pc.call("ack", map[string]any{"message_id": msgID}); isErr {
		t.Fatalf("paperclip ack = %s", text)
	}
	if msgs, text, _ := inboxOf(t, pc, map[string]any{}); len(msgs) != 0 {
		t.Errorf("inbox after ack = %s, want empty", text)
	}

	// The holder lists whom it may mail and replies to the desk session,
	// which reads it in its own inbox from paperclip-supervisor.
	roster, text, isErr := pc.call("list_agents", map[string]any{})
	if isErr || len(roster["agents"].([]any)) != 1 || roster["agents"].([]any)[0].(map[string]any)["sessionId"] != deskID {
		t.Errorf("paperclip list_agents = %s, want only the desk session", text)
	}
	if out, text, isErr := pc.call("send", map[string]any{"to": deskID, "body": "done: PR 860 reviewed"}); isErr || out["messageId"] == nil {
		t.Fatalf("paperclip send to desk = %s", text)
	}
	code, inbox := coordCall(t, "GET", url+"/api/v1/coordination/inbox", deskTok, "")
	msgs, _ := inbox["messages"].([]any)
	if code != http.StatusOK || len(msgs) != 1 ||
		msgs[0].(map[string]any)["from"].(map[string]any)["agentId"] != "paperclip-supervisor" {
		t.Errorf("desk inbox = %d %v, want the reply from paperclip-supervisor", code, inbox)
	}

	// It may not mail a session outside the owner's (no message:any-repo),
	// an unknown one, or an empty body.
	boundID, _ := registerSession(t, url, "bound-tok", "codex-bound2", "agents/Vapula")
	for _, c := range []struct {
		args map[string]any
		want string
	}{
		{map[string]any{"to": boundID, "body": "x"}, "not one of the owner's live sessions"},
		{map[string]any{"to": "cs-nobody00000000", "body": "x"}, "no session or standing mailbox"},
		{map[string]any{"to": deskID, "body": " "}, "non-empty"},
		{map[string]any{"to": deskID, "body": "x", "priority": "loud"}, "priority must be"},
	} {
		if _, text, isErr := pc.call("send", c.args); !isErr || !strings.Contains(text, c.want) {
			t.Errorf("paperclip send %v = %q (error %v), want %q", c.args, text, isErr, c.want)
		}
	}
	// A session that mailed it gets its reply even once it is offline: held
	// in its agent's mailbox, which the agent's next session reads.
	if code, _ := coordCall(t, "POST", url+"/api/v1/coordination/messages", boundTok,
		`{"to":{"mailbox":"paperclip-supervisor"},"body":"x"}`); code != http.StatusForbidden {
		t.Fatalf("bound send = %d, want 403", code)
	}
	if code, _ := coordCall(t, "DELETE", url+"/api/v1/coordination/sessions/"+deskID, deskTok, ""); code != http.StatusOK {
		t.Fatalf("end desk: %d", code)
	}
	if out, text, isErr := pc.call("send", map[string]any{"to": deskID, "body": "held reply"}); isErr || out["held"] != true {
		t.Errorf("paperclip reply to the offline desk = %s, want held", text)
	}
	_, desk2Tok := registerSession(t, url, "desk-tok", "claude-desk", "yalt/map")
	_, inbox2 := coordCall(t, "GET", url+"/api/v1/coordination/inbox", desk2Tok, "")
	msgs2, _ := inbox2["messages"].([]any)
	if len(msgs2) == 0 || msgs2[len(msgs2)-1].(map[string]any)["body"] != "held reply" {
		t.Errorf("next desk session inbox = %v, want the held reply", inbox2)
	}
	// To another standing mailbox it may.
	if _, text, isErr := pc.call("send", map[string]any{"to": "other-box", "body": "hello"}); isErr {
		t.Errorf("paperclip send to other-box = %s", text)
	}
	if msgs, text, _ := inboxOf(t, other, map[string]any{}); len(msgs) != 1 || msgs[0]["sender"] != "paperclip-supervisor" {
		t.Errorf("other-box inbox = %s", text)
	}
}

// The policy file refuses a malformed mailbox name, one on an owner token
// and one two clients claim.
func TestAPIClientPolicyChecksMailboxes(t *testing.T) {
	for _, c := range []struct{ raw, want string }{
		{`{"clients":[{"name":"a","mailboxes":["Bad Name"]}]}`, "must be 3-48 lowercase"},
		{`{"clients":[{"name":"a","owner":true,"mailboxes":["box-a"]}]}`, "owner token has no mailboxes"},
		{`{"clients":[{"name":"a","mailboxes":["box-a"]},{"name":"b","mailboxes":["box-a"]}]}`, `already "a"'s`},
	} {
		if _, err := hostconfig.ParseAPIClientPolicy([]byte(c.raw)); err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("ParseAPIClientPolicy(%s) = %v, want %q", c.raw, err, c.want)
		}
	}
	if got, err := hostconfig.ParseAPIClientPolicy([]byte(`{"clients":[{"name":"a","mailboxes":["paperclip-supervisor"]}]}`)); err != nil || got[0].Mailboxes[0] != "paperclip-supervisor" {
		t.Errorf("a good mailbox = %v %v", got, err)
	}
}

// A standing mailbox's sends count against MailSendsPerHour by its name,
// since it has no session for the per-session limit (vap-9z5x).
func TestStandingMailboxSendsAreRateLimited(t *testing.T) {
	_, url := standingMailboxFixture(t)
	pc := &mcpClient{t: t, url: url + "/mail-mcp", token: "tok-pc"}
	for i := 0; i < store.MailSendsPerHour; i++ {
		if _, text, isErr := pc.call("send", map[string]any{"to": "other-box", "body": "n"}); isErr {
			t.Fatalf("send %d = %s", i, text)
		}
	}
	if _, text, isErr := pc.call("send", map[string]any{"to": "other-box", "body": "one too many"}); !isErr || !strings.Contains(text, "its limit") {
		t.Errorf("send past the hourly limit = %q (error %v), want refused", text, isErr)
	}
}

// The owner's /mail-mcp reaches a standing mailbox by its name: a send lands
// where its holder reads, and inbox by the name shows it.
func TestOwnerMailMCPReachesAStandingMailboxByName(t *testing.T) {
	srv, url := standingMailboxFixture(t)
	srv.auth.AddBearerToken("tok-owner", "me")
	owner := &mcpClient{t: t, url: url + "/mail-mcp", token: "tok-owner"}
	if _, text, isErr := owner.call("send", map[string]any{"recipient": "paperclip-supervisor", "body": "from the owner"}); isErr {
		t.Fatalf("owner send = %s", text)
	}
	pc := &mcpClient{t: t, url: url + "/mail-mcp", token: "tok-pc"}
	if msgs, text, _ := inboxOf(t, pc, map[string]any{}); len(msgs) != 1 || msgs[0]["body"] != "from the owner" {
		t.Errorf("paperclip inbox = %s, want the owner's mail", text)
	}
	if msgs, text, _ := inboxOf(t, owner, map[string]any{"recipient": "paperclip-supervisor"}); len(msgs) != 1 {
		t.Errorf("owner inbox by name = %s, want the mail", text)
	}
}
