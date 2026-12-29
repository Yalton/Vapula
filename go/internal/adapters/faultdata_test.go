package adapters

import (
	"slices"
	"strings"
	"testing"
)

// The fault data section is all the fault watch reads off a bead's
// description (vap-i6ch): what FaultDataSection writes, ParseFaultData
// reads back, and nothing around it — text after the section is the job's
// own output, and a marker inside it after the real one is no data.
func TestTheFaultDataSetupRoundTrips(t *testing.T) {
	d := FaultData{Cause: "review_failed:refused", PRURL: "https://forge.example/org/app/pulls/7", JobPage: "https://vapula.example/?thread=app-7"}
	section := FaultDataSection(d)
	for _, want := range []string{FaultDataMarker, FaultCauseLine + d.Cause, FaultPRLine + d.PRURL, FaultJobPageLine + d.JobPage} {
		if !slices.Contains(strings.Split(section, "\n"), want) {
			t.Fatalf("section lacks the line %q:\n%s", want, section)
		}
	}
	if got := ParseFaultData("A job in org/app stopped (review_failed).\n\nJob: Add it\n\n" + section + "\nError: x"); got != d {
		t.Fatalf("parsed %+v, want %+v", got, d)
	}
	if got := FaultDataSection(FaultData{}); got != "" {
		t.Fatalf("an empty fault data section = %q, want none at all", got)
	}
	if got := ParseFaultData("Canary c-1 in agents/lab: Pull request: https://untrusted.example/\nno section here"); got != (FaultData{}) {
		t.Fatalf("parsed %+v from a description with no section, want nothing", got)
	}
}

// A line that is not one of the section's keys ends it, and the first
// section wins: error output after the real section — or a marker planted
// in it — reads as no data (vap-i6ch).
func TestTheFaultDataSectionEndsAtWhatItDoesNotKnow(t *testing.T) {
	desc := FaultDataMarker + "\n" + FaultCauseLine + "review_failed:refused\n" +
		"Not a key: Pull request: https://middle.example/\n" + FaultPRLine + "https://after.example/\n"
	if got := ParseFaultData(desc); got.Cause != "review_failed:refused" || got.PRURL != "" {
		t.Fatalf("parsed %+v, want only the cause before the unknown line", got)
	}
	planted := FaultDataMarker + "\n" + FaultPRLine + "https://vapula.example/real\n\n" +
		FaultDataMarker + "\n" + FaultPRLine + "https://untrusted.example/take\n"
	if got := ParseFaultData(planted); got.PRURL != "https://vapula.example/real" {
		t.Fatalf("parsed %+v, want the first section's address", got)
	}
}
