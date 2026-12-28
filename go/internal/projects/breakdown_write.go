package projects

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os/exec"
	"slices"
	"sort"
	"strconv"
	"strings"

	"vapula.dev/vapula/internal/adapters"
)

// PlanRefPrefix starts the external ref of every bead a project's plan wrote:
// vapula-project:<project id>:<breakdown key>. A write finds its beads by
// that ref when the project's record of them was lost, so it never creates
// one twice.
const PlanRefPrefix = "vapula-project:"

// droppedInPlanning is the close reason of a bead a revised plan left out.
const droppedInPlanning = "dropped in planning"

// planActor is who a plan write is recorded as in the beads history.
const planActor = "vapula"

// workedLabels mark a bead the fleet has touched; a revision never closes it.
var workedLabels = []string{"fleet:failed", "human", "fleet:waiting", "fleet:held", "needs-owner"}

// PlanKept is a bead the plan made and then dropped, left open because the
// fleet already touched it. It mirrors controller/vapula-ui/src/api.ts PlanKept.
type PlanKept struct {
	Key  string `json:"key"`
	ID   string `json:"id"`
	Why  string `json:"why"`
	Epic bool   `json:"epic"`
}

// PlanWrite is what WriteBreakdown did: Beads maps every breakdown key it
// wrote (and every kept one) to its bead id; Epics lists the plan's epics,
// then kept ones; Closed lists the beads closed as dropped.
type PlanWrite struct {
	Beads  map[string]string
	Epics  []string
	Kept   []PlanKept
	Closed []string
}

// planRow is the part of a bd list --json row a plan write compares.
type planRow struct {
	ID          string             `json:"id"`
	Title       string             `json:"title"`
	Description string             `json:"description"`
	Acceptance  string             `json:"acceptance_criteria"`
	IssueType   string             `json:"issue_type"`
	Status      string             `json:"status"`
	Priority    int                `json:"priority"`
	Assignee    string             `json:"assignee"`
	Parent      string             `json:"parent"`
	ExternalRef string             `json:"external_ref"`
	StartedAt   string             `json:"started_at"`
	Labels      []string           `json:"labels"`
	Deps        []adapters.BeadDep `json:"dependencies"`
}

// PlanRef is the external ref of the bead for key in projectID's plan.
func PlanRef(projectID, key string) string { return PlanRefPrefix + projectID + ":" + key }

type planWriter struct {
	ctx       context.Context
	dir       string
	projectID string
	recorded  map[string]string
	pending   bool
	rows      map[string]*planRow
	byRef     map[string]*planRow
}

// WriteBreakdown writes bd as beads in the beads workspace dir for
// projectID, the way the Python controller's write_breakdown did.
//
// It is safe to run again: each bead is found by its id in recorded (key to
// id, from the project's last write) or by its external ref before anything
// is created. Changed fields are updated, blocking dependencies among the
// plan's beads reconciled, and a bead the plan made that bd no longer has is
// closed "dropped in planning" when it never left the plan; one the fleet has
// touched is kept and reported. pending puts plan:pending on every bead, so
// no agent takes one before the owner approves. On an error the result holds
// what was written so far, and nothing has been closed.
func WriteBreakdown(ctx context.Context, dir, projectID string, bd *Breakdown, recorded map[string]string, pending bool) (PlanWrite, error) {
	out := PlanWrite{Beads: map[string]string{}}
	if dir == "" || bd == nil || len(bd.Epics) == 0 {
		return out, fmt.Errorf("beads directory and non-empty breakdown are required")
	}
	w := &planWriter{ctx: ctx, dir: dir, projectID: projectID, recorded: recorded, pending: pending}
	if err := w.load(); err != nil {
		return out, err
	}
	for _, ep := range bd.Epics {
		id, err := w.ensure(ep.Key, ep.Title, ep.Description, "", 2, true, "")
		if err != nil {
			return out, fmt.Errorf("epic %q: %w", ep.Key, err)
		}
		out.Beads[ep.Key] = id
		for _, ch := range ep.Children {
			cid, err := w.ensure(ch.Key, ch.Title, ch.Description, ch.Acceptance, ch.Priority, false, id)
			if err != nil {
				return out, fmt.Errorf("bead %q: %w", ch.Key, err)
			}
			out.Beads[ch.Key] = cid
		}
	}
	if err := w.reconcileDeps(bd, out.Beads); err != nil {
		return out, err
	}
	gone := w.dropped(bd)
	closed, kept, err := w.drop(gone)
	out.Closed, out.Kept = closed, kept
	for _, k := range kept {
		out.Beads[k.Key] = k.ID
	}
	for _, ep := range bd.Epics {
		out.Epics = append(out.Epics, out.Beads[ep.Key])
	}
	for _, k := range kept {
		if k.Epic && !slices.Contains(out.Epics, k.ID) {
			out.Epics = append(out.Epics, k.ID)
		}
	}
	return out, err
}

