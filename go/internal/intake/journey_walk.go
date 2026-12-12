package intake

import (
	"encoding/json"
	"fmt"
	"strings"
)

// A journey walk (vap-ygek.5.5, Python fleet/journey_walk.py vap-c6o8).
// Per-bead try-it records see one change at a time; the Allstotle bugs showed
// up only when someone walked a whole journey. So when every child of a
// fleet epic has closed, one fresh agent session runs on the repository's
// integration branch before the epic closes. It reads the epic for its user
// journeys, starts the program, walks each journey end to end, and writes
// WalkResultFile. A clean walk lets the epic close. Each problem found
// becomes a bug bead under the epic, worked like any other, and the next walk
// runs once they have all closed. After WalkRounds walks that still find
// bugs, or WalkRetries walks that leave no usable result, the epic goes to
// the owner. A repository opts out with "journey_walk": false in .fleet.json.
//
// This file is the pure part: the prompt, the result format and the decision.

const (
	// WalkResultFile is what the walker writes at the repository root.
	WalkResultFile = ".fleet-journeys.json"
	// WalkResultBytes caps how much of the result is read.
	WalkResultBytes = 64_000
	// WalkRounds is how many walks may find bugs before the epic goes to the owner.
	WalkRounds = 3
	// WalkRetries is how many walks may leave no usable result before the
	// epic goes to the owner.
	WalkRetries = 2
	// WalkMaxBugs is how many bug beads one walk files.
	WalkMaxBugs = 10

	walkTitleChars = 120
	walkBodyChars  = 4_000
	walkNoteChars  = 3_000
	walkLaterEpics = 5
	walkLaterChars = 300
	walkChildren   = 40
	walkEpicChars  = 6_000
)

// SourceKindWalk is the work item kind of a journey walk (scheduler
// stage_walk.go runs it).
const SourceKindWalk = "walk"

// The outcomes of a walk.
const (
	WalkClean   = "clean"
	WalkBugs    = "bugs"
	WalkInvalid = "invalid"
)

// WalkBead is the part of a bead the walk prompt names.
type WalkBead struct {
	ID          string `json:"id"`
	Title       string `json:"title"`
	Description string `json:"description,omitempty"`
}

// WalkPayload is what a walk work item carries (its payload_json "walk").
type WalkPayload struct {
	Database string     `json:"database"`
	Epic     WalkBead   `json:"epic"`
	Children []WalkBead `json:"children"`
	// Later are the open epics that wait for this one: what they will build
	// is missing here by design, so the walker must not file it (vap-vi32).
	Later []WalkBead `json:"later,omitempty"`
	// Previous are the titles of the bugs an earlier walk filed, now closed.
	Previous []string `json:"previous,omitempty"`
	// Round is this walk's number among the walks that found bugs, from 1.
	Round int `json:"round"`
}

// WalkJourney is one journey the walker reports.
type WalkJourney struct {
	Name     string `json:"name"`
	Result   string `json:"result"`
	Observed string `json:"observed,omitempty"`
}

// WalkBug is one bug the walker reports.
type WalkBug struct {
	Title string `json:"title"`
	Body  string `json:"body"`
}

// WalkResult is a judged walk.
type WalkResult struct {
	Outcome  string        `json:"outcome"`
	Journeys []WalkJourney `json:"journeys,omitempty"`
	Bugs     []WalkBug     `json:"bugs,omitempty"`
	Problem  string        `json:"problem,omitempty"`
}

const walkPromptHead = `You are walking the user journeys of a finished epic in the repository %s, checked out
at /workspace on its integration branch, where every piece of the epic has merged. Do not change
any project file, commit, push or open a pull request; you are testing, not fixing.

Epic %s: %s
%s
Its pieces (all merged):
%s%s%s
1. From the epic and its pieces, list the user journeys it promises: the end-to-end things a user
   now does (for example "draft a course, read a lesson, take its quiz, review the cards"). Use
   the epic's own words where it states them. A journey crosses pieces; it is not one feature.
2. Start the program the way a user would and walk each journey end to end on realistic input,
   including one wrong input per journey. Use the real services the program is configured for
   where they are reachable, not test fakes.
   - Web app or site: drive it with the Playwright MCP tools, or Playwright from a script, and
     navigate and click through.
   - Game or desktop GUI: use ` + "`godot --headless`" + ` or the program's own headless mode, with
     screenshots.
   - Command-line program: run the commands.
%s3. Write ` + "`%s`" + ` at the repository root as JSON, then finish:
   {"journeys": [{"name": "short name", "steps": ["what you did", "..."],
                  "result": "pass" or "fail", "observed": "what happened"}],
    "bugs": [{"title": "short bug title", "body": "steps to reproduce, expected, observed"}]}
   Every failed journey needs at least one bug. A bug is a real defect a user would hit, not a
   style wish. If the epic promises nothing a user can do (a library or internal change), write
   {"journeys": [], "bugs": [], "no_journeys": "why"}. If the program will not start, that is a
   bug: say what you ran and what it printed.
`

