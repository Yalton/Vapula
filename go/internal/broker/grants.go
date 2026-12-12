package broker

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"time"
)

// Worker grants, ported from the retired Python controller's
// controller/broker/grants.py (vap-4tf6.3). A grant lets exactly one worker
// spend one provider's subscription until its budget or deadline runs out.
// Unlike the Python broker's, grants are saved (never their tokens: only a
// token's SHA-256), so a broker restart keeps running jobs' grants.

const (
	// MaxConcurrentPerGrant is how many requests one grant may have open.
	MaxConcurrentPerGrant = 4
	// SoftLimitFraction of a grant's budget triggers a one-time wrap-up
	// notice in the next request, so the worker can save its work before
	// the 429 (vap-w0w9).
	SoftLimitFraction = 0.85
	// RevokeDrainTimeout is how long Revoke waits for the grant's open
	// requests to settle, so their charges are in the record it returns;
	// it stays under the admin client's 10 s socket timeout.
	RevokeDrainTimeout = 5 * time.Second
)

var (
	reWorkerName = regexp.MustCompile(`^(?:fleet-worker-[0-9a-f]{16}|fleet-direct-[0-9a-f]{16}|vapula-worker-[a-z0-9-]{1,48})$`)
	validProvs   = map[string]bool{"claude": true, "codex": true, "waygate": true}
	// grantProvs are the providers a worker grant may be for.
	grantProvs = map[string]bool{"claude": true, "codex": true}
)

// RefusedError is a request the broker will not forward, with its status.
type RefusedError struct {
	Status int
	Reason string
}

func (e *RefusedError) Error() string {
	return fmt.Sprintf("broker refused (%d): %s", e.Status, e.Reason)
}

func refused(status int, reason string) error { return &RefusedError{Status: status, Reason: reason} }

// UsageRecord is a grant's spend, as written to usage/<worker>.json and
// returned by revoke. PendingRequests counts a revoked grant's requests
// still open; each one settling rewrites the record.
type UsageRecord struct {
	Worker          string `json:"worker"`
	Provider        string `json:"provider"`
	InputTokens     int64  `json:"input_tokens"`
	OutputTokens    int64  `json:"output_tokens"`
	Requests        int64  `json:"requests"`
	Denied          int64  `json:"denied"`
	PendingRequests int    `json:"pending_requests,omitempty"`
}

// LiveGrant is a live grant's usage so far, for the admin usage op.
type LiveGrant struct {
	UsageRecord
	Budget     *int64 `json:"budget"`
	Active     int    `json:"active"`
	SoftWarned bool   `json:"soft_warned"`
}

// Grant is one worker's authorization and its spend.
type Grant struct {
	Worker       string    `json:"worker"`
	Provider     string    `json:"provider"`
	Budget       *int64    `json:"budget"` // nil: no token cap, only the deadline
	Deadline     time.Time `json:"deadline"`
	InputTokens  int64     `json:"input_tokens"`
	OutputTokens int64     `json:"output_tokens"`
	Requests     int64     `json:"requests"`
	Denied       int64     `json:"denied"`
	SoftWarned   bool      `json:"soft_warned"`

	active   int   // requests holding a concurrency slot
	reserved int64 // worst-case spend of admitted, still-open requests
	revoked  bool
}

func (g *Grant) usage() UsageRecord {
	return UsageRecord{Worker: g.Worker, Provider: g.Provider, InputTokens: g.InputTokens,
		OutputTokens: g.OutputTokens, Requests: g.Requests, Denied: g.Denied}
}

func (g *Grant) record() UsageRecord {
	rec := g.usage()
	if g.revoked {
		rec.PendingRequests = g.active
	}
	return rec
}

func (g *Grant) spent() int64 { return g.InputTokens + g.OutputTokens }

// GrantTable holds the live grants.
type GrantTable struct {
	usageDir  string
	statePath string // grants.json; "" keeps grants in memory only
	clock     func() time.Time

	mu       sync.Mutex
	settled  *sync.Cond
	byDigest map[string]*Grant
	byWorker map[string]string
	// saveMu is held from taking a record to writing it, so files are
	// written in the order their records were taken. It comes before mu.
	saveMu sync.Mutex
}

// NewGrantTable creates a GrantTable writing usage records to usageDir.
func NewGrantTable(usageDir string, clock func() time.Time) *GrantTable {
	if clock == nil {
		clock = time.Now
	}
	t := &GrantTable{usageDir: usageDir, clock: clock, byDigest: map[string]*Grant{}, byWorker: map[string]string{}}
	t.settled = sync.NewCond(&t.mu)
	return t
}

