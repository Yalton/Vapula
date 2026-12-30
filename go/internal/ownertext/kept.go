package ownertext

import "strings"

// KeptMarker starts the sentence about a job's unpublished work, which follows
// the job's own report and is not part of it.
const KeptMarker = "Held work:"

// report is detail without that sentence.
func report(detail string) string {
	before, _, _ := strings.Cut(detail, KeptMarker)
	return strings.TrimSpace(before)
}
