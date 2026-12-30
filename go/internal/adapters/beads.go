package adapters

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

// BeadDep describes one dependency edge returned by `bd list --json`.
type BeadDep struct {
	IssueID     string `json:"issue_id"`
	DependsOnID string `json:"depends_on_id"`
	Type        string `json:"type"`
}

// SourceBead is a bead read directly from an enrolled repository's Beads database.
type SourceBead struct {
	ID           string    `json:"id"`
	Title        string    `json:"title"`
	Description  string    `json:"description"`
	IssueType    string    `json:"issue_type"`
	Priority     int       `json:"priority"`
	Status       string    `json:"status"`
	Assignee     string    `json:"assignee"`
	Parent       string    `json:"parent"`
	Labels       []string  `json:"labels"`
	Dependencies []BeadDep `json:"dependencies"`
	// CreatedAt and UpdatedAt are zero when bd does not report them.
	CreatedAt time.Time `json:"created_at"`
	UpdatedAt time.Time `json:"updated_at"`
	// DeferUntil is nil when the bead has no defer date.
	DeferUntil *time.Time `json:"defer_until,omitempty"`
}

// BeadsSource reads and updates enrolled repositories' Beads databases directly
// without any intermediate fleet mirror database.
type BeadsSource interface {
	ListReady(ctx context.Context, database string) ([]SourceBead, error)
	Claim(ctx context.Context, database, beadID, assignee string) error
	Release(ctx context.Context, database, beadID string) error
	Close(ctx context.Context, database, beadID, reason string) error
	ReclaimExpired(ctx context.Context, database string, olderThan time.Duration) error
}

// BeadNoter is implemented by bead sources that can append a note to a bead.
type BeadNoter interface {
	Note(ctx context.Context, database, beadID, text string) error
}

// BeadReader is implemented by bead sources that can read one bead.
type BeadReader interface {
	Get(ctx context.Context, database, beadID string) (SourceBead, error)
}

// EpicLister is implemented by bead sources that can list open epics and a bead's children,
// for closing epics whose work is all done (vap-ygek.14).
type EpicLister interface {
	ListOpenEpics(ctx context.Context, database string) ([]SourceBead, error)
	ListChildren(ctx context.Context, database, parentID string) ([]SourceBead, error)
}

// BeadCreator is implemented by bead sources that can file a new bead.
type BeadCreator interface {
	Create(ctx context.Context, database string, b NewBead) (string, error)
}

// BeadLabeler is implemented by bead sources that can add a label to a bead.
type BeadLabeler interface {
	AddLabel(ctx context.Context, database, beadID, label string) error
}

// CLIBeadsClient implements BeadsSource using bounded context calls to the bd CLI.
type CLIBeadsClient struct {
	Bin     string
	Timeout time.Duration
}

// ResolveBDBinary locates the bd executable on PATH or under ~/.local/bin/bd.
func ResolveBDBinary() string {
	if p, err := exec.LookPath("bd"); err == nil && p != "" {
		return p
	}
	if home, err := os.UserHomeDir(); err == nil {
		cand := filepath.Join(home, ".local", "bin", "bd")
		if _, err := os.Stat(cand); err == nil {
			return cand
		}
	}
	return "bd"
}

func (c CLIBeadsClient) bin() string {
	if c.Bin != "" {
		return c.Bin
	}
	return ResolveBDBinary()
}

func (c CLIBeadsClient) timeout() time.Duration {
	if c.Timeout > 0 {
		return c.Timeout
	}
	return 15 * time.Second
}

func (c CLIBeadsClient) run(ctx context.Context, database string, args ...string) ([]byte, error) {
	rctx, cancel := context.WithTimeout(ctx, c.timeout())
	defer cancel()
	dir := ""
	if database != "" {
		if st, err := os.Stat(database); err == nil && st.IsDir() {
			dir = database
		} else {
			args = append(args, "--db", database)
		}
	}
	cmd := exec.CommandContext(rctx, c.bin(), args...)
	if dir != "" {
		cmd.Dir = dir
	}
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		detail := strings.TrimSpace(stderr.String())
		if detail == "" {
			detail = strings.TrimSpace(stdout.String())
		}
		return nil, fmt.Errorf("bd %s: %w: %s", strings.Join(args, " "), err, detail)
	}
	return stdout.Bytes(), nil
}

// RunAs runs bd in the beads workspace dir as actor (--actor, "" for the
// default) and returns its stdout. Coordination claims call it so the
// claim is recorded for the principal's own Beads assignee (vap-ygek.8.1).
func (c CLIBeadsClient) RunAs(ctx context.Context, dir, actor string, args ...string) ([]byte, error) {
	if actor != "" {
		args = append([]string{"--actor", actor}, args...)
	}
	return c.run(ctx, dir, args...)
}

