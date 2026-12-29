package scheduler

import (
	"context"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"

	"golang.org/x/net/publicsuffix"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// The pre-flight access check (CIT-227 leg 1). A job's worker starts in a
// container with no credentials of its own, so whatever the bead it runs
// needs — the push to the job's own repository, an SSH host, a Jenkins, a
// Cloudflare — either works from there or it does not. Before any agent work,
// Vapula probes exactly the systems the job's text names and refuses the job
// while the reason is still short: its bead is labelled for an agent with
// that access (PreflightLabel, by default agent:hands-on) and the job held,
// or blocked when there is no bead to label (vap-9m7t), and the thread says
// which access is missing (the thread
// carries the reason, as every ended job's does). Systems the text does not
// name are never probed: a job that would succeed by another route is not
// refused for a system it never mentioned.

// PhasePreflightDenied is the phase of a job refused before its worker
// started because an access the job's text names does not work from it.
const PhasePreflightDenied = "preflight_access"

// DefaultPreflightLabel is the label a refused job's bead gets when
// Scheduler.PreflightLabel is nil: missing access is work for an agent with
// hands on the host (the picker holds such beads back from the fleet), not an
// owner decision.
const DefaultPreflightLabel = "agent:hands-on"

// preflightProbeTimeout bounds one round of in-container probes: every probe
// carries its own shorter timeout (ssh ConnectTimeout, curl --max-time), so
// this only catches a container that cannot run them at all.
const preflightProbeTimeout = 30 * time.Second

// preflightMaxNeeds caps how many named systems one job probes; the probes
// run in parallel, so the cap bounds the argument list, not the clock.
const preflightMaxNeeds = 12

// sshHostALT is the host part of an SSH target: a dotted name, an IPv4
// address, or a single-label name — an /etc/hosts or ssh-config alias such
// as "mediabox". The alternatives are ordered so the longer forms win where
// they match. A single label holds only argument-safe characters (letters,
// digits, interior-hyphen-safe) and carries at least one letter: a bare
// number is no host. Shared by sshTargetRE and sshTargetShapeRE.
const sshHostALT = `(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}|\d{1,3}(?:\.\d{1,3}){3}|[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?|[0-9](?:[A-Za-z0-9-]*[A-Za-z][A-Za-z0-9-]*)`

// accessNeed is one system a job's text names and the probe checks. Kind is
// "ssh", "jenkins" or "cloudflare"; Target is user@host[:port], an http(s)
// URL, or the fixed Cloudflare name.
type accessNeed struct {
	Kind   string
	Target string
}

var (
	// sshTargetRE matches user@host[:port] where host is a dotted name, an
	// IPv4 address or a single-label name — an /etc/hosts or ssh-config alias
	// like "mediabox". A single label holds only argument-safe characters and
	// carries at least one letter. The match only runs on a line that names
	// ssh or scp, so an email address in other prose is not an SSH need.
	sshTargetRE = regexp.MustCompile(`([A-Za-z0-9._%+-]+)@(` + sshHostALT + `)(?::(\d{1,5}))?`)
	// urlRE matches an http(s) URL in prose. Only a URL that jenkinsURL
	// accepts becomes a jenkins need: the endpoint's own host or path must
	// identify Jenkins, so the worker's credential is sent only to a host that
	// verifiably is the named Jenkins.
	urlRE = regexp.MustCompile(`(?i)https?://[^\s<>"'` + "`" + `|()\[\]]+`)
	// jenkinsLabelRE is a host label that names Jenkins: "jenkins" itself or
	// "jenkins-<suffix>" (jenkins-ci), the same labels jenkinsHostRE accepts.
	jenkinsLabelRE = regexp.MustCompile(`(?i)^jenkins(?:-[a-z0-9-]+)?$`)
	// jenkinsHostRE matches a bare hostname containing "jenkins" (jenkins.example.net,
	// ci.jenkins.homelab), not one inside a longer word or an email.
	jenkinsHostRE = regexp.MustCompile(`(?i)(?:^|[^A-Za-z0-9._@-])((?:[A-Za-z0-9-]+\.)*jenkins(?:-[A-Za-z0-9-]+)?\.(?:[A-Za-z0-9-]+\.)*[A-Za-z]{2,})(?:$|[^A-Za-z0-9._-])`)
	// cloudflareRE matches the word Cloudflare anywhere in the text.
	cloudflareRE = regexp.MustCompile(`(?i)\bcloudflare\b`)
	// sshWordRE is a standalone ssh or scp command word.
	sshWordRE = regexp.MustCompile(`(?i)\b(?:ssh|scp)\b`)
	// bareHostRE is a hostname or IPv4 with an optional :port, as one field of
	// an ssh/scp command line.
	bareHostRE = regexp.MustCompile(`^(?:(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}|\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?$`)
	// sshTargetShapeRE re-validates an SSH target before it is probed.
	sshTargetShapeRE = regexp.MustCompile(`^(?:[A-Za-z0-9._%+-]+@)?(` + sshHostALT + `)(?::\d{1,5})?$`)
	// jenkinsURLShapeRE re-validates a Jenkins URL before it is probed: no
	// whitespace, quotes or shell metacharacters can be in it.
	jenkinsURLShapeRE = regexp.MustCompile(`^https?://[A-Za-z0-9._~:/?#\[\]@!$&'*+,;=%()-]+$`)
)

// sshPrepositions are the words between "ssh" and a bare hostname that name
// no host ("ssh into the nas", "scp to box.example.com").
var sshPrepositions = map[string]bool{
	"into": true, "to": true, "the": true, "a": true, "an": true,
	"our": true, "your": true, "this": true, "that": true,
}

// fileExtBlacklist keeps a file name that merely looks hostname-shaped
// ("key.pem") out of the SSH needs.
var fileExtBlacklist = map[string]bool{
	"pem": true, "key": true, "crt": true, "cer": true, "txt": true, "md": true,
	"py": true, "sh": true, "go": true, "rs": true, "js": true, "ts": true,
	"json": true, "yml": true, "yaml": true, "toml": true, "xml": true,
	"html": true, "htm": true, "csv": true, "log": true, "bak": true,
	"pub": true, "img": true, "pdf": true, "zip": true, "tar": true, "gz": true,
}

// namedAccess reads the systems a job's text names and that the pre-flight
// check probes: SSH and SCP targets on lines that name ssh or scp, Jenkins
// endpoints — a URL naming Jenkins or a hostname naming Jenkins, so the
// endpoint's own host or path identifies it — and Cloudflare. A bare mention
// of Jenkins, or a URL or host merely sitting beside one ("trigger Jenkins
// after the merge; discussion at https://github.com/…"), names no endpoint
// verified as Jenkins and is left alone: task text an attacker can edit puts
// any address next to the word, so probing such a target with the worker's
// credential would hand that credential to a host that is not verifiably the
// named Jenkins, and refusing on it would refuse a job for a system it never
// verifiably needed. Cloudflare's access is one credential, so the word alone
// is a need. Needs are deduplicated and capped at preflightMaxNeeds.
func namedAccess(text string) []accessNeed {
	var needs []accessNeed
	seen := map[string]bool{}
	add := func(n accessNeed) {
		if n.Target == "" || seen[n.Kind+"\x00"+n.Target] || len(needs) >= preflightMaxNeeds {
			return
		}
		switch n.Kind {
		case "ssh":
			if !sshTargetShapeRE.MatchString(n.Target) {
				return
			}
		case "jenkins":
			if !jenkinsURLShapeRE.MatchString(n.Target) {
				return
			}
		}
		seen[n.Kind+"\x00"+n.Target] = true
		needs = append(needs, n)
	}
	for _, line := range strings.Split(text, "\n") {
		if !namesSSHLine(line) {
			continue
		}
		for _, m := range sshTargetRE.FindAllStringSubmatchIndex(line, -1) {
			// The ssh or scp word must come before the target on the line:
			// "contact admin@example.com, or ssh to the box" names no SSH
			// login, while "restart via ssh deploy@box.example.com" does.
			if !sshWordRE.MatchString(line[:m[0]]) {
				continue
			}
			target := line[m[2]:m[3]] + "@" + line[m[4]:m[5]]
			if m[6] >= 0 {
				target += ":" + line[m[6]:m[7]]
			}
			add(accessNeed{Kind: "ssh", Target: target})
		}
		for _, h := range sshBareHosts(line) {
			add(accessNeed{Kind: "ssh", Target: h})
		}
	}
	urls := urlRE.FindAllStringIndex(text, -1)
	for _, m := range urls {
		if u, ok := jenkinsURL(text[m[0]:m[1]]); ok {
			add(accessNeed{Kind: "jenkins", Target: u})
		}
	}
	for _, m := range jenkinsHostRE.FindAllStringSubmatchIndex(text, -1) {
		// A host inside a URL is that URL's business: a Jenkins URL is
		// already a need with its own scheme, and any other URL is not one.
		if insideAny(urls, m[2]) || !hostShaped(text[m[2]:m[3]]) || strings.HasPrefix(text[m[3]:], "(") {
			continue
		}
		add(accessNeed{Kind: "jenkins", Target: "http://" + text[m[2]:m[3]]})
	}
	if cloudflareRE.MatchString(text) {
		add(accessNeed{Kind: "cloudflare", Target: "Cloudflare API"})
	}
	return needs
}

// privateSuffixes are the last labels of names on a home or office network
// that are no public top-level domain (jenkins.internal, ci.jenkins.homelab).
var privateSuffixes = map[string]bool{
	"lan": true, "local": true, "home": true, "homelab": true, "internal": true,
	"intranet": true, "corp": true, "localdomain": true, "localhost": true,
	"test": true, "example": true, "invalid": true,
}

// hostShaped reports whether a bare dotted name outside a URL reads as a
// host name rather than code: it is all lower case, and its last label is a
// public top-level domain or a private network suffix and no file extension.
// Code in a task or a pasted patch (jenkins.model.Jenkins, Jenkins.get,
// jenkins-config.json, jenkins.rootDir) has a capital or ends in a member,
// class or file extension that no network names, and a call
// (Jenkins.instance.save()) is skipped by the caller; a real host
// (jenkins.example.net, jenkins.internal) still counts. Jenkins named by a URL is
// checked whatever its host.
func hostShaped(name string) bool {
	if strings.ToLower(name) != name {
		return false
	}
	last := name[strings.LastIndex(name, ".")+1:]
	if fileExtBlacklist[last] {
		return false
	}
	if privateSuffixes[last] {
		return true
	}
	_, icann := publicsuffix.PublicSuffix(name)
	return icann
}

// jenkinsURL reports whether a URL's own endpoint identifies Jenkins and
// returns the URL to probe. Only the part before the first ? or # counts, and
// Jenkins must be a whole host label (jenkins.example.net, ci.jenkins.example.org) or
// a whole path segment (ci.example.com/jenkins/job/x): a query
// (?view=jenkins), a fragment (#jenkins-setup) or a longer path word
// (/org/jenkins-cli/) on another host names no Jenkins. The query and
// fragment are dropped from the target, since the probe appends /api/json.
func jenkinsURL(raw string) (string, bool) {
	u := strings.TrimRight(raw, ".,;:!?/")
	if i := strings.IndexAny(u, "?#"); i >= 0 {
		u = u[:i]
	}
	u = strings.TrimRight(u, ".,;:!?/")
	rest := u[strings.Index(u, "://")+3:]
	hostport, path, _ := strings.Cut(rest, "/")
	host := hostport
	if i := strings.LastIndex(host, "@"); i >= 0 {
		host = host[i+1:]
	}
	if h, _, ok := strings.Cut(host, ":"); ok {
		host = h
	}
	for _, label := range strings.Split(host, ".") {
		if jenkinsLabelRE.MatchString(label) {
			return u, true
		}
	}
	for _, seg := range strings.Split(path, "/") {
		if strings.EqualFold(seg, "jenkins") {
			return u, true
		}
	}
	return "", false
}

// insideAny reports whether offset i falls within one of the [start, end)
// spans.
func insideAny(spans [][]int, i int) bool {
	for _, sp := range spans {
		if i >= sp[0] && i < sp[1] {
			return true
		}
	}
	return false
}

// namesSSHLine reports whether a line of text runs an ssh or scp command (or
// quotes one), as opposed to mentioning a word that merely contains ssh.
func namesSSHLine(line string) bool {
	l := strings.ToLower(line)
	if strings.Contains(l, "ssh://") || strings.Contains(l, "scp://") {
		return true
	}
	for _, f := range strings.Fields(line) {
		switch strings.Trim(strings.ToLower(f), ".,:;!?()[]{}\"'`") {
		case "ssh", "scp":
			return true
		}
	}
	return false
}

// sshBareHosts finds the host of an "ssh <host>" or "scp <host>" mention: the
// first hostname-shaped field after the command word, skipping options and
// prepositions. A user@host in the same line is found by sshTargetRE instead.
func sshBareHosts(line string) []string {
	fields := strings.Fields(line)
	var out []string
	for i, f := range fields {
		switch strings.Trim(strings.ToLower(f), ".,:;!?()[]{}\"'`") {
		case "ssh", "scp":
		default:
			continue
		}
		for j := i + 1; j < len(fields) && j <= i+4; j++ {
			t := strings.Trim(fields[j], ".,:;!?()[]{}\"'`")
			if t == "" || strings.HasPrefix(t, "-") || strings.Contains(t, "@") {
				continue
			}
			if sshPrepositions[strings.ToLower(t)] {
				continue
			}
			if !isBareHost(t) {
				continue
			}
			out = append(out, t)
			break // one host per mention
		}
	}
	return out
}

// isBareHost reports whether a field is a hostname or IPv4 (with an optional
// :port) rather than a file name or some other word.
func isBareHost(t string) bool {
	if strings.ContainsAny(t, "/\\") || !bareHostRE.MatchString(t) {
		return false
	}
	host := t
	if i := strings.LastIndex(host, ":"); i >= 0 {
		host = host[:i]
	}
	if last := host[strings.LastIndex(host, ".")+1:]; fileExtBlacklist[strings.ToLower(last)] {
		return false
	}
	return true
}

// accessLabel names a need the way the owner is told it.
func accessLabel(n accessNeed) string {
	switch n.Kind {
	case "ssh":
		return "SSH to " + n.Target
	case "jenkins":
		return "Jenkins at " + n.Target
	default:
		return "Cloudflare access"
	}
}

// preflightGitPush checks the job can push to its own repository before any
// agent work starts: a dry-run push of the checkout's HEAD to a probe ref
// under the job's own branch, with the credentials the job will publish with.
// It returns the zero ExecutionOutcome when the push works; otherwise a
// requeued outcome while the forge is down, or a refusal naming what the
// forge answered. Bench and walk jobs are skipped by the caller: nothing of
// theirs is ever pushed.
func (g GitPipelineExecutor) preflightGitPush(ctx context.Context, item *store.WorkItem, askpass, repoDir string) ExecutionOutcome {
	ref := BranchName(item.ExternalID) + "/preflight-" + strconv.FormatInt(time.Now().UnixNano(), 10)
	err := retryWhileForgeDown(ctx, g.startRetryWindow(), func() error {
		out, err := runGit(ctx, repoDir, askpass, "push", "--dry-run", "origin", "HEAD:refs/heads/"+ref)
		if err != nil {
			return gitOp(out, err)
		}
		return nil
	})
	if err == nil {
		return ExecutionOutcome{}
	}
	if forgeDown(err) {
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseForgeUnavailable, ErrorKind: "forge_unavailable",
			ErrorDetail: "push pre-check: " + strings.TrimSpace(err.Error())}
	}
	detail := strings.TrimSpace(err.Error())
	if len(detail) > 500 {
		detail = detail[:500] + "…"
	}
	return ExecutionOutcome{FinalState: store.WorkStateBlocked, Phase: PhasePreflightDenied, ErrorKind: "access_denied",
		ErrorDetail: fmt.Sprintf("Vapula did not start this job: it cannot push to %s — %s. The job is blocked; give Vapula's token push access on the repository (or fix the task) and retry.", item.Repo, detail)}
}

