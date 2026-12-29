package harnesses

import (
	"encoding/json"
	"fmt"
	"time"
)

// BrokerSignIn is the broker's view of a sign-in from the page (vap-c4f8):
// the vendor's sign-in link, a one-time code it shows, and a plain message.
// It never carries a credential or the vendor CLI's output.
type BrokerSignIn struct {
	ID         string    `json:"id"`
	Provider   string    `json:"provider"`
	State      string    `json:"state"`
	Link       string    `json:"link,omitempty"`
	DeviceCode string    `json:"device_code,omitempty"`
	NeedsCode  bool      `json:"needs_code"`
	CodeHint   string    `json:"code_hint,omitempty"`
	Message    string    `json:"message"`
	ExpiresAt  time.Time `json:"expires_at"`
}

// SignInProviders is the providers the broker can sign in from the page.
func (c BrokerAdminClient) SignInProviders() ([]string, error) {
	reply, err := c.call(map[string]any{"op": "signin-providers"})
	if err != nil {
		return nil, err
	}
	var out []string
	raw, _ := json.Marshal(reply["providers"])
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, fmt.Errorf("broker sign-in providers: %w", err)
	}
	return out, nil
}

// SignIn runs one sign-in op: "start" (provider), "code" (id, code),
// "status" (id) or "cancel" (id).
func (c BrokerAdminClient) SignIn(op, provider, id, code string) (BrokerSignIn, error) {
	req := map[string]any{"op": "signin-" + op}
	if provider != "" {
		req["provider"] = provider
	}
	if id != "" {
		req["id"] = id
	}
	if code != "" {
		req["code"] = code
	}
	reply, err := c.call(req)
	if err != nil {
		return BrokerSignIn{}, err
	}
	var out BrokerSignIn
	raw, _ := json.Marshal(reply["signin"])
	if err := json.Unmarshal(raw, &out); err != nil {
		return BrokerSignIn{}, fmt.Errorf("broker sign-in: %w", err)
	}
	return out, nil
}
