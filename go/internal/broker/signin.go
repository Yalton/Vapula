package broker

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

// A sign-in from the page (vap-c4f8) runs the provider's own sign-in tool
// with a scratch home. The page gets only the sign-in link, a one-time code
// the vendor shows, and fixed plain messages: never the CLI's output and
// never the credential. The new login replaces the old one only once it is
// usable, so a failed or abandoned attempt leaves the old login in place.

// Sign-in states.
const (
	SignInStarting  = "starting"
	SignInWaiting   = "waiting"
	SignInChecking  = "checking"
	SignInDone      = "done"
	SignInFailed    = "failed"
	SignInExpired   = "expired"
	SignInCancelled = "cancelled"
)

// signInPrefix names every sign-in container and scratch home, so a broker
// restart can remove what an interrupted attempt left.
const signInPrefix = "vapula-signin-"

// SignInView is what the page may see of an attempt.
type SignInView struct {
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

type signInAttempt struct {
	view   SignInView
	stdin  io.WriteCloser
	cancel context.CancelFunc
	// saved and unusable are the markers a driver that saves its own
	// login printed (SignInSaved, SignInUnusable).
	saved, unusable bool
	// exchanged and noFile are the SignInExchanged and SignInNoFile
	// markers; toolError is the tool's last error line, cleaned
	// (toolErrorLine), and exit its exit code: they go to the log.
	exchanged, noFile bool
	toolError         string
	exit              int
}

// SignIns runs at most one sign-in attempt per provider.
type SignIns struct {
	// Home holds the scratch homes; CredentialsDir is the broker's store.
	Home, CredentialsDir string
	TTL                  time.Duration
	Drivers              map[string]SignInDriver
	// Command builds the argv that runs a driver (DockerSignInCommand).
	Command func(d SignInDriver, scratch, name string) []string
	// Remove force-removes a container by name; it may be a no-op.
	Remove func(name string)
	// Poll is how often the scratch home is checked for a usable login.
	Poll time.Duration
	// Installed, if set, is told each provider signed in, so the broker's
	// cached status of it is read again (CredentialStore.ForgetUsage).
	Installed func(provider string)
	// Log, if set, takes each attempt's end line; else it goes to stdout.
	Log func(map[string]any)

	// startMu keeps two starts for one provider from both running.
	startMu  sync.Mutex
	mu       sync.Mutex
	attempts map[string]*signInAttempt // by ID
	live     map[string]string         // provider -> live attempt ID
}

// NewSignIns is the broker's sign-in manager for image.
func NewSignIns(home, credentialsDir, image string) *SignIns {
	return &SignIns{Home: home, CredentialsDir: credentialsDir, TTL: 15 * time.Minute,
		Drivers: SignInDrivers, Command: DockerSignInCommand(image), Remove: removeContainer,
		Poll: 500 * time.Millisecond}
}

// ErrNoSignIn is an unknown or finished attempt.
var ErrNoSignIn = errors.New("no such sign-in in progress")

// Providers is the providers the page can sign in.
func (m *SignIns) Providers() []string {
	out := make([]string, 0, len(m.Drivers))
	for p := range m.Drivers {
		out = append(out, p)
	}
	return out
}

// Start begins a sign-in for provider, ending any attempt already running
// for it.
func (m *SignIns) Start(provider string) (SignInView, error) {
	d, ok := m.Drivers[provider]
	if !ok {
		return SignInView{}, errors.New("this provider cannot be signed in from the page")
	}
	if d.SavesItself && (d.Home == nil || d.Home() == "") {
		return SignInView{}, errors.New("this computer has no sign-in folder for this provider yet; sign it in once in a terminal")
	}
	m.startMu.Lock()
	defer m.startMu.Unlock()
	m.mu.Lock()
	if m.attempts == nil {
		m.attempts, m.live = map[string]*signInAttempt{}, map[string]string{}
	}
	if id := m.live[provider]; id != "" {
		m.endLocked(m.attempts[id], SignInCancelled, msgCancelled)
	}
	m.pruneLocked()
	m.mu.Unlock()

	id := newSignInID()
	if err := os.MkdirAll(m.Home, 0o700); err != nil {
		return SignInView{}, err
	}
	scratch, err := os.MkdirTemp(m.Home, signInPrefix+provider+"-")
	if err != nil {
		return SignInView{}, err
	}
	// The vendor CLI expects its config dir to exist.
	if src, ok := LoginSources[provider]; ok {
		if err := os.Mkdir(filepath.Join(scratch, filepath.Dir(src)), 0o700); err != nil {
			_ = os.RemoveAll(scratch)
			return SignInView{}, err
		}
	}
	name := signInPrefix + provider + "-" + id[:12]
	ctx, cancel := context.WithTimeout(context.Background(), m.TTL)
	argv := m.Command(d, scratch, name)
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Env = signInEnv()
	stdin, err := cmd.StdinPipe()
	if err != nil {
		cancel()
		_ = os.RemoveAll(scratch)
		return SignInView{}, err
	}
	// An own pipe, not StdoutPipe: Wait would close that before the
	// output is read to the end.
	out, pw, err := os.Pipe()
	if err != nil {
		cancel()
		_ = os.RemoveAll(scratch)
		return SignInView{}, err
	}
	cmd.Stdout, cmd.Stderr = pw, pw
	a := &signInAttempt{view: SignInView{ID: id, Provider: provider, State: SignInStarting,
		NeedsCode: d.NeedsCode, CodeHint: d.CodeHint, Message: msgStarting, ExpiresAt: time.Now().Add(m.TTL)},
		stdin: stdin, cancel: cancel}
	err = cmd.Start()
	_ = pw.Close()
	if err != nil {
		_ = out.Close()
		cancel()
		_ = os.RemoveAll(scratch)
		return SignInView{}, errors.New("the sign-in tool could not start")
	}
	m.mu.Lock()
	m.attempts[id], m.live[provider] = a, id
	m.mu.Unlock()

	exited, drained := make(chan error, 1), make(chan struct{})
	go func() { m.read(a, d, out); close(drained) }()
	go func() { exited <- cmd.Wait() }()
	go m.watch(ctx, a, d, scratch, name, exited, drained)
	return m.Status(id)
}

// Code hands the code the vendor page showed to the waiting CLI.
func (m *SignIns) Code(id, code string) (SignInView, error) {
	code = strings.TrimSpace(code)
	// A full callback address, which agy also takes, runs to about 1 KiB.
	if code == "" || len(code) > 4096 || strings.ContainsFunc(code, func(r rune) bool { return r < 0x21 || r > 0x7e }) {
		return SignInView{}, errors.New("that does not look like a sign-in code; copy it again from the sign-in page")
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	a := m.attempts[id]
	if a == nil || m.live[a.view.Provider] != id {
		return SignInView{}, ErrNoSignIn
	}
	if !a.view.NeedsCode || a.view.State != SignInWaiting {
		return SignInView{}, errors.New("this sign-in is not waiting for a code")
	}
	if _, err := io.WriteString(a.stdin, code+"\n"); err != nil {
		return SignInView{}, errors.New("the sign-in tool has stopped; start again")
	}
	a.view.State, a.view.Message = SignInChecking, msgChecking
	return a.view, nil
}

// Status is the attempt's current view.
func (m *SignIns) Status(id string) (SignInView, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	a := m.attempts[id]
	if a == nil {
		return SignInView{}, ErrNoSignIn
	}
	return a.view, nil
}

// Cancel ends an attempt; the old login stays.
func (m *SignIns) Cancel(id string) (SignInView, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	a := m.attempts[id]
	if a == nil {
		return SignInView{}, ErrNoSignIn
	}
	m.endLocked(a, SignInCancelled, msgCancelled)
	return a.view, nil
}

// Sweep removes the containers and scratch homes an interrupted attempt
// left; the broker runs it at start, before any attempt can exist.
func (m *SignIns) Sweep(containers []string) {
	for _, c := range containers {
		if strings.HasPrefix(c, signInPrefix) {
			m.Remove(c)
		}
	}
	entries, _ := os.ReadDir(m.Home)
	for _, e := range entries {
		if e.IsDir() && strings.HasPrefix(e.Name(), signInPrefix) {
			_ = os.RemoveAll(filepath.Join(m.Home, e.Name()))
		}
	}
}

// read scans the CLI's output for the link and device code. Output is
// drained to the end so the CLI never blocks, but at most 64 KiB is kept.
func (m *SignIns) read(a *signInAttempt, d SignInDriver, out io.ReadCloser) {
	defer out.Close()
	var seen []byte
	buf := make([]byte, 4096)
	for {
		n, err := out.Read(buf)
		if n > 0 && len(seen) < 64<<10 {
			seen = append(seen, buf[:n]...)
			m.scan(a, d, ansi.ReplaceAll(seen, nil))
		}
		if err != nil {
			return
		}
	}
}

var ansi = regexp.MustCompile(`\x1b\[[0-9;?]*[A-Za-z]`)

func (m *SignIns) scan(a *signInAttempt, d SignInDriver, text []byte) {
	m.mu.Lock()
	defer m.mu.Unlock()
	v := &a.view
	if finished(v.State) {
		return // output read after the end must not bring the link back
	}
	if v.Link == "" {
		v.Link = string(d.Link.Find(text))
	}
	if d.SavesItself {
		a.saved = a.saved || bytes.Contains(text, []byte(SignInSaved))
		a.unusable = a.unusable || bytes.Contains(text, []byte(SignInUnusable))
		a.exchanged = a.exchanged || bytes.Contains(text, []byte(SignInExchanged))
		a.noFile = a.noFile || bytes.Contains(text, []byte(SignInNoFile))
	}
	if e := toolErrorLine(text); e != "" {
		a.toolError = e
	}
	if d.DeviceCode != nil && v.DeviceCode == "" {
		if at := d.Link.FindIndex(text); at != nil {
			v.DeviceCode = string(d.DeviceCode.Find(text[at[1]:]))
		}
	}
	ready := v.Link != "" && (d.DeviceCode == nil || v.DeviceCode != "")
	if v.State == SignInStarting && ready {
		v.State, v.Message = SignInWaiting, msgWaitingLink
		if d.NeedsCode {
			v.Message = msgWaitingPaste
		} else if d.DeviceCode != nil {
			v.Message = msgWaitingDevice
		}
	}
}

// watch installs the login once the CLI writes a usable one, and ends the
// attempt when the CLI exits, the owner cancels or the attempt expires.
func (m *SignIns) watch(ctx context.Context, a *signInAttempt, d SignInDriver, scratch, name string, exited <-chan error, drained <-chan struct{}) {
	defer func() {
		a.cancel()
		m.Remove(name)
		_ = os.RemoveAll(scratch)
	}()
	tick := time.NewTicker(m.Poll)
	defer tick.Stop()
	for {
		select {
		case <-tick.C:
			if !d.SavesItself && m.install(a, d, scratch) {
				return
			}
		case err := <-exited:
			m.mu.Lock()
			a.exit = exitCode(err)
			m.mu.Unlock()
			if d.SavesItself {
				// The markers are the last output; read it to the end.
				select {
				case <-drained:
				case <-time.After(2 * time.Second):
				}
				if m.saved(a, d, err == nil) {
					return
				}
			} else if m.install(a, d, scratch) {
				return
			}
			m.mu.Lock()
			// A CLI that showed its sign-in page and then stopped with
			// no login was refused: a wrong or expired code.
			switch {
			case errors.Is(ctx.Err(), context.DeadlineExceeded):
				m.endLocked(a, SignInExpired, msgExpired)
			case a.view.State == SignInStarting:
				m.endLocked(a, SignInFailed, msgNoStart)
			case a.noFile:
				m.endLocked(a, SignInFailed, msgNoFile)
			case a.exchanged:
				m.endLocked(a, SignInFailed, msgNotSaved)
			case a.view.State == SignInChecking && strings.Contains(a.toolError, "state mismatch"):
				m.endLocked(a, SignInFailed, msgOtherPage)
			case a.view.State == SignInChecking:
				m.endLocked(a, SignInFailed, msgCodeRefused)
			default:
				m.endLocked(a, SignInFailed, msgRefused)
			}
			m.mu.Unlock()
			return
		case <-ctx.Done():
			m.mu.Lock()
			if errors.Is(ctx.Err(), context.DeadlineExceeded) {
				m.endLocked(a, SignInExpired, msgExpired)
			}
			m.mu.Unlock()
			return
		}
	}
}

// install moves a usable login from scratch into the broker's store.
func (m *SignIns) install(a *signInAttempt, d SignInDriver, scratch string) bool {
	data, err := readLogin(filepath.Join(scratch, LoginSources[d.Provider]))
	if err != nil || !loginUsable(d.Provider, data) {
		return false
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if finished(a.view.State) {
		return true
	}
	if _, err := InstallLogin(d.Provider, scratch, m.CredentialsDir); err != nil {
		m.endLocked(a, SignInFailed, msgNotSaved)
		return true
	}
	m.endLocked(a, SignInDone, msgDone)
	if m.Installed != nil {
		m.Installed(d.Provider)
	}
	return true
}

// saved ends an attempt whose driver saves its own login: done when the
// tool exited cleanly after printing SignInSaved, failed with a plain reason
// when the jobs' tool could not use the new login. It reports whether it
// ended the attempt.
func (m *SignIns) saved(a *signInAttempt, d SignInDriver, clean bool) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if finished(a.view.State) {
		return true
	}
	switch {
	case clean && a.saved:
		m.endLocked(a, SignInDone, msgDone)
		if m.Installed != nil {
			m.Installed(d.Provider)
		}
	case a.unusable:
		m.endLocked(a, SignInFailed, msgUnusable)
	default:
		return false
	}
	return true
}

// endLocked finishes a with state unless it already finished.
func (m *SignIns) endLocked(a *signInAttempt, state, msg string) {
	if a == nil || finished(a.view.State) {
		return
	}
	step := a.view.State // where the attempt was when it ended
	a.view.State, a.view.Message, a.view.Link, a.view.DeviceCode = state, msg, "", ""
	a.cancel()
	m.logEnd(a, step)
	if m.live[a.view.Provider] == a.view.ID {
		delete(m.live, a.view.Provider)
	}
}

// pruneLocked forgets finished attempts older than two TTLs.
func (m *SignIns) pruneLocked() {
	for id, a := range m.attempts {
		if finished(a.view.State) && time.Since(a.view.ExpiresAt) > m.TTL {
			delete(m.attempts, id)
		}
	}
}

func finished(state string) bool {
	return state == SignInDone || state == SignInFailed || state == SignInExpired || state == SignInCancelled
}

// signInEnv is the CLI's environment: enough to find docker, nothing that
// could open a window on a desktop.
func signInEnv() []string {
	env := []string{"BROWSER=/bin/false"}
	for _, k := range []string{"PATH", "HOME", "DOCKER_HOST", "XDG_RUNTIME_DIR"} {
		if v, ok := os.LookupEnv(k); ok {
			env = append(env, k+"="+v)
		}
	}
	return env
}

func newSignInID() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func removeContainer(name string) {
	_ = exec.Command("docker", "rm", "-f", name).Run()
}

// SignInContainers lists the containers whose names mark them as sign-ins.
func SignInContainers() []string {
	out, err := exec.Command("docker", "ps", "-a", "--format", "{{.Names}}", "--filter", "name="+signInPrefix).Output()
	if err != nil {
		return nil
	}
	return strings.Fields(string(out))
}

// The page's messages. They say what happened in plain words, and never
// carry the vendor CLI's own output.
const (
	msgStarting      = "Starting the sign-in."
	msgWaitingPaste  = "Open the sign-in page, sign in, then paste the code it shows here."
	msgWaitingDevice = "Open the sign-in page, sign in, and enter the code shown here. This page notices by itself when you are done."
	msgWaitingLink   = "Open the sign-in page and sign in. This page notices by itself when you are done."
	msgChecking      = "Checking the new sign-in."
	msgDone          = "Signed in. Jobs waiting for this provider will continue by themselves."
	msgRefused       = "The provider did not accept that sign-in. The old sign-in is unchanged. Start again for a new sign-in page."
	// msgCodeRefused is a pasted code the provider did not take: wrong, or
	// too old. The vendor tool stops on it, so a new code needs a new start.
	msgCodeRefused = "That code was not accepted. It may be mistyped or too old. The old sign-in is unchanged. Start again for a new sign-in page and a new code."
	msgNoStart     = "The sign-in tool stopped before it showed a sign-in page. The old sign-in is unchanged. Try again in a minute."
	msgNotSaved    = "The provider accepted the sign-in, but it could not be saved. The old sign-in is unchanged. Start again."
	msgUnusable    = "The provider accepted the sign-in, but the fleet's copy of the tool could not use it, so it was not saved. The old sign-in is unchanged. Ask your agent session to look into it."
	msgNoFile      = "Google accepted the code, but its sign-in tool saved no sign-in where the fleet reads it. The old sign-in is unchanged. Ask your agent session to look into it."
	msgOtherPage   = "That address belongs to an older sign-in page. The old sign-in is unchanged. Start again, and paste from the page that opens from the new link."
	msgExpired     = "The sign-in was not finished in time and was stopped. The old sign-in is unchanged. Start again."
	msgCancelled   = "The sign-in was cancelled. The old sign-in is unchanged."
)
