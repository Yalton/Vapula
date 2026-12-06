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

const (
	MaxConcurrentPerGrant = 4
	SoftLimitFraction     = 0.85
	RevokeDrainTimeout    = 5 * time.Second
)

var (
	reWorkerName = regexp.MustCompile(`^(?:fleet-worker-[0-9a-f]{16}|fleet-direct-[0-9a-f]{16}|vapula-worker-[a-z0-9-]{1,48})$`)
	validProvs   = map[string]bool{"claude": true, "codex": true, "waygate": true}
)

// RefusedError is returned when the broker denies a worker request.
type RefusedError struct {
	Status int
	Reason string
}

func (e *RefusedError) Error() string {
	return fmt.Sprintf("broker refused (%d): %s", e.Status, e.Reason)
}

// UsageRecord is the serializable token/request snapshot for one grant.
type UsageRecord struct {
	Worker       string  `json:"worker"`
	Provider     string  `json:"provider"`
	Budget       *int64  `json:"budget"`
	Deadline     float64 `json:"deadline"`
	InputTokens  int64   `json:"input_tokens"`
	OutputTokens int64   `json:"output_tokens"`
	Requests     int64   `json:"requests"`
	Denied       int64   `json:"denied"`
	Active       int     `json:"active"`
	Revoked      bool    `json:"revoked"`
}

// Grant tracks an active in-memory worker authorization and its spend.
type Grant struct {
	Worker       string
	Provider     string
	Budget       *int64
	Deadline     time.Time
	InputTokens  int64
	OutputTokens int64
	Requests     int64
	Denied       int64
	Active       int
	Reserved     int64
	SoftWarned   bool
	Revoked      bool
}

func (g *Grant) record() UsageRecord {
	var budgetCopy *int64
	if g.Budget != nil {
		v := *g.Budget
		budgetCopy = &v
	}
	return UsageRecord{
		Worker:       g.Worker,
		Provider:     g.Provider,
		Budget:       budgetCopy,
		Deadline:     float64(g.Deadline.UnixNano()) / 1e9,
		InputTokens:  g.InputTokens,
		OutputTokens: g.OutputTokens,
		Requests:     g.Requests,
		Denied:       g.Denied,
		Active:       g.Active,
		Revoked:      g.Revoked,
	}
}

// GrantTable stores active in-memory worker grants and persists usage snapshots.
type GrantTable struct {
	usageDir string
	clock    func() time.Time

	mu       sync.Mutex
	saveMu   sync.Mutex
	settled  *sync.Cond
	byDigest map[string]*Grant
	byWorker map[string]string
}

// NewGrantTable creates a GrantTable persisting usage files in usageDir.
func NewGrantTable(usageDir string, clock func() time.Time) *GrantTable {
	if clock == nil {
		clock = time.Now
	}
	t := &GrantTable{
		usageDir: usageDir,
		clock:    clock,
		byDigest: make(map[string]*Grant),
		byWorker: make(map[string]string),
	}
	t.settled = sync.NewCond(&t.mu)
	return t
}

func tokenDigest(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}

// Register mints a new bearer grant for worker against provider.
func (t *GrantTable) Register(worker, provider string, tokenBudget *int64, deadlineSeconds int64) (string, error) {
	if !reWorkerName.MatchString(worker) {
		return "", errors.New("invalid worker name")
	}
	if !validProvs[provider] {
		return "", errors.New("unknown provider")
	}
	if tokenBudget != nil && *tokenBudget <= 0 {
		return "", errors.New("budget must be null or a positive integer")
	}
	if deadlineSeconds <= 0 {
		return "", errors.New("deadline must be a positive integer")
	}
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", fmt.Errorf("generate grant token: %w", err)
	}
	token := base64.RawURLEncoding.EncodeToString(raw)
	digest := tokenDigest(token)

	var budgetCopy *int64
	if tokenBudget != nil {
		v := *tokenBudget
		budgetCopy = &v
	}
	grant := &Grant{
		Worker:   worker,
		Provider: provider,
		Budget:   budgetCopy,
		Deadline: t.clock().Add(time.Duration(deadlineSeconds) * time.Second),
	}

	t.mu.Lock()
	if old, ok := t.byWorker[worker]; ok {
		delete(t.byDigest, old)
	}
	t.byDigest[digest] = grant
	t.byWorker[worker] = digest
	t.mu.Unlock()
	return token, nil
}

