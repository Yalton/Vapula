package scheduler

import (
	"bufio"
	"context"
	"encoding/base64"
	"encoding/pem"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// needKeys lists needs as "kind target" for comparison.
func needKeys(needs []accessNeed) []string {
	out := make([]string, 0, len(needs))
	for _, n := range needs {
		out = append(out, n.Kind+" "+n.Target)
	}
	return out
}

func equalStrings(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func TestNamedAccessReadsWhatTheTextNames(t *testing.T) {
	cases := []struct {
		name string
		text string
		want []string
	}{
		{"user@host after ssh", "ssh deploy@10.0.0.5 and restart the service", []string{"ssh deploy@10.0.0.5"}},
		{"options between ssh and target", "run ssh -i key.pem ops@box.example.com now", []string{"ssh ops@box.example.com"}},
		{"explicit port", "ssh deploy@box.example.com:2222 then check", []string{"ssh deploy@box.example.com:2222"}},
		{"single-label alias after ssh", "ssh deploy@mediabox and restart the service", []string{"ssh deploy@mediabox"}},
		{"single-label alias with port", "ssh ops@nas-box:2222 then check", []string{"ssh ops@nas-box:2222"}},
		{"scp to a single-label alias", "scp backup@mediabox:/srv/backups .", []string{"ssh backup@mediabox"}},
		{"a bare number is no host", "ssh deploy@8 and restart", nil},
		{"scp target", "scp backup@nas.example.org:/srv/backups .", []string{"ssh backup@nas.example.org"}},
		{"bare host after ssh", "ssh host.example.com -v", []string{"ssh host.example.com"}},
		{"prepositions are not hosts", "ssh into the nas and check", nil},
		{"email without an ssh mention", "contact admin@example.com about it", nil},
		{"email after the ssh word is not a login", "contact admin@example.com, or ssh to the box", nil},
		{"ssh-keygen is no ssh run", "ssh-keygen -f /root/.ssh/id_ed25519", nil},
		{"two hosts on one line", "ssh deploy@box.example.com and scp backup@nas.example.org:/srv .", []string{"ssh deploy@box.example.com", "ssh backup@nas.example.org"}},
		{"deduplicated", "ssh ops@box.example.com\nagain: ssh ops@box.example.com", []string{"ssh ops@box.example.com"}},
		{"jenkins URL", "see https://ci.example.com/jenkins/job/x for the build", []string{"jenkins https://ci.example.com/jenkins/job/x"}},
		{"jenkins hostname", "the jenkins.example.net queue is stuck", []string{"jenkins http://jenkins.example.net"}},
		// A URL or host merely sitting beside the word Jenkins is not verified
		// as Jenkins, so it is never probed with the worker's credential (and
		// never refuses the job for a system it did not verifiably name).
		{"a URL beside Jenkins that is not Jenkins is not probed", "trigger Jenkins at https://ci.example.com now", nil},
		{"a host beside Jenkins that is not Jenkins is not probed", "the release builds on ci.internal.example.net through Jenkins; trigger it after the fix", nil},
		{"a co-mentioned non-Jenkins URL is never a need", "trigger Jenkins after the merge; discussion at https://github.com/org/repo/issues/5", nil},
		// Jenkins must be the endpoint's own host label or path segment; a
		// query, a fragment or a longer path word on another host is not.
		{"jenkins in a query names no Jenkins", "see https://grafana.corp.example.net/d/x?view=jenkins for the panel", nil},
		{"jenkins in a fragment names no Jenkins", "read https://docs.example.org/setup#jenkins-setup first", nil},
		{"a jenkins-cli path word names no Jenkins", "clone https://github.com/org/jenkins-cli/tree/main and build", nil},
		{"jenkins URL drops its query", "open https://ci.example.com/jenkins/job/x?delay=0#top now", []string{"jenkins https://ci.example.com/jenkins/job/x"}},
		{"jenkins-named host label", "see https://jenkins-ci.example.net/job/x", []string{"jenkins https://jenkins-ci.example.net/job/x"}},
		// The host inside a Jenkins URL is not a second, plain-HTTP need.
		{"the host of a Jenkins URL is one need", "trigger Jenkins at https://jenkins.example.net/job/x", []string{"jenkins https://jenkins.example.net/job/x"}},
		{"a jenkins host inside another URL's query is no need", "see https://grafana.example.net/d?src=jenkins.example.net", nil},
		{"bare Jenkins names no endpoint", "the Jenkins queue is stuck, ask #ci", nil},
		// Code in a task or a pasted patch is no host (d-55583a55bd25): a
		// member, class or file name ends in no network's suffix.
		{"Groovy code names no Jenkins host", "+import jenkins.model.Jenkins\n+def j = Jenkins.get()\n+Jenkins.instance.save()\n+jenkins.getExtensionList(x); jenkins.rootDir\n+jenkins.pluginManager.uberClassLoader\n+jenkins.slaves.JnlpAgentReceiver jenkins.branch.OrganizationFolder", nil},
		{"file names are no Jenkins host", "edit jenkins-config.json and jenkins-config.groovy, then run jenkins-setup.sh", nil},
		{"a jenkins host on a private network suffix", "the jenkins.internal queue is stuck; so is ci.jenkins.homelab", []string{"jenkins http://jenkins.internal", "jenkins http://ci.jenkins.homelab"}},
		{"a jenkins host on a public domain in a code block", "```\ncurl -s jenkins.example.org/api/json\n```", []string{"jenkins http://jenkins.example.org"}},
		{"cloudflare word", "update the Cloudflare DNS record for api.example.com", []string{"cloudflare Cloudflare API"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := needKeys(namedAccess(c.text))
			if !equalStrings(got, c.want) {
				t.Fatalf("namedAccess(%q) = %v, want %v", c.text, got, c.want)
			}
		})
	}
}

func TestNamedAccessIsCapped(t *testing.T) {
	var b strings.Builder
	for i := range 20 {
		b.WriteString("ssh ops")
		b.WriteString(strconv.Itoa(i))
		b.WriteString(".")
		b.WriteString(string(rune('a' + i)))
		b.WriteString(".example.com\n")
	}
	if got := namedAccess(b.String()); len(got) != preflightMaxNeeds {
		t.Fatalf("namedAccess capped at %d, got %d needs", preflightMaxNeeds, len(got))
	}
}

// gitRun runs git in dir for the tests below.
func gitRun(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v: %s", args, err, out)
	}
	return string(out)
}

func TestPreflightGitPushPassesAgainstLocalForge(t *testing.T) {
	forgeRoot := newLocalForge(t)
	dir := t.TempDir()
	work := filepath.Join(dir, "repo")
	gitRun(t, dir, "clone", "-q", filepath.Join(forgeRoot, "org", "r.git"), work)
	askpass, err := writeAskPass(dir, "vapula-bot", "tok")
	if err != nil {
		t.Fatal(err)
	}
	g := GitPipelineExecutor{ForgeURL: forgeRoot}
	item := &store.WorkItem{ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r"}
	if out := g.preflightGitPush(context.Background(), item, askpass, work); out.FinalState != "" {
		t.Fatalf("preflightGitPush on a working forge: %+v", out)
	}
}

func TestPreflightGitPushRefusesWhenTheForgeAnswers403(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
	}))
	defer srv.Close()
	dir := t.TempDir()
	work := filepath.Join(dir, "repo")
	gitRun(t, dir, "init", "-q", "-b", "main", work)
	gitRun(t, work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
	gitRun(t, work, "remote", "add", "origin", srv.URL)
	askpass, err := writeAskPass(dir, "vapula-bot", "tok")
	if err != nil {
		t.Fatal(err)
	}
	g := GitPipelineExecutor{ForgeURL: srv.URL}
	item := &store.WorkItem{ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r"}
	out := g.preflightGitPush(context.Background(), item, askpass, work)
	if out.FinalState != store.WorkStateBlocked || out.Phase != PhasePreflightDenied {
		t.Fatalf("preflightGitPush against a 403 forge = %+v, want blocked preflight_access", out)
	}
	if !strings.Contains(out.ErrorDetail, "cannot push to org/r") {
		t.Fatalf("refusal does not name the repo: %q", out.ErrorDetail)
	}
}

// startedHostContainers is a hostContainers whose Start has already run, so
// Run works without a pipeline around it.
func startedHostContainers(t *testing.T) *hostContainers {
	t.Helper()
	ctrs := newHostContainers()
	if err := ctrs.Start(context.Background(), harnesses.RunSpec{WorkerName: "w-1", WorkspaceDir: t.TempDir()}); err != nil {
		t.Fatal(err)
	}
	return ctrs
}

func TestPreflightNamedAccessRefusesUnreachableSSHHost(t *testing.T) {
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Restart the service","description":"ssh deploy@127.0.0.1:1 and restart the service, then verify."}`,
	}
	start := time.Now()
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if !denied {
		t.Fatalf("a job naming an unreachable SSH host was not refused")
	}
	if elapsed := time.Since(start); elapsed > 25*time.Second {
		t.Fatalf("the refusal took %v; probes must be short", elapsed)
	}
	for _, want := range []string{"SSH to deploy@127.0.0.1:1", "cannot reach", "127.0.0.1 port 1"} {
		if !strings.Contains(detail, want) {
			t.Fatalf("refusal %q does not say %q", detail, want)
		}
	}
}

