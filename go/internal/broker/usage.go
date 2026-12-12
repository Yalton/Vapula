package broker

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"time"
)

// Usage windows of the claude and codex subscriptions, read from the
// vendors' usage endpoints with the broker's logins, ported from the retired
// Python controller's fleet/subscription.py (vap-4tf6.2). A window is the
// percent used, 0-100.

const (
	claudeUsageURL = "https://api.anthropic.com/api/oauth/usage"
	claudeBeta     = "oauth-2025-04-20"
	codexUsageURL  = "https://chatgpt.com/backend-api/wham/usage"
)

// Window is one provider's usage: five_hour and seven_day percent used, and
// when each resets (epoch seconds), when the vendor says.
type Window map[string]any

// errUsageRejected is a usage endpoint's 401: the token needs a refresh.
var errUsageRejected = errors.New("usage endpoint rejected the token")

// readUsage asks the provider's usage endpoint with the current login.
func (s *CredentialStore) readUsage(provider string) (Window, error) {
	headers, err := s.Headers(provider)
	if err != nil {
		return nil, err
	}
	url := codexUsageURL
	if provider == "claude" {
		url = claudeUsageURL
		headers["anthropic-beta"] = claudeBeta
	}
	status, raw, err := s.http(http.MethodGet, url, headers, nil)
	if err != nil {
		return nil, fmt.Errorf("usage endpoint: %s", Redact(err.Error()))
	}
	if status == http.StatusUnauthorized {
		return nil, errUsageRejected
	}
	if status != http.StatusOK {
		return nil, fmt.Errorf("usage endpoint returned %d", status)
	}
	var values map[string]any
	if err := json.Unmarshal(raw, &values); err != nil || values == nil {
		return nil, errors.New("unparseable usage response")
	}
	if provider == "claude" {
		return claudeWindow(values)
	}
	return codexWindow(values, s.clock())
}

// usage reads provider's window, refreshing a rejected token once. A token
// rejected again right after a refresh needs a new login.
func (s *CredentialStore) usage(provider string) (Window, error) {
	before := s.accessToken(provider)
	w, err := s.readUsage(provider)
	if !errors.Is(err, errUsageRejected) {
		return w, err
	}
	if err := s.Refresh(provider, before); err != nil {
		return nil, err
	}
	w, err = s.readUsage(provider)
	if errors.Is(err, errUsageRejected) {
		s.mark(provider, "needs-login")
		return nil, needsLogin("usage endpoint rejected a freshly refreshed token")
	}
	return w, err
}

func percent(v any) (float64, bool) {
	f, ok := v.(float64)
	return f, ok
}

// claudeWindow reads Anthropic's usage reply. five_hour is null until the
// first request of a five-hour window: nothing used yet.
func claudeWindow(values map[string]any) (Window, error) {
	w := Window{"five_hour": 0.0}
	if five, ok := values["five_hour"].(map[string]any); ok {
		u, ok := percent(five["utilization"])
		if !ok {
			return nil, errors.New("invalid usage response: five_hour")
		}
		w["five_hour"] = u
	}
	seven, _ := values["seven_day"].(map[string]any)
	u, ok := percent(seven["utilization"])
	if !ok {
		return nil, errors.New("invalid usage response: seven_day")
	}
	w["seven_day"] = u
	resets := map[string]any{}
	for _, name := range []string{"five_hour", "seven_day"} {
		win, _ := values[name].(map[string]any)
		at, _ := win["resets_at"].(string)
		if t := parseRFC3339(at); !t.IsZero() {
			resets[name] = float64(t.UnixNano()) / 1e9
		}
	}
	if len(resets) > 0 {
		w["resets_at"] = resets
	}
	return w, nil
}

// codexWindow reads ChatGPT's usage reply. Codex does not promise that the
// primary window is five hours or that a secondary one exists, so each is
// named by its length; one of another length is skipped.
func codexWindow(values map[string]any, now time.Time) (Window, error) {
	limits, _ := values["rate_limit"].(map[string]any)
	w, resets := Window{}, map[string]any{}
	for _, f := range []struct{ field, fallback string }{{"primary_window", "five_hour"}, {"secondary_window", "seven_day"}} {
		win, _ := limits[f.field].(map[string]any)
		if len(win) == 0 {
			continue
		}
		used, ok := percent(win["used_percent"])
		if !ok {
			return nil, errors.New("invalid usage response: used_percent")
		}
		name := f.fallback
		if secs, present := win["limit_window_seconds"]; present && secs != nil {
			switch secs {
			case float64(18_000):
				name = "five_hour"
			case float64(604_800):
				name = "seven_day"
			default:
				continue
			}
		}
		w[name] = used
		if at, ok := percent(win["reset_at"]); ok {
			resets[name] = at
		} else if after, ok := percent(win["reset_after_seconds"]); ok {
			resets[name] = float64(now.Unix()) + after
		}
	}
	if _, ok := w["seven_day"]; !ok {
		return nil, errors.New("invalid usage response: missing weekly window")
	}
	if len(resets) > 0 {
		w["resets_at"] = resets
	}
	return w, nil
}
