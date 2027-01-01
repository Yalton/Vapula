package harnesses

import (
	"bufio"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// BrokerAdminClient mints and revokes scoped frontier worker tokens over the
// credential broker's Unix admin socket (~/agent-fleet/broker/admin.sock).
type BrokerAdminClient struct {
	SocketPath string
	BrokerURL  string
}

// DefaultBrokerAdminClient returns the standard broker admin socket client.
func DefaultBrokerAdminClient(brokerURL string) BrokerAdminClient {
	home, _ := os.UserHomeDir()
	if brokerURL == "" {
		brokerURL = "http://host.docker.internal:8790"
	}
	return BrokerAdminClient{
		SocketPath: filepath.Join(home, "agent-fleet", "broker", "admin.sock"),
		BrokerURL:  brokerURL,
	}
}

// Available returns true when the broker admin socket exists on disk.
func (c BrokerAdminClient) Available() bool {
	if c.SocketPath == "" {
		return false
	}
	_, err := os.Stat(c.SocketPath)
	return err == nil
}

// Register mints a scoped grant token for worker + provider. The grant has
// no token budget: a job is never cut off for the tokens it uses (the owner,
// 2026-12-11). It ends when the job ends, or at the deadline if it leaks.
func (c BrokerAdminClient) Register(worker, provider string, deadlineSec int) (string, error) {
	reply, err := c.call(map[string]any{
		"op":               "register",
		"worker":           worker,
		"provider":         provider,
		"token_budget":     nil,
		"deadline_seconds": deadlineSec,
	})
	if err != nil {
		return "", err
	}
	tok, _ := reply["token"].(string)
	if tok == "" {
		return "", fmt.Errorf("broker register returned empty token")
	}
	return tok, nil
}

// Revoke revokes worker's active broker grant.
func (c BrokerAdminClient) Revoke(worker string) {
	_, _ = c.call(map[string]any{"op": "revoke", "worker": worker})
}

func (c BrokerAdminClient) call(req map[string]any) (map[string]any, error) {
	conn, err := net.DialTimeout("unix", c.SocketPath, 10*time.Second)
	if err != nil {
		return nil, fmt.Errorf("broker socket %s: %w", c.SocketPath, err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(10 * time.Second))
	raw, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	if _, err := conn.Write(append(raw, '\n')); err != nil {
		return nil, err
	}
	line, err := bufio.NewReader(conn).ReadString('\n')
	if err != nil {
		return nil, err
	}
	var reply map[string]any
	if err := json.Unmarshal([]byte(strings.TrimSpace(line)), &reply); err != nil {
		return nil, err
	}
	if ok, _ := reply["ok"].(bool); !ok {
		errMsg, _ := reply["error"].(string)
		if errMsg == "" {
			errMsg = "broker rejected request"
		}
		return nil, fmt.Errorf("%s", errMsg)
	}
	return reply, nil
}

// BuildCodexOpenCodeConfig builds OPENCODE_CONFIG_CONTENT pointing OpenCode at
// the credential broker's OpenAI/Codex proxy endpoint with a scoped grant token.
func BuildCodexOpenCodeConfig(modelID, brokerURL, token string) string {
	name := "openai/" + modelID
	cfg := map[string]any{
		"model":       name,
		"small_model": name,
		"provider": map[string]any{
			"openai": map[string]any{
				"options": map[string]any{
					"baseURL": strings.TrimRight(brokerURL, "/") + "/v1",
					"apiKey":  token,
				},
				"models": map[string]any{
					modelID: map[string]any{},
				},
			},
		},
		"permission": map[string]string{
			"read":               "allow",
			"edit":               "allow",
			"bash":               "allow",
			"doom_loop":          "deny",
			"external_directory": "deny",
		},
	}
	raw, _ := json.Marshal(cfg)
	return string(raw)
}

// BrokerProviderStatus is one provider's login state and usage window, as
// the broker's status op reports it (broker.ProviderStatus).
type BrokerProviderStatus struct {
	State  string         `json:"state"`
	Window map[string]any `json:"window"`
	Detail string         `json:"detail"`
	// ReadAt is when Window was read from the vendor.
	ReadAt time.Time `json:"read_at"`
}

// Status asks the broker for each provider's login state and usage window.
func (c BrokerAdminClient) Status() (map[string]BrokerProviderStatus, error) {
	reply, err := c.call(map[string]any{"op": "status"})
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(reply["providers"])
	if err != nil {
		return nil, err
	}
	out := map[string]BrokerProviderStatus{}
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, fmt.Errorf("broker status: %w", err)
	}
	return out, nil
}