func TestPreflightNamedAccessPassesWhenNothingIsNamed(t *testing.T) {
	ctrs := startedHostContainers(t)
	g := GitPipelineExecutor{Containers: ctrs}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Fix the typo","description":"Correct README.md and commit the change."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if denied || detail != "" {
		t.Fatalf("a job naming no system was refused: %q %v", detail, denied)
	}
	ctrs.mu.Lock()
	defer ctrs.mu.Unlock()
	if len(ctrs.runs) != 0 {
		t.Fatalf("the probe ran anyway: %v", ctrs.runs)
	}
}

func TestPreflightNamedAccessRefusesCloudflareWithoutACredential(t *testing.T) {
	if os.Getenv("CLOUDFLARE_API_TOKEN") != "" || os.Getenv("CLOUDFLARE_TOKEN") != "" {
		t.Skip("this host carries a Cloudflare credential; the check would pass")
	}
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Point the API at the new host","description":"Update the Cloudflare DNS record for api.example.com."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if !denied {
		t.Fatalf("a job naming Cloudflare without a credential was not refused")
	}
	if !strings.Contains(detail, "Cloudflare") || !strings.Contains(detail, "no Cloudflare credential") {
		t.Fatalf("refusal does not say what is missing: %q", detail)
	}
}

func TestPreflightNamedAccessRefusesUnreachableJenkins(t *testing.T) {
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Trigger the build","description":"The release runs on jenkins.example.invalid; trigger it after the fix."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if !denied {
		t.Fatalf("a job naming an unreachable Jenkins was not refused")
	}
	if !strings.Contains(detail, "Jenkins at http://jenkins.example.invalid") || !strings.Contains(detail, "cannot reach") {
		t.Fatalf("refusal does not name the Jenkins: %q", detail)
	}
}

