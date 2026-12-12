package intake

import (
	"encoding/json"
	"strings"
	"testing"
)

func judgeJSON(t *testing.T, v any) WalkResult {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return JudgeWalk(string(b))
}

func TestPassingJourneysAndNoBugsAreClean(t *testing.T) {
	r := judgeJSON(t, map[string]any{"journeys": []any{map[string]any{"name": "read a lesson", "result": "pass", "observed": "shown"}}, "bugs": []any{}})
	if r.Outcome != WalkClean || len(r.Journeys) != 1 || len(r.Bugs) != 0 || r.Problem != "" {
		t.Fatalf("judge = %+v; want clean with one journey", r)
	}
}

func TestAnEpicWithNoUserJourneysIsCleanWhenItSaysWhy(t *testing.T) {
	if r := judgeJSON(t, map[string]any{"journeys": []any{}, "bugs": []any{}, "no_journeys": "library only"}); r.Outcome != WalkClean {
		t.Fatalf("with no_journeys = %+v; want clean", r)
	}
	if r := judgeJSON(t, map[string]any{"journeys": []any{}, "bugs": []any{}}); r.Outcome != WalkInvalid {
		t.Fatalf("without no_journeys = %+v; want invalid", r)
	}
}

func TestBugsMakeTheWalkFindBugs(t *testing.T) {
	r := judgeJSON(t, map[string]any{"journeys": []any{map[string]any{"name": "quiz", "result": "fail"}},
		"bugs": []any{map[string]any{"title": "Quiz errors", "body": "steps"}}})
	if r.Outcome != WalkBugs || r.Bugs[0].Title != "Quiz errors" || r.Bugs[0].Body != "steps" {
		t.Fatalf("judge = %+v; want bugs with Quiz errors", r)
	}
}

func TestAFailedJourneyWithoutABugIsNotAccepted(t *testing.T) {
	if r := judgeJSON(t, map[string]any{"journeys": []any{map[string]any{"name": "quiz", "result": "fail"}}, "bugs": []any{}}); r.Outcome != WalkInvalid {
		t.Fatalf("judge = %+v; want invalid", r)
	}
}

func TestUnreadableWalkResultsAreInvalid(t *testing.T) {
	for _, raw := range []string{"", "not json", "[]", `{"journeys": "x", "bugs": []}`, `{"bugs": []}`,
		`{"journeys": [{"name": "q", "result": "maybe"}], "bugs": []}`,
		`{"journeys": [{"result": "pass"}], "bugs": []}`,
		`{"journeys": [], "bugs": [{"body": "no title"}]}`} {
		if r := JudgeWalk(raw); r.Outcome != WalkInvalid || r.Problem == "" {
			t.Errorf("JudgeWalk(%q) = %+v; want invalid with a problem", raw, r)
		}
	}
}

func TestWalkBugsAreBounded(t *testing.T) {
	bugs := make([]any, 50)
	for i := range bugs {
		bugs[i] = map[string]any{"title": strings.Repeat("x", 500), "body": strings.Repeat("b", 9000)}
	}
	r := judgeJSON(t, map[string]any{"journeys": []any{}, "bugs": bugs})
	if len(r.Bugs) != WalkMaxBugs || len(r.Bugs[0].Title) != walkTitleChars || len(r.Bugs[0].Body) != walkBodyChars {
		t.Fatalf("bugs = %d, title %d, body %d; want %d, %d, %d", len(r.Bugs), len(r.Bugs[0].Title), len(r.Bugs[0].Body),
			WalkMaxBugs, walkTitleChars, walkBodyChars)
	}
}

func TestTheWalkPromptNamesTheEpicItsPiecesAndEarlierBugs(t *testing.T) {
	text := WalkPrompt("o/r", WalkPayload{Epic: WalkBead{ID: "vap-m3", Title: "M3", Description: "Quizzes."},
		Children: []WalkBead{{ID: "vap-m3.1", Title: "Quiz page"}}, Previous: []string{"Quiz errors"}}, "npm run dev")
	for _, part := range []string{"Epic vap-m3: M3", "Quizzes.", "vap-m3.1: Quiz page", "Quiz errors",
		"npm run dev", "Playwright MCP", WalkResultFile, "o/r"} {
		if !strings.Contains(text, part) {
			t.Errorf("prompt lacks %q:\n%s", part, text)
		}
	}
	if strings.Contains(text, "%!") {
		t.Fatalf("prompt has a formatting error:\n%s", text)
	}
	if !strings.Contains(WalkPrompt("o/r", WalkPayload{}, ""), "README.md") {
		t.Fatal("without a try_command the prompt does not say where to find how to start the program")
	}
}

// vap-vi32: the walk of M1 ("No CLI in this epic") filed "README promises a
// command line but there is none"; the command line was all of M2, the epic
// waiting for M1.
func TestTheWalkPromptNamesTheLaterEpicsWhoseWorkIsNotABugHere(t *testing.T) {
	epic := WalkBead{ID: "tally-baj", Title: "M1 library", Description: "No CLI in this epic."}
	later := []WalkBead{{ID: "tally-88k", Title: "M2 command line", Description: "The tally command.\n" + strings.Repeat("x", 900)}}
	with := WalkPrompt("o/tally", WalkPayload{Epic: epic, Later: later}, "")
	without := WalkPrompt("o/tally", WalkPayload{Epic: epic}, "")
	if !strings.Contains(with, "- tally-88k: M2 command line: The tally command. xxx") || !strings.Contains(with, "is not a bug") {
		t.Fatalf("prompt does not name the later epic:\n%s", with)
	}
	if len(with) >= len(without)+900 {
		t.Fatalf("the later epic's text is not cut: %d vs %d", len(with), len(without))
	}
	if strings.Contains(without, "is not a bug") {
		t.Fatal("a prompt without later epics still talks about them")
	}
}

func TestWalkNoteAndSummary(t *testing.T) {
	r := WalkResult{Outcome: WalkBugs, Journeys: []WalkJourney{{Name: "quiz", Result: "fail", Observed: "500"}, {Name: "read", Result: "pass"}},
		Bugs: []WalkBug{{Title: "Quiz errors"}, {Title: "Slow"}}}
	note := WalkNote(r, 2, []string{"x-1"})
	for _, part := range []string{"Journey walk 2: 1 of 2 journeys passed; 2 bugs filed.", "- quiz: fail (500)", "- bug x-1: Quiz errors", "- bug: Slow"} {
		if !strings.Contains(note, part) {
			t.Errorf("note lacks %q:\n%s", part, note)
		}
	}
	if s := WalkSummary(WalkResult{Outcome: WalkClean}, 1); s != "Journey walk 1: clean, no user journeys to walk." {
		t.Errorf("clean summary = %q", s)
	}
	if s := WalkSummary(WalkResult{Outcome: WalkInvalid, Problem: "no file"}, 1); !strings.Contains(s, "no usable result (no file)") {
		t.Errorf("invalid summary = %q", s)
	}
	if m := WalkBugMarker("e-1", 2, 3); m != "fleet-walk:e-1:2:3" {
		t.Errorf("marker = %q", m)
	}
}
