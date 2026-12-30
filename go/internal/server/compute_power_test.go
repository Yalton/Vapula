package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/hostconfig"
)

// powerPool is a pool of an old and a new host; only the new one needs a reading.
func powerPool(t *testing.T) (*Server, func(path, token, body string) (int, http.Header, map[string]any)) {
	t.Helper()
	srv, call := poolTestServerWith(t, hostconfig.VapulaComputeConfig{Power: hostconfig.VapulaPowerConfig{
		Source: "prometheus", NeedReading: []string{"new"}}}, "old", "new")
	for name, cores := range map[string]string{"old": "8", "new": "16"} {
		if code, _, answer := call("/api/v1/compute/hosts/register", name+"-tok", `{"data_url":"http://`+name+
			`:8788","labels":["go"],"cores":`+cores+`,"memory_mb":65536,"max_runs":4}`); code != http.StatusOK {
			t.Fatalf("register %s: %d %v", name, code, answer)
		}
	}
	return srv, call
}

func reading(srv *Server, load float64, err error, at time.Time) {
	srv.computePool.mu.Lock()
	defer srv.computePool.mu.Unlock()
	srv.computePool.takeReading(load, at, err, at)
}

func TestNoRunStartsWhileThePowerSupplyIsAboveTheStartLimit(t *testing.T) {
	srv, call := powerPool(t)
	small := `{"request":{"cpus":1},"requires":["go"],"dry_run":true}`
	reading(srv, 80.5, nil, time.Now())
	code, hdr, answer := call("/api/v1/compute/runs", "client-tok", small)
	if code != http.StatusServiceUnavailable || answer["reason"] != "no host free" || hdr.Get("Retry-After") == "" {
		t.Fatalf("above the limit: got %d %v, want 503 no host free with Retry-After", code, answer)
	}
	_, _, pool := call("/api/v1/compute/pool", "client-tok", "")
	power, _ := pool["power"].(map[string]any)
	if hold, _ := power["hold"].(string); power["load"] != 80.5 || !strings.Contains(hold, "power supply") {
		t.Fatalf("pool says %v of the power supply, want the load and why it holds", power)
	}
	reading(srv, 80, nil, time.Now())
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", small); code != http.StatusCreated {
		t.Fatalf("at the limit: got %d %v, want the run placed", code, answer)
	}
}

func TestLargeRunsStartSomeTimeApart(t *testing.T) {
	srv, call := powerPool(t)
	reading(srv, 50, nil, time.Now())
	run := func(cpus, rest string) int {
		code, _, _ := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":`+cpus+`},"requires":["go"]`+rest+`}`)
		return code
	}
	// Asking where a run would go starts nothing, so it does not push the next one back.
	if a, b := run("4", `,"dry_run":true`), run("4", ""); a != http.StatusCreated || b != http.StatusCreated {
		t.Fatalf("first large run: dry run %d, run %d, want both placed", a, b)
	}
	if got := run("4", ""); got != http.StatusServiceUnavailable {
		t.Fatalf("second large run at once: got %d, want 503", got)
	}
	if got := run("1", ""); got != http.StatusCreated {
		t.Fatalf("a small run after a large one: got %d, want it placed", got)
	}
	srv.computePool.mu.Lock()
	srv.computePool.power.lastHeavy = time.Now().Add(-121 * time.Second)
	srv.computePool.mu.Unlock()
	if got := run("4", ""); got != http.StatusCreated {
		t.Fatalf("a large run two minutes later: got %d, want it placed", got)
	}
}

func TestWithoutAReadingOnlyTheHostsThatNeedOneAreClosed(t *testing.T) {
	srv, call := powerPool(t)
	// A sample monitoring still serves long after it was measured is no reading, however new the answer.
	stale := func() {
		srv.computePool.mu.Lock()
		defer srv.computePool.mu.Unlock()
		srv.computePool.takeReading(50, time.Now().Add(-61*time.Second), nil, time.Now())
	}
	// "new" has more cores free and would be chosen. An old reading, even a high one, is none.
	for name, read := range map[string]func(){
		"never read":         func() {},
		"last read long ago": func() { reading(srv, 99, nil, time.Now().Add(-2*time.Minute)) },
		"an old sample":      stale,
	} {
		read()
		if name != "an old sample" {
			reading(srv, 0, errors.New("no answer"), time.Now())
		}
		if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":1},"requires":["go"],"dry_run":true}`); code != http.StatusCreated || answer["host"] != "old" {
			t.Fatalf("%s: got %d %v, want host old", name, code, answer)
		}
		if h := poolHost(t, call, "new"); h["busy"] != true || !strings.Contains(h["busy_reason"].(string), "no reading") {
			t.Fatalf("%s: pool lists new as %v, want it busy for want of a reading", name, h)
		}
		if h := poolHost(t, call, "old"); h["busy"] != false {
			t.Fatalf("%s: pool lists old as %v, want it open", name, h)
		}
	}
	reading(srv, 50, nil, time.Now())
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":1},"requires":["go"],"dry_run":true}`); code != http.StatusCreated || answer["host"] != "new" {
		t.Fatalf("with a reading: got %d %v, want host new", code, answer)
	}
}