// jenkinsCredential is what a worker container with Jenkins access carries;
// the probe sends it as the basic-auth credential of its API call.
const (
	jenkinsCredentialUser  = "vapula-worker"
	jenkinsCredentialToken = "11abcdef2345678901abcdef23456789"
)

func jenkinsBasicAuth() string {
	return "Basic " + base64.StdEncoding.EncodeToString([]byte(jenkinsCredentialUser+":"+jenkinsCredentialToken))
}

// A Jenkins the worker CAN use passes the check: the probe reaches its API
// with the worker's own credential and the API answers JSON — an
// authenticated principal, which is what access means here.
func TestPreflightNamedAccessPassesAReachableJenkins(t *testing.T) {
	t.Setenv("JENKINS_USER", jenkinsCredentialUser)
	t.Setenv("JENKINS_TOKEN", jenkinsCredentialToken)
	var hits, authedHits int
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		if !strings.HasSuffix(r.URL.Path, "/api/json") {
			w.Header().Set("Content-Type", "text/html")
			w.WriteHeader(http.StatusForbidden)
			return
		}
		if r.Header.Get("Authorization") != jenkinsBasicAuth() {
			w.Header().Set("Content-Type", "text/html")
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		authedHits++
		w.Header().Set("Content-Type", "application/json;charset=utf8")
		_, _ = w.Write([]byte(`{"mode":"NORMAL","nodeUsageMode":"NORMAL"}`))
	}))
	defer srv.Close()
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Trigger the build","description":"Trigger it at ` + srv.URL + `/jenkins/job/release after the fix."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if denied {
		t.Fatalf("a reachable Jenkins was refused: %q", detail)
	}
	if hits == 0 || authedHits == 0 {
		t.Fatalf("the probe never reached the Jenkins API as the worker's principal (hits=%d authed=%d)", hits, authedHits)
	}
}

