package adapters

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// CILogReader is implemented by forges that can read the failing lines of a
// commit's failed CI jobs, for a CI repair round (vap-ygek.3).
type CILogReader interface {
	// FailedCILogs returns the failing lines of each failed check of sha
	// under its name, or, when none could be read, why not.
	FailedCILogs(ctx context.Context, owner, repo, sha string) (excerpt, unavailable string, err error)
}

// A Forgejo Actions status links the job's page,
// /<owner>/<repo>/actions/runs/<run number>/jobs/<job index>. The worker has
// no forge login, so it cannot open it; the API has the log, but by ids the
// link does not carry: the run number is a run's index_in_repo, the run id
// comes from /actions/runs, and the job id from /actions/runs/<id>/jobs.
var (
	ciJobURL       = regexp.MustCompile(`/actions/runs/(\d+)/jobs/(\d+)/?$`)
	ciLogTimestamp = regexp.MustCompile(`^\d{4}-\d\d-\d\dT[\d:.]+Z( |$)`)
	ciLogSignal    = regexp.MustCompile(`(?i)FAIL|Error|error:|panic|Traceback|assert|exceeded|timed out|exit code|not ok|failed`)
)

const (
	ciRunPages     = 3    // /actions/runs pages searched for the run number, newest first
	ciRunPageSize  = 50   //
	ciTailLines    = 40   // the end of each job log, where the failure summary is
	ciSignalLines  = 80   // failure-looking lines kept from the rest of the log
	CIExcerptLimit = 6000 // characters for all failed checks together
	ciLogReadLimit = 8 << 20
)

// ciJobRef returns the run number and job index an Actions status links.
func ciJobRef(targetURL string) (run, job int, ok bool) {
	m := ciJobURL.FindStringSubmatch(strings.SplitN(targetURL, "?", 2)[0])
	if m == nil {
		return 0, 0, false
	}
	run, _ = strconv.Atoi(m[1])
	job, _ = strconv.Atoi(m[2])
	return run, job, true
}

// CILogExcerpt keeps the failure-looking lines of one job log and its last
// lines, without timestamps, within limit characters.
func CILogExcerpt(text string, limit int) string {
	var lines []string
	for _, line := range strings.Split(text, "\n") {
		line = ciLogTimestamp.ReplaceAllString(strings.TrimRight(line, " \r\t"), "")
		if strings.TrimSpace(line) != "" {
			lines = append(lines, line)
		}
	}
	tailStart := len(lines) - ciTailLines
	if tailStart < 0 {
		tailStart = 0
	}
	var signal []string
	for _, line := range lines[:tailStart] {
		if ciLogSignal.MatchString(line) {
			signal = append(signal, line)
		}
	}
	if len(signal) > ciSignalLines {
		signal = signal[len(signal)-ciSignalLines:]
	}
	kept := signal
	if len(signal) > 0 {
		kept = append(kept, "...")
	}
	body := strings.Join(append(kept, lines[tailStart:]...), "\n")
	if len(body) <= limit {
		return body
	}
	return "...\n" + body[len(body)-limit:]
}