func TestTheNewestRunIsStoppedWhenTheLoadStaysHigh(t *testing.T) {
	srv, call := powerPool(t)
	now := time.Now()
	reading(srv, 50, nil, now)
	var ids []string
	for i := 0; i < 3; i++ {
		_, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":1},"requires":["go"],"host":"new"}`)
		ids = append(ids, answer["run_id"].(string))
	}
	cp := srv.computePool
	cp.mu.Lock()
	for i, id := range ids {
		cp.runs[id].Created = now.Unix() - int64(10*(len(ids)-i)) // the last is the newest
	}
	cp.mu.Unlock()
	stopped := func() (n int) {
		_, _, beat := call("/api/v1/compute/hosts/heartbeat", "new-tok", runnerBeat(ids, false, ""))
		stop, _ := beat["stop"].([]any)
		return len(stop)
	}
	at := func(seconds int, load float64, err error) {
		reading(srv, load, err, now.Add(time.Duration(seconds)*time.Second))
	}

	// A reading at the limit, and one that fails, each start the two minutes again.
	at(0, 99, nil)
	at(110, 95, nil)
	at(125, 99, nil)
	at(230, 0, errors.New("no answer"))
	at(245, 99, nil)
	at(364, 99, nil)
	if n := stopped(); n != 0 {
		t.Fatalf("%d runs stopped before the load was high for two minutes, want none", n)
	}
	at(365, 99, nil)
	at(380, 99, nil)
	if n := stopped(); n != 1 {
		t.Fatalf("%d runs stopped after two minutes, want only the newest", n)
	}
	_, _, run := call("/api/v1/compute/runs/"+ids[2], "client-tok", "")
	if reason, _ := run["failure_reason"].(string); run["state"] != "failed" || !strings.Contains(reason, "power supply") {
		t.Fatalf("the newest run reads %v, want failed with the reason", run)
	}
	if _, _, run := call("/api/v1/compute/runs/"+ids[1], "client-tok", ""); run["state"] == "failed" || run["failure_reason"] != nil {
		t.Fatalf("an older run reads %v, want it left alone", run)
	}
	at(485, 99, nil)
	if n := stopped(); n != 2 {
		t.Fatalf("%d runs stopped after two more minutes, want 2", n)
	}
}

func TestThePrometheusReading(t *testing.T) {
	answer := ""
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/query" || r.URL.Query().Get("query") != `load{job="ups"}[5m]` {
			t.Errorf("asked for %s", r.URL)
		}
		_, _ = w.Write([]byte(answer))
	}))
	defer ts.Close()
	meter := powerMeters["prometheus"](hostconfig.VapulaPowerConfig{URL: ts.URL + "/", Query: `load{job="ups"}`})
	series := func(value string) string {
		return `{"metric":{},"values":[[1700000000.5,"20"],[1700000030.5,"` + value + `"]]}`
	}
	for _, c := range []struct {
		name, result string
		want         float64
		fails        bool
	}{
		{"one series, of which the newest sample", series("71.5"), 71.5, false},
		{"no series, as when nothing was measured for minutes", "", 0, true},
		{"two series", series("1") + "," + series("2"), 0, true},
		{"not a number", series("NaN"), 0, true},
	} {
		answer = `{"status":"success","data":{"resultType":"matrix","result":[` + c.result + `]}}`
		got, measured, err := meter.Read(context.Background())
		if got != c.want || (err != nil) != c.fails {
			t.Errorf("%s: got %v, %v", c.name, got, err)
		}
		if !c.fails && measured.UnixMilli() != 1700000030500 {
			t.Errorf("%s: measured at %v, want the time of the sample", c.name, measured)
		}
	}
	answer = "<html>"
	if _, _, err := meter.Read(context.Background()); err == nil {
		t.Error("an answer that is not JSON: got no error")
	}
}

func TestAPoolWithNoPowerSourceHoldsNothing(t *testing.T) {
	srv, call := poolTestServerWith(t, hostconfig.VapulaComputeConfig{}, "box")
	srv.WatchPower(context.Background()) // returns at once
	if _, _, pool := call("/api/v1/compute/pool", "client-tok", ""); pool["power"] != nil {
		t.Fatalf("pool says %v of the power supply, want nothing", pool["power"])
	}
}