// WalkPrompt is the walker's prompt for p in repo; tryCommand is the
// repository's .fleet.json try_command, "" when it sets none.
func WalkPrompt(repo string, p WalkPayload, tryCommand string) string {
	var children strings.Builder
	for i, c := range p.Children {
		if i == walkChildren {
			break
		}
		fmt.Fprintf(&children, "- %s: %s\n", c.ID, c.Title)
	}
	if children.Len() == 0 {
		children.WriteString("- (none listed)\n")
	}
	previous := ""
	if len(p.Previous) > 0 {
		var b strings.Builder
		b.WriteString("\nAn earlier walk found these bugs; they have since been fixed and merged. Check them again on the way:\n")
		for i, t := range p.Previous {
			if i == WalkMaxBugs {
				break
			}
			fmt.Fprintf(&b, "- %s\n", t)
		}
		previous = b.String()
	}
	later := ""
	if len(p.Later) > 0 {
		var b strings.Builder
		b.WriteString("\nThese later epics wait for this one and are not built yet. Something missing here that one of them covers is not a bug of this epic: do not file it.\n")
		for i, e := range p.Later {
			if i == walkLaterEpics {
				break
			}
			fmt.Fprintf(&b, "- %s: %s", e.ID, e.Title)
			if text := oneLine(e.Description, walkLaterChars); text != "" {
				fmt.Fprintf(&b, ": %s", text)
			}
			b.WriteString("\n")
		}
		later = b.String()
	}
	start := "   Find how to start the program in README.md or AGENTS.md, or from the code.\n"
	if strings.TrimSpace(tryCommand) != "" {
		start = "   This repository starts its program with: " + strings.TrimSpace(tryCommand) + "\n"
	}
	desc := strings.TrimSpace(p.Epic.Description)
	if len(desc) > walkEpicChars {
		desc = desc[:walkEpicChars]
	}
	return fmt.Sprintf(walkPromptHead, repo, p.Epic.ID, p.Epic.Title, desc, children.String(),
		previous, later, start, WalkResultFile)
}

// oneLine is s with its whitespace collapsed, cut to limit bytes.
func oneLine(s string, limit int) string {
	s = strings.Join(strings.Fields(s), " ")
	if len(s) > limit {
		s = strings.ToValidUTF8(s[:limit], "")
	}
	return s
}

// JudgeWalk reads the walker's result file. A clean walk walked its journeys
// and found no bug, or says why the epic has none; a walk with bugs found at
// least one; anything else is invalid, with the problem said.
func JudgeWalk(raw string) WalkResult {
	invalid := func(problem string) WalkResult { return WalkResult{Outcome: WalkInvalid, Problem: problem} }
	if strings.TrimSpace(raw) == "" {
		return invalid("no " + WalkResultFile + " was written")
	}
	var data map[string]json.RawMessage
	if err := json.Unmarshal([]byte(raw), &data); err != nil {
		var any any
		if json.Unmarshal([]byte(raw), &any) == nil {
			return invalid("the result is not a JSON object")
		}
		return invalid("the result is not valid JSON")
	}
	var journeys, bugs []json.RawMessage
	if json.Unmarshal(data["journeys"], &journeys) != nil || json.Unmarshal(data["bugs"], &bugs) != nil ||
		data["journeys"] == nil || data["bugs"] == nil {
		return invalid("the result needs a journeys list and a bugs list")
	}
	out := WalkResult{}
	for i, rawJ := range journeys {
		if i == 20 {
			break
		}
		var j struct {
			Name     any `json:"name"`
			Result   any `json:"result"`
			Observed any `json:"observed"`
		}
		if json.Unmarshal(rawJ, &j) != nil || scalarText(j.Name, 200) == "" {
			return invalid("each journey needs a name")
		}
		res, _ := j.Result.(string)
		if res != "pass" && res != "fail" {
			return invalid("each journey's result is pass or fail")
		}
		out.Journeys = append(out.Journeys, WalkJourney{Name: scalarText(j.Name, 200), Result: res, Observed: scalarText(j.Observed, 400)})
	}
	for i, rawB := range bugs {
		if i == WalkMaxBugs {
			break
		}
		var b struct {
			Title any `json:"title"`
			Body  any `json:"body"`
		}
		_ = json.Unmarshal(rawB, &b)
		title := scalarText(b.Title, walkTitleChars)
		if title == "" {
			return invalid("each bug needs a title")
		}
		body, _ := b.Body.(string)
		body = strings.TrimSpace(body)
		if len(body) > walkBodyChars {
			body = strings.ToValidUTF8(body[:walkBodyChars], "")
		}
		out.Bugs = append(out.Bugs, WalkBug{Title: title, Body: body})
	}
	var noJourneys any
	_ = json.Unmarshal(data["no_journeys"], &noJourneys)
	if len(out.Journeys) == 0 && len(out.Bugs) == 0 && scalarText(noJourneys, 300) == "" {
		return invalid("no journeys were walked and no_journeys does not say why")
	}
	if len(out.Bugs) == 0 {
		for _, j := range out.Journeys {
			if j.Result == "fail" {
				return invalid("a journey failed but no bug was filed for it")
			}
		}
		out.Outcome = WalkClean
		return out
	}
	out.Outcome = WalkBugs
	return out
}

