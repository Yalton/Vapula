package server

import (
	"encoding/base64"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
)

// TestMain gives the package's tests an empty HOME, so no test reaches the
// real ~/agent-fleet/beads stubs or, through them, the shared beads server,
// and a git config without automatic maintenance.
func TestMain(m *testing.M) {
	home, err := os.MkdirTemp("", "vapula-server-test-home-")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	os.Setenv("HOME", home)
	os.Unsetenv("BEADS_SERVER_HOST") // a developer's server is not these tests'
	// No detached "git maintenance run --auto" after a test's push or fetch,
	// still writing in a repository t.TempDir removes (vap-u30h).
	cfg := filepath.Join(home, ".gitconfig")
	if err := os.WriteFile(cfg, []byte("[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n"), 0o600); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	os.Setenv("GIT_CONFIG_GLOBAL", cfg)
	code := m.Run()
	os.RemoveAll(home)
	os.Exit(code)
}

// serverBeads makes a HOME with one server-mode stub (the template) and a
// fake bd whose server holds the databases tmpl and LocalIRS.
func serverBeads(t *testing.T) (root string, bdLog func() string) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	serverDBCache.Lock()
	serverDBCache.template = ""
	serverDBCache.Unlock()
	root = filepath.Join(home, "agent-fleet", "beads")
	tmpl := filepath.Join(root, "server-tmpl", ".beads")
	if err := os.MkdirAll(tmpl, 0o755); err != nil {
		t.Fatal(err)
	}
	for f, body := range map[string]string{
		"metadata.json":    `{"backend":"dolt","dolt_mode":"server","dolt_server_host":"10.0.0.1","dolt_server_user":"beads","dolt_database":"tmpl","project_id":"x"}`,
		"dolt-server.port": "3307\n",
	} {
		if err := os.WriteFile(filepath.Join(tmpl, f), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	bin := t.TempDir()
	script := `#!/bin/sh
echo "$(basename "$PWD") $*" >> "$HOME/bd.log"
case "$*" in
  "sql --json SHOW DATABASES") echo 'warning: x'; echo '[{"Database":"information_schema"},{"Database":"tmpl"},{"Database":"LocalIRS"},{"Database":"neon_asteroids"},{"Database":"broken"}]' ;;
  "config get issue_prefix")
    case "$(cat .beads/metadata.json)" in
      *'"dolt_database": "LocalIRS"'*) echo localirs ;;
      *'"dolt_database": "neon_asteroids"'*) echo na ;;
      *) echo "database not found" >&2; exit 1 ;;
    esac ;;
  "sql --json SELECT "*"_project_id'"*)
    case "$(cat .beads/metadata.json)" in
      *'"dolt_database": "LocalIRS"'*) echo '[{"value":"pid-localirs"}]' ;;
      *) echo '[]' ;;
    esac ;;
  *) exit 1 ;;
esac
`
	if err := os.WriteFile(filepath.Join(bin, "bd"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
	return root, func() string {
		raw, _ := os.ReadFile(filepath.Join(home, "bd.log"))
		return string(raw)
	}
}

// A repository with no stub but a database on the shared server gets a
// stub written for it, pointing at that database (vap-nc24).
func TestResolveBeadsDirWritesAStubForAServerDatabase(t *testing.T) {
	root, bdLog := serverBeads(t)
	dir := resolveBeadsDir("ancilla/LocalIRS")
	if dir != filepath.Join(root, "server-LocalIRS") {
		t.Fatalf("resolveBeadsDir = %q, want the new stub", dir)
	}
	meta, err := readStubMetadata(dir)
	if err != nil || meta["dolt_database"] != "LocalIRS" || meta["dolt_server_host"] != "10.0.0.1" || meta["project_id"] != "pid-localirs" {
		t.Errorf("stub metadata = %v (%v)", meta, err)
	}
	if port, _ := os.ReadFile(filepath.Join(dir, ".beads", "dolt-server.port")); string(port) != "3307\n" {
		t.Errorf("stub port = %q", port)
	}
	if config, _ := os.ReadFile(filepath.Join(dir, ".beads", "config.yaml")); string(config) != "dolt.auto-start: false\ndolt.port: 3307\n" {
		t.Errorf("stub config = %q", config)
	}
	// The next lookup finds the stub without asking the server.
	before := bdLog()
	if again := resolveBeadsDir("ancilla/LocalIRS"); again != dir || bdLog() != before {
		t.Errorf("second lookup = %q, bd calls %q", again, strings.TrimPrefix(bdLog(), before))
	}
	// Dashes match underscores, as in the server's database names. A
	// database without a _project_id gets a stub without one.
	if got := resolveBeadsDir("vapula-bot/neon-asteroids"); got != filepath.Join(root, "server-neon-asteroids") {
		t.Errorf("neon-asteroids = %q", got)
	} else if meta, _ := readStubMetadata(got); meta["dolt_database"] != "neon_asteroids" || meta["project_id"] != nil {
		t.Errorf("neon-asteroids stub metadata = %v", meta)
	}
	// No database: nothing written, and the list is not fetched again.
	before = bdLog()
	if got := resolveBeadsDir("yalt/orchestrator"); got != "" {
		t.Errorf("orchestrator = %q, want none", got)
	}
	if strings.Contains(strings.TrimPrefix(bdLog(), before), "SHOW DATABASES") {
		t.Errorf("the database list was not cached: %q", bdLog())
	}
	entries, _ := os.ReadDir(root)
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	if got := strings.Join(names, ","); got != "server-LocalIRS,server-neon-asteroids,server-tmpl" {
		t.Errorf("stubs = %s, want no leftovers", got)
	}
}

// A database bd cannot read through the new stub leaves no stub behind.
func TestResolveBeadsDirSkipsADatabaseBdCannotRead(t *testing.T) {
	root, _ := serverBeads(t)
	if got := resolveBeadsDir("yalt/broken"); got != "" {
		t.Errorf("broken = %q, want none", got)
	}
	entries, _ := os.ReadDir(root)
	if len(entries) != 1 {
		t.Errorf("stubs after a failed check: %d entries, want only the template", len(entries))
	}
	if err := os.RemoveAll(filepath.Join(root, "server-tmpl")); err != nil {
		t.Fatal(err)
	}
	if got := resolveBeadsDir("ancilla/LocalIRS"); got != "" {
		t.Errorf("with no template stub, LocalIRS = %q, want none", got)
	}
}

// vap-1y7r: a repository whose beads database is not named after it (slop/SlopSuite uses
// "slop") is found through the database its .fleet.json names, with no stub made by hand.
func TestResolveBeadsDirFollowsTheDatabaseFleetJSONNames(t *testing.T) {
	root, _ := serverBeads(t)
	declaredDBCache.Lock()
	declaredDBCache.repos = nil
	declaredDBCache.Unlock()
	fleet := base64.StdEncoding.EncodeToString([]byte(`{"beads":{"database":"LocalIRS"}}`))
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/repos/yalt/TaxTool/contents":
			_, _ = w.Write([]byte(`[{"name":".fleet.json"},{"name":"src"}]`))
		case "/api/v1/repos/yalt/TaxTool/contents/.fleet.json":
			_, _ = w.Write([]byte(`{"content":"` + fleet + `","encoding":"base64"}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer forge.Close()
	srv := &Server{cfg: config.Config{ForgeURL: forge.URL}, forgeToken: "tok"}

	if got := resolveBeadsDir("yalt/TaxTool"); got != "" {
		t.Fatalf("without the declared database, resolveBeadsDir = %q, want none", got)
	}
	dir := srv.BeadsDirFor("yalt/TaxTool")
	if dir != filepath.Join(root, "server-TaxTool") || stubDatabase(dir) != "LocalIRS" {
		t.Fatalf("resolveBeadsDir = %q (database %q), want a new stub for LocalIRS", dir, stubDatabase(dir))
	}
	// A stub already pointing at the database is used as it is.
	if err := os.Rename(dir, filepath.Join(root, "server-localirs-by-hand")); err != nil {
		t.Fatal(err)
	}
	if got := srv.resolveBeadsDir("yalt/TaxTool"); got != filepath.Join(root, "server-localirs-by-hand") {
		t.Fatalf("resolveBeadsDir = %q, want the existing stub for LocalIRS", got)
	}
	// A repository with no .fleet.json still falls back to the name match.
	if got := srv.resolveBeadsDir("ancilla/LocalIRS"); stubDatabase(got) != "LocalIRS" {
		t.Fatalf("name match: %q", got)
	}
}

// A leftover stub named after the repository (an old embedded <owner>-<name>
// database) does not shadow the database .fleet.json declares: beads filed
// through Vapula go where intake reads them (vap-aabg).
func TestADeclaredDatabaseWinsOverAStaleStubNamedAfterTheRepository(t *testing.T) {
	root, _ := serverBeads(t)
	declaredDBCache.Lock()
	declaredDBCache.repos = nil
	declaredDBCache.Unlock()
	stale := filepath.Join(root, "yalt-TaxTool", ".beads")
	if err := os.MkdirAll(stale, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stale, "metadata.json"), []byte(`{"backend":"dolt","dolt_mode":"embedded","dolt_database":"taxtool"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	live := filepath.Join(root, "server-localirs", ".beads")
	if err := os.MkdirAll(live, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(live, "metadata.json"), []byte(`{"backend":"dolt","dolt_mode":"server","dolt_database":"LocalIRS"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	fleet := base64.StdEncoding.EncodeToString([]byte(`{"beads":{"database":"LocalIRS"}}`))
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/repos/yalt/TaxTool/contents":
			_, _ = w.Write([]byte(`[{"name":".fleet.json"}]`))
		case "/api/v1/repos/yalt/TaxTool/contents/.fleet.json":
			_, _ = w.Write([]byte(`{"content":"` + fleet + `","encoding":"base64"}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer forge.Close()
	srv := &Server{cfg: config.Config{ForgeURL: forge.URL}, forgeToken: "tok"}

	if got := srv.BeadsDirFor("yalt/TaxTool"); got != filepath.Dir(live) {
		t.Fatalf("BeadsDirFor = %q, want the declared database's stub %q", got, filepath.Dir(live))
	}
	// With nothing declared the name-based stub is still found.
	if got := resolveBeadsDir("yalt/TaxTool"); got != filepath.Dir(stale) {
		t.Fatalf("resolveBeadsDir without a declaration = %q, want %q", got, filepath.Dir(stale))
	}
}

// An old local folder does not hide the shared database of the same
// repository, found by name or by declared database; alone, it is kept.
func TestAServerFolderWinsOverALocalOne(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	beads := filepath.Join(root, "agent-fleet", "beads")
	folder := func(name, mode string) string {
		dir := filepath.Join(beads, name)
		if err := os.MkdirAll(filepath.Join(dir, ".beads"), 0o755); err != nil {
			t.Fatal(err)
		}
		meta := fmt.Sprintf(`{"dolt_mode":%q,"dolt_database":"Stack"}`, mode)
		if err := os.WriteFile(filepath.Join(dir, ".beads", "metadata.json"), []byte(meta), 0o644); err != nil {
			t.Fatal(err)
		}
		return dir
	}
	declared := func(string) string { return "Stack" }
	local := folder("business-Stack", "embedded")
	for _, by := range []func(string) string{nil, declared} {
		if got := resolveBeadsDirDeclared("business/Stack", by); got != local {
			t.Fatalf("with only a local folder: %q, want %q", got, local)
		}
	}
	shared := folder("server-Stack", "server")
	for _, by := range []func(string) string{nil, declared} {
		if got := resolveBeadsDirDeclared("business/Stack", by); got != shared {
			t.Fatalf("with both folders: %q, want %q", got, shared)
		}
	}
}