// ListReady lists the first 100 ready beads, bd ready's own limit.
func (c CLIBeadsClient) ListReady(ctx context.Context, database string) ([]SourceBead, error) {
	return c.ready(ctx, database)
}

// ListEveryReady lists all the ready beads.
func (c CLIBeadsClient) ListEveryReady(ctx context.Context, database string) ([]SourceBead, error) {
	return c.ready(ctx, database, "--limit", "0")
}

func (c CLIBeadsClient) ready(ctx context.Context, database string, limit ...string) ([]SourceBead, error) {
	out, err := c.run(ctx, database, append([]string{"ready", "--json"}, limit...)...)
	if err != nil {
		return nil, err
	}
	if len(bytes.TrimSpace(out)) == 0 {
		return nil, nil
	}
	var beads []SourceBead
	if err := json.Unmarshal(out, &beads); err != nil {
		return nil, err
	}
	return beads, nil
}

// ListAll returns every bead that is not closed, with epics and dependency
// edges, followed by the closed ones, so a project view can count an epic's
// finished children (vap-ca3i). Open beads are listed on their own, without a
// limit: one list with closed beads mixed in could crowd them out.
func (c CLIBeadsClient) ListAll(ctx context.Context, database string) ([]SourceBead, error) {
	out, err := c.run(ctx, database, "list", "--json", "--limit", "0")
	if err != nil {
		return c.ListEveryReady(ctx, database)
	}
	beads, err := decodeBeadList(out)
	if err != nil {
		return nil, err
	}
	closedOut, err := c.run(ctx, database, "list", "--json", "--status", "closed", "--limit", "0")
	if err != nil {
		return beads, nil // the open beads still make a useful view
	}
	closed, err := decodeBeadList(closedOut)
	if err != nil {
		return beads, nil
	}
	return append(beads, closed...), nil
}

// WithLabel lists the beads that carry label: those not closed, and with
// all, the closed ones too (the canary, vap-yk2y.10).
func (c CLIBeadsClient) WithLabel(ctx context.Context, database, label string, all bool) ([]SourceBead, error) {
	args := []string{"list", "--json", "--limit", "0", "--label=" + label}
	if all {
		args = append(args, "--all")
	}
	out, err := c.run(ctx, database, args...)
	if err != nil {
		return nil, err
	}
	return decodeBeadList(out)
}

// ListOpenEpics lists the epics that are not closed.
func (c CLIBeadsClient) ListOpenEpics(ctx context.Context, database string) ([]SourceBead, error) {
	out, err := c.run(ctx, database, "list", "--json", "--type", "epic", "--status", "open,in_progress,blocked", "--limit", "0")
	if err != nil {
		return nil, err
	}
	return decodeBeadList(out)
}

// ListChildren lists every child of parentID, closed ones included.
func (c CLIBeadsClient) ListChildren(ctx context.Context, database, parentID string) ([]SourceBead, error) {
	out, err := c.run(ctx, database, "list", "--json", "--all", "--parent", parentID, "--limit", "0")
	if err != nil {
		return nil, err
	}
	return decodeBeadList(out)
}

func decodeBeadList(out []byte) ([]SourceBead, error) {
	if len(bytes.TrimSpace(out)) == 0 {
		return nil, nil
	}
	var beads []SourceBead
	if err := json.Unmarshal(out, &beads); err != nil {
		return nil, err
	}
	return beads, nil
}

func (c CLIBeadsClient) Claim(ctx context.Context, database, beadID, assignee string) error {
	_, err := c.run(ctx, database, "update", beadID, "--if-assignee=", "--status", "in_progress", "--assignee", assignee)
	if err != nil && assignee != "" && strings.Contains(err.Error(), fmt.Sprintf("held by %q", assignee)) {
		return nil
	}
	return err
}

func (c CLIBeadsClient) Release(ctx context.Context, database, beadID string) error {
	_, err := c.run(ctx, database, "update", beadID, "--force", "--status", "open", "--assignee", "")
	return err
}

func (c CLIBeadsClient) Close(ctx context.Context, database, beadID, reason string) error {
	_, err := c.run(ctx, database, "close", beadID, "--force", "--reason", reason)
	return err
}

func (c CLIBeadsClient) ReclaimExpired(ctx context.Context, database string, olderThan time.Duration) error {
	_, err := c.run(ctx, database, "reclaim", "--older-than", olderThan.String())
	return err
}

// Note appends text to the bead's notes field. The text goes in a
// --append-notes=value argument and the id after --, so neither is read as a
// flag of its own.
func (c CLIBeadsClient) Note(ctx context.Context, database, beadID, text string) error {
	_, err := c.run(ctx, database, "update", "--append-notes="+text, "--", beadID)
	return err
}