// preflightNamedAccess probes the systems a job's text names inside the
// job's own worker container — the environment the work would run in, with
// its credentials and routes — before the agent is given any of it. It
// returns the reason to give the owner and whether the job must be refused.
// Bench and walk jobs are never probed: neither does access work of its own.
func (g GitPipelineExecutor) preflightNamedAccess(ctx context.Context, item *store.WorkItem, workerName string) (string, bool) {
	if itemBench(item) != nil || itemWalk(item) != nil {
		return "", false
	}
	prompt, _, _ := parseItemPrompt(item)
	needs := namedAccess(prompt)
	if len(needs) == 0 {
		return "", false
	}
	args := make([]string, 0, 2*len(needs)+1)
	args = append(args, "preflight")
	for _, n := range needs {
		args = append(args, n.Kind, n.Target)
	}
	pctx, cancel := context.WithTimeout(ctx, preflightProbeTimeout)
	defer cancel()
	res, err := g.containers().Run(pctx, workerName, append([]string{"sh", "-c", preflightScript}, args...), nil)
	if err != nil {
		return fmt.Sprintf("Vapula did not start this job: the access check for %s did not complete (%v). The job is blocked; run it again, or fix the worker environment.", describeNeeds(needs), err), true
	}
	verdicts := parsePreflightVerdicts(res.Output)
	var failed []string
	for _, v := range verdicts {
		if v.status == "FAIL" {
			failed = append(failed, fmt.Sprintf("%s — %s", accessLabel(accessNeed{Kind: v.kind, Target: v.target}), v.reason))
		}
	}
	// A need the script printed no verdict for did not get checked: refuse
	// with that said, rather than start work on an unverified access.
	for _, n := range needs {
		found := false
		for _, v := range verdicts {
			if v.kind == n.Kind && v.target == n.Target {
				found = true
				break
			}
		}
		if !found {
			failed = append(failed, fmt.Sprintf("%s — the access check produced no result", accessLabel(n)))
		}
	}
	if len(failed) == 0 {
		return "", false
	}
	return "Vapula did not start this job: its worker cannot do the access the task names — " +
		strings.Join(failed, "; ") +
		". The job is blocked; grant the missing access and retry, or rescope the task.", true
}