type savedGrants struct {
	Grants map[string]*Grant `json:"grants"` // by token digest
}

// Persist keeps the table in path from now on, after loading the grants a
// previous broker saved there whose deadline has not passed.
func (t *GrantTable) Persist(path string) error {
	t.mu.Lock()
	t.statePath = path
	t.mu.Unlock()
	raw, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	var saved savedGrants
	if err := json.Unmarshal(raw, &saved); err != nil {
		return fmt.Errorf("%s: %w", filepath.Base(path), err)
	}
	now := t.clock()
	t.mu.Lock()
	for digest, g := range saved.Grants {
		if g == nil || !grantProvs[g.Provider] || !reWorkerName.MatchString(g.Worker) || !now.Before(g.Deadline) {
			continue
		}
		t.byDigest[digest] = g
		t.byWorker[g.Worker] = digest
	}
	t.mu.Unlock()
	t.saveState()
	return nil
}

// saveState writes the live grants. The caller must not hold mu.
func (t *GrantTable) saveState() {
	t.saveMu.Lock()
	defer t.saveMu.Unlock()
	t.mu.Lock()
	path := t.statePath
	if path == "" {
		t.mu.Unlock()
		return
	}
	snapshot := savedGrants{Grants: make(map[string]*Grant, len(t.byDigest))}
	for d, g := range t.byDigest {
		c := *g
		snapshot.Grants[d] = &c
	}
	t.mu.Unlock()
	if err := writeJSONAtomically(path, snapshot); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker: save grants: %v\n", err)
	}
}

func tokenDigest(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}

// Register mints a grant for worker against provider and returns its
// token; a worker's earlier grant is replaced.
func (t *GrantTable) Register(worker, provider string, tokenBudget *int64, deadlineSeconds int64) (string, error) {
	if !reWorkerName.MatchString(worker) {
		return "", errors.New("invalid worker name")
	}
	if !grantProvs[provider] {
		return "", errors.New("unknown provider")
	}
	if (tokenBudget != nil && *tokenBudget <= 0) || deadlineSeconds <= 0 {
		return "", errors.New("budget must be null or a positive integer; deadline a positive integer")
	}
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", fmt.Errorf("generate grant token: %w", err)
	}
	token := base64.RawURLEncoding.EncodeToString(raw)
	g := &Grant{Worker: worker, Provider: provider, Deadline: t.clock().Add(time.Duration(deadlineSeconds) * time.Second)}
	if tokenBudget != nil {
		b := *tokenBudget
		g.Budget = &b
	}
	t.mu.Lock()
	if old, ok := t.byWorker[worker]; ok {
		delete(t.byDigest, old)
	}
	t.byDigest[tokenDigest(token)] = g
	t.byWorker[worker] = tokenDigest(token)
	t.mu.Unlock()
	t.saveState()
	return token, nil
}

// Check finds token's grant, refusing an unknown token, a passed deadline
// or a spent budget.
func (t *GrantTable) Check(token string) (*Grant, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	g := t.byDigest[tokenDigest(token)]
	if token == "" || g == nil {
		return nil, refused(401, "unknown token")
	}
	if !t.clock().Before(g.Deadline) {
		return nil, refused(401, "deadline passed")
	}
	if g.Budget != nil && g.spent() >= *g.Budget {
		return nil, refused(429, "budget exhausted")
	}
	return g, nil
}

// Acquire takes one of the grant's concurrency slots; Finish frees it. The
// proxy takes it before reading a request body, so a worker cannot hold
// more than MaxConcurrentPerGrant connections mid-upload.
func (t *GrantTable) Acquire(g *Grant) error {
	t.mu.Lock()
	defer t.mu.Unlock()
	if g.active >= MaxConcurrentPerGrant {
		return refused(403, "too many concurrent requests")
	}
	g.active++
	return nil
}

