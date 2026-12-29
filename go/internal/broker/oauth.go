package broker

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

// The claude and codex OAuth logins the broker refreshes, ported from the
// retired Python controller's fleet/subscription.py (vap-4tf6.1). Each
// provider's login is one file in the broker's credentials directory, in
// the format its own CLI writes: claude/.credentials.json and
// codex/auth.json.

const (
	claudeTokenURL = "https://platform.claude.com/v1/oauth/token"
	claudeClientID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
	codexTokenURL  = "https://auth.openai.com/oauth/token"
	codexClientID  = "app_EMoamEEZ73f0CkXaXp7hrann"

	// Cloudflare in front of the Claude token endpoint rejects default
	// client User-Agents with 403 (error 1010).
	brokerUserAgent = "fleet-broker/1.0"
	oauthTimeout    = 15 * time.Second
	// A claude token this close to its expiry is refreshed first.
	claudeExpiryBuffer = 60 * time.Second
	// A codex login not refreshed for this long is refreshed first.
	codexStaleAfter = 24 * time.Hour
)

var loginFiles = map[string]string{"claude": ".credentials.json", "codex": "auth.json"}

// HTTPDoer sends one request and returns the status and body. A transport
// failure is an error; any HTTP status is not.
type HTTPDoer func(method, url string, headers map[string]string, body []byte) (int, []byte, error)

// DefaultHTTP is the broker's HTTP client for the vendors' token and usage
// endpoints.
func DefaultHTTP(method, url string, headers map[string]string, body []byte) (int, []byte, error) {
	req, err := http.NewRequest(method, url, bytes.NewReader(body))
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("User-Agent", brokerUserAgent)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := (&http.Client{Timeout: oauthTimeout}).Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	return resp.StatusCode, raw, err
}

// ErrNeedsLogin wraps a login only an operator can fix: the file is missing
// or unusable, or the vendor rejected the refresh token.
var ErrNeedsLogin = errors.New("needs login")

// ErrRefreshFailed wraps a refresh that failed for a reason that may pass:
// a vendor 5xx or 429, or a network error.
var ErrRefreshFailed = errors.New("refresh failed")

// Access tokens and refresh tokens of every vendor the broker sees, so an
// error message never carries one.
var secretPattern = regexp.MustCompile(`(sk-ant-[A-Za-z0-9_-]+|Bearer [^\s'"]+|eyJ[A-Za-z0-9_.-]+|rt-[A-Za-z0-9_-]+|ya29\.[A-Za-z0-9_.-]{20,}|1//0[A-Za-z0-9_-]{30,})`)

// Redact removes anything that looks like a token from s.
func Redact(s string) string { return secretPattern.ReplaceAllString(s, "[redacted]") }

func needsLogin(format string, a ...any) error {
	return fmt.Errorf("%w: %s", ErrNeedsLogin, Redact(fmt.Sprintf(format, a...)))
}

func refreshFailed(format string, a ...any) error {
	return fmt.Errorf("%w: %s", ErrRefreshFailed, Redact(fmt.Sprintf(format, a...)))
}

// readLogin reads a provider's login file as a generic JSON object, so
// fields the broker does not know survive a rewrite.
func readLogin(path string) (map[string]any, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, needsLogin("%s missing", filepath.Base(path))
		}
		return nil, needsLogin("could not read %s", filepath.Base(path))
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil || data == nil {
		return nil, needsLogin("could not parse %s", filepath.Base(path))
	}
	return data, nil
}

// writeLoginAtomically replaces path with data, mode 0600, synced: a rotated
// refresh token lost in a crash logs the fleet out.
func writeLoginAtomically(path string, data map[string]any) error {
	return writeJSONAtomically(path, data)
}

// writeJSONAtomically replaces path with v as JSON, mode 0600, synced.
func writeJSONAtomically(path string, v any) error {
	raw, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".")
	if err != nil {
		return refreshFailed("could not write %s", filepath.Base(path))
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(raw); err == nil {
		err = tmp.Sync()
	}
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Chmod(tmp.Name(), 0o600)
	}
	if err == nil {
		err = os.Rename(tmp.Name(), path)
	}
	if err != nil {
		return refreshFailed("could not write %s", filepath.Base(path))
	}
	if dir, derr := os.Open(filepath.Dir(path)); derr == nil {
		_ = dir.Sync()
		dir.Close()
	}
	return nil
}