// describeNeeds lists needs the way the owner is told them.
func describeNeeds(needs []accessNeed) string {
	labels := make([]string, 0, len(needs))
	for _, n := range needs {
		labels = append(labels, accessLabel(n))
	}
	return strings.Join(labels, ", ")
}

// preflightVerdict is one line the probe script printed: its status, the kind
// and target it probed, and (for a FAIL) the reason.
type preflightVerdict struct{ status, kind, target, reason string }

// parsePreflightVerdicts reads the probe script's verdict lines from its
// output; anything else it printed is ignored.
func parsePreflightVerdicts(out string) []preflightVerdict {
	var vs []preflightVerdict
	for _, line := range strings.Split(out, "\n") {
		f := strings.Split(line, "\t")
		if len(f) < 3 || (f[0] != "OK" && f[0] != "FAIL") {
			continue
		}
		v := preflightVerdict{status: f[0], kind: f[1], target: f[2]}
		if len(f) > 3 {
			v.reason = strings.Join(f[3:], " ")
		}
		vs = append(vs, v)
	}
	return vs
}

// markPreflightRefused labels the bead a refused job stands for with the
// hands-on route (preflightLabel) and
// puts the missing access on the bead itself, so the reason is where the work
// is tracked and not only in vapulad's state. A direct job's named bead was
// already released by releaseNamedBead and only gets the label and this note.
// It reports whether a bead got the label: the job is then held, not left
// for the owner, and the bead waits for a session with that access (vap-9m7t).
func (s *Scheduler) markPreflightRefused(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome, now time.Time) bool {
	if s.Beads == nil {
		return false
	}
	tag := s.preflightLabel()
	note := fmt.Sprintf("%s Vapula refused this job before its worker started: %s",
		now.UTC().Format("2006-01-02 15:04 UTC"), outcome.ErrorDetail)
	if tag != "" {
		note = fmt.Sprintf("%s Vapula refused this job before its worker started and labelled the bead %s: %s",
			now.UTC().Format("2006-01-02 15:04 UTC"), tag, outcome.ErrorDetail)
	}
	labelled := false
	label := func(db, bead string) {
		if db == "" || bead == "" {
			return
		}
		if lab, ok := s.Beads.(adapters.BeadLabeler); ok && tag != "" {
			if err := lab.AddLabel(ctx, db, bead, tag); err != nil {
				fmt.Printf("vapulad preflight label failed bead=%s db=%s err=%v\n", bead, db, err)
			} else {
				labelled = true
			}
		}
		if noter, ok := s.Beads.(adapters.BeadNoter); ok {
			if err := noter.Note(ctx, db, bead, note); err != nil {
				fmt.Printf("vapulad preflight note failed bead=%s db=%s err=%v\n", bead, db, err)
			}
		}
	}
	if item.SourceKind == "bead" {
		label(extractDatabase(item.PayloadJSON), item.ExternalID)
	} else if bead, db := s.namedBeadDB(item); bead != "" {
		label(db, bead)
	}
	return labelled
}

