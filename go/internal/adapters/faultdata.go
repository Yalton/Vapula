package adapters

import "strings"

// The fault data section of a fault bead's description (vap-i6ch): what
// Vapula's fault watch reads back off the bead — the stable cause of the
// trouble, and the addresses of its work. Both filers write it (the
// server's agent faults, agent_faults.go, and the maintenance canary's,
// canary.go); the watch parses only the section, never the description
// around it, where a job's error output can carry any line.

const (
	// FaultDataMarker opens the section; the lines under it are "Key:
	// value" pairs until the first line that is not one of them.
	FaultDataMarker  = "Fault data for Vapula's fault watch:"
	FaultCauseLine   = "Cause: "
	FaultPRLine      = "Pull request: "
	FaultJobPageLine = "Job page: "
)

// FaultData is what a fault bead's fault data section carries: the stable
// cause of the trouble, and the addresses of its work as Vapula wrote
// them. An empty field was not set when the bead was filed.
type FaultData struct {
	Cause   string
	PRURL   string
	JobPage string
}

// FaultDataSection renders d as the fault data section of a bead's
// description: the marker line, then one "Key: value" line per field d
// sets, in the order Cause, Pull request, Job page, each ending with a
// newline. It is "" when d sets nothing, and a bead then carries no
// section for the watch to read.
func FaultDataSection(d FaultData) string {
	var lines []string
	if d.Cause != "" {
		lines = append(lines, FaultCauseLine+d.Cause)
	}
	if d.PRURL != "" {
		lines = append(lines, FaultPRLine+d.PRURL)
	}
	if d.JobPage != "" {
		lines = append(lines, FaultJobPageLine+d.JobPage)
	}
	if len(lines) == 0 {
		return ""
	}
	return FaultDataMarker + "\n" + strings.Join(lines, "\n") + "\n"
}

// ParseFaultData reads the fault data section of a bead's description:
// the marker line, then the "Key: value" lines that follow it, and
// nothing else — a line that is not one of the keys ends the section, so
// no text after it (a job's error output, say) is read as data. The
// first section wins. A repeated key keeps its first value.
func ParseFaultData(desc string) FaultData {
	var d FaultData
	fields := []struct {
		prefix string
		into   *string
	}{{FaultCauseLine, &d.Cause}, {FaultPRLine, &d.PRURL}, {FaultJobPageLine, &d.JobPage}}
	lines := strings.Split(desc, "\n")
	for i, line := range lines {
		if strings.TrimRight(line, " \t\r") != FaultDataMarker {
			continue
		}
		for _, l := range lines[i+1:] {
			matched := false
			for _, f := range fields {
				if v, ok := strings.CutPrefix(l, f.prefix); ok {
					matched = true
					if *f.into == "" {
						*f.into = strings.TrimSpace(v)
					}
					break
				}
			}
			if !matched {
				return d // the section ended at a line that is not one of its keys
			}
		}
		return d
	}
	return d
}
