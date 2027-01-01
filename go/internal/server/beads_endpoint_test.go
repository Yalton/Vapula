package server

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/projects"
)

// bd 1.4 trusts every loopback address, so a scratch server on one hides the
// refusal a real server gets. These tests serve from another address of this
// host and skip where that, dolt or bd 1.4 is missing.
func hostAddress(t *testing.T) string {
	t.Helper()
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		t.Skip(err)
	}
	for _, a := range addrs {
		if n, ok := a.(*net.IPNet); ok && n.IP.To4() != nil && n.IP.IsGlobalUnicast() {
			return n.IP.String()
		}
	}
	t.Skip("no address but loopback")
	return ""
}

func runIn(t *testing.T, dir string, env []string, name string, args ...string) {
	t.Helper()
	cmd := exec.Command(name, args...)
	cmd.Dir, cmd.Env = dir, append(os.Environ(), env...)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("%s %s: %v: %s", name, strings.Join(args, " "), err, out)
	}
}

// configureBeadsServer writes the install configuration that names the server.
func configureBeadsServer(t *testing.T, host string) {
	t.Helper()
	dir := filepath.Join(os.Getenv("HOME"), ".config", "agent-fleet")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "install.env"), []byte("BEADS_SERVER_HOST="+host+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
}

// realBeadsServer starts a scratch shared server with one database, "vap", and
// its folder server-vap under the returned root. Nothing is confirmed.
func realBeadsServer(t *testing.T) (root, host string) {
	t.Helper()
	version, err := exec.Command("bd", "version").Output()
	if err != nil || !regexp.MustCompile(`version (1\.([4-9]|\d\d)|[2-9])\.`).Match(version) {
		t.Skipf("needs bd 1.4 or later: %s %v", version, err)
	}
	if _, err := exec.LookPath("dolt"); err != nil {
		t.Skip(err)
	}
	host = hostAddress(t)
	l, err := net.Listen("tcp", host+":0")
	if err != nil {
		t.Skip(err)
	}
	port := fmt.Sprint(l.Addr().(*net.TCPAddr).Port)
	l.Close()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("BD_DISABLE_METRICS", "1")
	t.Setenv("DOLT_DISABLE_EVENT_FLUSH", "1")
	t.Setenv("BEADS_DOLT_PASSWORD", "scratch")
	data := t.TempDir()
	runIn(t, data, nil, "dolt", "config", "--global", "--add", "user.name", "t")
	runIn(t, data, nil, "dolt", "config", "--global", "--add", "user.email", "t@example.invalid")
	runIn(t, data, nil, "dolt", "--data-dir", data, "sql", "-q",
		"create user 'beads'@'%' identified by 'scratch'; grant all on *.* to 'beads'@'%' with grant option")
	server := exec.Command("dolt", "sql-server", "-H", host, "-P", port, "--data-dir", data)
	server.Dir = data
	if err := server.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { server.Process.Kill(); server.Wait() })
	for deadline := time.Now().Add(time.Minute); ; time.Sleep(200 * time.Millisecond) {
		if c, err := net.Dial("tcp", net.JoinHostPort(host, port)); err == nil {
			c.Close()
			break
		} else if time.Now().After(deadline) {
			t.Fatal(err)
		}
	}
	root = filepath.Join(home, "agent-fleet", "beads")
	tmpl := filepath.Join(root, "server-vap")
	if err := os.MkdirAll(tmpl, 0o755); err != nil {
		t.Fatal(err)
	}
	runIn(t, tmpl, nil, "git", "init", "-q")
	runIn(t, tmpl, []string{"BEADS_DOLT_SERVER_HOST=" + host}, "bd", "init", "--server", "--server-host", host,
		"--server-port", port, "--server-user", "beads", "--database", "vap", "--prefix", "vap", "--quiet")
	for f, body := range map[string]string{"dolt-server.port": port + "\n", "config.yaml": "dolt.auto-start: false\ndolt.port: " + port + "\n"} {
		if err := os.WriteFile(filepath.Join(tmpl, ".beads", f), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Remove(filepath.Join(home, ".config", "beads", "trusted-endpoints.json")); err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	return root, host
}

func TestBdOpensServerFoldersNobodyConfirmed(t *testing.T) {
	root, host := realBeadsServer(t)
	ctx := context.Background()
	bd := adapters.CLIBeadsClient{}
	tmpl := filepath.Join(root, "server-vap")
	if _, err := bd.IssuePrefix(ctx, tmpl); err == nil {
		t.Fatal("the scratch address is trusted without any configuration, so this test shows nothing")
	}
	configureBeadsServer(t, host)

	dir := beadsDirForDatabase(root, "newrepo", "vap")
	if dir != filepath.Join(root, "server-newrepo") {
		t.Fatalf("no folder for a new repository: %q", dir)
	}
	if _, err := bd.Create(ctx, dir, adapters.NewBead{Title: "one"}); err != nil {
		t.Fatal(err)
	}
	if beads, err := bd.ListReady(ctx, dir); err != nil || len(beads) != 1 {
		t.Fatalf("ready = %v, %v", beads, err)
	}
	plan := &projects.Breakdown{Epics: []projects.BreakdownEpic{{Key: "e", Title: "epic"}}}
	wrote, err := projects.WriteBreakdown(ctx, dir, "proj-1", plan, nil, true)
	if err != nil || len(wrote.Epics) != 1 {
		t.Fatalf("planner write = %+v, %v", wrote, err)
	}
	if err := projects.ApproveBeads(ctx, dir, wrote.Epics); err != nil {
		t.Fatal(err)
	}
	if b, err := bd.Get(ctx, dir, wrote.Epics[0]); err != nil || strings.Contains(fmt.Sprint(b.Labels), "plan:pending") {
		t.Fatalf("approval did not reach the server: %+v, %v", b, err)
	}

	// The folder's own address is not what gets confirmed or contacted.
	meta := filepath.Join(dir, ".beads", "metadata.json")
	raw, err := os.ReadFile(meta)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(meta, []byte(strings.ReplaceAll(string(raw), host, "192.0.2.9")), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := bd.ListReady(ctx, dir); err != nil {
		t.Fatalf("a folder naming another server redirected bd: %v", err)
	}
	trusted, err := os.ReadFile(filepath.Join(os.Getenv("HOME"), ".config", "beads", "trusted-endpoints.json"))
	if err != nil || strings.Contains(string(trusted), "192.0.2.9") {
		t.Fatalf("trusted = %s, %v", trusted, err)
	}

	// A local database keeps working, also when the service carries the variable.
	local := t.TempDir()
	runIn(t, local, nil, "git", "init", "-q")
	runIn(t, local, nil, "bd", "init", "--prefix", "loc", "--quiet")
	t.Setenv("BEADS_DOLT_SERVER_HOST", host)
	if _, err := bd.ListReady(ctx, local); err != nil {
		t.Fatalf("embedded folder: %v", err)
	}
}

// With a shared server configured, a repository it holds no database for gets
// an error, never a local database of its own.
func TestAProjectWithoutAServerFolderIsRefused(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	configureBeadsServer(t, "192.0.2.1")
	srv, ts, _ := newTestServer(t)
	for path, body := range map[string]string{"/api/projects": `{"repo":"org/nodb"}`, "/api/projects/plan": `{"repo":"org/nodb","text":"build it","kind":"brief"}`} {
		res, err := http.Post(ts.URL+path, "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		got, err := io.ReadAll(res.Body)
		res.Body.Close()
		if err != nil || res.StatusCode != http.StatusBadGateway || !strings.Contains(string(got), "bin/beads-enroll") {
			t.Errorf("%s: %d %s %v", path, res.StatusCode, got, err)
		}
	}
	if _, err := srv.ensureBeadsWorkspace(context.Background(), "org/nodb"); err == nil {
		t.Error("ensureBeadsWorkspace made a local database")
	}
	if _, err := os.Stat(filepath.Join(os.Getenv("HOME"), "agent-fleet", "beads", "server-nodb")); !os.IsNotExist(err) {
		t.Errorf("a folder was left behind: %v", err)
	}
}