// preflightLabel is the label of a refused job's bead: PreflightLabel's
// answer, DefaultPreflightLabel when it is nil, none when it answers "".
func (s *Scheduler) preflightLabel() string {
	if s.PreflightLabel == nil {
		return DefaultPreflightLabel
	}
	return strings.TrimSpace(s.PreflightLabel())
}

// preflightScript probes the needs given as "kind target" argument pairs
// inside the job's worker container. Every probe runs in the background and
// prints exactly one verdict line — "OK<TAB>kind<TAB>target" or
// "FAIL<TAB>kind<TAB>target<TAB>reason" — so a job naming several systems is
// checked as fast as its slowest one. A reason never carries a tab or a
// newline, and no probe ever prints a credential. The script itself exits 0:
// vapulad reads the verdict lines, and a probe that cannot run says so as a
// FAIL of its own. POSIX sh only (the container's /bin/sh is dash).
const preflightScript = `
pf_fail() { printf 'FAIL\t%s\t%s\t%s\n' "$1" "$2" "$3"; }
pf_ok() { printf 'OK\t%s\t%s\n' "$1" "$2"; }

pf_ssh() {
	pf_target=$1
	pf_host=$pf_target
	pf_port=22
	case $pf_target in
	*:) ;;
	*:*)
		pf_maybe=${pf_target##*:}
		case $pf_maybe in
		*[!0-9]*) ;;
		*) pf_port=$pf_maybe; pf_host=${pf_target%:*} ;;
		esac
		;;
	esac
	if ! command -v ssh >/dev/null 2>&1; then
		pf_fail ssh "$pf_target" "the worker image has no ssh client"
		return
	fi
	pf_err=$(ssh -o BatchMode=yes -o ConnectTimeout=6 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -p "$pf_port" "$pf_host" exit 2>&1)
	pf_rc=$?
	if [ $pf_rc -eq 0 ]; then
		pf_ok ssh "$pf_target"
		return
	fi
	pf_last=$(printf '%s' "$pf_err" | tail -n 1 | tr '\t\n' '  ')
	case $pf_err in
	*"Permission denied"*|*"permission denied"*|*"Authentication failed"*)
		pf_fail ssh "$pf_target" "the worker has no SSH credential that $pf_host accepts (sshd said: $pf_last)"
		;;
	*"Connection refused"*|*"timed out"*|*"Timed out"*|*"No route to host"*|*"Network is unreachable"*|*"Could not resolve hostname"*)
		pf_fail ssh "$pf_target" "the worker cannot reach $pf_host port $pf_port ($pf_last)"
		;;
	*)
		pf_fail ssh "$pf_target" "the SSH check for $pf_host port $pf_port failed ($pf_last)"
		;;
	esac
}

# pf_jcurl is one request to a Jenkins API endpoint: it prints "code
# content-type" and never the body or a credential. It sends the worker's own
# Jenkins credential (JENKINS_USER with JENKINS_TOKEN or JENKINS_API_TOKEN)
# when the container has one, and goes in anonymously otherwise. Only an
# endpoint whose own host or path identifies Jenkins reaches here as a jenkins
# need (namedAccess decides that), so this credential is never sent to a host
# that is not verifiably the named Jenkins.
pf_jcurl() {
	if [ -n "$pf_user" ] && [ -n "$pf_tok" ]; then
		curl -sS -u "$pf_user:$pf_tok" -o /dev/null -w '%{http_code} %{content_type}' --max-time 8 "$1" 2>"$pf_e"
	else
		curl -sS -o /dev/null -w '%{http_code} %{content_type}' --max-time 8 "$1" 2>"$pf_e"
	fi
}

pf_jenkins() {
	pf_target=$1
	pf_idx=$2
	if ! command -v curl >/dev/null 2>&1; then
		pf_fail jenkins "$pf_target" "the worker image has no curl"
		return
	fi
	pf_user=${JENKINS_USER:-}
	pf_tok=${JENKINS_TOKEN:-${JENKINS_API_TOKEN:-}}
	pf_e="${TMPDIR:-/tmp}/.vapula-pf-$$.${pf_idx}"
	# The probe is the non-mutating Jenkins API of the named endpoint, sent
	# with the worker's own credential: a protected Jenkins answers an
	# unauthenticated GET with a 200 login page, so only a JSON API answer
	# made with a credential counts as access. An anonymous or login-page
	# answer is the missing credential it reports.
	pf_url=${pf_target%/}
	case $pf_url in
	*/api/json) ;;
	*) pf_url=$pf_url/api/json ;;
	esac
	pf_meta=$(pf_jcurl "$pf_url")
	pf_rc=$?
	pf_shown=$pf_target
	# A transport failure or a redirect (an HTTPS-enforcing proxy answering
	# plain HTTP with 301) is retried once on the other scheme of the same
	# host; only the final answer is judged.
	pf_redirect=false
	if [ $pf_rc -eq 0 ]; then
		case ${pf_meta%%[!0-9]*} in
		301|302|303|307|308) pf_redirect=true ;;
		esac
	fi
	if [ $pf_rc -ne 0 ] || [ "$pf_redirect" = true ]; then
		pf_first_meta=$pf_meta
		pf_first_rc=$pf_rc
		pf_alt=
		case $pf_target in
		https://*) pf_alt=http://${pf_target#https://} ;;
		http://*) pf_alt=https://${pf_target#http://} ;;
		esac
		if [ -n "$pf_alt" ]; then
			pf_url=${pf_alt%/}
			case $pf_url in
			*/api/json) ;;
			*) pf_url=${pf_url}/api/json ;;
			esac
			pf_meta=$(pf_jcurl "$pf_url")
			pf_rc=$?
			if [ $pf_rc -eq 0 ]; then
				pf_shown=$pf_alt
			elif [ $pf_first_rc -eq 0 ]; then
				# The other scheme is unreachable: judge the redirect itself.
				pf_meta=$pf_first_meta
				pf_rc=0
			fi
		fi
	fi
	if [ $pf_rc -ne 0 ]; then
		pf_last=$(tail -n 1 "$pf_e" 2>/dev/null | tr '\t\n' '  ')
		rm -f "$pf_e"
		pf_fail jenkins "$pf_target" "the worker cannot reach Jenkins at $pf_shown ($pf_last)"
		return
	fi
	rm -f "$pf_e"
	pf_code=${pf_meta%%[!0-9]*}
	if [ -n "$pf_user" ] && [ -n "$pf_tok" ]; then
		case $pf_code in
		2??)
			case ${pf_meta#* } in
			*json*) pf_ok jenkins "$pf_target" ;;
			*) pf_fail jenkins "$pf_target" "Jenkins at $pf_shown did not accept the worker's credential - its API answered a non-API page (HTTP $pf_code)" ;;
			esac
			;;
		401|403)
			pf_fail jenkins "$pf_target" "Jenkins at $pf_shown rejected the worker's Jenkins credential (HTTP $pf_code)"
			;;
		*)
			pf_fail jenkins "$pf_target" "Jenkins at $pf_shown answered HTTP $pf_code to the worker's Jenkins API call"
			;;
		esac
	else
		case $pf_code in
		2??|3??)
			pf_fail jenkins "$pf_target" "the task names Jenkins at $pf_shown but the worker has no Jenkins credential (no JENKINS_USER/JENKINS_TOKEN in its environment); Jenkins answered HTTP $pf_code to an anonymous call, and a login page or an anonymous answer is not access"
			;;
		401|403)
			pf_fail jenkins "$pf_target" "Jenkins at $pf_shown needs a credential the worker does not have (HTTP $pf_code)"
			;;
		*)
			pf_fail jenkins "$pf_target" "Jenkins at $pf_shown answered HTTP $pf_code and the worker has no Jenkins credential (no JENKINS_USER/JENKINS_TOKEN in its environment)"
			;;
		esac
	fi
}

pf_cloudflare() {
	pf_target=$1
	pf_idx=$2
	pf_tok=${CLOUDFLARE_API_TOKEN:-}
	[ -n "$pf_tok" ] || pf_tok=${CLOUDFLARE_TOKEN:-}
	if [ -z "$pf_tok" ]; then
		if env | grep -q '^CLOUDFLARE'; then
			pf_fail cloudflare "$pf_target" "the task names Cloudflare but the worker's CLOUDFLARE environment carries no API token"
		else
			pf_fail cloudflare "$pf_target" "the task names Cloudflare but the worker container has no Cloudflare credential (no CLOUDFLARE_* in its environment)"
		fi
		return
	fi
	if ! command -v curl >/dev/null 2>&1; then
		pf_fail cloudflare "$pf_target" "the worker image has no curl"
		return
	fi
	pf_e="${TMPDIR:-/tmp}/.vapula-pf-$$.${pf_idx}"
	pf_code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 -H "Authorization: Bearer $pf_tok" https://api.cloudflare.com/client/v4/user 2>"$pf_e")
	pf_rc=$?
	pf_last=$(tail -n 1 "$pf_e" 2>/dev/null | tr '\t\n' '  ')
	rm -f "$pf_e"
	if [ $pf_rc -ne 0 ]; then
		pf_fail cloudflare "$pf_target" "the worker cannot reach the Cloudflare API ($pf_last)"
		return
	fi
	case $pf_code in
	2??) pf_ok cloudflare "$pf_target" ;;
	401|403) pf_fail cloudflare "$pf_target" "Cloudflare rejected the worker's API token (HTTP $pf_code)" ;;
	*) pf_fail cloudflare "$pf_target" "the Cloudflare API answered HTTP $pf_code" ;;
	esac
}

pf_i=0
while [ $# -ge 2 ]; do
	pf_kind=$1
	pf_t=$2
	shift 2
	pf_i=$((pf_i + 1))
	case $pf_kind in
	ssh) pf_ssh "$pf_t" & ;;
	jenkins) pf_jenkins "$pf_t" "$pf_i" & ;;
	cloudflare) pf_cloudflare "$pf_t" "$pf_i" & ;;
	esac
done
wait
exit 0
`