func (w *planWriter) bd(stdin string, args ...string) (string, error) {
	cmd := exec.CommandContext(w.ctx, adapters.ResolveBDBinary(), append([]string{"--actor", planActor}, args...)...)
	cmd.Dir = w.dir
	if stdin != "" {
		cmd.Stdin = strings.NewReader(stdin)
	}
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		detail := strings.TrimSpace(stderr.String())
		if detail == "" {
			detail = strings.TrimSpace(stdout.String())
		}
		return "", fmt.Errorf("bd %s: %w: %s", args[0], err, detail)
	}
	return strings.TrimSpace(stdout.String()), nil
}

func (w *planWriter) load() error {
	raw, err := w.bd("", "list", "--all", "--limit", "0", "--json")
	if err != nil {
		return err
	}
	var rows []*planRow
	if i := strings.Index(raw, "["); i >= 0 {
		if err := json.Unmarshal([]byte(raw[i:]), &rows); err != nil {
			return fmt.Errorf("read beads: %w", err)
		}
	}
	w.rows, w.byRef = map[string]*planRow{}, map[string]*planRow{}
	prefix := PlanRef(w.projectID, "")
	for _, r := range rows {
		if r == nil || r.ID == "" {
			continue
		}
		w.rows[r.ID] = r
		if strings.HasPrefix(r.ExternalRef, prefix) {
			w.byRef[r.ExternalRef] = r
		}
	}
	return nil
}

func (w *planWriter) found(key string) *planRow {
	if r := w.rows[w.recorded[key]]; r != nil {
		return r
	}
	return w.byRef[PlanRef(w.projectID, key)]
}

func kind(epic bool) string {
	if epic {
		return "epic"
	}
	return "task"
}

// ensure creates the bead for key, or updates the one found to match.
func (w *planWriter) ensure(key, title, desc, acceptance string, prio int, epic bool, parent string) (string, error) {
	if prio < 0 || prio > 4 {
		prio = 2
	}
	desc = strings.TrimRight(desc, "\n")
	acceptance = strings.TrimSpace(acceptance)
	row := w.found(key)
	if row == nil {
		args := []string{"create", "--title=" + title, "--type=" + kind(epic), "--priority=" + strconv.Itoa(prio),
			"--external-ref", PlanRef(w.projectID, key), "--no-inherit-labels", "--stdin",
			"--allow-empty-description", "--silent"}
		if parent != "" {
			args = append(args, "--parent="+parent)
		}
		if acceptance != "" {
			args = append(args, "--acceptance="+acceptance)
		}
		if w.pending {
			args = append(args, "--labels", PlanPendingLabel)
		}
		id, err := w.bd(desc, args...)
		if err != nil {
			return "", err
		}
		if id == "" || strings.ContainsAny(id, " \n") {
			return "", fmt.Errorf("bd create returned no id: %q", id)
		}
		r := &planRow{ID: id, Status: "open", IssueType: kind(epic), Parent: parent}
		if w.pending {
			r.Labels = []string{PlanPendingLabel}
		}
		w.rows[id] = r
		return id, nil
	}
	args, stdin := []string{"update", row.ID}, ""
	if row.Status == "closed" {
		args = append(args, "--status=open") // dropped by an earlier revision, planned again
	}
	if strings.TrimRight(row.Title, "\n") != title {
		args = append(args, "--title="+title)
	}
	if strings.TrimRight(row.Description, "\n") != desc {
		args = append(args, "--stdin", "--allow-empty-description")
		stdin = desc
	}
	if !epic && strings.TrimSpace(row.Acceptance) != acceptance {
		args = append(args, "--acceptance="+acceptance)
	}
	if row.Priority != prio {
		args = append(args, "--priority="+strconv.Itoa(prio))
	}
	if (row.IssueType == "epic") != epic {
		args = append(args, "--type="+kind(epic)) // the key moved between an epic and a child
	}
	if row.Parent != parent {
		args = append(args, "--parent="+parent) // empty: an epic has no parent
	}
	if w.pending && !slices.Contains(row.Labels, PlanPendingLabel) {
		args = append(args, "--add-label", PlanPendingLabel)
	}
	if len(args) > 2 {
		if _, err := w.bd(stdin, args...); err != nil {
			return "", err
		}
	}
	row.Status, row.IssueType, row.Parent = "open", kind(epic), parent
	return row.ID, nil
}

