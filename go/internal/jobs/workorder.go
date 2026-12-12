package jobs

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"
)

// An orchestrator's Work Order, contract v1.x (vap-ygek.10, ported from the
// retired Python controller's orchestrator_handoff.py). The orchestrator
// (Ancilla, the operation map) submits a direct job with handoff: true and
// puts the order in the instruction as a fenced ```json opmodel-handoff
// block; its work_id is the job's client_ref.

// WorkIDLimit is the longest work_id (and client_ref) accepted.
const WorkIDLimit = 200

// WorkOrder is the part of a validated order the job API uses.
type WorkOrder struct {
	WorkID     string
	ApprovalID string
	Repo       string
}

// WorkOrderError is an order that breaks the contract; Field names the
// offending field for the 400 answer.
type WorkOrderError struct{ Field, Message string }

func (e *WorkOrderError) Error() string { return e.Message }

var (
	workOrderFence = regexp.MustCompile("(?s)```json\\s+opmodel-handoff\\s*\\n(.*?)\\n```")
	semverRe       = regexp.MustCompile(`^(\d+)\.(\d+)(?:\.(\d+))?$`)
	repoRe         = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
	budgetClasses  = map[string]bool{"local": true, "standard": true, "frontier": true}
)

// ExtractWorkOrder finds and validates the fenced work order in
// instruction. It returns nil, nil when there is none.
func ExtractWorkOrder(instruction string) (*WorkOrder, error) {
	m := workOrderFence.FindStringSubmatch(instruction)
	if m == nil {
		return nil, nil
	}
	return ParseWorkOrder(m[1])
}

// ParseWorkOrder validates a work order's JSON. Unknown fields are ignored,
// as a 1.x minor version may add them.
func ParseWorkOrder(raw string) (*WorkOrder, error) {
	var d map[string]any
	if err := json.Unmarshal([]byte(raw), &d); err != nil || d == nil {
		return nil, &WorkOrderError{"handoff", "work order must be a JSON object"}
	}
	str := func(field string) (string, error) {
		v, _ := d[field].(string)
		if strings.TrimSpace(v) == "" {
			return "", &WorkOrderError{field, field + " must be a non-empty string"}
		}
		return strings.TrimSpace(v), nil
	}
	version, _ := d["contract_version"].(string)
	vm := semverRe.FindStringSubmatch(strings.TrimSpace(version))
	if vm == nil {
		return nil, &WorkOrderError{"contract_version", fmt.Sprintf("invalid contract_version %q", version)}
	}
	if major, _ := strconv.Atoi(vm[1]); major != 1 {
		return nil, &WorkOrderError{"contract_version", fmt.Sprintf("unsupported contract_version major %d (supported: 1.x)", major)}
	}
	var o WorkOrder
	var err error
	if o.WorkID, err = str("work_id"); err != nil {
		return nil, err
	}
	if !printable(o.WorkID) || len(o.WorkID) > WorkIDLimit {
		return nil, &WorkOrderError{"work_id", fmt.Sprintf("work_id must be a printable string of at most %d characters", WorkIDLimit)}
	}
	if o.ApprovalID, err = str("approval_id"); err != nil {
		return nil, err
	}
	for _, f := range []string{"title", "description"} {
		if _, err := str(f); err != nil {
			return nil, err
		}
	}
	if o.Repo, err = str("repo"); err != nil {
		return nil, err
	}
	if !repoRe.MatchString(o.Repo) {
		return nil, &WorkOrderError{"repo", fmt.Sprintf("repo must be owner/name, got %q", o.Repo)}
	}
	dw, _ := d["done_when"].(map[string]any)
	if cmd, _ := dw["command"].(string); strings.TrimSpace(cmd) == "" {
		return nil, &WorkOrderError{"done_when", "done_when.command must be a non-empty string"}
	}
	goals, _ := d["goals"].([]any)
	if len(goals) == 0 {
		return nil, &WorkOrderError{"goals", "goals must be a non-empty list of strings"}
	}
	for _, g := range goals {
		if s, ok := g.(string); !ok || strings.TrimSpace(s) == "" {
			return nil, &WorkOrderError{"goals", "goals must be a non-empty list of strings"}
		}
	}
	if bc, _ := d["budget_class"].(string); !budgetClasses[bc] {
		return nil, &WorkOrderError{"budget_class", "budget_class must be one of frontier, local, standard"}
	}
	if g, _ := d["git_authority_source"].(string); g != ".fleet.json" {
		return nil, &WorkOrderError{"git_authority_source", `git_authority_source must be ".fleet.json"`}
	}
	created, err := str("created_at")
	if err != nil {
		return nil, &WorkOrderError{"created_at", "created_at must be an ISO-8601 timestamp"}
	}
	if !isoTime(created) {
		return nil, &WorkOrderError{"created_at", "created_at is not a valid ISO-8601 timestamp"}
	}
	return &o, nil
}

func isoTime(s string) bool {
	s = strings.Replace(s, "Z", "+00:00", 1)
	for _, layout := range []string{time.RFC3339Nano, "2006-01-02T15:04:05.999999999-07:00", "2006-01-02T15:04:05", "2006-01-02T15:04:05.999999999", "2006-01-02"} {
		if _, err := time.Parse(layout, s); err == nil {
			return true
		}
	}
	return false
}

// printable reports whether s has only printable characters, as Python's
// str.isprintable does.
func printable(s string) bool {
	for _, r := range s {
		if !unicode.IsPrint(r) {
			return false
		}
	}
	return true
}