// AddLabel adds label to the bead.
func (c CLIBeadsClient) AddLabel(ctx context.Context, database, beadID, label string) error {
	_, err := c.run(ctx, database, "label", "add", "--", beadID, label)
	return err
}

// RemoveLabel takes label off the bead.
func (c CLIBeadsClient) RemoveLabel(ctx context.Context, database, beadID, label string) error {
	_, err := c.run(ctx, database, "label", "remove", "--", beadID, label)
	return err
}

// NewBead is a bead to create. Zero fields take bd's defaults (type task,
// priority 2).
type NewBead struct {
	Title       string
	Description string
	IssueType   string
	Priority    *int
	Labels      []string
	Parent      string
}

// Create files a bead and returns its id. Every value goes in a --flag=value
// argument, so none is read as a flag of its own.
func (c CLIBeadsClient) Create(ctx context.Context, database string, b NewBead) (string, error) {
	args := []string{"create", "--silent", "--title=" + b.Title}
	if b.Description != "" {
		args = append(args, "--description="+b.Description)
	}
	if b.IssueType != "" {
		args = append(args, "--type="+b.IssueType)
	}
	if b.Priority != nil {
		args = append(args, fmt.Sprintf("--priority=%d", *b.Priority))
	}
	if len(b.Labels) > 0 {
		args = append(args, "--labels="+strings.Join(b.Labels, ","))
	}
	if b.Parent != "" {
		args = append(args, "--parent="+b.Parent)
	}
	out, err := c.run(ctx, database, args...)
	if err != nil {
		return "", err
	}
	// --silent prints only the id, but bd may warn on lines before it.
	lines := strings.Fields(strings.TrimSpace(string(out)))
	if len(lines) == 0 {
		return "", fmt.Errorf("bd create: no bead id in the output")
	}
	return lines[len(lines)-1], nil
}

// ServerDatabases lists the databases on the Dolt server that the beads
// workspace in dir points at (vap-nc24). System schemas are left out.
func (c CLIBeadsClient) ServerDatabases(ctx context.Context, dir string) ([]string, error) {
	out, err := c.run(ctx, dir, "sql", "--json", "SHOW DATABASES")
	if err != nil {
		return nil, err
	}
	// bd may print a warning line before the JSON.
	if i := bytes.IndexByte(out, '['); i > 0 {
		out = out[i:]
	}
	var rows []struct {
		Database string `json:"Database"`
	}
	if err := json.Unmarshal(out, &rows); err != nil {
		return nil, fmt.Errorf("bd sql SHOW DATABASES: %w", err)
	}
	var dbs []string
	for _, r := range rows {
		switch strings.ToLower(r.Database) {
		case "", "information_schema", "mysql", "performance_schema", "sys":
			continue
		}
		dbs = append(dbs, r.Database)
	}
	return dbs, nil
}

// ProjectID reads the database's _project_id metadata row ("" when it has
// none), which a stub copies into metadata.json so bd refuses any other
// database through it (docs/beads.md).
func (c CLIBeadsClient) ProjectID(ctx context.Context, dir string) (string, error) {
	out, err := c.run(ctx, dir, "sql", "--json", "SELECT `value` FROM metadata WHERE `key` = '_project_id'")
	if err != nil {
		return "", err
	}
	if i := bytes.IndexByte(out, '['); i > 0 {
		out = out[i:]
	}
	var rows []struct {
		Value string `json:"value"`
	}
	if err := json.Unmarshal(out, &rows); err != nil {
		return "", fmt.Errorf("bd sql _project_id: %w", err)
	}
	if len(rows) == 0 {
		return "", nil
	}
	return rows[0].Value, nil
}

// IssuePrefix reads the issue prefix of the beads workspace in dir; it fails
// when the workspace's database cannot be reached or does not exist.
func (c CLIBeadsClient) IssuePrefix(ctx context.Context, dir string) (string, error) {
	out, err := c.run(ctx, dir, "config", "get", "issue_prefix")
	if err != nil {
		return "", err
	}
	fields := strings.Fields(strings.TrimSpace(string(out)))
	if len(fields) == 0 {
		return "", fmt.Errorf("bd config get issue_prefix: empty")
	}
	return fields[len(fields)-1], nil
}

// Get reads one bead, whatever its status.
func (c CLIBeadsClient) Get(ctx context.Context, database, beadID string) (SourceBead, error) {
	out, err := c.run(ctx, database, "show", beadID, "--json")
	if err != nil {
		return SourceBead{}, err
	}
	var beads []SourceBead
	if err := json.Unmarshal(out, &beads); err != nil {
		return SourceBead{}, err
	}
	if len(beads) == 0 {
		return SourceBead{}, fmt.Errorf("bd show %s: no bead", beadID)
	}
	return beads[0], nil
}
