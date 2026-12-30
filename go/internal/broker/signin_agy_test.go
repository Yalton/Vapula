package broker

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The fake agy's login prints what agy 1.6.5 `login --no-browser` prints
// through a pipe, and on the good code writes the token and its session
// marker the way agy does. Its other commands are a job reading the new
// sign-in: they succeed unless FAKE_AGY_REFUSES is set.
const (
	fakeAgy = `#!/bin/sh
if [ "$1" != login ]; then
  [ -z "${FAKE_AGY_REFUSES:-}" ] || { echo "not signed in"; exit 1; }
  read -r _ 2>/dev/null && { echo "read stdin"; exit 1; }
  echo '{"command":{"data":{"remaining_credits":0}}}'
  exit 0
fi
printf 'Open this URL in a browser to sign in with Google:\n\n  https://accounts.google.com/o/oauth2/auth?access_type=offline&client_id=c&redirect_uri=https%%3A%%2F%%2Fantigravity.google%%2Foauth-callback&response_type=code&state=s\n\n'
printf 'RAWOUTPUT-MARKER\n'
printf 'Paste the authorization code (or full callback URL) and press Enter:\n'
read code
if [ "$code" = "good#code" ]; then
  mkdir -p "$HOME/.gemini/antigravity-cli"
  printf '{"auth_method":"consumer","unified":true,"token":{"access_token":"ACCESS-MARKER","refresh_token":"REFRESH-MARKER"}}' > "$HOME/.gemini/antigravity-cli/antigravity-oauth-token-unified"
  : > "$HOME/.gemini/antigravity-cli/antigravity-oauth-token-unified-session"
  exit 0
fi
if [ "$code" = "nofile#code" ]; then
  exit 0
fi
case "$code" in https://*)
  echo 'Error: oauth callback state mismatch'
  exit 1
esac
echo 'E1230 02:37:26.411858       1 unified_oauth.go:278] unifiedOAuth: token exchange failed'
echo 'Error: token exchange failed: oauth2: "invalid_grant" "Malformed auth code."'
exit 1
`
	// agyToken is the sign-in agy makes and the fleet carries; agyLegacy
	// is the older one, which a new sign-in leaves in place.
	agyToken  = ".gemini/antigravity-cli/antigravity-oauth-token-unified"
	agyLegacy = ".gemini/antigravity-cli/antigravity-oauth-token"
)

type agyRig struct {
	*signInRig
	master string
}

// newAgyRig runs the real sign-in script against fake agy binaries, with
// the fleet's Antigravity home holding an old sign-in.
func newAgyRig(t *testing.T, refuses bool) *agyRig {
	t.Helper()
	bin := t.TempDir()
	if err := os.WriteFile(filepath.Join(bin, "agy"), []byte(fakeAgy), 0o755); err != nil {
		t.Fatal(err)
	}
	master := t.TempDir()
	t.Setenv("FLEET_ANTIGRAVITY_HOME", master)
	if err := os.MkdirAll(filepath.Join(master, filepath.Dir(agyToken)), 0o700); err != nil {
		t.Fatal(err)
	}
	for _, f := range []string{agyToken, agyToken + "-session", agyLegacy} {
		if err := os.WriteFile(filepath.Join(master, f), []byte("OLD-SIGN-IN"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	r := &agyRig{signInRig: newSignInRig(t, nil), master: master}
	env := []string{"env", "PATH=" + bin + ":" + os.Getenv("PATH"), "FLEET_AGY_HOME=" + master}
	if refuses {
		env = append(env, "FAKE_AGY_REFUSES=1")
	}
	r.m.Command = func(d SignInDriver, scratch, name string) []string {
		return append(append(env, "HOME="+scratch), d.Argv...)
	}
	return r
}

func (r *agyRig) masterToken(t *testing.T) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(r.master, agyToken))
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestGeminiSignInFromThePage(t *testing.T) {
	r := newAgyRig(t, false)
	var told []string
	r.m.Installed = func(p string) { told = append(told, p) }
	v, err := r.m.Start("antigravity")
	if err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInWaiting)
	noLeak(t, v)
	if !strings.HasPrefix(v.Link, "https://accounts.google.com/o/oauth2/auth?") || !v.NeedsCode || v.CodeHint == "" {
		t.Fatalf("view %+v", v)
	}
	if _, err := r.m.Code(v.ID, "good#code"); err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInDone, SignInFailed)
	noLeak(t, v)
	if v.State != SignInDone {
		t.Fatalf("state %q: %s", v.State, v.Message)
	}
	if got := r.masterToken(t); !strings.Contains(got, "ACCESS-MARKER") {
		t.Fatalf("the fleet's Antigravity home kept %q", got)
	}
	for _, f := range []string{agyToken, agyToken + "-session"} {
		if st, _ := os.Stat(filepath.Join(r.master, f)); st == nil || st.Mode().Perm() != 0o600 {
			t.Fatalf("%s: %v", f, st)
		}
	}
	if b, _ := os.ReadFile(filepath.Join(r.master, agyToken+"-session")); len(b) != 0 {
		t.Fatal("the session marker was not replaced")
	}
	if b, _ := os.ReadFile(filepath.Join(r.master, agyLegacy)); string(b) != "OLD-SIGN-IN" {
		t.Fatal("the new sign-in changed the legacy one")
	}
	if _, err := os.Stat(filepath.Join(r.credDir, "antigravity")); !os.IsNotExist(err) {
		t.Fatal("the broker stored an Antigravity login of its own")
	}
	r.waitClean(t)
	if len(told) != 1 || told[0] != "antigravity" {
		t.Fatalf("told %v", told)
	}
}