func object(data map[string]any, key string) map[string]any {
	m, _ := data[key].(map[string]any)
	if m == nil {
		m = map[string]any{}
	}
	return m
}

func text(m map[string]any, key string) string {
	s, _ := m[key].(string)
	return s
}

// postToken asks a vendor's token endpoint for a new access token.
func postToken(do HTTPDoer, url, clientID, refreshToken string) (map[string]any, error) {
	body, _ := json.Marshal(map[string]string{"grant_type": "refresh_token", "refresh_token": refreshToken, "client_id": clientID})
	status, raw, err := do(http.MethodPost, url, map[string]string{"Content-Type": "application/json"}, body)
	if err != nil {
		return nil, refreshFailed("token endpoint: %v", err)
	}
	if status == http.StatusBadRequest || status == http.StatusUnauthorized {
		return nil, needsLogin("token endpoint returned %d%s", status, oauthErrorCode(raw))
	}
	if status != http.StatusOK {
		return nil, refreshFailed("token endpoint returned %d", status)
	}
	var reply map[string]any
	if err := json.Unmarshal(raw, &reply); err != nil || reply == nil {
		return nil, refreshFailed("unparseable token response")
	}
	if text(reply, "access_token") == "" {
		return nil, needsLogin("invalid token response: no access_token")
	}
	return reply, nil
}

// refreshClaude refreshes the claude login at path.
func refreshClaude(do HTTPDoer, path string, now time.Time) error {
	data, err := readLogin(path)
	if err != nil {
		return err
	}
	oauth := object(data, "claudeAiOauth")
	rt := text(oauth, "refreshToken")
	if rt == "" {
		return needsLogin("%s has no refreshToken", filepath.Base(path))
	}
	reply, err := postToken(do, claudeTokenURL, claudeClientID, rt)
	if err != nil {
		return err
	}
	expiresIn, ok := reply["expires_in"].(float64)
	if !ok {
		return needsLogin("invalid token response: no expires_in")
	}
	oauth["accessToken"] = text(reply, "access_token")
	if next := text(reply, "refresh_token"); next != "" {
		oauth["refreshToken"] = next
	}
	oauth["expiresAt"] = now.Add(time.Duration(expiresIn) * time.Second).UnixMilli()
	data["claudeAiOauth"] = oauth
	return writeLoginAtomically(path, data)
}

// refreshCodex refreshes the codex login at path.
func refreshCodex(do HTTPDoer, path string, now time.Time) error {
	data, err := readLogin(path)
	if err != nil {
		return err
	}
	tokens := object(data, "tokens")
	rt := text(tokens, "refresh_token")
	if rt == "" {
		return needsLogin("%s has no refresh_token", filepath.Base(path))
	}
	reply, err := postToken(do, codexTokenURL, codexClientID, rt)
	if err != nil {
		return err
	}
	tokens["access_token"] = text(reply, "access_token")
	if next := text(reply, "refresh_token"); next != "" {
		tokens["refresh_token"] = next
	}
	if id := text(reply, "id_token"); id != "" {
		tokens["id_token"] = id
	}
	data["tokens"] = tokens
	data["last_refresh"] = now.UTC().Format("2006-01-02T15:04:05.000000Z")
	return writeLoginAtomically(path, data)
}

// parseRFC3339 reads a vendor timestamp, which may carry more than six
// fractional digits; the zero time means none.
func parseRFC3339(s string) time.Time {
	s = strings.TrimSpace(s)
	if s == "" {
		return time.Time{}
	}
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		return time.Time{}
	}
	return t
}

// oauthErrorCode is the OAuth error code of a token endpoint's refusal
// (" (invalid_grant)"), or "": the code says why the vendor refused, and
// carries no secret. Anything else in the body is not kept.
func oauthErrorCode(raw []byte) string {
	var reply struct {
		Error any `json:"error"`
	}
	if json.Unmarshal(raw, &reply) != nil {
		return ""
	}
	code, _ := reply.Error.(string)
	if m, ok := reply.Error.(map[string]any); ok { // {"error":{"type":"invalid_grant",...}}
		code, _ = m["type"].(string)
	}
	if code == "" || len(code) > 64 || strings.ContainsAny(code, " \n\"") {
		return ""
	}
	return " (" + code + ")"
}