// Admit validates token, checks deadline/budget/concurrency, and reserves tokens.
func (t *GrantTable) Admit(token string, reservation int64) (*Grant, error) {
	if token == "" {
		return nil, &RefusedError{Status: 401, Reason: "unknown token"}
	}
	digest := tokenDigest(token)
	now := t.clock()

	t.mu.Lock()
	defer t.mu.Unlock()

	grant, ok := t.byDigest[digest]
	if !ok || grant.Revoked {
		return nil, &RefusedError{Status: 401, Reason: "unknown token"}
	}
	if !now.Before(grant.Deadline) {
		grant.Denied++
		return nil, &RefusedError{Status: 401, Reason: "deadline passed"}
	}
	if grant.Active >= MaxConcurrentPerGrant {
		grant.Denied++
		return nil, &RefusedError{Status: 429, Reason: "too many concurrent requests"}
	}
	if grant.Budget != nil && grant.InputTokens+grant.OutputTokens+grant.Reserved+reservation > *grant.Budget {
		grant.Denied++
		return nil, &RefusedError{Status: 429, Reason: "budget exhausted"}
	}
	grant.Active++
	grant.Requests++
	grant.Reserved += reservation
	return grant, nil
}

// Finish settles one admitted request, charging actual tokens and persisting usage.
func (t *GrantTable) Finish(grant *Grant, reservation, inputTokens, outputTokens int64) {
	t.mu.Lock()
	if grant.Active > 0 {
		grant.Active--
	}
	grant.Reserved -= reservation
	if grant.Reserved < 0 {
		grant.Reserved = 0
	}
	if inputTokens > 0 {
		grant.InputTokens += inputTokens
	}
	if outputTokens > 0 {
		grant.OutputTokens += outputTokens
	}
	rec := grant.record()
	if grant.Active == 0 {
		t.settled.Broadcast()
	}
	t.mu.Unlock()

	t.persistUsage(rec)
}

// Revoke disables a worker's grant, drains in-flight requests briefly, and returns final usage.
func (t *GrantTable) Revoke(worker string) *UsageRecord {
	t.mu.Lock()
	digest, ok := t.byWorker[worker]
	if !ok {
		t.mu.Unlock()
		return nil
	}
	grant := t.byDigest[digest]
	delete(t.byWorker, worker)
	delete(t.byDigest, digest)
	grant.Revoked = true

	if grant.Active > 0 {
		timer := time.AfterFunc(RevokeDrainTimeout, func() {
			t.mu.Lock()
			t.settled.Broadcast()
			t.mu.Unlock()
		})
		deadline := time.Now().Add(RevokeDrainTimeout)
		for grant.Active > 0 && time.Now().Before(deadline) {
			t.settled.Wait()
		}
		timer.Stop()
	}
	rec := grant.record()
	t.mu.Unlock()

	t.persistUsage(rec)
	return &rec
}

// Live returns read-only snapshots of all active grants (tokens never leave here).
func (t *GrantTable) Live() map[string]UsageRecord {
	t.mu.Lock()
	defer t.mu.Unlock()
	out := make(map[string]UsageRecord, len(t.byWorker))
	for worker, digest := range t.byWorker {
		if g, ok := t.byDigest[digest]; ok {
			out[worker] = g.record()
		}
	}
	return out
}

func (t *GrantTable) persistUsage(rec UsageRecord) {
	if t.usageDir == "" || rec.Worker == "" {
		return
	}
	t.saveMu.Lock()
	defer t.saveMu.Unlock()

	if err := os.MkdirAll(t.usageDir, 0o700); err != nil {
		return
	}
	data, err := json.MarshalIndent(rec, "", "  ")
	if err != nil {
		return
	}
	dst := filepath.Join(t.usageDir, rec.Worker+".json")
	tmp := dst + ".tmp"
	if err := os.WriteFile(tmp, append(data, '\n'), 0o600); err != nil {
		return
	}
	_ = os.Rename(tmp, dst)
}
