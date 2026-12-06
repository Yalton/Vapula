package runner

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	TicketVersion     = "v2"
	DefaultLifetime   = 300
	MaxLifetime       = 600
	MaxTicketLength   = 768
	MaxClientLength   = 128
	MaxRepoLength     = 200
	noRequestField    = "-"
	ticketContext     = "vapula-run-ticket"
	maxRequestDepth   = 16
	exactFloatCeiling = 1 << 53
)

// Ticket rejection reasons; safe to log and return to callers without leaking secrets.
const (
	ReasonMalformed    = "malformed"
	ReasonBadSignature = "bad signature"
	ReasonExpired      = "expired"
	ReasonTooFarAhead  = "expires too far ahead"
	ReasonNotForStart  = "not signed to start a run"
	ReasonOtherRequest = "signed for another run request"
)

var (
	reSecret  = regexp.MustCompile(`^[!-~]{32,256}$`)
	reRunID   = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,62}$`)
	reClient  = regexp.MustCompile(`^[!-~]{1,128}$`)
	reExpires = regexp.MustCompile(`^[1-9][0-9]{0,11}$`)
	reDigest  = regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)
)

// TicketError reports why a run ticket was refused.
type TicketError struct {
	Reason string
}

func (e *TicketError) Error() string {
	return "ticket refused: " + e.Reason
}

// Ticket holds the verified fields of a v2 run ticket.
type Ticket struct {
	RunID   string
	Client  string
	Expires int64
	Request string // SHA-256 base64url digest when signed to start a run, else ""
	Repo    string // optional repository hint for cache scoping
}

// CacheScope returns 16 hex digits scoping a cache volume to repo.
func CacheScope(repo string) string {
	sum := sha256.Sum256([]byte(repo))
	return hex.EncodeToString(sum[:])[:16]
}

// SlotKey returns 32 hex digits naming a warm build slot for (client, repo, tree).
func SlotKey(client, repo, tree string) string {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	_ = enc.Encode([]string{client, repo, tree})
	raw := bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])[:32]
}

// CheckSecret validates that secret is 32..256 printable ASCII characters without spaces.
func CheckSecret(secret string) ([]byte, error) {
	if !reSecret.MatchString(secret) {
		return nil, errors.New("ticket secret must be 32 to 256 printable ASCII characters without spaces")
	}
	return []byte(secret), nil
}

// CanonicalRequest encodes a run request object into the canonical UTF-8 JSON bytes
// hashed by both controller signers and runner verifiers.
func CanonicalRequest(req map[string]any) ([]byte, error) {
	if req == nil {
		return nil, errors.New("a run request must be an object")
	}
	var buf bytes.Buffer
	if err := writeCanonicalValue(&buf, req, 0); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func writeCanonicalValue(buf *bytes.Buffer, v any, depth int) error {
	switch val := v.(type) {
	case nil:
		buf.WriteString("null")
		return nil
	case bool:
		if val {
			buf.WriteString("true")
		} else {
			buf.WriteString("false")
		}
		return nil
	case string:
		return writeCanonicalString(buf, val)
	case int:
		buf.WriteString(strconv.Itoa(val))
		return nil
	case int64:
		buf.WriteString(strconv.FormatInt(val, 10))
		return nil
	case float64:
		return writeCanonicalFloat(buf, val)
	case json.Number:
		return writeCanonicalNumber(buf, val)
	case []any:
		if depth >= maxRequestDepth {
			return errors.New("a run request cannot be nested that deep")
		}
		buf.WriteByte('[')
		for i, item := range val {
			if i > 0 {
				buf.WriteByte(',')
			}
			if err := writeCanonicalValue(buf, item, depth+1); err != nil {
				return err
			}
		}
		buf.WriteByte(']')
		return nil
	case []string:
		if depth >= maxRequestDepth {
			return errors.New("a run request cannot be nested that deep")
		}
		buf.WriteByte('[')
		for i, item := range val {
			if i > 0 {
				buf.WriteByte(',')
			}
			if err := writeCanonicalString(buf, item); err != nil {
				return err
			}
		}
		buf.WriteByte(']')
		return nil
	case map[string]any:
		if depth >= maxRequestDepth {
			return errors.New("a run request cannot be nested that deep")
		}
		keys := make([]string, 0, len(val))
		for k := range val {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		buf.WriteByte('{')
		for i, k := range keys {
			if i > 0 {
				buf.WriteByte(',')
			}
			if err := writeCanonicalString(buf, k); err != nil {
				return err
			}
			buf.WriteByte(':')
			if err := writeCanonicalValue(buf, val[k], depth+1); err != nil {
				return err
			}
		}
		buf.WriteByte('}')
		return nil
	default:
		return errors.New("a run request holds only objects, lists, strings, numbers, true, false and null")
	}
}

func writeCanonicalString(buf *bytes.Buffer, s string) error {
	if !utf8.ValidString(s) {
		return errors.New("a run request must be valid Unicode")
	}
	var tmp bytes.Buffer
	enc := json.NewEncoder(&tmp)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(s); err != nil {
		return err
	}
	buf.Write(bytes.TrimSuffix(tmp.Bytes(), []byte("\n")))
	return nil
}

func writeCanonicalFloat(buf *bytes.Buffer, f float64) error {
	if math.IsNaN(f) || math.IsInf(f, 0) {
		return errors.New("a run request cannot hold a number that is not finite")
	}
	if math.Trunc(f) == f && math.Abs(f) < exactFloatCeiling {
		buf.WriteString(strconv.FormatInt(int64(f), 10))
		return nil
	}
	buf.WriteString(strconv.FormatFloat(f, 'g', -1, 64))
	return nil
}

func writeCanonicalNumber(buf *bytes.Buffer, n json.Number) error {
	if i, err := n.Int64(); err == nil {
		buf.WriteString(strconv.FormatInt(i, 10))
		return nil
	}
	f, err := n.Float64()
	if err != nil {
		return fmt.Errorf("invalid number %q: %w", n, err)
	}
	return writeCanonicalFloat(buf, f)
}

// RequestDigest returns the base64url-encoded SHA-256 digest of raw request bytes.
func RequestDigest(raw []byte) string {
	sum := sha256.Sum256(raw)
	return base64.RawURLEncoding.EncodeToString(sum[:])
}

func computeMAC(key []byte, runID, client string, expires int64, covered, repo string) string {
	var msg bytes.Buffer
	msg.WriteString(ticketContext)
	msg.WriteByte(0)
	msg.WriteString(TicketVersion)
	msg.WriteByte(0)
	msg.WriteString(runID)
	msg.WriteByte(0)
	msg.WriteString(client)
	msg.WriteByte(0)
	msg.WriteString(strconv.FormatInt(expires, 10))
	msg.WriteByte(0)
	msg.WriteString(covered)
	if repo != "" {
		msg.WriteByte(0)
		msg.WriteString(repo)
	}
	mac := hmac.New(sha256.New, key)
	mac.Write(msg.Bytes())
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

// SignTicket creates a v2 HMAC run ticket for (runID, client, expires).
// Pass reqBytes == nil for a status/cancel-only ticket that cannot start a run.
func SignTicket(secret, runID, client string, expires int64, reqBytes []byte, repo string) (string, error) {
	key, err := CheckSecret(secret)
	if err != nil {
		return "", err
	}
	if !reRunID.MatchString(runID) {
		return "", errors.New("run id must be lower-case letters, digits and dashes")
	}
	if !reClient.MatchString(client) {
		return "", fmt.Errorf("client name must be 1 to %d printable ASCII characters without spaces", MaxClientLength)
	}
	if len(repo) > MaxRepoLength {
		return "", fmt.Errorf("repo must be a string of at most %d characters", MaxRepoLength)
	}
	expStr := strconv.FormatInt(expires, 10)
	if expires <= 0 || !reExpires.MatchString(expStr) {
		return "", errors.New("expiry must be a positive whole number of seconds since the epoch")
	}
	covered := noRequestField
	if reqBytes != nil {
		covered = RequestDigest(reqBytes)
	}
	clientEnc := base64.RawURLEncoding.EncodeToString([]byte(client))
	parts := []string{TicketVersion, expStr, clientEnc, covered}
	if repo != "" {
		parts = append(parts, base64.RawURLEncoding.EncodeToString([]byte(repo)))
	}
	parts = append(parts, computeMAC(key, runID, client, expires, covered, repo))
	return strings.Join(parts, "."), nil
}

// VerifyTicket validates token for runID at nowUnix (or time.Now().Unix() if nowUnix <= 0).
// The MAC is verified in constant time before checking expiration.
func VerifyTicket(secret, runID, token string, nowUnix int64, maxLifetime int64) (Ticket, error) {
	key, err := CheckSecret(secret)
	if err != nil {
		return Ticket{}, err
	}
	if !reRunID.MatchString(runID) || len(token) > MaxTicketLength {
		return Ticket{}, &TicketError{Reason: ReasonMalformed}
	}
	parts := strings.Split(token, ".")
	if (len(parts) != 5 && len(parts) != 6) || parts[0] != TicketVersion || !reExpires.MatchString(parts[1]) {
		return Ticket{}, &TicketError{Reason: ReasonMalformed}
	}
	covered := parts[3]
	if covered != noRequestField && !reDigest.MatchString(covered) {
		return Ticket{}, &TicketError{Reason: ReasonMalformed}
	}
	expires, err := strconv.ParseInt(parts[1], 10, 64)
	if err != nil {
		return Ticket{}, &TicketError{Reason: ReasonMalformed}
	}
	clientBytes, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		return Ticket{}, &TicketError{Reason: ReasonMalformed}
	}
	client := string(clientBytes)
	if !reClient.MatchString(client) || base64.RawURLEncoding.EncodeToString(clientBytes) != parts[2] {
		return Ticket{}, &TicketError{Reason: ReasonMalformed}
	}
	repo := ""
	if len(parts) == 6 {
		repoBytes, err := base64.RawURLEncoding.DecodeString(parts[4])
		if err != nil || !utf8.Valid(repoBytes) {
			return Ticket{}, &TicketError{Reason: ReasonMalformed}
		}
		repo = string(repoBytes)
		if repo == "" || len(repo) > MaxRepoLength || base64.RawURLEncoding.EncodeToString(repoBytes) != parts[4] {
			return Ticket{}, &TicketError{Reason: ReasonMalformed}
		}
	}
	expected := computeMAC(key, runID, client, expires, covered, repo)
	got := parts[len(parts)-1]
	if subtle.ConstantTimeCompare([]byte(expected), []byte(got)) != 1 {
		return Ticket{}, &TicketError{Reason: ReasonBadSignature}
	}
	if nowUnix <= 0 {
		nowUnix = time.Now().Unix()
	}
	if maxLifetime <= 0 {
		maxLifetime = MaxLifetime
	}
	if nowUnix >= expires {
		return Ticket{}, &TicketError{Reason: ReasonExpired}
	}
	if expires-nowUnix > maxLifetime {
		return Ticket{}, &TicketError{Reason: ReasonTooFarAhead}
	}
	reqField := ""
	if covered != noRequestField {
		reqField = covered
	}
	return Ticket{
		RunID:   runID,
		Client:  client,
		Expires: expires,
		Request: reqField,
		Repo:    repo,
	}, nil
}

// CheckRequest verifies that t was signed to start a run with exactly rawReq bytes.
func CheckRequest(t Ticket, rawReq []byte) error {
	if t.Request == "" {
		return &TicketError{Reason: ReasonNotForStart}
	}
	got := RequestDigest(rawReq)
	if subtle.ConstantTimeCompare([]byte(t.Request), []byte(got)) != 1 {
		return &TicketError{Reason: ReasonOtherRequest}
	}
	return nil
}