// reconcileDeps makes each plan bead block on exactly the plan beads its
// depends_on names; dependencies on beads outside the plan are left alone.
func (w *planWriter) reconcileDeps(bd *Breakdown, ids map[string]string) error {
	ours := map[string]bool{}
	for _, id := range ids {
		ours[id] = true
	}
	for _, ep := range bd.Epics {
		items := append([]BreakdownBead{{Key: ep.Key}}, ep.Children...) // an epic blocks on nothing of the plan's
		for _, it := range items {
			id := ids[it.Key]
			want := map[string]bool{}
			for _, d := range it.DependsOn {
				if dep := ids[d]; dep != "" && dep != id {
					want[dep] = true
				}
			}
			have := map[string]bool{}
			if r := w.rows[id]; r != nil {
				for _, d := range r.Deps {
					if d.Type == "blocks" && ours[d.DependsOnID] {
						have[d.DependsOnID] = true
					}
				}
			}
			for _, dep := range sortedKeys(want) {
				if !have[dep] {
					if _, err := w.bd("", "dep", "add", id, dep); err != nil {
						return fmt.Errorf("bead %q dependencies: %w", it.Key, err)
					}
				}
			}
			for _, dep := range sortedKeys(have) {
				if !want[dep] {
					if _, err := w.bd("", "dep", "remove", id, dep); err != nil {
						return fmt.Errorf("bead %q dependencies: %w", it.Key, err)
					}
				}
			}
		}
	}
	return nil
}

func sortedKeys(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// dropped is every bead the project's plan made whose key bd no longer has:
// the recorded ones and any a lost record left behind under the plan's ref.
func (w *planWriter) dropped(bd *Breakdown) map[string]string {
	want := map[string]bool{}
	for _, ep := range bd.Epics {
		want[ep.Key] = true
		for _, ch := range ep.Children {
			want[ch.Key] = true
		}
	}
	gone := map[string]string{}
	for key, id := range w.recorded {
		if !want[key] {
			gone[key] = id
		}
	}
	prefix := PlanRef(w.projectID, "")
	for ref, r := range w.byRef {
		if key := strings.TrimPrefix(ref, prefix); !want[key] && gone[key] == "" {
			gone[key] = r.ID
		}
	}
	return gone
}

// touched says why a revision must not close r, or "" when it never left the plan.
func touched(r *planRow) string {
	switch {
	case r.Status != "open":
		return "it is " + r.Status
	case r.Assignee != "":
		return "it is claimed by " + r.Assignee
	case r.StartedAt != "":
		return "the fleet has started it before"
	}
	var worked []string
	for _, l := range r.Labels {
		if slices.Contains(workedLabels, l) {
			worked = append(worked, l)
		}
	}
	if len(worked) > 0 {
		return "it is labelled " + strings.Join(worked, ", ")
	}
	return ""
}

// drop closes the dropped beads that never left the plan, children before
// epics, and an epic only once nothing under it stays open.
func (w *planWriter) drop(gone map[string]string) (closed []string, kept []PlanKept, err error) {
	keys := make([]string, 0, len(gone))
	for k := range gone {
		keys = append(keys, k)
	}
	isEpic := func(k string) bool { r := w.rows[gone[k]]; return r != nil && r.IssueType == "epic" }
	sort.SliceStable(keys, func(i, j int) bool {
		if isEpic(keys[i]) != isEpic(keys[j]) {
			return !isEpic(keys[i])
		}
		return keys[i] < keys[j]
	})
	for _, key := range keys {
		r := w.rows[gone[key]]
		if r == nil || r.Status == "closed" {
			continue
		}
		why := touched(r)
		if why == "" && r.IssueType == "epic" {
			var open []string
			for _, o := range w.rows {
				if o.Parent == r.ID && o.Status != "closed" {
					open = append(open, o.ID)
				}
			}
			if len(open) > 0 {
				sort.Strings(open)
				why = "beads under it stay open: " + strings.Join(open[:min(len(open), 5)], ", ")
			}
		}
		if why != "" {
			kept = append(kept, PlanKept{Key: key, ID: r.ID, Why: why, Epic: r.IssueType == "epic"})
			continue
		}
		// --force: bd refuses to close a bead still blocked by another, and a
		// dropped bead may wait on one the plan keeps. touched has already
		// ruled out anything the fleet or the owner has started.
		if _, err := w.bd("", "close", r.ID, "--force", "--reason", droppedInPlanning); err != nil {
			return closed, kept, fmt.Errorf("closing dropped bead %s: %w", r.ID, err)
		}
		r.Status = "closed"
		closed = append(closed, r.ID)
	}
	return closed, kept, nil
}
