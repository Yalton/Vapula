package hostconfig

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestAPIClientPolicyIsReadStrictly(t *testing.T) {
	for _, c := range []struct{ name, file, want string }{
		{"unknown key", `{"clients":[{"name":"a","may_wrte_beads":true}]}`, "unknown field"},
		{"hash in the file", `{"clients":[{"name":"a","token_sha256":"ab"}]}`, "belongs in config.json"},
		{"no name", `{"clients":[{"repos":["o/r"]}]}`, "no name"},
		{"twice", `{"clients":[{"name":"a"},{"name":"a"}]}`, "listed twice"},
		{"bad repo", `{"clients":[{"name":"a","repos":["r"]}]}`, "owner/name"},
		{"negative cap", `{"clients":[{"name":"a","max_open_jobs":-1}]}`, "negative"},
		{"no list", `{}`, "no \"clients\""},
		{"two values", `{"clients":[]} {}`, "more than one"},
		{"not json", `{"clients":[`, "parse"},
	} {
		if _, err := ParseAPIClientPolicy([]byte(c.file)); err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: got %v, want an error with %q", c.name, err, c.want)
		}
	}
	got, err := ParseAPIClientPolicy([]byte(`{"clients":[{"name":"a","repos":["o/*"],"contacts":["forge"],"may_write_beads":true,"max_open_jobs":3}]}`))
	if err != nil || len(got) != 1 || !got[0].MayWriteBeads || got[0].MaxOpenJobs != 3 {
		t.Fatalf("good file: %+v %v", got, err)
	}
}

func writeVapulaConfigDir(t *testing.T, config, policy string) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), ".config", "vapula")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(config), 0o600); err != nil {
		t.Fatal(err)
	}
	if policy != "" {
		if err := os.WriteFile(filepath.Join(dir, APIClientPolicyFile), []byte(policy), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return filepath.Join(dir, "config.json")
}

const twoClients = `{"api_clients":[
 {"name":"picker","token_sha256":"h1","repos":["o/old"],"max_open_jobs":1},
 {"name":"other","token_sha256":"h2","may_run_compute":true}]}`

func TestAPIClientPolicyReplacesWhatAClientMayDoAndKeepsItsToken(t *testing.T) {
	path := writeVapulaConfigDir(t, twoClients, `{"clients":[
 {"name":"picker","repos":["o/new"],"contacts":["frontier"],"may_write_beads":true},
 {"name":"ghost","repos":["o/x"]}]}`)
	cfg, ok := LoadVapulaConfig(path)
	if !ok || len(cfg.APIClients) != 2 {
		t.Fatalf("load: %v %+v", ok, cfg.APIClients)
	}
	p, o := cfg.APIClients[0], cfg.APIClients[1]
	if p.TokenSHA256 != "h1" || len(p.Repos) != 1 || p.Repos[0] != "o/new" || !p.MayWriteBeads || p.MaxOpenJobs != 0 || len(p.Contacts) != 1 || !p.FromPolicyFile {
		t.Errorf("picker: %+v", p)
	}
	// A client the file does not name keeps its config.json settings.
	if o.TokenSHA256 != "h2" || !o.MayRunCompute || o.FromPolicyFile {
		t.Errorf("other: %+v", o)
	}
}

// A refused policy file may be narrower than config.json, so no token is
// accepted; without a policy file config.json stands (vap-b9dfp).
func TestABrokenPolicyFileTakesNoTokenAndAMissingOneChangesNothing(t *testing.T) {
	cfg, ok := LoadVapulaConfig(writeVapulaConfigDir(t, twoClients, ""))
	if !ok || len(cfg.APIClients) != 2 || cfg.APIClients[0].Repos[0] != "o/old" || cfg.APIClients[0].MaxOpenJobs != 1 {
		t.Errorf("missing: %v %+v", ok, cfg.APIClients)
	}
	_, problems := ReadVapulaConfig(writeVapulaConfigDir(t, twoClients, `{"clients":[{"name":"picker","repo":["o/x"]}]}`))
	cfg, _ = LoadVapulaConfig(writeVapulaConfigDir(t, twoClients, `{"clients":[{"name":"picker","repo":["o/x"]}]}`))
	if problems.Policy == nil || len(cfg.APIClients) != 0 {
		t.Errorf("broken: %v %+v", problems.Policy, cfg.APIClients)
	}
}
