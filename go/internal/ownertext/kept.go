package ownertext

import "strings"

// KeptMarker starts the sentence about a job's unpublished work, which follows
// the job's own report and is not part of it.
const KeptMarker = "Vapula held work:"

// Extend adds more to detail's report, ahead of that sentence.
func Extend(detail, more string) string {
	before, kept, found := strings.Cut(detail, KeptMarker)
	if !found {
		return detail + more
	}
	return strings.TrimSpace(before) + more + " " + KeptMarker + kept
}

// report is detail without that sentence.
func report(detail string) string {
	before, _, _ := strings.Cut(detail, KeptMarker)
	return strings.TrimSpace(before)
}
