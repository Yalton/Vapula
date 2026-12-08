package projects

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestParseBreakdownJSONHandlesFencesAndThinkBlocks(t *testing.T) {
	raw := "<think>let me plan</think>\n```json\n" + `{
  "summary": "Build a small CLI timer",
  "questions": [],
  "epics": [{
    "key": "e1",
    "title": "Timer Core",
    "description": "Countdown CLI",
    "children": [{
      "key": "t1",
      "title": "Add countdown loop",
      "description": "Implement timer.go",
      "acceptance": "go test ./...",
      "priority": 1,
      "depends_on": []
    }]
  }]
}` + "\n```"

	bd, err := ParseBreakdownJSON(raw)
	if err != nil {
		t.Fatalf("ParseBreakdownJSON: %v", err)
	}
	if bd.Summary != "Build a small CLI timer" || len(bd.Epics) != 1 || len(bd.Epics[0].Children) != 1 {
		t.Fatalf("unexpected breakdown: %+v", bd)
	}
	if bd.Epics[0].Children[0].Key != "t1" {
		t.Fatalf("unexpected child key: %+v", bd.Epics[0].Children[0])
	}
}

func TestPlanBreakdownCallsChatCompletions(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/chat/completions" {
			t.Errorf("unexpected path %s", r.URL.Path)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"choices": []map[string]any{{
				"message": map[string]any{
					"content": `{"summary":"Plan ready","questions":["Use SQLite?"],"epics":[{"key":"e1","title":"API","description":"HTTP server","children":[{"key":"t1","title":"Add /health","description":"main.go","acceptance":"go test ./...","priority":1,"depends_on":[]}]}]}`,
				},
			}},
		})
	}))
	defer srv.Close()

	bd, err := PlanBreakdown(context.Background(), srv.URL, "k", "deep", "yalt/demo", "spec", "Build a health API", nil)
	if err != nil {
		t.Fatalf("PlanBreakdown: %v", err)
	}
	if bd.Summary != "Plan ready" || len(bd.Questions) != 1 || len(bd.Epics) != 1 {
		t.Fatalf("unexpected breakdown: %+v", bd)
	}
}