// FailedCILogs reads the failed Actions jobs of sha. A check whose log cannot
// be read is named in unavailable; err is only for the commit's status.
func (f *ForgejoClient) FailedCILogs(ctx context.Context, owner, repo, sha string) (string, string, error) {
	var combined struct {
		Statuses []struct {
			Context   string `json:"context"`
			Status    string `json:"status"`
			State     string `json:"state"`
			TargetURL string `json:"target_url"`
		} `json:"statuses"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/commits/%s/status", owner, repo, sha), nil, &combined); err != nil {
		return "", "", err
	}
	type failed struct{ name, url string }
	var failures []failed
	for _, st := range combined.Statuses {
		state := strings.ToLower(st.Status)
		if state == "" {
			state = strings.ToLower(st.State)
		}
		if state == "failure" || state == "error" {
			name := st.Context
			if name == "" {
				name = "check"
			}
			failures = append(failures, failed{name, st.TargetURL})
		}
	}
	var sections, problems []string
	var runs map[int]int64
	for _, fl := range failures {
		number, index, ok := ciJobRef(fl.url)
		if !ok {
			problems = append(problems, fl.name+": its status links no Actions job")
			continue
		}
		if runs == nil {
			runs = f.ciRunIDs(ctx, owner, repo, number)
		}
		runID, ok := runs[number]
		if !ok {
			problems = append(problems, fmt.Sprintf("%s: run %d is not among the repository's recent runs", fl.name, number))
			continue
		}
		var jobs []struct {
			ID int64 `json:"id"`
		}
		if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/actions/runs/%d/jobs", owner, repo, runID), nil, &jobs); err != nil {
			problems = append(problems, fmt.Sprintf("%s: %v", fl.name, err))
			continue
		}
		sort.Slice(jobs, func(i, j int) bool { return jobs[i].ID < jobs[j].ID })
		if index >= len(jobs) {
			problems = append(problems, fmt.Sprintf("%s: run %d has no job %d", fl.name, number, index))
			continue
		}
		text, err := f.getText(ctx, fmt.Sprintf("/repos/%s/%s/actions/jobs/%d/logs", owner, repo, jobs[index].ID))
		if err != nil {
			problems = append(problems, fmt.Sprintf("%s: %v", fl.name, err))
			continue
		}
		if f.token != "" {
			text = strings.ReplaceAll(text, f.token, "[redacted]")
		}
		sections = append(sections, fmt.Sprintf("== %s ==\n%s", fl.name, CILogExcerpt(text, CIExcerptLimit/len(failures))))
	}
	if len(sections) > 0 {
		return strings.Join(sections, "\n\n"), "", nil
	}
	if len(problems) == 0 {
		return "", "no failed check was reported", nil
	}
	return "", strings.Join(problems, "; "), nil
}

// ciRunIDs maps run numbers (index_in_repo) to run ids, reading recent runs
// until number is found.
func (f *ForgejoClient) ciRunIDs(ctx context.Context, owner, repo string, number int) map[int]int64 {
	runs := map[int]int64{}
	for page := 1; page <= ciRunPages; page++ {
		var listing struct {
			Runs []struct {
				ID    int64 `json:"id"`
				Index *int  `json:"index_in_repo"`
			} `json:"workflow_runs"`
		}
		if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/repos/%s/%s/actions/runs?limit=%d&page=%d", owner, repo, ciRunPageSize, page), nil, &listing); err != nil {
			break
		}
		for _, r := range listing.Runs {
			if r.Index != nil {
				runs[*r.Index] = r.ID
			}
		}
		if _, ok := runs[number]; ok || len(listing.Runs) < ciRunPageSize {
			break
		}
	}
	return runs
}

// getText GETs path under /api/v1 as text, at most ciLogReadLimit bytes.
func (f *ForgejoClient) getText(ctx context.Context, path string) (string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, f.baseURL+"/api/v1"+path, nil)
	if err != nil {
		return "", err
	}
	if f.token != "" {
		req.Header.Set("Authorization", "token "+f.token)
	}
	resp, err := f.client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return "", newStatusError("forgejo", http.MethodGet, path, resp.StatusCode, msg)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, ciLogReadLimit))
	return string(raw), err
}

// FailedCILogs routes to the forge that holds owner's repositories.
func (r *ForgeRouter) FailedCILogs(ctx context.Context, owner, repo, sha string) (string, string, error) {
	f, realOwner, err := r.route(owner)
	if err != nil {
		return "", "", err
	}
	reader, ok := f.(CILogReader)
	if !ok {
		return "", "this forge cannot read CI logs", nil
	}
	return reader.FailedCILogs(ctx, realOwner, repo, sha)
}
