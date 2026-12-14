package scheduler

import (
	"context"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// The pre-flight access check (CIT-227 leg 1). A job's worker starts in a
// container with no credentials of its own, so whatever the bead it runs
// needs — the push to the job's own repository, an SSH host, a Jenkins, a
// Cloudflare — either works from there or it does not. Before any agent work,
// Vapula probes exactly the systems the job's text names and refuses the job
// while the reason is still short: the job ends blocked, its bead is labelled
// needs:owner, and the owner is told which access is missing (the thread
// carries the reason, as every ended job's does). Systems the text does not
// name are never probed: a job that would succeed by another route is not
// refused for a system it never mentioned.

// PhasePreflightDenied is the phase of a job refused before its worker
// started because an access the job's text names does not work from it.
const PhasePreflightDenied = "preflight_access"

// preflightOwnerLabel is the label a refused job's bead gets, so the owner
// sees in Beads what the thread and the job record say.
const preflightOwnerLabel = "needs:owner"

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
	// jenkinsURLRE matches an http(s) URL whose text names Jenkins.
	jenkinsURLRE = regexp.MustCompile(`(?i)https?://[^\s<>"'` + "`" + `|()\[\]]*jenkins[^\s<>"'` + "`" + `|()\[\]]*`)
	// jenkinsWordRE matches a standalone mention of Jenkins ("trigger
	// Jenkins at ..."), not "jenkinsfile" or part of a longer word.
	jenkinsWordRE = regexp.MustCompile(`(?i)\bjenkins\b`)
	// anyURLRE matches any http(s) URL, the endpoint a line that names
	// Jenkins sits beside even when the URL itself does not say jenkins
	// ("trigger Jenkins at https://ci.example.com").
	anyURLRE = regexp.MustCompile(`(?i)https?://[^\s<>"'` + "`" + `|()\[\]]+`)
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
// endpoints (a URL naming Jenkins, a hostname naming Jenkins, or the endpoint
// a line names beside its mention of Jenkins), and Cloudflare. A bare mention
// of Jenkins with no endpoint anywhere near it names nothing concrete to
// probe, so it is left alone; Cloudflare's access is one credential, so the
// word alone is a need. Needs are deduplicated and capped at preflightMaxNeeds.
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
	for _, m := range jenkinsURLRE.FindAllString(text, -1) {
		add(accessNeed{Kind: "jenkins", Target: strings.TrimRight(m, ".,;:!?/")})
	}
	for _, m := range jenkinsHostRE.FindAllStringSubmatch(text, -1) {
		add(accessNeed{Kind: "jenkins", Target: "http://" + m[1]})
	}
	// A mention of Jenkins names its endpoint even when the word and the
	// address sit apart ("trigger Jenkins at https://ci.example.com"): a URL
	// or a bare host on the same line as the standalone word is that
	// endpoint. The URL itself need not contain "jenkins" (that is what
	// jenkinsURLRE above already covers); hosts are held to the same bare-host
	// shape sshBareHosts uses, so filenames and prose words are not endpoints.
	for _, line := range strings.Split(text, "\n") {
		if !jenkinsWordRE.MatchString(line) {
			continue
		}
		for _, u := range anyURLRE.FindAllString(line, -1) {
			add(accessNeed{Kind: "jenkins", Target: strings.TrimRight(u, ".,;:!?/")})
		}
		for _, f := range strings.Fields(line) {
			if t := strings.Trim(f, ".,:;!?()[]{}\"'`"); isBareHost(t) {
				add(accessNeed{Kind: "jenkins", Target: "http://" + t})
			}
		}
	}
	if cloudflareRE.MatchString(text) {
		add(accessNeed{Kind: "cloudflare", Target: "Cloudflare API"})
	}
	return needs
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

// markPreflightOwner labels the bead a refused job stands for needs:owner and
// puts the missing access on the bead itself, so the reason is where the work
// is tracked and not only in vapulad's state. A bead job keeps its claim (the
// job is blocked, not released); a direct job's named bead was already
// released by releaseNamedBead and only gets the label and this note.
func (s *Scheduler) markPreflightOwner(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome, now time.Time) {
	if s.Beads == nil {
		return
	}
	note := fmt.Sprintf("%s Vapula refused this job before its worker started and labelled the bead %s: %s",
		now.UTC().Format("2006-01-02 15:04 UTC"), preflightOwnerLabel, outcome.ErrorDetail)
	label := func(db, bead string) {
		if db == "" || bead == "" {
			return
		}
		if lab, ok := s.Beads.(adapters.BeadLabeler); ok {
			if err := lab.AddLabel(ctx, db, bead, preflightOwnerLabel); err != nil {
				fmt.Printf("vapulad preflight label failed bead=%s db=%s err=%v\n", bead, db, err)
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
		return
	}
	if bead, db := s.namedBeadDB(item); bead != "" {
		label(db, bead)
	}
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
# when the container has one, and goes in anonymously otherwise.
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
	if [ $pf_rc -ne 0 ]; then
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
			[ $pf_rc -eq 0 ] && pf_shown=$pf_alt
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
