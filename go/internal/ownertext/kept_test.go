package ownertext

import "testing"

// The sentence about kept work is not read as part of the job's own report.
func TestKeptWorkIsNotReadAsTheReport(t *testing.T) {
	for _, report := range []string{"no change made: blocked until the owner says yes", "no change made: the file is already right"} {
		f := Facts{State: "blocked", Detail: report}
		with := f
		with.Detail += " " + KeptMarker + " The job's unpublished work is kept on the Vapula host in /s/token/x.bundle."
		if Kind(with) != Kind(f) || len(Lacking(with)) != len(Lacking(f)) || len(lacking(with.Detail)) != len(lacking(f.Detail)) {
			t.Errorf("%q: %v %v %v, want %v %v %v", report, Kind(with), Lacking(with), lacking(with.Detail), Kind(f), Lacking(f), lacking(f.Detail))
		}
	}
}

// A report that only quotes the words is read whole.
func TestAReportThatQuotesTheWordsIsNotCut(t *testing.T) {
	if !AsksOwner("the log says 'Held work:' twice; blocked until the owner says yes") {
		t.Error("the report was cut")
	}
}