// Reserve holds an acquired request's worst-case spend against the budget
// until Finish, and counts it as a request. Charged spend alone would let a
// worker just under budget open several huge requests at once.
func (t *GrantTable) Reserve(g *Grant, reservation int64) error {
	if reservation < 0 {
		reservation = 0
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if g.revoked {
		return refused(401, "grant revoked")
	}
	if g.Budget != nil && g.spent()+g.reserved+reservation > *g.Budget {
		return refused(429, "budget exhausted")
	}
	g.reserved += reservation
	g.Requests++
	return nil
}

// Finish settles a request: frees its slot and releases its reservation. A
// revoked grant's record counts requests still open, so each one settling
// rewrites it.
func (t *GrantTable) Finish(g *Grant, reservation int64) {
	t.saveMu.Lock()
	defer t.saveMu.Unlock()
	t.mu.Lock()
	if g.active > 0 {
		g.active--
	}
	if reservation > 0 {
		g.reserved = max(0, g.reserved-reservation)
	}
	t.settled.Broadcast()
	revoked, rec := g.revoked, g.record()
	t.mu.Unlock()
	if revoked {
		t.saveUsage(rec)
	}
}

// Charge adds a settled request's vendor-reported tokens to the grant.
func (t *GrantTable) Charge(g *Grant, input, output int64) {
	t.mu.Lock()
	g.InputTokens += max(0, input)
	g.OutputTokens += max(0, output)
	t.mu.Unlock()
	t.saveRecord(g)
	t.saveState()
}

// Deny counts a refused request against the grant.
func (t *GrantTable) Deny(g *Grant) {
	t.mu.Lock()
	g.Denied++
	t.mu.Unlock()
	t.saveRecord(g)
}

func (t *GrantTable) saveRecord(g *Grant) {
	t.saveMu.Lock()
	defer t.saveMu.Unlock()
	t.mu.Lock()
	rec := g.record()
	t.mu.Unlock()
	t.saveUsage(rec)
}

// ConsumeSoftWarning returns the spend and budget once, when the grant
// first crosses SoftLimitFraction of its budget.
func (t *GrantTable) ConsumeSoftWarning(g *Grant) (spent, budget int64, ok bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if g.Budget == nil || g.SoftWarned || float64(g.spent()) < float64(*g.Budget)*SoftLimitFraction {
		return 0, 0, false
	}
	g.SoftWarned = true
	return g.spent(), *g.Budget, true
}

// Live returns every live grant's usage so far, by worker. Tokens never
// leave here.
func (t *GrantTable) Live() map[string]LiveGrant {
	t.mu.Lock()
	defer t.mu.Unlock()
	out := make(map[string]LiveGrant, len(t.byDigest))
	for _, g := range t.byDigest {
		out[g.Worker] = LiveGrant{UsageRecord: g.usage(), Budget: g.Budget, Active: g.active, SoftWarned: g.SoftWarned}
	}
	return out
}

// Revoke kills a worker's token and returns its usage record. It waits up
// to RevokeDrainTimeout for the grant's open requests to settle, so a
// drained response's charge is in the record; requests still open after
// that are counted in pending_requests. A worker with no live grant gets
// its last saved record.
func (t *GrantTable) Revoke(worker string) *UsageRecord {
	if !reWorkerName.MatchString(worker) {
		return nil
	}
	t.mu.Lock()
	digest, ok := t.byWorker[worker]
	g := t.byDigest[digest]
	if !ok || g == nil {
		t.mu.Unlock()
		return t.savedUsage(worker)
	}
	delete(t.byWorker, worker)
	delete(t.byDigest, digest)
	g.revoked = true
	deadline := time.Now().Add(RevokeDrainTimeout)
	timer := time.AfterFunc(RevokeDrainTimeout, func() {
		t.mu.Lock()
		t.settled.Broadcast()
		t.mu.Unlock()
	})
	for g.active > 0 && time.Now().Before(deadline) {
		t.settled.Wait()
	}
	timer.Stop()
	t.mu.Unlock()
	t.saveRecord(g)
	t.saveState()
	t.mu.Lock()
	rec := g.record()
	t.mu.Unlock()
	return &rec
}

func (t *GrantTable) savedUsage(worker string) *UsageRecord {
	raw, err := os.ReadFile(filepath.Join(t.usageDir, worker+".json"))
	if err != nil {
		return nil
	}
	var rec UsageRecord
	if json.Unmarshal(raw, &rec) != nil {
		return nil
	}
	return &rec
}

// saveUsage writes a usage record; the caller holds saveMu.
func (t *GrantTable) saveUsage(rec UsageRecord) {
	if t.usageDir == "" || rec.Worker == "" {
		return
	}
	if err := os.MkdirAll(t.usageDir, 0o700); err != nil {
		return
	}
	if err := writeJSONAtomically(filepath.Join(t.usageDir, rec.Worker+".json"), rec); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker: save usage: %v\n", err)
	}
}
