package server

import (
	"database/sql"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// registerAs registers principal in repo and returns its session token and id.
func (f *coordBeadsFixture) registerAs(principal, repo string) (string, string) {
	code, a := f.call("POST", "/api/v1/coordination/sessions", principal+"-tok",
		`{"agentId":"`+principal+`","runtime":"claude","repository":"`+repo+`","instanceId":"`+principal+repo+`"}`)
	tok, _ := a["sessionToken"].(string)
	sid, _ := a["sessionId"].(string)
	if code != http.StatusCreated || tok == "" || sid == "" {
		f.t.Fatalf("register %s in %s: %d %v", principal, repo, code, a)
	}
	return tok, sid
}

func (f *coordBeadsFixture) hold(actor string) {
	if err := os.WriteFile(filepath.Join(f.state, "held"), []byte(actor+"\n"), 0o600); err != nil {
		f.t.Fatal(err)
	}
}

func offerBody(to, ref, reason string) string {
	return `{"repository":"agents/lab","beadId":"lab-1","toSessionId":"` + to + `","reason":"` + reason + `","clientRef":"` + ref + `"}`
}

// The holder offers its bead once per clientRef; both sides read it, a
// second live offer for the bead is refused, the recipient declines it, and
// accept and publish say plainly they are not supported.
func TestCoordDelegationOfferReadAndDecline(t *testing.T) {
	f := newCoordBeadsFixture(t)
	f.hold("dan-bd")
	dan, _ := f.registerAs("dan", "agents/lab")
	rita, ritaID := f.registerAs("rita", "agents/lab")

	code, a := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "h-1", "Implement the parser"))
	if code != http.StatusCreated || a["created"] != true || a["state"] != "proposed" {
		t.Fatalf("offer = %d %v", code, a)
	}
	id, _ := a["delegationId"].(string)
	if code, b := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "h-1", " Implement the parser ")); code != http.StatusOK || b["delegationId"] != id || b["created"] != false {
		t.Fatalf("resend = %d %v", code, b)
	}
	if code, b := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "h-1", "Something else")); code != http.StatusConflict || b["code"] != "CLIENT_REF_CONFLICT" {
		t.Fatalf("reused clientRef = %d %v", code, b)
	}
	if code, b := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "h-2", "Again")); code != http.StatusConflict || b["code"] != "BEAD_DELEGATION_BUSY" {
		t.Fatalf("second live offer = %d %v", code, b)
	}
	for _, tok := range []string{dan, rita} {
		if code, b := f.call("GET", "/api/v1/coordination/delegations/"+id, tok, ""); code != http.StatusOK || b["beadId"] != "lab-1" {
			t.Fatalf("read = %d %v", code, b)
		}
	}
	if code, b := f.call("POST", "/api/v1/coordination/delegations/"+id+"/decline", dan, ""); code != http.StatusForbidden || b["code"] != "RECIPIENT_ONLY" {
		t.Fatalf("sender declining = %d %v", code, b)
	}
	for _, action := range []string{"accept", "publish"} {
		if code, b := f.call("POST", "/api/v1/coordination/delegations/"+id+"/"+action, rita, "{}"); code != http.StatusNotImplemented || b["code"] != "UNSUPPORTED" {
			t.Fatalf("%s = %d %v", action, code, b)
		}
	}
	if code, b := f.call("POST", "/api/v1/coordination/delegations/"+id+"/decline", rita, ""); code != http.StatusOK || b["state"] != "declined" {
		t.Fatalf("decline = %d %v", code, b)
	}
	if code, b := f.call("POST", "/api/v1/coordination/delegations/"+id+"/decline", rita, ""); code != http.StatusOK || b["state"] != "declined" {
		t.Fatalf("decline again = %d %v", code, b)
	}
	// Declined frees the bead for a new offer.
	if code, b := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "h-3", "Once more")); code != http.StatusCreated {
		t.Fatalf("offer after decline = %d %v", code, b)
	}
}

// A proposed offer expires after its 15 minutes: it frees the bead and can
// no longer be declined.
func TestCoordDelegationOfferExpires(t *testing.T) {
	f := newCoordBeadsFixture(t)
	f.hold("dan-bd")
	dan, _ := f.registerAs("dan", "agents/lab")
	rita, ritaID := f.registerAs("rita", "agents/lab")
	_, a := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "e-1", "Parser"))
	id, _ := a["delegationId"].(string)
	db, err := sql.Open("sqlite", f.dbPath)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if _, err := db.Exec(`UPDATE vap_coord_delegations SET expires_at = ?`, time.Now().Add(-time.Second).Unix()); err != nil {
		t.Fatal(err)
	}
	if code, b := f.call("GET", "/api/v1/coordination/delegations/"+id, rita, ""); code != http.StatusOK || b["state"] != "expired" {
		t.Fatalf("read expired = %d %v", code, b)
	}
	if code, b := f.call("POST", "/api/v1/coordination/delegations/"+id+"/decline", rita, ""); code != http.StatusConflict || b["code"] != "OFFER_UNAVAILABLE" {
		t.Fatalf("decline expired = %d %v", code, b)
	}
	if code, b := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "e-2", "Parser")); code != http.StatusCreated {
		t.Fatalf("offer after expiry = %d %v", code, b)
	}
}

