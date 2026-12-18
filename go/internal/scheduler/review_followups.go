package scheduler

import (
	"context"
	"fmt"
	"strings"
)

// Reviewer follow-ups (vap-bc0j). A task often asks for something the worker
// cannot do from its checkout: work on a host, a credential, a change in
// another repository, or a new bead for later work. A reviewer that asked for
// those as changes sent the author into repair rounds it could never pass,
// and the leg stalled with its PR open (homelab-xqmw: "the task requires a
// follow-up bead ... the PR leaves that bead uncreated"). The reviewer now
// lists such work under follow_ups instead; Vapula files each as a bead in
// the job's repository, labelled by its route (settings
// fleet.follow_up_labels and fleet.hands_on_label), and links the beads in
// the review comment. The PR is judged on the rest.

// maxFollowUps bounds the beads one review may file.
const maxFollowUps = 5

// reviewFollowUp is one piece of work the reviewer says belongs in its own
// bead.
type reviewFollowUp struct {
	Title       string `json:"title"`
	Description string `json:"description,omitempty"`
	// HandsOn marks work that needs access an unattended worker lacks (a
	// host, a credential, another repository); it gets the hands-on route.
	HandsOn bool `json:"hands_on,omitempty"`
}

// FollowUp is a bead to file for a reviewer's follow-up.
type FollowUp struct {
	Title       string
	Description string
	HandsOn     bool
}

// FollowUpFiler files a follow-up bead in repo's beads database and returns
// its id. The server implements it, with the labels from its settings.
type FollowUpFiler func(ctx context.Context, repo string, f FollowUp) (string, error)

// cleanFollowUps keeps the follow-ups that have a title, at most
// maxFollowUps, with their text trimmed.
func cleanFollowUps(in []reviewFollowUp) []reviewFollowUp {
	out := make([]reviewFollowUp, 0, len(in))
	for _, f := range in {
		f.Title = strings.Join(strings.Fields(f.Title), " ")
		if f.Title == "" {
			continue
		}
		if r := []rune(f.Title); len(r) > 200 {
			f.Title = string(r[:200])
		}
		f.Description = strings.TrimSpace(f.Description)
		out = append(out, f)
		if len(out) == maxFollowUps {
			break
		}
	}
	return out
}

// fileFollowUps files the verdict's follow-ups that no earlier review of
// this job filed (matched by title), and records the outcome of each in
// rs.FollowUps, which the review comment lists. A follow-up that could not
// be filed is recorded with the reason and tried again by a later review.
func (g GitPipelineExecutor) fileFollowUps(ctx context.Context, run *jobRun, rs *reviewState) {
	if rs.Verdict == nil || len(rs.Verdict.FollowUps) == 0 {
		return
	}
	if rs.FollowUps == nil {
		rs.FollowUps = map[string]string{}
	}
	repo := run.js.ForgeOwner + "/" + run.js.RepoName
	for _, f := range rs.Verdict.FollowUps {
		if id := rs.FollowUps[f.Title]; id != "" && !strings.HasPrefix(id, followUpNotFiled) {
			continue
		}
		if g.FileFollowUp == nil {
			rs.FollowUps[f.Title] = followUpNotFiled + "Vapula files no beads here"
			continue
		}
		id, err := g.FileFollowUp(ctx, repo, FollowUp{Title: f.Title, Description: followUpText(run, f), HandsOn: f.HandsOn})
		if err != nil || strings.TrimSpace(id) == "" {
			why := "no bead id came back"
			if err != nil {
				why = tailText(err.Error(), 200)
			}
			rs.FollowUps[f.Title] = followUpNotFiled + why
			continue
		}
		rs.FollowUps[f.Title] = strings.TrimSpace(id)
	}
}

// followUpNotFiled starts the recorded outcome of a follow-up that has no
// bead yet.
const followUpNotFiled = "not filed: "

func followUpText(run *jobRun, f reviewFollowUp) string {
	var b strings.Builder
	if f.Description != "" {
		b.WriteString(f.Description + "\n\n")
	}
	pr := "its pull request"
	if run.vs != nil && run.vs.pr != nil {
		pr = fmt.Sprintf("pull request #%d (%s)", run.vs.pr.Number, run.vs.pr.URL)
	}
	fmt.Fprintf(&b, "Found by the reviewer of %s, Vapula job %s, as work the job could not do from its checkout.", pr, run.item.ExternalID)
	if t := strings.TrimSpace(run.js.Title); t != "" {
		b.WriteString(" The job's task: " + t + ".")
	}
	return b.String()
}

// followUpsText lists the follow-ups of v with what became of each.
func followUpsText(v reviewVerdict, filed map[string]string) string {
	if len(v.FollowUps) == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString("Follow-ups, filed as their own beads rather than asked of this PR:")
	for _, f := range v.FollowUps {
		got := filed[f.Title]
		switch {
		case got == "":
			got = followUpNotFiled + "not tried"
		case !strings.HasPrefix(got, followUpNotFiled):
			got = "bead " + got
		}
		route := ""
		if f.HandsOn {
			route = ", needs hands on a host"
		}
		fmt.Fprintf(&b, "\n- %s (%s%s)", f.Title, got, route)
	}
	return b.String()
}