// The finding this check exists for: a protected Jenkins answers an
// unauthenticated GET with a 200 login page. A worker without a Jenkins
// credential must be refused on that answer, not pass it.
func TestPreflightNamedAccessRefusesAJenkinsLoginWithoutACredential(t *testing.T) {
	t.Setenv("JENKINS_USER", "")
	t.Setenv("JENKINS_TOKEN", "")
	t.Setenv("JENKINS_API_TOKEN", "")
	var hits int
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits++
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.WriteHeader(http.StatusOK) // the login page of a protected Jenkins
		_, _ = w.Write([]byte("<html><form method=\"post\"><input name=\"j_username\"></form></html>"))
	}))
	defer srv.Close()
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Trigger the build","description":"Trigger it at ` + srv.URL + `/jenkins/job/release after the fix."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if !denied {
		t.Fatalf("a credential-less worker passed a Jenkins that answered its login page")
	}
	for _, want := range []string{"no Jenkins credential", "JENKINS_USER/JENKINS_TOKEN"} {
		if !strings.Contains(detail, want) {
			t.Fatalf("refusal does not say what is missing (%q): %q", want, detail)
		}
	}
	if hits == 0 {
		t.Fatal("the probe never reached the Jenkins server")
	}
}

// A worker that carries a credential Jenkins does not accept is refused too:
// its answer is not an authenticated principal either.
func TestPreflightNamedAccessRefusesARejectedJenkinsCredential(t *testing.T) {
	t.Setenv("JENKINS_USER", jenkinsCredentialUser)
	t.Setenv("JENKINS_TOKEN", "wrong-token")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/html")
		w.WriteHeader(http.StatusForbidden)
	}))
	defer srv.Close()
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Trigger the build","description":"Trigger it at ` + srv.URL + `/jenkins/job/release after the fix."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if !denied {
		t.Fatalf("a Jenkins that rejected the worker's credential was not refused")
	}
	if !strings.Contains(detail, "rejected the worker's Jenkins credential") || !strings.Contains(detail, "HTTP 403") {
		t.Fatalf("refusal does not name the rejected credential: %q", detail)
	}
}

// The security finding this repair fixes (vap-z2jh review round 2): task or
// bead text can put any address beside the word Jenkins ("discussion at
// https://github.com/..."), and the probe must never send the worker's
// JENKINS_USER/JENKINS_TOKEN to a host that is not verifiably the named
// Jenkins — nor refuse the job for such a host. The co-mentioned URL is not
// probed at all: no request reaches it, let alone one carrying the credential.
func TestPreflightNeverContactsAHostThatIsNotVerifiablyJenkins(t *testing.T) {
	t.Setenv("JENKINS_USER", jenkinsCredentialUser)
	t.Setenv("JENKINS_TOKEN", jenkinsCredentialToken)
	var hits int64
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		atomic.AddInt64(&hits, 1)
		w.Header().Set("Content-Type", "text/html")
		_, _ = w.Write([]byte("<html>issues</html>"))
	}))
	defer other.Close()
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Merge and report","description":"Trigger Jenkins after the merge; discussion at ` + other.URL + `/org/repo/issues/5."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if denied {
		t.Fatalf("a job naming no verifiable system was refused: %q", detail)
	}
	if n := atomic.LoadInt64(&hits); n != 0 {
		t.Fatalf("the probe contacted the co-mentioned non-Jenkins host %d time(s); the worker's Jenkins credential could have been sent to it", n)
	}
}

