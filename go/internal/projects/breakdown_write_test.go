package projects

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
)

// The test binary stands in for bd when FAKE_BD_FILE is set: it keeps the
// beads as JSON rows in that file and answers list, create, update, dep and
// close the way bd does, including refusing to close a blocked bead without
// --force.
func TestMain(m *testing.M) {
	if file := os.Getenv("FAKE_BD_FILE"); file != "" {
		if err := fakeBD(file, os.Args[1:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

type fakeRow = planRow

type depT = adapters.BeadDep

func adapterDep(id, on string) depT { return depT{IssueID: id, DependsOnID: on, Type: "blocks"} }

func fakeBD(file string, args []string) error {
	var rows []*fakeRow
	if raw, err := os.ReadFile(file); err == nil {
		_ = json.Unmarshal(raw, &rows)
	}
	if len(args) >= 2 && args[0] == "--actor" {
		args = args[2:]
	}
	log, _ := os.OpenFile(file+".log", os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	fmt.Fprintln(log, strings.Join(args, " "))
	log.Close()
	flags := map[string]string{}
	var pos []string
	for i := 1; i < len(args); i++ {
		a := args[i]
		if !strings.HasPrefix(a, "--") {
			pos = append(pos, a)
			continue
		}
		name, val, ok := strings.Cut(a[2:], "=")
		if !ok && i+1 < len(args) && slices.Contains([]string{"external-ref", "labels", "add-label", "reason"}, name) {
			val, i = args[i+1], i+1
		}
		flags[name] = val
	}
	find := func(id string) *fakeRow {
		for _, r := range rows {
			if r.ID == id {
				return r
			}
		}
		return nil
	}
	stdin := func() string {
		if _, ok := flags["stdin"]; !ok {
			return ""
		}
		b, _ := io.ReadAll(os.Stdin)
		return string(b)
	}
	switch args[0] {
	case "list":
		out, _ := json.Marshal(rows)
		fmt.Println(string(out))
		return nil
	case "create":
		r := &fakeRow{Title: flags["title"], IssueType: flags["type"], Status: "open", Parent: flags["parent"],
			ExternalRef: flags["external-ref"], Acceptance: flags["acceptance"], Description: stdin()}
		fmt.Sscan(flags["priority"], &r.Priority)
		if l := flags["labels"]; l != "" {
			r.Labels = []string{l}
		}
		if r.Parent != "" {
			n := 0
			for _, o := range rows {
				if o.Parent == r.Parent {
					n++
				}
			}
			r.ID = fmt.Sprintf("%s.%d", r.Parent, n+1)
		} else {
			r.ID = fmt.Sprintf("lab-%d", len(rows)+1)
		}
		rows = append(rows, r)
		fmt.Println(r.ID)
	case "update":
		r := find(pos[0])
		if r == nil {
			return fmt.Errorf("no bead %s", pos[0])
		}
		for k, v := range flags {
			switch k {
			case "status":
				r.Status = v
			case "title":
				r.Title = v
			case "acceptance":
				r.Acceptance = v
			case "priority":
				fmt.Sscan(v, &r.Priority)
			case "type":
				r.IssueType = v
			case "parent":
				r.Parent = v
			case "add-label":
				r.Labels = append(r.Labels, v)
			case "stdin":
				r.Description = stdin()
			}
		}
	case "dep":
		r := find(pos[1])
		if pos[0] == "add" {
			r.Deps = append(r.Deps, adapterDep(r.ID, pos[2]))
		} else {
			r.Deps = slices.DeleteFunc(r.Deps, func(d depT) bool { return d.DependsOnID == pos[2] && d.Type == "blocks" })
		}
	case "close":
		r := find(pos[0])
		if _, force := flags["force"]; !force {
			for _, d := range r.Deps {
				if b := find(d.DependsOnID); d.Type == "blocks" && b != nil && b.Status != "closed" {
					return fmt.Errorf("cannot close blocked issue: %s", r.ID)
				}
			}
		}
		r.Status = "closed"
	default:
		return fmt.Errorf("fake bd: %s not handled", args[0])
	}
	out, _ := json.Marshal(rows)
	return os.WriteFile(file, out, 0o600)
}

type fakeBeads struct {
	t    *testing.T
	dir  string
	file string
}

func newFakeBeads(t *testing.T) *fakeBeads {
	t.Helper()
	bin := t.TempDir()
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(self, filepath.Join(bin, "bd")); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
	f := &fakeBeads{t: t, dir: t.TempDir()}
	f.file = filepath.Join(f.dir, "beads.json")
	t.Setenv("FAKE_BD_FILE", f.file)
	return f
}

func (f *fakeBeads) rows() map[string]*fakeRow {
	f.t.Helper()
	var rows []*fakeRow
	raw, _ := os.ReadFile(f.file)
	_ = json.Unmarshal(raw, &rows)
	out := map[string]*fakeRow{}
	for _, r := range rows {
		out[r.ID] = r
	}
	return out
}

func (f *fakeBeads) edit(id string, change func(*fakeRow)) {
	f.t.Helper()
	var rows []*fakeRow
	raw, _ := os.ReadFile(f.file)
	_ = json.Unmarshal(raw, &rows)
	for _, r := range rows {
		if r.ID == id {
			change(r)
		}
	}
	out, _ := json.Marshal(rows)
	if err := os.WriteFile(f.file, out, 0o600); err != nil {
		f.t.Fatal(err)
	}
}

func blocksOn(r *fakeRow) []string {
	var out []string
	for _, d := range r.Deps {
		if d.Type == "blocks" {
			out = append(out, d.DependsOnID)
		}
	}
	return out
}

func plan(children ...BreakdownBead) *Breakdown {
	return &Breakdown{Epics: []BreakdownEpic{{Key: "e1", Title: "Epic one", Description: "d", Children: children}}}
}

// vap-dqju.2: writing a revised plan again updates the beads the first write
// made instead of writing a second copy, closes the one the plan dropped, and
// finds its beads by external ref when the project's record of them is lost.
func TestARevisedPlanUpdatesItsBeadsInsteadOfWritingThemAgain(t *testing.T) {
	f := newFakeBeads(t)
	ctx := context.Background()
	first := plan(BreakdownBead{Key: "c1", Title: "Child one", Description: "x", Priority: 2},
		BreakdownBead{Key: "c2", Title: "Child two", Description: "y", Priority: 2, DependsOn: []string{"c1"}})
	w1, err := WriteBreakdown(ctx, f.dir, "proj-1", first, nil, true)
	if err != nil || len(f.rows()) != 3 {
		t.Fatalf("first write = %v, %d beads", err, len(f.rows()))
	}
	c1, c2 := w1.Beads["c1"], w1.Beads["c2"]
	if r := f.rows()[c2]; !slices.Equal(blocksOn(r), []string{c1}) || !slices.Contains(r.Labels, PlanPendingLabel) ||
		r.ExternalRef != PlanRef("proj-1", "c2") {
		t.Fatalf("c2 after first write = %+v", r)
	}

	revised := plan(BreakdownBead{Key: "c1", Title: "Child one, renamed", Description: "x", Priority: 1},
		BreakdownBead{Key: "c3", Title: "Child three", Description: "z", Priority: 2, DependsOn: []string{"c1"}})
	w2, err := WriteBreakdown(ctx, f.dir, "proj-1", revised, w1.Beads, true)
	if err != nil {
		t.Fatal(err)
	}
	rows := f.rows()
	if len(rows) != 4 || w2.Beads["c1"] != c1 || w2.Beads["e1"] != w1.Beads["e1"] {
		t.Fatalf("second write made %d beads, beads %v (first %v)", len(rows), w2.Beads, w1.Beads)
	}
	if r := rows[c1]; r.Title != "Child one, renamed" || r.Priority != 1 {
		t.Fatalf("c1 not updated: %+v", r)
	}
	if rows[c2].Status != "closed" || !slices.Equal(w2.Closed, []string{c2}) || w2.Beads["c2"] != "" {
		t.Fatalf("dropped c2 = %+v, closed %v", rows[c2], w2.Closed)
	}
	if !slices.Equal(blocksOn(rows[w2.Beads["c3"]]), []string{c1}) || !slices.Equal(w2.Epics, []string{w1.Beads["e1"]}) {
		t.Fatalf("c3 deps %v, epics %v", blocksOn(rows[w2.Beads["c3"]]), w2.Epics)
	}

	// The record is lost: the beads are found by their ref, and nothing is made twice.
	w3, err := WriteBreakdown(ctx, f.dir, "proj-1", revised, nil, true)
	if err != nil || len(f.rows()) != 4 || w3.Beads["c3"] != w2.Beads["c3"] {
		t.Fatalf("write without a record = %v, %d beads, %v", err, len(f.rows()), w3.Beads)
	}
}

// A bead the fleet has touched is kept open when the plan drops it, and its
// epic stays with it.
func TestARevisionKeepsADroppedBeadTheFleetTouched(t *testing.T) {
	f := newFakeBeads(t)
	ctx := context.Background()
	w1, err := WriteBreakdown(ctx, f.dir, "proj-1", &Breakdown{Epics: []BreakdownEpic{
		{Key: "e1", Title: "Epic one", Children: []BreakdownBead{{Key: "c1", Title: "One"}}},
		{Key: "e2", Title: "Epic two", Children: []BreakdownBead{{Key: "c2", Title: "Two"}, {Key: "c3", Title: "Three"}}},
	}}, nil, true)
	if err != nil {
		t.Fatal(err)
	}
	f.edit(w1.Beads["c2"], func(r *fakeRow) { r.Assignee = "vapula/forge" })
	w2, err := WriteBreakdown(ctx, f.dir, "proj-1", plan(BreakdownBead{Key: "c1", Title: "One"}), w1.Beads, true)
	if err != nil {
		t.Fatal(err)
	}
	rows := f.rows()
	if rows[w1.Beads["c3"]].Status != "closed" || rows[w1.Beads["c2"]].Status != "open" || rows[w1.Beads["e2"]].Status != "open" {
		t.Fatalf("c2 %s, c3 %s, e2 %s", rows[w1.Beads["c2"]].Status, rows[w1.Beads["c3"]].Status, rows[w1.Beads["e2"]].Status)
	}
	var whys []string
	for _, k := range w2.Kept {
		whys = append(whys, k.Key+": "+k.Why)
	}
	slices.Sort(whys)
	want := []string{"c2: it is claimed by vapula/forge", "e2: beads under it stay open: " + w1.Beads["c2"]}
	if !slices.Equal(whys, want) || !slices.Contains(w2.Epics, w1.Beads["e2"]) || w2.Beads["c2"] == "" {
		t.Fatalf("kept %v, epics %v, beads %v", whys, w2.Epics, w2.Beads)
	}
}
