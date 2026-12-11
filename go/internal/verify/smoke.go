package verify

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// SmokeCheckSpec declares an optional read-only HTTP probe in .fleet.json
// executed on the controller host after PR open without granting workers LAN access.
type SmokeCheckSpec struct {
	URL                string `json:"url"`
	Method             string `json:"method"`               // GET (default) or HEAD only
	ExpectStatus       int    `json:"expect_status"`        // default 200
	ExpectBodyContains string `json:"expect_body_contains"` // optional substring check
	TimeoutSeconds     int    `json:"timeout_seconds"`      // default 10, max 30
}

// SmokeResult reports the outcome of a read-only post-PR smoke probe.
type SmokeResult struct {
	Passed     bool
	StatusCode int
	Detail     string
}

// LoadSmokeCheck reads an optional smoke_check block from repoDir/.fleet.json.
// Returns (nil, nil) if .fleet.json has no smoke_check.
func LoadSmokeCheck(repoDir string) (*SmokeCheckSpec, error) {
	raw, err := os.ReadFile(filepath.Join(repoDir, ".fleet.json"))
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	return ParseSmokeCheck(raw)
}

// ParseSmokeCheck reads the smoke_check block of a .fleet.json body; nil when
// it has none.
func ParseSmokeCheck(raw []byte) (*SmokeCheckSpec, error) {
	var fj struct {
		SmokeCheck *SmokeCheckSpec `json:"smoke_check"`
	}
	if err := json.Unmarshal(raw, &fj); err != nil {
		return nil, fmt.Errorf("parse .fleet.json smoke_check: %w", err)
	}
	if fj.SmokeCheck == nil || strings.TrimSpace(fj.SmokeCheck.URL) == "" {
		return nil, nil
	}
	if err := validateSmokeCheck(fj.SmokeCheck); err != nil {
		return nil, err
	}
	return fj.SmokeCheck, nil
}

func validateSmokeCheck(sc *SmokeCheckSpec) error {
	method := strings.ToUpper(strings.TrimSpace(sc.Method))
	if method == "" {
		method = http.MethodGet
	}
	if method != http.MethodGet && method != http.MethodHead {
		return fmt.Errorf("smoke_check method %q refused: only read-only GET or HEAD allowed", sc.Method)
	}
	sc.Method = method
	if !strings.HasPrefix(sc.URL, "http://") && !strings.HasPrefix(sc.URL, "https://") {
		return errors.New("smoke_check url must start with http:// or https://")
	}
	if sc.ExpectStatus <= 0 {
		sc.ExpectStatus = http.StatusOK
	}
	if sc.TimeoutSeconds <= 0 {
		sc.TimeoutSeconds = 10
	}
	if sc.TimeoutSeconds > 30 {
		sc.TimeoutSeconds = 30
	}
	return nil
}

// RunSmokeCheck executes a strictly read-only GET/HEAD HTTP probe against spec.URL.
func RunSmokeCheck(ctx context.Context, spec *SmokeCheckSpec) SmokeResult {
	if spec == nil {
		return SmokeResult{Passed: true, Detail: "no smoke check configured"}
	}
	if err := validateSmokeCheck(spec); err != nil {
		return SmokeResult{Passed: false, Detail: err.Error()}
	}
	rctx, cancel := context.WithTimeout(ctx, time.Duration(spec.TimeoutSeconds)*time.Second)
	defer cancel()

	req, err := http.NewRequestWithContext(rctx, spec.Method, spec.URL, nil)
	if err != nil {
		return SmokeResult{Passed: false, Detail: err.Error()}
	}
	resp, err := (&http.Client{Timeout: time.Duration(spec.TimeoutSeconds) * time.Second}).Do(req)
	if err != nil {
		return SmokeResult{Passed: false, Detail: fmt.Sprintf("smoke check %s %s failed: %v", spec.Method, spec.URL, err)}
	}
	defer resp.Body.Close()

	bodyBytes, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	if resp.StatusCode != spec.ExpectStatus {
		return SmokeResult{
			Passed:     false,
			StatusCode: resp.StatusCode,
			Detail:     fmt.Sprintf("smoke check %s %s returned HTTP %d (expected %d)", spec.Method, spec.URL, resp.StatusCode, spec.ExpectStatus),
		}
	}
	if spec.ExpectBodyContains != "" && !strings.Contains(string(bodyBytes), spec.ExpectBodyContains) {
		return SmokeResult{
			Passed:     false,
			StatusCode: resp.StatusCode,
			Detail:     fmt.Sprintf("smoke check %s %s body missing %q", spec.Method, spec.URL, spec.ExpectBodyContains),
		}
	}
	return SmokeResult{
		Passed:     true,
		StatusCode: resp.StatusCode,
		Detail:     fmt.Sprintf("smoke check %s %s passed (HTTP %d)", spec.Method, spec.URL, resp.StatusCode),
	}
}