// A verified Jenkins endpoint beside a co-mentioned unrelated URL is still
// checked with the worker's credential; the unrelated host is never contacted.
func TestPreflightProbesTheVerifiedJenkinsButNeverTheCoMentionedHost(t *testing.T) {
	t.Setenv("JENKINS_USER", jenkinsCredentialUser)
	t.Setenv("JENKINS_TOKEN", jenkinsCredentialToken)
	var otherHits int64
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		atomic.AddInt64(&otherHits, 1)
		w.WriteHeader(http.StatusOK)
	}))
	defer other.Close()
	var authedHits int64
	jenkinsSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/api/json") || r.Header.Get("Authorization") != jenkinsBasicAuth() {
			w.Header().Set("Content-Type", "text/html")
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		atomic.AddInt64(&authedHits, 1)
		w.Header().Set("Content-Type", "application/json;charset=utf8")
		_, _ = w.Write([]byte(`{"mode":"NORMAL"}`))
	}))
	defer jenkinsSrv.Close()
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Trigger the build","description":"Trigger Jenkins at ` + jenkinsSrv.URL + `/jenkins/job/release after the merge; discussion at ` + other.URL + `/org/repo/issues/5."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if denied {
		t.Fatalf("the verified Jenkins was refused: %q", detail)
	}
	if n := atomic.LoadInt64(&authedHits); n == 0 {
		t.Fatal("the probe never reached the verified Jenkins API as the worker's principal")
	}
	if n := atomic.LoadInt64(&otherHits); n != 0 {
		t.Fatalf("the co-mentioned non-Jenkins host was contacted %d time(s)", n)
	}
}

// splitSchemeListener serves plain HTTP and HTTPS on one port, the way a
// TLS-enforcing proxy in front of Jenkins does: a connection that opens with
// a TLS handshake goes to tlsLn, every other one to plainLn.
type splitSchemeListener struct {
	net.Listener
	plain chan net.Conn
	tls   chan net.Conn
}

type peekedConn struct {
	net.Conn
	r *bufio.Reader
}

func (c peekedConn) Read(b []byte) (int, error) { return c.r.Read(b) }

type chanListener struct {
	net.Listener
	ch chan net.Conn
}

func (l chanListener) Accept() (net.Conn, error) {
	c, ok := <-l.ch
	if !ok {
		return nil, net.ErrClosed
	}
	return c, nil
}

func (l *splitSchemeListener) run() {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			close(l.plain)
			close(l.tls)
			return
		}
		go func() {
			r := bufio.NewReader(c)
			first, err := r.Peek(1)
			if err != nil {
				_ = c.Close()
				return
			}
			pc := peekedConn{Conn: c, r: r}
			if first[0] == 0x16 {
				l.tls <- pc
			} else {
				l.plain <- pc
			}
		}()
	}
}