func TestAWrongGoogleCodeKeepsTheOldSignIn(t *testing.T) {
	r := newAgyRig(t, false)
	v, err := r.m.Start("antigravity")
	if err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInWaiting)
	if _, err := r.m.Code(v.ID, "bad-code"); err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInFailed)
	noLeak(t, v)
	if v.Message != msgCodeRefused || r.masterToken(t) != "OLD-SIGN-IN" {
		t.Fatalf("message %q, token %q", v.Message, r.masterToken(t))
	}
}

func TestASignInTheJobsAgyCannotReadIsNotSaved(t *testing.T) {
	r := newAgyRig(t, true)
	v, err := r.m.Start("antigravity")
	if err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInWaiting)
	if _, err := r.m.Code(v.ID, "good#code"); err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInFailed, SignInDone)
	noLeak(t, v)
	if v.Message != msgUnusable || r.masterToken(t) != "OLD-SIGN-IN" {
		t.Fatalf("state %q message %q, token %q", v.State, v.Message, r.masterToken(t))
	}
}

func TestNoAntigravityHomeMeansNoGeminiSignIn(t *testing.T) {
	r := newSignInRig(t, nil)
	t.Setenv("FLEET_ANTIGRAVITY_HOME", filepath.Join(t.TempDir(), "missing"))
	if _, err := r.m.Start("antigravity"); err == nil {
		t.Fatal("a sign-in started with nowhere to save it")
	}
	if len(r.scratchHomes()) != 0 {
		t.Fatal("a refused start left a scratch home")
	}
}

func TestTheGeminiSignInMountsTheAntigravityHome(t *testing.T) {
	master := t.TempDir()
	t.Setenv("FLEET_ANTIGRAVITY_HOME", master)
	argv := strings.Join(DockerSignInCommand("fleet-worker:test")(SignInDrivers["antigravity"], "/s", "vapula-signin-antigravity-x"), " ")
	for _, want := range []string{"src=/s,dst=/home/worker", "src=" + master + ",dst=" + AgyHomeMount,
		"FLEET_AGY_HOME=" + AgyHomeMount, "AGY_CLI_DISABLE_AUTO_UPDATE=1", "--entrypoint sh fleet-worker:test -c"} {
		if !strings.Contains(argv, want) {
			t.Fatalf("argv %q lacks %q", argv, want)
		}
	}
	if strings.Contains(strings.Join(DockerSignInCommand("i")(SignInDrivers["claude"], "/s", "n"), " "), AgyHomeMount) {
		t.Fatal("the Claude sign-in sees the Antigravity home")
	}
}