// scalarText is a JSON string or number as one line of at most limit bytes,
// and "" for anything else.
func scalarText(v any, limit int) string {
	switch t := v.(type) {
	case string:
		return oneLine(t, limit)
	case float64:
		return oneLine(fmt.Sprint(t), limit)
	}
	return ""
}

// WalkSummary is one line saying how walk round went.
func WalkSummary(r WalkResult, round int) string {
	if r.Outcome == WalkInvalid {
		return fmt.Sprintf("Journey walk %d: no usable result (%s).", round, r.Problem)
	}
	walked := "no user journeys to walk"
	if len(r.Journeys) > 0 {
		passed := 0
		for _, j := range r.Journeys {
			if j.Result == "pass" {
				passed++
			}
		}
		walked = fmt.Sprintf("%d of %d journeys passed", passed, len(r.Journeys))
	}
	if r.Outcome == WalkClean {
		return fmt.Sprintf("Journey walk %d: clean, %s.", round, walked)
	}
	s := "s"
	if len(r.Bugs) == 1 {
		s = ""
	}
	return fmt.Sprintf("Journey walk %d: %s; %d bug%s filed.", round, walked, len(r.Bugs), s)
}

// WalkNote is the walk's record, written as a note on the epic; filed are
// the bead ids of its bugs, in order, "" for one that was not filed.
func WalkNote(r WalkResult, round int, filed []string) string {
	lines := []string{WalkSummary(r, round)}
	for _, j := range r.Journeys {
		line := "- " + j.Name + ": " + j.Result
		if j.Observed != "" {
			line += " (" + j.Observed + ")"
		}
		lines = append(lines, line)
	}
	for i, b := range r.Bugs {
		id := ""
		if i < len(filed) && filed[i] != "" {
			id = " " + filed[i]
		}
		lines = append(lines, "- bug"+id+": "+b.Title)
	}
	note := strings.Join(lines, "\n")
	if len(note) > walkNoteChars {
		note = strings.ToValidUTF8(note[:walkNoteChars], "")
	}
	return note
}

// WalkBugMarker is the line in a walk bug's description that names the walk
// and the bug's place in it, so a retried settle files each bug once.
func WalkBugMarker(epicID string, round, index int) string {
	return fmt.Sprintf("fleet-walk:%s:%d:%d", epicID, round, index)
}

// WalkItemPayload is a walk work item's payload_json.
func WalkItemPayload(p WalkPayload) (string, error) {
	raw, err := json.Marshal(map[string]any{"title": "Journey walk: " + p.Epic.Title, "walk": p})
	return string(raw), err
}

// ItemWalkPayload is the walk in a walk work item's payload_json, or nil.
func ItemWalkPayload(payloadJSON string) *WalkPayload {
	var p struct {
		Walk *WalkPayload `json:"walk"`
	}
	if json.Unmarshal([]byte(payloadJSON), &p) != nil {
		return nil
	}
	return p.Walk
}

// WalkBugDescription is the description of the bead filed for a walk's bug.
func WalkBugDescription(b WalkBug, epicID string, round, index int) string {
	return strings.TrimSpace(b.Body) + fmt.Sprintf("\n\nFound by the journey walk of %s, round %d.\n", epicID, round) +
		WalkBugMarker(epicID, round, index)
}