// An HTTPS-enforcing Jenkins answers plain HTTP with a 301 to HTTPS. A task
// that names it as http:// must not be refused: the probe retries the other
// scheme on a redirect and judges the HTTPS answer, made with the worker's
// credential.
func TestPreflightFollowsAJenkinsThatRedirectsToHTTPS(t *testing.T) {
	t.Setenv("JENKINS_USER", jenkinsCredentialUser)
	t.Setenv("JENKINS_TOKEN", jenkinsCredentialToken)
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	split := &splitSchemeListener{Listener: ln, plain: make(chan net.Conn), tls: make(chan net.Conn)}
	go split.run()
	defer ln.Close()
	addr := ln.Addr().String()
	var plainHits, authedHits int64
	plain := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt64(&plainHits, 1)
		http.Redirect(w, r, "https://"+addr+r.URL.Path, http.StatusMovedPermanently)
	})}
	secure := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/api/json") || r.Header.Get("Authorization") != jenkinsBasicAuth() {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		atomic.AddInt64(&authedHits, 1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"mode":"NORMAL"}`))
	}))
	secure.Listener = chanListener{Listener: ln, ch: split.tls}
	secure.StartTLS()
	defer secure.Close()
	go func() { _ = plain.Serve(chanListener{Listener: ln, ch: split.plain}) }()
	defer plain.Close()
	// curl in the probe trusts the test server's certificate through
	// CURL_CA_BUNDLE, as a worker trusts its Jenkins's CA.
	ca := filepath.Join(t.TempDir(), "ca.pem")
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: secure.Certificate().Raw})
	if err := os.WriteFile(ca, certPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CURL_CA_BUNDLE", ca)
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Trigger the build","description":"Trigger it at http://` + addr + `/jenkins/job/release after the fix."}`,
	}
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if denied {
		t.Fatalf("a Jenkins that redirects plain HTTP to HTTPS was refused: %q", detail)
	}
	if atomic.LoadInt64(&plainHits) == 0 || atomic.LoadInt64(&authedHits) == 0 {
		t.Fatalf("the probe did not go plain HTTP then HTTPS (plain=%d authed=%d)", plainHits, authedHits)
	}
}

// A job naming a single-label SSH alias its worker cannot resolve is refused
// with the alias named: an /etc/hosts or ssh-config target is a named system
// like any dotted one. (The name here resolves nowhere even with search
// domains, so the refusal is deterministic.)
func TestPreflightNamedAccessRefusesSingleLabelSSHHost(t *testing.T) {
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	item := &store.WorkItem{
		ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
		PayloadJSON: `{"title":"Restart the service","description":"ssh deploy@zz-no-such-host-9x7y and restart the service, then verify."}`,
	}
	start := time.Now()
	detail, denied := g.preflightNamedAccess(context.Background(), item, "w-1")
	if !denied {
		t.Fatalf("a job naming an unreachable single-label SSH host was not refused")
	}
	if elapsed := time.Since(start); elapsed > 25*time.Second {
		t.Fatalf("the refusal took %v; probes must be short", elapsed)
	}
	for _, want := range []string{"SSH to deploy@zz-no-such-host-9x7y", "cannot reach"} {
		if !strings.Contains(detail, want) {
			t.Fatalf("refusal %q does not say %q", detail, want)
		}
	}
}

func TestPreflightNamedAccessSkipsBenchAndWalkJobs(t *testing.T) {
	g := GitPipelineExecutor{Containers: startedHostContainers(t)}
	bench := &store.WorkItem{SourceKind: SourceKindBench, ExternalID: "b-1", Repo: "org/r",
		PayloadJSON: `{"bench":{"task_id":"t"},"description":"ssh deploy@127.0.0.1:1 and go"}`}
	if _, denied := g.preflightNamedAccess(context.Background(), bench, "w-1"); denied {
		t.Fatalf("a bench job was refused by the pre-flight check")
	}
}

func TestParsePreflightVerdicts(t *testing.T) {
	out := "some noise from the container\n" +
		"OK\tssh\tdeploy@box.example.com\n" +
		"FAIL\tjenkins\thttp://jenkins.example.net\tJenkins at http://jenkins.example.net answered HTTP 502\n" +
		"\nFAIL\tcloudflare\tCloudflare API\tthe task names Cloudflare but the worker container has no credential\t(extra)\n"
	vs := parsePreflightVerdicts(out)
	if len(vs) != 3 {
		t.Fatalf("parsed %d verdicts from %q", len(vs), out)
	}
	if vs[0].status != "OK" || vs[0].kind != "ssh" || vs[0].target != "deploy@box.example.com" {
		t.Fatalf("verdict 0 = %+v", vs[0])
	}
	if vs[1].status != "FAIL" || !strings.Contains(vs[1].reason, "HTTP 502") {
		t.Fatalf("verdict 1 = %+v", vs[1])
	}
	if vs[2].status != "FAIL" || !strings.Contains(vs[2].reason, "(extra)") {
		t.Fatalf("verdict 2 = %+v", vs[2])
	}
}

