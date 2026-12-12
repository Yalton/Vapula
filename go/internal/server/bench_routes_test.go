package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"testing"
	"time"

	"vapula.dev/vapula/internal/bench"
	"vapula.dev/vapula/internal/store"
)

func postBench(t *testing.T, url string, body any) (int, map[string]any) {
	t.Helper()
	raw, _ := json.Marshal(body)
	resp, err := http.Post(url+"/api/v1/bench/runs", "application/json", bytes.NewReader(raw))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

// Starting a run queues every task of the suite behind real work and
// records each as queued; the results route reports the run.
func TestBenchRunQueuesTheSuite(t *testing.T) {
	_, ts, st := newTestServer(t)
	code, out := postBench(t, ts.URL, map[string]any{"suite": "local-smoke", "configuration": "local-opencode"})
	if code != http.StatusAccepted {
		t.Fatalf("start = %d %v", code, out)
	}
	runID, _ := out["run_id"].(string)
	rows, err := st.BenchResults(context.Background(), runID, 0)
	if err != nil || len(rows) == 0 || rows[0].Outcome != store.BenchQueued || rows[0].Agent != "local" {
		t.Fatalf("results %+v %v", rows, err)
	}
	item, ok, err := st.ClaimNextWorkItem(context.Background(), "t", map[string]int{"local": 1}, time.Minute, time.Now())
	if err != nil || !ok || item.ID != "bench:"+runID+":"+rows[0].TaskID || item.SourceKind != "bench" || item.Priority != benchPriority || item.Repo != "yalt/map" {
		t.Fatalf("work item %+v %v", item, err)
	}

	resp, err := http.Get(ts.URL + "/api/v1/bench/runs?run=" + runID)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var got struct {
		Runs []struct {
			RunID  string `json:"run_id"`
			Tasks  int    `json:"tasks"`
			Queued int    `json:"queued"`
		} `json:"runs"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&got)
	if len(got.Runs) != 1 || got.Runs[0].RunID != runID || got.Runs[0].Queued != got.Runs[0].Tasks {
		t.Fatalf("runs %+v", got.Runs)
	}
}

func TestBenchRunRefusesUnknownSuiteAndConfiguration(t *testing.T) {
	_, ts, _ := newTestServer(t)
	for _, body := range []map[string]any{
		{"suite": "nope", "configuration": "local-opencode"},
		{"suite": "local-smoke", "configuration": "nope"},
	} {
		if code, out := postBench(t, ts.URL, body); code != http.StatusBadRequest {
			t.Errorf("%v = %d %v", body, code, out)
		}
	}
}

func TestBenchPaidConfigurationsAreRecognised(t *testing.T) {
	s, _, _ := newTestServer(t)
	if !s.benchConfigPaid(bench.Configuration{Name: "c", Agent: "local", Paid: true}) {
		t.Error("a configuration marked paid is not paid")
	}
	if s.benchConfigPaid(bench.Configuration{Name: "c", Agent: "local"}) {
		t.Error("the local agent counts as paid")
	}
}