func TestCoordDelegationRefusesWhatItMayNotDo(t *testing.T) {
	f := newCoordBeadsFixture(t)
	f.hold("dan-bd")
	dan, danID := f.registerAs("dan", "agents/lab")
	ritaTok, ritaID := f.registerAs("rita", "agents/lab")
	_, rexID := f.registerAs("rex", "agents/lab")
	alice, _ := f.registerAs("alice", "agents/lab")
	danPlain, _ := f.registerAs("dan", "agents/plain")
	cases := []struct {
		name, token, body string
		status            int
		code              string
	}{
		{"no offer scope", alice, offerBody(ritaID, "x", "r"), 403, "DELEGATION_NOT_ALLOWED"},
		{"extra key", dan, `{"repository":"agents/lab","beadId":"lab-1","toSessionId":"` + ritaID + `","reason":"r","clientRef":"x","more":1}`, 400, ""},
		{"blank reason", dan, offerBody(ritaID, "x", "  "), 400, ""},
		{"bad session id", dan, offerBody("rita", "x", "r"), 400, ""},
		{"to itself", dan, offerBody(danID, "x", "r"), 404, "RECIPIENT_UNAVAILABLE"},
		{"recipient cannot accept", dan, offerBody(rexID, "x", "r"), 404, "RECIPIENT_UNAVAILABLE"},
		{"recipient offline", dan, offerBody("cs-0123456789abcdef", "x", "r"), 404, "RECIPIENT_UNAVAILABLE"},
		{"session elsewhere", danPlain, offerBody(ritaID, "x", "r"), 403, "REPOSITORY_UNAVAILABLE"},
	}
	for _, c := range cases {
		code, a := f.call("POST", "/api/v1/coordination/delegations", c.token, c.body)
		if code != c.status || (c.code != "" && a["code"] != c.code) {
			t.Errorf("%s: %d %v; want %d %s", c.name, code, a, c.status, c.code)
		}
	}
	// A principal that may both offer and accept still cannot offer to its
	// own session, nor decline an offer it sent.
	f.hold("sam-bd")
	sam, samID := f.registerAs("sam", "agents/lab")
	if code, a := f.call("POST", "/api/v1/coordination/delegations", sam, offerBody(samID, "s-1", "r")); code != http.StatusNotFound || a["code"] != "RECIPIENT_UNAVAILABLE" {
		t.Errorf("offer to itself: %d %v", code, a)
	}
	_, sa := f.call("POST", "/api/v1/coordination/delegations", sam, offerBody(ritaID, "s-2", "r"))
	sid, _ := sa["delegationId"].(string)
	if code, a := f.call("POST", "/api/v1/coordination/delegations/"+sid+"/decline", sam, ""); code != http.StatusForbidden || a["code"] != "RECIPIENT_ONLY" {
		t.Errorf("sender declines its own offer: %d %v", code, a)
	}
	f.call("POST", "/api/v1/coordination/delegations/"+sid+"/decline", ritaTok, "")
	gone := `{"repository":"agents/lab","beadId":"lab-gone","toSessionId":"` + ritaID + `","reason":"r","clientRef":"g"}`
	if code, a := f.call("POST", "/api/v1/coordination/delegations", dan, gone); code != http.StatusNotFound || a["code"] != "BEAD_UNAVAILABLE" {
		t.Errorf("missing bead: %d %v", code, a)
	}
	// Vapula cannot push to agents/nopush, so no offer there.
	danNP, _ := f.registerAs("dan", "agents/nopush")
	_, ritaNP := f.registerAs("rita", "agents/nopush")
	np := `{"repository":"agents/nopush","beadId":"lab-1","toSessionId":"` + ritaNP + `","reason":"r","clientRef":"np"}`
	if code, a := f.call("POST", "/api/v1/coordination/delegations", danNP, np); code != http.StatusForbidden || a["code"] != "REPOSITORY_UNAVAILABLE" {
		t.Errorf("no push: %d %v", code, a)
	}
	// nora may accept offers, but not in agents/lab.
	_, noraID := f.registerAs("nora", "agents/plain")
	if code, a := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(noraID, "n", "r")); code != http.StatusNotFound || a["code"] != "RECIPIENT_UNAVAILABLE" {
		t.Errorf("recipient outside the repository: %d %v", code, a)
	}
	// dup1 shares its Beads actor with dup2, so it cannot offer.
	f.hold("dup-bd")
	dup, _ := f.registerAs("dup1", "agents/lab")
	if code, a := f.call("POST", "/api/v1/coordination/delegations", dup, offerBody(ritaID, "d", "r")); code != http.StatusForbidden || a["code"] != "DELEGATION_NOT_ALLOWED" {
		t.Errorf("shared sender actor: %d %v", code, a)
	}
	f.hold("someone-else")
	if code, a := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "y", "r")); code != http.StatusConflict || a["code"] != "NOT_BEAD_OWNER" {
		t.Errorf("not the holder: %d %v", code, a)
	}
	f.hold("dan-bd")
	_, a := f.call("POST", "/api/v1/coordination/delegations", dan, offerBody(ritaID, "z", "r"))
	id, _ := a["delegationId"].(string)
	if code, b := f.call("GET", "/api/v1/coordination/delegations/"+id, alice, ""); code != http.StatusNotFound {
		t.Errorf("outsider reads offer: %d %v", code, b)
	}
}