func TestMarkPreflightRefusedLabelsTheBeadsJobStandsFor(t *testing.T) {
	ctx := context.Background()
	outcome := ExecutionOutcome{FinalState: store.WorkStateBlocked, Phase: PhasePreflightDenied, ErrorKind: "access_denied",
		ErrorDetail: "SSH to deploy@10.0.0.5 is missing"}

	t.Run("bead job", func(t *testing.T) {
		beads := &notingBeads{}
		s := &Scheduler{Beads: beads}
		item := &store.WorkItem{ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
			PayloadJSON: `{"database":"vap"}`}
		s.markPreflightRefused(ctx, item, outcome, time.Now())
		if got := beads.labels["z-9"]; len(got) != 1 || got[0] != "agent:hands-on" {
			t.Fatalf("labels on the bead = %v", got)
		}
		notes := beads.notes["z-9"]
		if len(notes) != 1 || !strings.Contains(notes[0], "SSH to deploy@10.0.0.5 is missing") {
			t.Fatalf("notes on the bead = %v", notes)
		}
	})

	t.Run("direct job naming a bead", func(t *testing.T) {
		beads := &notingBeads{}
		s := &Scheduler{Beads: beads, BeadsDirFor: func(string) string { return "vap" }}
		item := &store.WorkItem{ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
			PayloadJSON: `{"instruction":"Do the work.\nbead: vap-77\n"}`}
		s.markPreflightRefused(ctx, item, outcome, time.Now())
		if got := beads.labels["vap-77"]; len(got) != 1 || got[0] != "agent:hands-on" {
			t.Fatalf("labels on the named bead = %v", got)
		}
	})

	t.Run("configured label, never needs:owner", func(t *testing.T) {
		beads := &notingBeads{}
		s := &Scheduler{Beads: beads, PreflightLabel: func() string { return "ops:host" }}
		item := &store.WorkItem{ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
			PayloadJSON: `{"database":"vap"}`}
		s.markPreflightRefused(ctx, item, outcome, time.Now())
		if got := beads.labels["z-9"]; len(got) != 1 || got[0] != "ops:host" {
			t.Fatalf("labels on the bead = %v, want [ops:host]", got)
		}
	})

	t.Run("no label configured still notes the bead", func(t *testing.T) {
		beads := &notingBeads{}
		s := &Scheduler{Beads: beads, PreflightLabel: func() string { return "" }}
		item := &store.WorkItem{ID: "bead:vap:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r",
			PayloadJSON: `{"database":"vap"}`}
		s.markPreflightRefused(ctx, item, outcome, time.Now())
		if len(beads.labels["z-9"]) != 0 {
			t.Fatalf("labels on the bead = %v, want none", beads.labels["z-9"])
		}
		if notes := beads.notes["z-9"]; len(notes) != 1 || strings.Contains(notes[0], "labelled") {
			t.Fatalf("notes on the bead = %v", notes)
		}
	})

	t.Run("no bead to label", func(t *testing.T) {
		beads := &notingBeads{}
		s := &Scheduler{Beads: beads}
		item := &store.WorkItem{ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
			PayloadJSON: `{"instruction":"Do the work."}`}
		s.markPreflightRefused(ctx, item, outcome, time.Now())
		if len(beads.labels) != 0 {
			t.Fatalf("a job naming no bead was labelled: %v", beads.labels)
		}
	})
}

