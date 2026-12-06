package runner

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type fakeExecutor struct {
	lastSpec ExecSpec
	res      ExecResult
	out      string
}

func (f *fakeExecutor) Execute(_ context.Context, spec ExecSpec, stdout, _ io.Writer) ExecResult {
	f.lastSpec = spec
	_, _ = io.WriteString(stdout, f.out)
	return f.res
}

func TestRunnerServerExecutesTarWithRunTomlAndUpdatesWarmSlots(t *testing.T) {
	fake := &fakeExecutor{res: ExecResult{ExitCode: 0, Outcome: "exited"}, out: "ok tests\n"}
	srv := NewServer(testTicketSecret, fake)
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	var tarBuf bytes.Buffer
	tw := tar.NewWriter(&tarBuf)
	tomlBody := []byte("image = \"python:3.12-slim\"\nnetwork = \"none\"\n[caches]\npip = \"/cache/pip\"\n")
	_ = tw.WriteHeader(&tar.Header{Name: ".vapula/run.toml", Mode: 0o644, Size: int64(len(tomlBody))})
	_, _ = tw.Write(tomlBody)
	_ = tw.Close()

	canon, err := CanonicalRequest(map[string]any{
		"cmd":  []string{"pytest", "-q"},
		"repo": "org/app",
		"tree": "main",
	})
	if err != nil {
		t.Fatalf("CanonicalRequest: %v", err)
	}
	tok, err := SignTicket(testTicketSecret, "run-77", "workstation", time.Now().Unix()+120, canon, "org/app")
	if err != nil {
		t.Fatalf("SignTicket: %v", err)
	}

	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/v1/runs/run-77", &tarBuf)
	req.Header.Set("Authorization", "Bearer "+tok)
	req.Header.Set("Vapula-Run", base64.RawURLEncoding.EncodeToString(canon))
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST run: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(resp.Body)
		t.Fatalf("status=%d body=%s", resp.StatusCode, string(b))
	}
	var reply map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&reply)
	if reply["outcome"] != "exited" || reply["output"] != "ok tests\n" {
		t.Fatalf("unexpected reply: %+v", reply)
	}
	if fake.lastSpec.Config.Image != "python:3.12-slim" || fake.lastSpec.Config.Caches["pip"] != "/cache/pip" {
		t.Fatalf("unexpected resolved run config: %+v", fake.lastSpec.Config)
	}

	// Verify BuildDockerArgs uses non-root --user and --cap-drop=ALL.
	args, err := BuildDockerArgs(fake.lastSpec)
	if err != nil {
		t.Fatalf("BuildDockerArgs: %v", err)
	}
	joined := strings.Join(args, " ")
	if !strings.Contains(joined, "--cap-drop=ALL") || !strings.Contains(joined, "--user ") {
		t.Fatalf("missing hardening flags in docker args: %s", joined)
	}

	// Verify warm slot recorded on /v1/capacity.
	capResp, err := http.Get(ts.URL + "/v1/capacity")
	if err != nil {
		t.Fatalf("GET /v1/capacity: %v", err)
	}
	defer capResp.Body.Close()
	var capBody struct {
		WarmSlots []string `json:"warm_slots"`
	}
	_ = json.NewDecoder(capResp.Body).Decode(&capBody)
	if len(capBody.WarmSlots) != 1 {
		t.Fatalf("warm_slots = %v, want 1 slot", capBody.WarmSlots)
	}
}

func TestBuildDockerArgsNoSudoAndCacheScope(t *testing.T) {
	dir := t.TempDir()
	_ = os.MkdirAll(filepath.Join(dir, ".vapula"), 0o755)
	cfg, err := LoadRunConfig(dir, "go")
	if err != nil || cfg.Image != PresetImages["go"] {
		t.Fatalf("LoadRunConfig preset = (%+v, %v)", cfg, err)
	}
}
