package adapters

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// The failing lines of a red commit are found from the status link: run
// number 12 is index_in_repo 12 (run id 900, on the second page), job index 1
// is the run's second job by id. The token is redacted from the log.
func TestFailedCILogsReadsTheFailedJobsLog(t *testing.T) {
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.RequestURI())
		switch {
		case r.URL.Path == "/api/v1/repos/o/r/commits/abc/status":
			fmt.Fprint(w, `{"state":"failure","statuses":[
				{"context":"ci / lint","status":"success","target_url":"/o/r/actions/runs/12/jobs/0"},
				{"context":"ci / unit","status":"failure","target_url":"/o/r/actions/runs/12/jobs/1"},
				{"context":"deploy","status":"error","target_url":"https://jenkins.example/job/1/"}]}`)
		case r.URL.Path == "/api/v1/repos/o/r/actions/runs" && r.URL.Query().Get("page") == "1":
			var rows []string
			for i := 0; i < ciRunPageSize; i++ {
				rows = append(rows, fmt.Sprintf(`{"id":%d,"index_in_repo":%d}`, 1000+i, 100+i))
			}
			fmt.Fprintf(w, `{"workflow_runs":[%s]}`, strings.Join(rows, ","))
		case r.URL.Path == "/api/v1/repos/o/r/actions/runs" && r.URL.Query().Get("page") == "2":
			fmt.Fprint(w, `{"workflow_runs":[{"id":900,"index_in_repo":12}]}`)
		case r.URL.Path == "/api/v1/repos/o/r/actions/runs/900/jobs":
			fmt.Fprint(w, `[{"id":51},{"id":50}]`)
		case r.URL.Path == "/api/v1/repos/o/r/actions/jobs/51/logs":
			fmt.Fprint(w, "2026-12-11T10:00:00.1Z setting up\n2026-12-11T10:00:01.2Z token sekrit in a url\n2026-12-11T10:00:02.3Z --- FAIL: TestThing\n2026-12-11T10:00:03.4Z exit code 1\n")
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	f := NewForgejoClient(srv.URL, "sekrit", 5*time.Second)
	excerpt, unavailable, err := f.FailedCILogs(context.Background(), "o", "r", "abc")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(excerpt, "== ci / unit ==\n") || !strings.Contains(excerpt, "--- FAIL: TestThing") {
		t.Fatalf("excerpt = %q; want the unit job's failing lines", excerpt)
	}
	if strings.Contains(excerpt, "sekrit") || strings.Contains(excerpt, "2026-12-11T") || strings.Contains(excerpt, "ci / lint") {
		t.Fatalf("excerpt = %q; want no token, timestamps or passing checks", excerpt)
	}
	if unavailable != "" {
		t.Fatalf("unavailable = %q with a log read", unavailable)
	}
}

// No log can be read: why not, check by check.
func TestFailedCILogsSaysWhyNoLogCouldBeRead(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/repos/o/r/commits/abc/status":
			fmt.Fprint(w, `{"statuses":[{"context":"deploy","status":"failure","target_url":"https://jenkins.example/job/1/"},
				{"context":"ci / unit","status":"failure","target_url":"/o/r/actions/runs/7/jobs/0"}]}`)
		case "/api/v1/repos/o/r/actions/runs":
			fmt.Fprint(w, `{"workflow_runs":[{"id":1,"index_in_repo":3}]}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	excerpt, unavailable, err := NewForgejoClient(srv.URL, "", 5*time.Second).FailedCILogs(context.Background(), "o", "r", "abc")
	if err != nil || excerpt != "" {
		t.Fatalf("excerpt %q err %v; want none", excerpt, err)
	}
	if unavailable != "deploy: its status links no Actions job; ci / unit: run 7 is not among the repository's recent runs" {
		t.Fatalf("unavailable = %q", unavailable)
	}
}

// A long log keeps its failure-looking lines and its end within the limit.
func TestCILogExcerptKeepsFailuresAndTheEnd(t *testing.T) {
	var b strings.Builder
	b.WriteString("panic: early failure\n")
	for i := 0; i < 200; i++ {
		fmt.Fprintf(&b, "line %d\n", i)
	}
	got := CILogExcerpt(b.String(), 10000)
	if !strings.HasPrefix(got, "panic: early failure\n...\nline 160\n") || !strings.HasSuffix(got, "line 199") {
		t.Fatalf("excerpt = %q", got)
	}
	if short := CILogExcerpt(b.String(), 50); len(short) > 54 || !strings.HasPrefix(short, "...\n") {
		t.Fatalf("short excerpt = %q", short)
	}
}

// A Forgejo log line with nothing after its timestamp has the line's trailing
// space trimmed first: it is a blank line, not a bare timestamp (vap-ygek.23).
func TestCILogExcerptDropsLinesThatAreOnlyATimestamp(t *testing.T) {
	log := "2026-12-12T04:42:14.8593163Z \n" +
		"2026-12-12T04:42:14.8593273Z Turn off this advice\n" +
		"2026-12-12T04:42:14.8593364Z\n" +
		"2026-12-12T04:42:15.1000000Z CI-SMOKE-7Q: the file ci-ok.txt must exist\n"
	got := CILogExcerpt(log, CIExcerptLimit)
	if want := "Turn off this advice\nCI-SMOKE-7Q: the file ci-ok.txt must exist"; got != want {
		t.Fatalf("excerpt = %q; want %q", got, want)
	}
}