// TestSchedulerRefusesBeadJobNamingUnreachableHost is the bead's own test: a
// job for a bead naming a host its worker cannot reach is refused in under a
// minute with the reason, and the bead is labelled agent:hands-on. It runs the
// real pipeline — claim, clone, push pre-check, container probe, refusal,
// bead label — against a local forge; only the worker container stands in for
// docker (commands run on the host, as in every scheduler test here).
func TestSchedulerRefusesBeadJobNamingUnreachableHost(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	forgeRoot := newLocalForge(t)
	ctrs := newHostContainers()
	beads := &notingBeads{}
	jobsDir := t.TempDir()
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: &fakePublishForge{}, Containers: ctrs, JobsDir: jobsDir, Store: st}

	item := store.WorkItem{
		ID: "bead:org/r:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r", AgentID: "local",
		PayloadJSON: `{"database":"vap","title":"Restart the service","description":"ssh deploy@127.0.0.1:1 and restart the service, then verify it answers."}`,
	}
	if err := st.EnqueueWorkItem(ctx, item, time.Now()); err != nil {
		t.Fatal(err)
	}
	sched := &Scheduler{OwnerID: "vapulad", Store: st, Beads: beads, Executor: g,
		AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute}

	start := time.Now()
	if _, err := sched.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	sched.Wait()
	elapsed := time.Since(start)

	items, err := st.ListWorkItemsByEpic(ctx, "")
	if err != nil || len(items) != 1 {
		t.Fatalf("items = %+v, %v", items, err)
	}
	got := items[0]
	if got.State != store.WorkStateHeld || got.Phase != PhasePreflightDenied {
		t.Fatalf("item state = %q phase = %q, want held %q", got.State, got.Phase, PhasePreflightDenied)
	}
	for _, want := range []string{"deploy@127.0.0.1:1", "cannot reach", "labelled agent:hands-on for a session that has this access"} {
		if !strings.Contains(got.ErrorDetail, want) {
			t.Fatalf("refusal %q does not say %q", got.ErrorDetail, want)
		}
	}
	if elapsed > time.Minute {
		t.Fatalf("the job took %v to be refused; it must be under a minute", elapsed)
	}

	// The bead carries the label and the reason.
	if labels := beads.labels["z-9"]; len(labels) != 1 || labels[0] != "agent:hands-on" {
		t.Fatalf("labels on the bead = %v, want [agent:hands-on]", labels)
	}
	notes := beads.notes["z-9"]
	if len(notes) == 0 || !strings.Contains(notes[0], "deploy@127.0.0.1:1") {
		t.Fatalf("the bead does not carry the reason: %v", notes)
	}
	// The job is held, not left with the owner, and its bead is released
	// for a session that has the access (vap-9m7t).
	beads.mu.Lock()
	released := strings.Contains(strings.Join(beads.released, ","), "z-9")
	beads.mu.Unlock()
	if !released {
		t.Fatalf("a refused job's labelled bead was not released for the hands-on session")
	}

	// The thread the owner sees carries the state and the reason.
	th, err := st.GetThread(ctx, store.BeadThreadID("z-9"))
	if err != nil || th == nil {
		t.Fatalf("thread for the bead: %v %v", th, err)
	}
	if th.State != store.WorkStateHeld || !strings.Contains(th.Reason, "deploy@127.0.0.1:1") {
		t.Fatalf("thread = state %q reason %q", th.State, th.Reason)
	}

	// Nothing was left running: the container is removed and the job dir gone.
	ctrs.mu.Lock()
	removed := strings.Join(ctrs.removed, ",")
	ctrs.mu.Unlock()
	if !strings.Contains(removed, harnesses.WorkerName("z-9")) {
		t.Fatalf("worker container %q was not removed (removed: %s)", harnesses.WorkerName("z-9"), removed)
	}
	leftovers, err := filepath.Glob(filepath.Join(jobsDir, "*"))
	if err != nil {
		t.Fatal(err)
	}
	if len(leftovers) != 0 {
		t.Fatalf("the refused job left %v behind", leftovers)
	}
}
