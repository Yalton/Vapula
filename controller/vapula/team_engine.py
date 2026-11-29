"""Drive team jobs: a lead plans pieces, builders build them, reviewers check them.

Every tick advances each piece one step, then the lead, then the final
review, then derives the job's state from what is live. Each step records its
effect before the next, so a restart resumes rather than repeats (Task 12).
"""

from __future__ import annotations

import json
import html
import secrets
import shutil
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from fleet import evidence, isolation, launch, merge, project, recovery, settings as fleet_settings, try_it, usage
from fleet.opencode_config import team_mcp_url
from vapula import capacity as capacity_gate, engine as base, workflow_lifecycle
from vapula import (approvals, lead, pieces, plan, publication_review, review, spec_uploads, team as team_rules,
                    team_messages, team_prompts, track_record)
from vapula.gitea import RISK_PENDING
from vapula.store import FINAL, Store, agent_address, hash_team_token, now

SAY_TYPE = "fleet.say"
# The UI has no neutral notice event; a controller notice is a tool_call row in the role's activity (no callId,
# status "noted", so the tool-loop and working-indicator checks skip it). fleet.say is the lead speaking.
NOTICE_TOOL = "fleet: same-model review"
BUILDER_GONE = "its builder left the team; waiting for the lead"
# Members with a broker grant (budgets apply); an Antigravity member holds its own sign-in.
FRONTIER = {"claude", "codex"}
REVIEW_ROLES = {"piece-review", "final-review"}  # never run on a runtime default model
# The events that show a worker had a turn (_had_turn): model text (token from Claude Code and the
# OpenCode harness, text from older OpenCode parts) and tool calls. A tool_call with status "noted" is
# a controller notice (NOTICE_TOOL) and does not count.
TURN_EVENTS = ("token", "text", "tool_call")
EARLIER_LOOKBACK = 10_000  # earlier messages read for a prompt: all of them, to count those not shown
EXHAUSTED = "budget exhausted"  # the credential broker's refusal once a worker's budget is spent
# A builder that ended this way left unfinished work in its checkout; the next attempt starts from it.
CARRY_STATUSES = {"ERROR", "TIMED_OUT", "interrupted"}
PUSH_BACKOFF_SECONDS = 30  # after a failed urgent push, a job's next pushes wait this long
REVIEW_PULL_BACKOFF = (60, 300, 1800)
MERGE_REVIEW_CI_WAIT = 24 * 3600  # merge_review gives up on CI that has not reported after this
STREAMING_SECONDS = 60  # an OpenCode session that streamed this recently is not idle
# A repository without CI workflows gets this commit status from the controller's own verify (vap-1gq0).
FLEET_VERIFY_CONTEXT = "fleet/verify"
FLEET_VERIFY_NOTICE = "fleet: own check"  # the piece timeline's notice that the fleet posted it
CI_RECHECK_SECONDS = 600  # how long "this repository has no CI" is believed before Gitea is asked again
STATUS_RETRY_SECONDS = 300  # after Gitea refuses a fleet/verify post, the next try waits this long
STATUS_REFUSALS = 3  # refused fleet/verify posts on one head before the job needs you
MERGE_CONFLICTS = 3  # merge 409s on an unchanged head before the job needs you
OUTSIDE_NOTE = "branch changed outside the fleet"  # starts the note of a piece held on such a head
# A member paused at a vendor usage limit (attempt status usage-wait) records in its detail whether
# usage read as available then: a few such pauses in a row mean waiting will not help (vap-6e0u).
USAGE_PAUSED = "paused at its usage limit"
USAGE_MISREAD = "paused at a usage limit while usage read as available"
# A past-gate member refused while a window read over the fleet gate but under 100% (poll lag,
# rounding): it waits for that window's reset as the fleet gate sees it.
USAGE_NEAR_LIMIT = "paused at a usage limit while usage read just under it"
USAGE_WAIT = "waiting for usage reset"


def review_pull_title(job, default):
    name = (job["title"] or (job["instruction"] or "").strip().split("\n")[0] or job["id"]).strip()
    return f"Team job {base.neutralize(name)[:80]}: integration -> {default}"


def review_pull_text(opened):
    """The completion message's pointer to the review pull requests."""
    return "\n\nReview and merge: " + ", ".join(f"{repo} #{number} {url}".rstrip() for repo, number, url in opened)


def review_body_quote(value):
    """Keep model text inert in a shared Gitea PR body and scanner proposal parser."""
    value = str(value).replace("\r\n", "\n").replace("\r", "\n")
    value = html.escape(base.neutralize(value), quote=False).replace("\n", "&#10;")
    return f"> <pre><code>{value}</code></pre>"


def repo_dir(repo):
    return f".fleet-repos/{repo.replace('/', '__')}"


def same_model_note(model, who=""):
    by = f"{who} on {model}" if who else model
    return f"reviewed by {by}, the builder's own model, as the team chose"


def agent_label(settings_doc, agent_id):
    """How a piece note names an agent: "Qwen (@qwen)", or its id when settings no longer list it."""
    agent = settings_doc.agent(agent_id) if agent_id else None
    if agent is None:
        return agent_id or "the reviewer"
    return f"{agent.name} (@{agent.handle})" if agent.handle else agent.name


def piece_pr_body(job, p, assumptions, tried_it=""):
    body = (f"{base.neutralize(p['title'])}\n\n{base.neutralize(p['description'])}\n\n"
            f"**Done when:** {base.neutralize(p['acceptance'])}\n\n"
            f"Part of Vapula team job {job['id']}, piece {p['id']}.")
    if assumptions:
        body += f"\n\n**Assumptions**\n\n{base.neutralize(assumptions)}"
    if tried_it:
        body += "\n\n" + try_it.pr_section(tried_it)
    return body


class TeamRunner(workflow_lifecycle.TeamLifecycle):
    def __init__(self, engine):
        self.e = engine
        self.store = engine.store
        self._parked = False  # True while a job that needs you finishes its in-flight workers
        self._mirror_failed_until = {}
        self._mirror_reconcile_at = 0
        self._mirror_last_job = None
        self._mirror_ready = False  # Vapula bd workspace was ensured by this controller
        self._repeating = {}  # job id -> the error last logged for a job that retries it every tick
        self._push_backoff = {}  # job id -> time.monotonic() before which no urgent push is tried
        self._review_pull_retry = {}  # job id -> clock time before which its review pull request is not retried
        self._review_pull_failures = {}  # job id -> consecutive failed tries, capped at the final backoff
        self._integration_ci = {}  # (job id, repo) -> (integration branch has a CI workflow, checked at)
        self._status_retry = {}  # (job id, piece id, head) -> clock time before which no post is retried
        self._status_refusals = {}  # (job id, piece id, head) -> fleet/verify posts Gitea refused
        self._merge_refusals = {}  # (job id, piece id) -> (head, merge 409s on that unchanged head)
        self._head_ci = {}  # (repo, head sha) -> that commit has a CI workflow; a commit never changes
        self._review_progress = {}  # attempt id -> (latest inserted event seq, controller observation time)
        self._own_login = None  # Vapula's Gitea login, read once when a review pull request is noted

    # -- the loop
    def _open_review_pulls(self, job):
        """Open (or reuse) each repository's integration -> default-branch pull request for the owner.

        Every repository of the job whose integration branch is not its default branch and is ahead
        of it gets one. The fleet never merges it unless the client asked for merge_review: then
        _merge_review merges it once its head's CI is green. Returns [(repo, number, url)] for those
        opened or reused; on a Gitea error, or while CI runs, the job stays 'pending' and the tick retries.
        """
        repos = Store.repos(job) or [job["repo"]]
        opened, errors, waiting = [], [], False
        for repo in repos:
            try:
                pull = self.e.git.review_pull(
                    repo, head=self._repo_settings(repo)["integration_branch"],
                    title=lambda default, repo=repo: review_pull_title(job, default),
                    body=self._review_pull_body(job, repo))
                if pull:
                    final_risk = next((r["risk"] for r in reversed(self.store.reviews(job["id"]))
                                       if r["kind"] == "final"), "high")
                    self.e.git.set_risk_label(repo, pull["number"], final_risk)
                    if self._unverified_for_repo(job, repo):
                        self.e.git.add_label(repo, pull["number"], review.OWNER_CHECK_LABEL)
                    self._note_review_pull(job, repo, pull, final_risk)
                    url = pull.get("html_url") or ""
                    self.store.record_review_pull(job["id"], repo, pull["number"], url, primary=repo == repos[0])
                    link = (repo, pull["number"], url)
                    self._review_event(job, f"review-pr:{repo}:{pull['number']}",
                                       review_pull_text([link]).strip())
                    opened.append(link)
                    if job.get("merge_review") and not self._merge_review(job, repo, pull):
                        waiting = True
            except Exception as exc:  # noqa: BLE001 - try every repository, retry the failed ones
                errors.append(f"{repo}: {self.e._clean(exc, 200)}")
        if errors:
            self._review_pull_failed(job, "; ".join(errors))
            return opened
        if waiting:  # CI still running on a review pull request: look again after the first backoff
            self._review_pull_retry[job["id"]] = self.e.clock() + REVIEW_PULL_BACKOFF[0]
            self._review_pull_failures.pop(job["id"], None)
            return opened
        self._review_pull_retry.pop(job["id"], None)
        self._review_pull_failures.pop(job["id"], None)
        self.store.set_review_pull(job["id"], "done")
        return opened

    def _note_review_pull(self, job, repo, pull, risk):
        """Record the review pull request in the track record (vap-71eu) with the integration commit the
        final review checked; the scanner judges it from that commit when it closes. Noting it again
        (a retry, a restart, a second job sharing it) only adds that job's reviewed commit. A job with
        no reviewed commit for *repo* has nothing to judge against and is not recorded."""
        reviewed = json.loads(job.get("reviewed_shas_json") or "{}").get(repo)
        if not reviewed:
            return
        try:
            # review_pull reuses an open pull request whoever opened it. One the owner opened makes the
            # owner part of "the fleet" when it is judged, so only Vapula's own is recorded.
            if self._own_login is None:
                self._own_login = self.e.git.bot_login()
            if ((pull.get("user") or {}).get("login") or None) != self._own_login:
                return
            self.store.note_fleet_pull(repo, pull["number"], source="vapula-team-review", work_ref=job["id"],
                                       risk=risk, fleet_sha=reviewed)
        except Exception as exc:  # noqa: BLE001 - bookkeeping never holds back the review pull request
            print(f"vapula: {job['id']} review pull request track record note failed: {self.e._clean(exc)}",
                  file=sys.stderr)

    def _merge_review(self, job, repo, pull):
        """Merge a merge_review job's review pull request when its head's CI is green; True once settled.

        The job is 'merged' only after its final review approved (set_state require_review), so the
        review is already done here. The integration branch is shared, so the pull request's head must
        be the commit that final review checked out (reviewed_shas_json); any other head holds work it
        never saw. The review saw only bases_json[repo]..head, so that base must already be on the
        default branch: otherwise integration carries earlier commits (direct jobs, non-plan builds)
        the review never covered, and the pull request would merge them too. Green: merge, pinned
        to that head, and record review-pr-merged. Red, a moved head, an uncovered base, no CI at
        all, or CI that has not finished MERGE_REVIEW_CI_WAIT after the job merged: record
        review-pr-not-merged and leave the pull request for a person, for good. Pending: False, so
        the tick looks again. Each pull request is decided at most once (its event id records it).
        """
        number = pull["number"]
        merged_id, left_id = f"review-pr-merged:{repo}:{number}", f"review-pr-not-merged:{repo}:{number}"
        if self.store.has_event(job["id"], merged_id) or self.store.has_event(job["id"], left_id):
            return True
        head = (pull.get("head") or {}).get("sha")
        if not head:  # an older Gitea reply without the head: read the pull request itself
            head = ((self.e.git.pull(repo, number) or {}).get("head") or {}).get("sha")
        if not head:
            return False
        fallback = (self.e.git.pull_url(repo, number) if hasattr(self.e.git, "pull_url")
                    else f"{self.e.git.base}/{repo}/pulls/{number}")
        url = pull.get("html_url") or fallback
        reviewed = json.loads(job.get("reviewed_shas_json") or "{}").get(repo)
        if head != reviewed:
            state, why = "red", "the integration branch moved after the final review"
        elif not self.e.git.on_default(repo, json.loads(job.get("bases_json") or "{}").get(repo, "")):
            state, why = "red", "the integration branch holds work this job's review did not cover"
        else:
            state = self.e.git.check_state(repo, head)
            if state == "none" and not self.e.git.has_workflows(repo, head):
                state, why = "red", "it has no CI to pass"
            elif state != "green" and state != "red" and self._ci_wait_over(job):
                state, why = "red", f"CI did not report within {MERGE_REVIEW_CI_WAIT // 3600} hours"
            else:
                why = "its CI failed"
        if state == "green":
            if self._unverified_for_repo(job, repo):
                self.e.git.add_label(repo, number, review.OWNER_CHECK_LABEL)
                reason = "review flagged unverified mechanism(s) for owner check"
                try:
                    self.store.queue_owner_merge_pr(repo, number, url, reason, head=head, at=self.e.clock())
                except approvals.ApprovalError as exc:
                    self._log_once(job, f"review pull request #{number}: owner Inbox handoff deferred ({exc})")
                    return False
                self._review_event(job, left_id, merge.owner_notice(url, reason))
                return True
            if pull.get("mergeable") is False:
                state, why = "red", "it does not merge cleanly"
            else:
                try:
                    self.e.git.merge(repo, number, head=head)
                except merge.MergeDenied as exc:
                    try:
                        self.store.queue_owner_merge_pr(repo, number, url, str(exc), head=head, at=self.e.clock())
                    except approvals.ApprovalError as app_exc:
                        self._log_once(job, f"review pull request #{number}: owner Inbox handoff deferred ({app_exc})")
                        return False
                    self._review_event(job, left_id, merge.owner_notice(url, exc))
                    return True
                except merge.AuthorityUnreadable as exc:
                    self._log_once(job, f"review pull request #{number}: merge deferred ({exc})")
                    return False
                self._review_event(job, merged_id, f"Merged the review pull request: {repo} #{number} {url}".strip())
                return True
        if state == "red":
            try:
                self.store.queue_owner_merge_pr(repo, number, url, why, head=head, at=self.e.clock())
            except approvals.ApprovalError as exc:
                self._log_once(job, f"review pull request #{number}: owner Inbox handoff deferred ({exc})")
                return False
            self._review_event(job, left_id, f"Did not merge the review pull request {repo} #{number} because "
                                             f"{why}; it waits for you: {url}".strip())
            return True
        return False

    def _ci_wait_over(self, job):
        """True once MERGE_REVIEW_CI_WAIT has passed since the job reached merged (stored, so restarts count)."""
        try:
            merged = datetime.fromisoformat(job.get("merged_at") or "").timestamp()
        except ValueError:
            return False  # merged before merged_at existed: _review_pull_retry's backoff only
        return self.e.clock() - merged > MERGE_REVIEW_CI_WAIT

    def _review_pull_failed(self, job, error):
        count = self._review_pull_failures.get(job["id"], 0)
        self._review_pull_retry[job["id"]] = self.e.clock() + REVIEW_PULL_BACKOFF[min(count, 2)]
        self._review_pull_failures[job["id"]] = count + 1
        detail = self.e._clean(error, 300)
        self._log_once(job, f"review pull request: {detail}")
        try:
            self._review_event(job, "review-pr:pending",
                               f"Review pull request pending; I'll retry after a Gitea error: {detail}")
        except Exception as notice_exc:  # noqa: BLE001 - reporting must not stop other jobs
            self._log_once(job, f"review pull request notice: {self.e._clean(notice_exc, 200)}")

    def _review_event(self, job, event_id, text):
        self.store.add_events(job["id"], [{"id": event_id, "timestamp": now(),
                                           "type": SAY_TYPE, "text": text}], role="lead")

    def _unverified_for_piece(self, job, piece_id):
        latest = next((r for r in reversed(self.store.reviews(job["id"]))
                       if r["kind"] == "piece" and r["piece_id"] == piece_id), None)
        return review.split_notes(latest["notes"] if latest else ())[0]

    def _unverified_for_repo(self, job, repo):
        reviews = self.store.reviews(job["id"])
        seen, items = set(), []
        latest_final = next((r for r in reversed(reviews) if r["kind"] == "final"), None)
        if latest_final:
            for note in review.split_notes(latest_final["notes"])[0]:
                if note not in seen:
                    seen.add(note)
                    items.append(note)
        for p in self.store.pieces(job["id"]):
            if p["repo"] != repo:
                continue
            for note in self._unverified_for_piece(job, p["id"]):
                if note not in seen:
                    seen.add(note)
                    items.append(note)
        return items

    def _review_pull_body(self, job, repo):
        """The job in one page: its request, epics and pieces with their pull requests, and the summary."""
        final_risk = next((r["risk"] for r in reversed(self.store.reviews(job["id"]))
                           if r["kind"] == "final"), "high")
        rows = [p for p in self.store.pieces(job["id"]) if p["repo"] == repo]
        reviewed = json.loads(job.get("reviewed_shas_json") or "{}")
        contracts = self._review_contracts(
            job, "final-review", repo,
            reviewed=lambda a: json.loads(a.get("repo_shas_json") or "{}") == reviewed)
        checklist = publication_review.unverified_checklist(self._unverified_for_repo(job, repo))
        lines = [f"**Risk: {final_risk}**", *(["", contracts] if contracts else []),
                 *(["", checklist] if checklist else []), "",
                 (f"Vapula team job {job['id']} finished. Its final review approved; Vapula merges this "
                  f"pull request once its CI passes (merge_review)." if job.get("merge_review") else
                  f"Vapula team job {job['id']} finished. Review the integration branch and merge "
                  f"it when satisfied; the fleet never merges this pull request."), "",
                 "**Request:**", review_body_quote((job['instruction'] or '').strip()[:1000])]

        def piece_line(p):
            link = f" ([#{p['pr_number']}]({p['pr_url']}))" if p["pr_url"] and p["pr_number"] else ""
            return f"- Piece {p['id']}{link}: {p['state']}\n{review_body_quote(p['title'])}"

        epics = self.store.epics(job["id"])
        grouped = {e["epic_id"]: [p for p in rows if p["epic_id"] == e["epic_id"]] for e in epics}
        loose = [p for p in rows if p["epic_id"] not in grouped]
        for e in epics:
            if grouped[e["epic_id"]]:
                lines += ["", f"### Epic {e['epic_id']}", review_body_quote(e['title']),
                          *map(piece_line, grouped[e["epic_id"]])]
        if loose:
            lines += ["", "### Pieces" if epics else "**Pieces**", *map(piece_line, loose)]
        summary = (job["completion_summary"] or "").strip()
        if summary:
            lines += ["", "**Summary**", "", review_body_quote(summary)]
        marker = f"<!-- fleet-job:{job['id']}"
        return f"{marker}:start -->\n" + "\n".join(lines) + f"\n{marker}:end -->"

    def _push_urgent_messages(self, job):
        """Push lead/owner urgent inbox items to live OpenCode workers only.

        Claude workers remain pull-only. Messages from builders and reviewers
        remain in the inbox, regardless of urgency. The runtime only schedules
        a push, so the tick never waits on OpenCode; after a failure, this
        job's pushes pause for PUSH_BACKOFF_SECONDS.
        """
        runtime = getattr(self.e, "opencode_runtime", None)
        if runtime is None or self._push_backoff.get(job["id"], 0) > time.monotonic():
            return
        pending = {}
        for message in self.store.agent_messages(job["id"]):
            if (message["urgent"] and message["from_role"] in {"lead", "owner"}
                    and message["delivered_attempt"] is None and message["push_attempt"] is None):
                pending.setdefault((message["to_role"], message["to_piece"]), []).append(message)
        if not pending:
            return
        for attempt in self.store.live_attempts(job["id"]):
            if attempt["runtime"] != "opencode" or attempt["role"] not in {
                    "builder", "piece-review", "final-review"}:
                continue
            for message in pending.get((attempt["role"], attempt["piece_id"]), ()):
                try:
                    started = runtime.push_urgent(attempt, message["id"], team_prompts.pushed_message(message))
                    # A push fails on the runtime's loop, after push_urgent returned; the
                    # session then refuses pushes for a while, which is the failure signal.
                    failing = not started and runtime.push_backing_off(attempt)
                except Exception as exc:  # noqa: BLE001 - preserve inbox state; retry after a pause
                    self._push_backoff[job["id"]] = time.monotonic() + PUSH_BACKOFF_SECONDS
                    self._log_once(job, f"urgent message push: {self.e._clean(exc, 200)}")
                    return
                if failing:
                    self._push_backoff[job["id"]] = time.monotonic() + PUSH_BACKOFF_SECONDS
                    self._log_once(job, f"urgent message push: attempt {attempt['id']} refused or lost a"
                                        " recent push; pushes pause, and the messages stay unread")
                    return

    def _retry_stopping(self):
        for job in self.store.team_threads_in({"stopping"}):
            try:
                self.e.stop(job["id"])
            except Exception as exc:  # noqa: BLE001 - preserve the terminal intent and retry next tick
                reason = f"Stopping job; cleanup pending: {self.e._clean(exc, 200)}"
                if self.store.thread(job["id"])["reason"] != reason:
                    self.store.set_state(job["id"], "stopping", reason)
                print(f"vapula: {job['id']} stop cleanup pending: {self.e._clean(exc)}", file=sys.stderr)

    def _failed(self, job, exc):
        detail = self.e._clean(exc, 300)
        print(f"vapula: {job['id']} {job['state']}: {detail}", file=sys.stderr)
        if self.store.thread(job["id"])["state"] in FINAL | {"needs-you"}:
            self.e._failures.pop(job["id"], None)  # it ended or waits for the owner; its reason says why
            return
        count, first_at = self.e._failures.get(job["id"], (0, self.e.clock()))
        count += 1
        self.e._failures[job["id"]] = (count, first_at)
        if count >= base.MAX_STEP_FAILURES and self.e.clock() - first_at >= base.GIVE_UP_AFTER_SECONDS:
            self.e._failures.pop(job["id"], None)
            self._needs_you(job, f"stopped after repeated errors: {detail}")
        else:
            # The step may have moved the job (queued -> leading) before it raised.
            self.store.set_state(job["id"], self.store.thread(job["id"])["state"], f"waiting: {detail}")

    def _drain(self, job):
        """A job that needs you steps its pieces' workers to the end but starts none, so their slots free.

        Its live lead or final reviewer keeps running until it finishes or fails.
        Their ordinary result is applied after the job resumes.
        """
        self._parked = True
        try:
            try:
                self._advance_pieces(job, Store.team(job), self.e.cfg.settings())
                self._repeating.pop(job["id"], None)
            except Exception as exc:  # noqa: BLE001 - piece failure must not skip worker deadlines
                self._log_once(job, f"needs-you: {self.e._clean(exc, 300)}")
            for role in ("lead", "final-review"):
                try:
                    attempt = self._live(job, role)
                    status = self._worker_status(attempt) if attempt is not None else None
                    looped = status == "ERROR" and self._loop_stopped(attempt) is not None
                    if status == "TIMED_OUT" or looped:
                        self.e.finish_worker(job, attempt, status)
                        detail = self._ended(job, attempt, status, "the " + role.replace("-", " "))
                        self.store.update_attempt(attempt["id"], detail=detail)
                        current = self.store.thread(job["id"])
                        self.store.set_state(job["id"], "needs-you", f"{current['reason']}; {detail} while parked")
                except Exception as exc:  # noqa: BLE001 - one failed stop must not strand the other worker
                    print(f"vapula: {job['id']} needs-you {role}: {self.e._clean(exc, 300)}", file=sys.stderr)
        finally:
            self._parked = False

    def forget(self, job_id):
        """Drop what this runner remembers about a deleted job (Engine.delete)."""
        for memo in (self._mirror_failed_until, self._repeating, self._push_backoff, self._review_pull_retry,
                     self._review_pull_failures, self._integration_ci, self._status_retry,
                     self._status_refusals, self._merge_refusals):
            for key in [k for k in memo if k == job_id or (isinstance(k, tuple) and k and k[0] == job_id)]:
                del memo[key]
        attempt_ids = {a["id"] for a in self.store.attempts(job_id)}
        for attempt_id in attempt_ids & set(self._review_progress):
            del self._review_progress[attempt_id]

    def _log_once(self, job, text):
        if self._repeating.get(job["id"]) != text:
            self._repeating[job["id"]] = text
            print(f"vapula: {job['id']} {text}", file=sys.stderr)

    def _wake(self, job, text):
        """Wake the lead; a job that needs you wakes only for the owner, so its pieces' news waits."""
        if not self._parked:
            self.store.add_checkpoint(job["id"], text)

    def _resume(self, job):
        """A message, a retry or a team change wakes a job that needs you; its counters start afresh."""
        self._repeating.pop(job["id"], None)
        for held in (self._status_retry, self._status_refusals, self._merge_refusals):
            for key in [k for k in held if k[0] == job["id"]]:
                del held[key]
        if "timed out after" in job["reason"]:
            self.store.add_checkpoint(job["id"], f"parked-worker: {job['reason']}")
        for p in self.store.pieces(job["id"]):
            if p["state"] == "reviewing" and p["failures"] and self._live(job, "piece-review", p["id"]) is None:
                self.store.update_piece(job["id"], p["id"], failures=0)
        if not job["repo"]:
            self.store.set_state(job["id"], "queued", "", lead_runs=0, invalid_batches=0, final_rounds=0)
            return
        if self._quota_prior(job, "lead") or self._quota_prior(job, "final-review"):
            self.store.set_state(job["id"], "leading", "", invalid_batches=0)
            return
        self.store.set_state(job["id"], "leading", "", lead_runs=0, invalid_batches=0, final_rounds=0)

    def _roles_missing(self, job, team, settings):
        """Needs-you for a lead or reviewer who cannot work; a gone builder's pending pieces wait for the lead."""
        problems = dict(team_rules.check(team, settings))
        for field in ("team.lead", "team.piece_reviewer", "team.final_reviewer"):
            if field in problems:
                self._needs_you(job, f"{problems[field]}; change the team to continue")
                return True
        usable = {b["agent"] for b in team_rules.builder_order(team, settings)} & set(team["builders"])
        for p in self.store.pieces(job["id"]):
            if p["state"] == "pending" and p["builder"] not in usable and p["note"] != BUILDER_GONE:
                self.store.update_piece(job["id"], p["id"], note=BUILDER_GONE)
                self.store.add_checkpoint(job["id"], f"builder-removed:{p['builder']}:{p['id']}")
        return False

    def _settle(self, job):
        """The job's state from what is live; needs-you when nothing is left to wake anyone."""
        if job["state"] in FINAL | {"needs-you", "epic-final-pending"}:
            return
        rows = self.store.pieces(job["id"])
        if self._usage_held(job, rows):
            return
        if self._live(job, "lead") or self._quota_prior(job, "lead"):
            state = "leading"
        elif self._live(job, "final-review") or self._quota_prior(job, "final-review"):
            state = "final-review"
        elif pieces.active(rows) or self._startable(job, rows):
            state = "running"
        elif self.store.checkpoints(job["id"]):
            state = "leading"
        else:
            return self._needs_you(job, "the lead finished with nothing left to run; send a message or retry")
        reason = "" if job["state"] == "usage-wait" else job["reason"]
        gate_wait = False
        if state == "running" and not pieces.active(rows):
            ready = self._startable(job, rows)
            # A ready piece with no note has not been tried this tick (no slot reached it yet):
            # it says nothing about the gate, so it neither holds nor clears the reason.
            waits = [p["note"] for p in ready if p["note"]]
            gated = [note for note in waits if note.startswith("waiting: ")]
            gate_wait = bool(gated) and all(
                note.startswith(("waiting: ", "waiting for a free worker")) for note in waits)
            if gate_wait:
                reason = f"waiting for builders: {gated[0][len('waiting: '):]}"
        if reason.startswith("waiting for builders: ") and not gate_wait:
            reason = ""
        if state != job["state"] or reason != job["reason"]:
            self.store.set_state(job["id"], state, reason)

    def _needs_you(self, job, reason):
        """Only a wake that arrives after this (message, retry, team change) resumes the job."""
        self.store.take_checkpoints(job["id"])
        self.store.set_state(job["id"], "needs-you", reason)

    # -- workers
    def _live(self, job, role, piece_id=""):
        return next((a for a in self.store.live_attempts(job["id"])
                     if a["role"] == role and a["piece_id"] == piece_id), None)

    def _attempts(self, job, role, piece_id=""):
        return [a for a in self.store.attempts(job["id"]) if a["role"] == role and a["piece_id"] == piece_id]

    def _final_assistant_text(self, attempt):
        """Last top-level assistant text from this attempt's cached events."""
        after, last = attempt["event_seq"], None
        while True:
            batch = self.store.events(attempt["thread_id"], after=after)
            if not batch:
                return last
            for row in batch:
                after = row["seq"]
                event = row["event"]
                if (row["piece_id"] == attempt["piece_id"] and row["role"] == attempt["role"]
                        and event.get("type") == "token" and not event.get("childSessionId")
                        and isinstance(event.get("content"), str)):
                    last = event["content"]
            if len(batch) < 500:
                return last

    def _builder_models(self, job, piece_id):
        """Models that authored the current candidate, including quota predecessors."""
        attempts = self._attempts(job, "builder", piece_id)
        if not attempts:
            return set()
        models, seen = set(), set()
        attempt = attempts[-1]
        while attempt is not None and attempt["id"] not in seen:
            seen.add(attempt["id"])
            if attempt["model"]:
                models.add(attempt["model"])
            attempt = self.store.attempt(attempt["continuation_of"]) if attempt["continuation_of"] else None
        return models

    def _independent_reviewer(self, builder_models, settings_doc):
        """(agent, engine) of a fleet agent whose model is outside every author model, or None.

        Every model the fleet runs is an agent the owner can see, so only an existing, unarchived
        local agent that takes direct tasks qualifies. Used only when the chosen reviewer cannot run
        at all (a quota resume with no local engine); a working chosen reviewer is never replaced.
        """
        for agent in settings_doc.agents:
            if agent.archived or "direct" not in agent.modes \
                    or agent.engine.provider not in fleet_settings.LOCAL_PROVIDERS:
                continue
            engine = settings_doc.engine_for(agent)
            if engine.model and engine.model not in builder_models:
                return agent, engine
        return None

    @staticmethod
    def _local_engine(settings_doc, agent_id):
        """The local engine an unarchived agent that takes direct tasks runs (an auto agent's local
        fallback), or None: the same eligibility as _independent_reviewer's."""
        agent = settings_doc.agent(agent_id) if agent_id else None
        if agent is None or agent.archived or "direct" not in agent.modes:
            return None
        try:
            engine = settings_doc.engine_for(agent, "local" if agent.engine.runtime == "auto" else None)
        except ValueError:  # an auto agent with no local fallback
            return None
        return engine if engine.provider in fleet_settings.LOCAL_PROVIDERS and engine.model else None

    def _engine(self, agent_id, provider):
        """*agent_id*'s engine on *provider*, or None when it has none (unknown agent, other provider)."""
        try:
            return self.e.cfg.engine_for(agent_id, provider)
        except ValueError:
            return None

    def _worker_status(self, attempt):
        """A running team turn expires at its role's wall-clock limit."""
        status = self.e.worker_status(attempt)
        if status:
            return status
        if (attempt["role"] == "lead" and attempt["runtime"] in {"opencode-worker", "claude-code"}
                and self.store.repeated_tool_result(attempt)):
            self.store.add_events(attempt["thread_id"], [{"id": f"lead-tool-loop-{attempt['id']}",
                                  "timestamp": now(), "type": "error",
                                  "error": "lead repeated the same tool call and result 8 times"}],
                                  role="lead")
            return "ERROR"
        # Varied refused sends (vap-7szr) never repeat one result: count the refusals instead, on
        # either runtime and for every role.
        refused = self.store.refused_team_tool_calls(attempt)
        if refused >= self.e.cfg.limit("team_tool_refusals"):
            self.store.add_events(attempt["thread_id"], [{"id": f"team-tool-refusals-{attempt['id']}",
                                  "timestamp": now(), "type": "error",
                                  "error": f"repeated refused team messages: {refused} team tool calls refused"}],
                                  bead_seq=attempt.get("bead_seq") or 0, series=attempt.get("series") or 0,
                                  piece_id=attempt["piece_id"], role=attempt["role"])
            return "ERROR"
        limit = self.e.cfg.limit(f"{attempt['role'].replace('-', '_')}_timeout_seconds")
        started = datetime.fromisoformat(attempt["created_at"]).timestamp()
        if limit is not None and self.e.clock() - started >= limit:  # None: no wall-clock limit
            return "TIMED_OUT"
        if attempt["role"] == "piece-review":
            activity_at = self._review_activity_at(attempt)
            if self.e.clock() - activity_at >= self.e.cfg.limit("piece_review_idle_timeout_seconds"):
                return "TIMED_OUT"
        return None

    def _review_activity_at(self, attempt):
        """Observe new event IDs, whose source timestamps may stay fixed while text streams.

        A tool call still running (a long test suite) is activity too, and so is an OpenCode
        session that streamed within the last minute (a long reasoning turn stores no events);
        the wall-clock limit still bounds both."""
        seq = self.store.last_team_event_seq(attempt)
        previous = self._review_progress.get(attempt["id"])
        if (previous is None or seq > previous[0] or self.store.attempt_tool_running(attempt)
                or self._streaming(attempt)):
            self._review_progress[attempt["id"]] = (seq, self.e.clock())
        return self._review_progress[attempt["id"]][1]
    def _streaming(self, attempt):
        """Whether *attempt*'s in-process OpenCode session showed work within STREAMING_SECONDS."""
        runtime = self.e.opencode_runtime
        if attempt["runtime"] != "opencode" or runtime is None:
            return False
        age = runtime.seconds_since_activity(attempt)
        return age is not None and age < STREAMING_SECONDS

    def _quota_prior(self, job, role, piece_id=""):
        return self.store.continuation_source(job["id"], job["followups"], role=role, piece_id=piece_id)

    def _resume_interrupted(self, job, attempt):
        if not self.e.continuation_interrupted(attempt):
            return False
        self.e.finish_worker(job, attempt, "quota-resume")
        return True

    # -- usage pauses: a Claude or Codex member that hit its vendor limit waits for the reset (vap-6e0u)
    def _usage_pause(self, job, attempt, who):
        """Pause a finished frontier member whose events show a vendor usage-limit error.

        Runs only after finish_worker found no local fallback, so an Auto agent that falls back
        never gets here. Returns None when *attempt* did not end on a usage limit, "" once it is
        paused (status usage-wait; a builder's checkout is pushed to its WIP ref first), or why
        the owner must look instead: limit errors kept coming while usage read as available."""
        if self.e.sign_in_expired(attempt):
            # Waiting will not help: agy's sign-in is gone until the owner signs in again.
            self.store.update_attempt(attempt["id"], detail=base.ANTIGRAVITY_SIGN_IN)
            return f"{who}: {base.ANTIGRAVITY_SIGN_IN}"
        if attempt["provider"] not in usage.PROVIDERS or not self.e.usage_limit_hit(attempt):
            return None
        sha = self._save_wip(job, attempt) if attempt["role"] == "builder" else ""
        contact = self.e.cfg.contact(attempt["agent"])
        self.e.forget_usage(attempt["provider"])
        self.e.capacity.refresh()
        available = self.e.capacity.decide(contact)[0] if contact is not None else None
        blocked = (self.e._blocked_until(replace(contact, provider=attempt["provider"]))
                   if contact is not None else None)
        # A member past the gate is admitted until 100%: a refusal just under it is the vendor limit.
        near_limit = bool(contact is not None and contact.past_gate
                          and self.e.capacity.over_fleet_gate(attempt["provider"]) is True)
        misread = available == attempt["provider"] and blocked is None and not near_limit
        if misread and self._misread_pauses(attempt) + 1 >= base.USAGE_PAUSE_LIMIT:
            reason = (f"{who} on {attempt['provider']} kept refusing with a usage-limit error while its usage "
                      "read as available")
            self.store.update_attempt(attempt["id"], detail=reason, wip_sha=sha)
            return reason
        self.store.update_attempt(attempt["id"], status="usage-wait", wip_sha=sha,
                                  detail=(USAGE_MISREAD if misread else USAGE_NEAR_LIMIT if near_limit
                                          else USAGE_PAUSED))
        self.store.add_events(job["id"], [{"id": f"usage-pause-{attempt['id']}", "timestamp": now(),
                                            "type": SAY_TYPE,
                                            "text": f"{who.capitalize()} hit the {attempt['provider']} usage limit"
                                                    f"; it continues after the usage reset."}],
                              piece_id=attempt["piece_id"], role=attempt["role"])
        return ""

    def _misread_pauses(self, attempt):
        """How many of *attempt*'s continuation predecessors paused while usage read as available."""
        count, seen, prior_id = 0, set(), attempt["continuation_of"]
        while prior_id and prior_id not in seen:
            seen.add(prior_id)
            prior = self.store.attempt(prior_id)
            if prior is None:
                break
            count += prior["detail"] == USAGE_MISREAD
            prior_id = prior["continuation_of"]
        return count

    def _save_wip(self, job, attempt):
        """Push a paused builder's checkout to its WIP ref in the piece's repository; its sha, or ""."""
        ref = recovery.wip_ref(job["id"], attempt["id"])
        wip_dir = Path(attempt["workspace"] + "-wip")
        repo = self.e.wip_repo(job, attempt)
        p = self.store.piece(job["id"], attempt["piece_id"])
        # The checkout the builder started from, as the gate imports it: a rebuild's is the reviewed one.
        clone = p["checkout"] if p and p["checkout"] and p["commit_sha"] else self.e.git.clone_url(repo)
        sha = ""
        try:
            candidate = recovery.import_candidate(attempt["workspace"], wip_dir, clone, attempt["branch"],
                                                  token=self.e.token, starting_sha=attempt["starting_sha"])
            if candidate is None:
                raise RuntimeError("the worker checkout is missing")
            sha = recovery.save_wip(Path(candidate.workspace), ref,
                                    f"Vapula: team work paused at a usage limit (attempt {attempt['id']})",
                                    token=self.e.token, remote_url=self.e.git.clone_url(repo))
        except Exception as exc:  # noqa: BLE001 - the local checkout still holds the work
            self.store.add_events(job["id"], [{"id": f"wip-unsaved-{attempt['id']}", "timestamp": now(),
                                                "type": SAY_TYPE,
                                                "text": "The paused work was not saved off this machine "
                                                        f"({self.e._clean(exc, 200)}); it stays in the local "
                                                        "workspace."}],
                                  piece_id=attempt["piece_id"], role=attempt["role"])
        finally:
            shutil.rmtree(wip_dir, ignore_errors=True)  # the ref holds the commit; the checkout resumes
        return sha

    def _usage_ready(self, job, prior, agent):
        """(provider, None) when *agent* may resume the paused *prior*, else (None, the expected
        resume epoch or None when unknown). A pause while usage read as available waits one
        recheck interval, so a misdetected limit cannot relaunch every tick."""
        contact = self.e.cfg.contact(agent)
        if contact is None:
            return prior["provider"], None  # _start says the agent is gone; the owner is asked
        provider, _ = self.e.capacity.decide(contact)
        # Admission ignores Codex's five_hour window; blocked_until sees every window that blocks.
        blocked = self.e._blocked_until(contact)
        clock = self.e.clock()
        until = blocked if blocked is not None and blocked > clock else None
        recheck = (base._epoch(prior["finished_at"]) or clock) + capacity_gate.USAGE_RECHECK_SECONDS
        not_before = 0
        if prior["detail"] == USAGE_MISREAD:
            not_before = recheck
        elif prior["detail"] == USAGE_NEAR_LIMIT:
            # The agent's own gate is 100% and reads as free: wait for the fleet gate's reset instead.
            not_before = self.e._blocked_until(replace(contact, past_gate=False)) or recheck
        if not_before > clock:
            until = max(until or 0, not_before)
        if provider is not None and (until is None or provider not in usage.PROVIDERS):
            return provider, None
        return None, until

    def _supersede_paused(self, job, pid, why):
        """The piece's paused members never resume: it was reassigned or cancelled."""
        for attempt in self.store.attempts(job["id"]):
            if attempt["piece_id"] == pid and attempt["status"] == "usage-wait":
                self.store.update_attempt(attempt["id"], status="superseded", detail=f"piece {why}")

    @staticmethod
    def _usage_note(prior, until):
        note = f"{USAGE_WAIT} ({prior['provider']})"
        return note + (f"; resumes around {base._iso(until)}" if until else "")

    def _usage_held(self, job, rows):
        """Put the job in usage-wait when every runnable member is paused at a usage limit.

        True once it is (or stays) there; None when anything else can still move."""
        team = Store.team(job)
        paused = []  # (paused attempt, the agent that resumes it)
        lead_prior = self._quota_prior(job, "lead")
        if lead_prior is not None and lead_prior["status"] == "usage-wait":
            paused.append((lead_prior, team["lead"]))
        elif lead_prior is not None or (self.store.checkpoints(job["id"]) and not self._live(job, "lead")):
            return None  # the lead can run
        final_prior = self._quota_prior(job, "final-review")
        if final_prior is not None and final_prior["status"] == "usage-wait":
            paused.append((final_prior, team["final_reviewer"]))
        elif final_prior is not None:
            return None
        for p in pieces.active(rows):
            role = {"building": "builder", "reviewing": "piece-review"}.get(p["state"])
            prior = self._quota_prior(job, role, p["id"]) if role else None
            if prior is None or prior["status"] != "usage-wait":
                return None
            paused.append((prior, p["builder"] if role == "builder" else prior["agent"] or team["piece_reviewer"]))
        if not paused or self.store.live_attempts(job["id"]):
            return None
        # A ready piece the usage gate holds waits on usage too; any other ready piece can start.
        if any(not p["note"].startswith("waiting: ") or self.e.worker_wait(p["builder"])
               for p in self._startable(job, rows)):
            return None
        untils = []
        for prior, agent in paused:
            provider, until = self._usage_ready(job, prior, agent)
            if provider is not None:
                return None  # it resumes as soon as a slot frees
            if until is not None:
                untils.append(until)
        clock = self.e.clock()
        if untils:
            resume_at = base._iso(min(untils))
        elif job["state"] == "usage-wait" and (base._epoch(job["resume_at"]) or 0) > clock:
            resume_at = job["resume_at"]
        else:
            resume_at = self.e._recheck_at(None)
        providers = ", ".join(sorted({prior["provider"] for prior, _ in paused}))
        reason = f"{providers} usage limit reached; {USAGE_WAIT}"
        if (job["state"], job["reason"], job["resume_at"]) != ("usage-wait", reason, resume_at):
            self.store.set_state(job["id"], "usage-wait", reason, resume_at=resume_at)
        return True

    def _repo_settings(self, repo):
        return self.e._settings({"repo": repo, "repo_created": 0})

    def _verify_repos(self, job, p, settings):
        declared = settings.get("verify_repos", [])
        allowed = set(Store.repos(job)) - {p["repo"]}
        missing = set(declared) - allowed
        if missing:
            raise ValueError(f"verify_repos outside this team job: {', '.join(sorted(missing))}")
        if len({repo_dir(repo) for repo in declared}) != len(declared):
            raise ValueError("verify_repos map to the same checkout path")
        return [(repo, self._repo_settings(repo)["integration_branch"]) for repo in declared]

    def _spec_read_repos(self, job, p, extra):
        """Make the main repo's specs visible without adding it to verification gates."""
        if (self.store.has_team_specs(job["id"]) and p["repo"] != job["repo"]
                and job["repo"] not in {repo for repo, _ in extra}):
            return [*extra, (job["repo"], self._repo_settings(job["repo"])["integration_branch"])]
        return extra

    def _spec_request(self, job, *, lead_role=False):
        if not self.store.has_team_specs(job["id"]):
            return job["instruction"]
        root = f"docs/specs/{job['id']}/"
        direction = ("Read every Markdown/text spec before planning epics and pieces."
                     if lead_role else "Read the specs relevant to this piece before working on it.")
        return (f"{job['instruction']}\n\nSpecs are in the main repository at {root}. {direction} "
                "For another repository's piece, the main repository is available under .fleet-repos/.")

    def _spec_hint(self, job, repo):
        if not self.store.has_team_specs(job["id"]):
            return ""
        root = f"docs/specs/{job['id']}/"
        if repo != job["repo"]:
            root = f"{repo_dir(job['repo'])}/{root}"
        return f"\n\nRead the Markdown/text specs relevant to this work at {root}.\n"

    def _budget(self, settings, provider, limit="worker_budget"):
        """A frontier worker's broker budget: the fleet's own (none by default), lowered to the team
        *limit* when one is set."""
        cap = self.e.cfg.limit(limit)
        if provider not in FRONTIER or cap is None:
            return settings
        return dict(settings, broker_budget=project.capped_budget(
            settings.get("broker_budget", project.DEFAULTS["broker_budget"]), cap))

    def _ended(self, job, attempt, status, who):
        """Why a worker failed: "<who> ended <status>", naming a spent broker budget when that stopped it.

        Every runtime reports the broker's refusal as an error event, but only Claude Code tags it with
        the attempt's conversation, so the attempt's own events are found by when they were stored.
        """
        if status == "TIMED_OUT":
            limit = self.e.cfg.limit(f"{attempt['role'].replace('-', '_')}_timeout_seconds")
            if attempt["role"] == "piece-review":
                started = datetime.fromisoformat(attempt["created_at"]).timestamp()
                activity_at = self._review_activity_at(attempt)
                idle_limit = self.e.cfg.limit("piece_review_idle_timeout_seconds")
                if (limit is None or self.e.clock() - started < limit) and self.e.clock() - activity_at >= idle_limit:
                    return f"{who} timed out after {idle_limit} seconds without activity"
            return f"{who} timed out after {limit} seconds"
        why = f"{who} ended {status}"
        for event in self.store.attempt_events_saying(attempt, EXHAUSTED):
            if event.get("type") == "error" and EXHAUSTED in str(event.get("error", "")).lower():
                return f"{why}: {EXHAUSTED}"
        if status == "ERROR":
            looped = self._loop_stopped(attempt)
            if looped:
                return f"{why}: {looped}"
            said = self._runtime_error(attempt)
            if said:
                return f"{why}: {said}"
        return why

    def _runtime_error(self, attempt):
        """The last error *attempt*'s runtime reported (an unsuccessful turn's or an error event's), or ""."""
        said = ""
        for event in self.store.attempt_events_saying(attempt, "error"):
            if event.get("type") == "execution_complete" and not event.get("success"):
                said = event.get("error") or said
            elif event.get("type") == "error":
                said = event.get("error") or event.get("text") or said
        return self.e._clean(said, 300) if said else ""

    def _loop_stopped(self, attempt):
        """Why _worker_status ended *attempt* for looping ("repeated identical tool results" or
        "repeated refused team messages"), or None when it did not."""
        for marker, why in ((f"lead-tool-loop-{attempt['id']}", "repeated identical tool results"),
                            (f"team-tool-refusals-{attempt['id']}", "repeated refused team messages")):
            if marker.startswith("lead-") and attempt["role"] != "lead":
                continue
            if any(event.get("id") == marker and event.get("type") == "error"
                   for event in self.store.attempt_events_saying(attempt, marker)):
                return why
        return None

    def _start(self, job, *, role, agent, provider, workdir, clone, source, branch, prompt, settings,
               piece_id="", resolved=None, read_only=False, writable=(), extra_repos=(), optional=(), files=None,
               detail="", notice=None, carry=None):
        """Prepare a checkout (plus read-only *extra_repos* inside it) and start one worker.

        A *detail* is stored on the new attempt before anything can fail, and a *notice* event right
        after the attempt is recorded, so the timeline files it under that attempt. A worker never
        runs on a runtime default model: with no engine for its agent it does not start.

        Returns (attempt id, "") or (None, why it could not start). *extra_repos* are
        (repo, source) pairs, checked out under .fleet-repos/; their starting shas
        are returned through self.prepared. An *optional* repo that cannot be checked
        out is left out, with why, in self.dropped. A callable *prompt* is built once they are.

        A worker other than the lead (whose messages travel in its state file) finds in self.inbox
        the messages waiting for its address (Store.inbox, with the newest EARLIER_MESSAGES its
        earlier attempts had) and in self.team_tools whether its team MCP entry is configured, both
        for a callable *prompt* (team_prompts.fit_inbox cuts it to what the prompt shows). The
        unread ones shown are marked delivered ("prompt") only once the worker has started, so a
        failed launch leaves them for the next attempt, and the previous attempt's go back to
        unread if it never had a turn (_release_unrun).

        A start refused for want of an agent engine sets self.no_agent: retrying cannot help, so
        callers hand it to the owner (needs-you) rather than count it as a failure.

        A *carry* attempt's files (a builder that stopped part way) are imported into the new
        checkout on top of its starting commit; self.carried says whether they held any change. A
        carry that cannot be imported is logged and the checkout starts clean.
        """
        use_opencode = (not read_only and provider in usage.LOCAL_TIERS and self.e.opencode_runtime is not None)
        quota_prior = self._quota_prior(job, role, piece_id)
        # A member paused at its usage limit resumes on the provider its caller found free again.
        usage_prior = quota_prior if quota_prior is not None and quota_prior.get("status") == "usage-wait" else None
        resumed = False  # the paused member's work was laid into the new checkout
        if usage_prior is not None:
            quota_prior = None
            handoff = base.USAGE_CONTINUE
        elif quota_prior is not None:
            provider = resolved.provider if resolved is not None and resolved.provider in usage.LOCAL_TIERS else "local"
            use_opencode = not read_only and self.e.opencode_runtime is not None
            handoff = ("\n\nThe frontier subscription reached its usage limit. Continue this same "
                       "assignment from the files already present. Inspect unfinished work and finish it; "
                       "do not repeat completed pieces or reviews.")
        else:
            handoff = ""
        attempt_id = name = team_token = None
        self.prepared, self.dropped = {}, {}
        self.inbox, self.team_tools = None, False
        self.carried = self.no_agent = False
        if role != "lead":
            self._release_unrun(job, role, piece_id)
        try:
            # Resolve again even when a caller supplied an engine: an agent may have been removed
            # from settings between selection and launch. ValueError means it cannot run this provider.
            resolved = self._engine(agent, provider)
            if resolved is None:
                kind = "review" if role in REVIEW_ROLES else "worker"
                location = "local engine" if quota_prior is not None else f"engine for {provider}"
                raise launch.MissingAgentEngine(f"agent {agent or '(none)'} has no {location}; "
                                                f"no {kind} runs on a model without an agent")
            model = resolved.model
            wait = self.e.local_slot_wait(provider, resolved)
            if wait:
                return None, wait
            attempt_id = self.store.new_attempt(job["id"], branch, str(workdir), provider,
                                                runtime="opencode" if use_opencode else "openhands", model=model,
                                                piece_id=piece_id, role=role, agent=agent,
                                                continuation_of=(quota_prior or usage_prior or {"id": 0})["id"])
            if detail:
                self.store.update_attempt(attempt_id, detail=detail)
            if notice:
                self.store.add_events(job["id"], [notice], piece_id=piece_id, role=role)
            # The worker's bearer token for /team-mcp: only its hash is stored; finishing the attempt clears it.
            team_token = secrets.token_urlsafe(32)
            self.store.set_team_token(attempt_id, hash_team_token(team_token))
            self.team_tools = bool(team_mcp_url(team_token))
            if role != "lead":
                # Every earlier message, so the prompt can say how many older ones it leaves out.
                self.inbox = team_prompts.fit_inbox(self.store.inbox(job["id"], role, piece_id, attempt_id,
                                                                     earlier=EARLIER_LOOKBACK))
            name = isolation.new_direct_name()
            self.store.update_attempt(attempt_id, container=name)  # before Docker can run it
            if quota_prior is not None:
                if not Path(quota_prior["workspace"]).is_dir():
                    raise RuntimeError("quota handoff workspace is missing")
                recovery.import_candidate(quota_prior["workspace"], workdir, clone, branch,
                                          token=self.e.token,
                                          starting_sha=quota_prior["starting_sha"])
                sha = quota_prior["starting_sha"]
            elif usage_prior is not None and Path(usage_prior["workspace"]).is_dir():
                recovery.import_candidate(usage_prior["workspace"], workdir, clone, branch, token=self.e.token,
                                          starting_sha=usage_prior["starting_sha"])
                sha, resumed = usage_prior["starting_sha"], True
            elif usage_prior is not None and usage_prior["wip_sha"]:
                # The paused checkout is gone from this machine; its work was pushed to a WIP ref.
                recovery.prepare_resume(workdir, self.e.git.clone_url(self.e.wip_repo(job, usage_prior)), branch,
                                        token=self.e.token, base=usage_prior["starting_sha"],
                                        wip_ref=recovery.wip_ref(job["id"], usage_prior["id"]),
                                        wip_sha=usage_prior["wip_sha"])
                sha, resumed = usage_prior["starting_sha"], True
            else:
                if carry is not None:
                    try:
                        self.carried = recovery.import_candidate(
                            carry["workspace"], workdir, clone, branch, token=self.e.token,
                            starting_sha=carry["starting_sha"]) is not None
                        sha = carry["starting_sha"]
                    except Exception as exc:  # noqa: BLE001 - the earlier work is lost, not the attempt
                        print(f"vapula: {job['id']} attempt {attempt_id} could not take attempt {carry['id']}'s"
                              f" files, starting clean ({type(exc).__name__}: {self.e._clean(exc, 200)})",
                              file=sys.stderr)
                        shutil.rmtree(workdir, ignore_errors=True)
                        carry = None
                if carry is None:
                    _, sha = recovery.prepare(workdir, clone, branch, token=self.e.token, source=source)
            self.store.update_attempt(attempt_id, starting_sha=sha)
            if extra_repos:
                fixture_root = Path(workdir) / ".fleet-repos"
                if fixture_root.exists() or fixture_root.is_symlink():
                    raise RuntimeError("verification fixture path .fleet-repos already exists in the repository")
            for repo, repo_source in extra_repos:
                try:
                    _, self.prepared[repo] = recovery.prepare(Path(workdir) / repo_dir(repo),
                                                              self.e.git.clone_url(repo), branch,
                                                              token=self.e.token, source=repo_source)
                    recovery.make_read_only(Path(workdir) / repo_dir(repo))
                except Exception as exc:  # noqa: BLE001 - an optional repo's failure is reported, not fatal
                    if repo not in optional:
                        raise
                    # git's own message says why (not found, no access); the exception text alone does not.
                    said = getattr(exc, "stderr", None) or ""
                    self.dropped[repo] = self.e._clean(f"{exc} {said}".strip(), 300)
            if role == "final-review":  # what it reviews, so merge_review merges nothing it did not see
                main = (Store.repos(job) or [job["repo"]])[0]
                self.store.update_attempt(attempt_id, repo_shas_json=json.dumps({main: sha, **self.prepared}))
            prompt = (prompt() if callable(prompt) else prompt) + handoff
            for file_name, text in (() if quota_prior or resumed or self.carried else (files or {}).items()):
                (Path(workdir) / file_name).write_text(text)
            # Team workers are one turn each: never resumed, so no Claude session is kept.
            worker = self.e.spawn(attempt_id, workdir, name, prompt, provider, resolved, settings,
                                  use_opencode=use_opencode, resumable=False, read_only=read_only,
                                  writable=writable, team_token=team_token, agent_id=agent)
        except Exception as exc:  # noqa: BLE001 - the caller decides what a failed start means
            self.no_agent = isinstance(exc, launch.MissingAgentEngine)
            if team_token and team_token in str(exc):  # the reason is stored and shown
                exc = RuntimeError(str(exc).replace(team_token, "[redacted]"))
            if name is None:  # no container was named, so there is nothing to stop
                if attempt_id is not None:
                    self.store.update_attempt(attempt_id, status="launch-failed", detail=self.e._clean(exc),
                                              finished_at=now())
                return None, self.e._clean(exc, 300)
            return None, self.e.abort_spawn(attempt_id, name, exc, use_opencode=use_opencode)
        waiting = [m["id"] for m in (self.inbox or {}).get("messages", ())]
        if waiting:
            try:
                self.store.mark_agent_delivered(waiting, attempt_id, "prompt")
            except Exception as exc:  # noqa: BLE001 - the worker runs: record it; its messages stay unread
                print(f"vapula: attempt {attempt_id} took {len(waiting)} message(s) in its prompt but they"
                      f" could not be marked delivered ({type(exc).__name__}: {self.e._clean(exc, 200)})",
                      file=sys.stderr)
        if not use_opencode:
            self.e.record_worker(attempt_id, worker)
        if quota_prior is not None:
            self.store.update_attempt(quota_prior["id"], status="continued",
                                      detail=f"continued on local model {model}")
            self.store.add_events(job["id"], [{"id": f"quota-switch-{attempt_id}", "timestamp": now(),
                                                "type": SAY_TYPE,
                                                "text": f"Frontier usage exhausted; {role} continues on local model {model}."}],
                                  piece_id=piece_id, role=role)
        if usage_prior is not None:
            # The paused attempt stays usage-wait, as a direct job's does: this successor supersedes it
            # (continuation_source), and a restart that cuts the successor off resumes from it again.
            self.store.add_events(job["id"], [{"id": f"usage-resume-{attempt_id}", "timestamp": now(),
                                                "type": SAY_TYPE,
                                                "text": f"Usage is available again; {role} continues on {provider}."}],
                                  piece_id=piece_id, role=role)
        return attempt_id, ""

    def _release_unrun(self, job, role, piece_id):
        """The address's previous attempt took messages in its prompt; if it finished without a turn
        (it died at start, or only errored), they were never read: make them unread again, so this
        attempt gets them as new rather than as earlier. Each start checks the attempt before it, so
        no dead attempt keeps its messages. Never fails the start."""
        try:
            previous = self._attempts(job, role, piece_id)
            if not previous or previous[-1]["finished_at"] is None or self._had_turn(previous[-1]):
                return
            self.store.release_agent_messages(previous[-1]["id"], "prompt")
        except Exception as exc:  # noqa: BLE001 - at worst the messages show as earlier
            print(f"vapula: could not check {job['id']} {role} {piece_id} for unread messages"
                  f" ({type(exc).__name__})", file=sys.stderr)

    def _had_turn(self, attempt):
        """Whether *attempt*'s worker produced model output: text or a tool call, not a controller
        notice. Step boundaries and errors do not count: Claude Code reports a step_finish even for
        a run that failed at start (a spent budget, a refused login)."""
        return self.store.attempt_has_event(attempt, TURN_EVENTS, except_status="noted")

    def _say(self, job, text, attempt_id):
        stamp = now()
        self.store.add_events(job["id"], [{"id": f"say-{attempt_id}-{secrets.token_hex(4)}", "timestamp": stamp,
                                           "type": SAY_TYPE, "text": text}], role="lead")

    # -- the lead
    def _advance_lead(self, job, team, settings):
        attempt = self._live(job, "lead")
        if attempt is not None:
            if self._resume_interrupted(job, attempt):
                return
            status = self._worker_status(attempt)
            if not status:
                return
            switched = self.e.finish_worker(job, attempt, status, fallback_agent=team["lead"])
            if switched:
                self.store.set_state(job["id"], "leading", "frontier usage exhausted; continuing lead locally")
                return
            if status != "FINISHED":
                paused = self._usage_pause(job, self.store.attempt(attempt["id"]), "the lead")
                if paused is not None:
                    return self._needs_you(job, f"{paused}; retry to continue") if paused else None
            try:
                return self._lead_finished(self.store.thread(job["id"]), team, settings, attempt, status)
            except Exception as exc:
                # The lead's file is already read and its run finished: only a rerun recovers the batch.
                self.store.add_checkpoint(job["id"], f"lead-batch-lost: {self.e._clean(exc, 300)}")
                raise
        if (self._live(job, "final-review") or self._quota_prior(job, "final-review")
                or (not self.store.checkpoints(job["id"]) and not self._quota_prior(job, "lead"))):
            return
        if job["lead_runs"] >= self.e.cfg.limit("lead_runs") and not self._quota_prior(job, "lead"):
            return self._needs_you(job, f"the lead ran {job['lead_runs']} times without a piece merging")
        self._start_lead(job, team, settings)

    def _start_lead(self, job, team, settings_doc):
        if self._parked:
            return
        if wait := self.e.worker_wait(team["lead"]):
            if job["reason"] != wait:
                self.store.set_state(job["id"], job["state"], wait)
            return
        contact = self.e.cfg.contact(team["lead"])
        prior = self._quota_prior(job, "lead")
        if prior is not None and prior["status"] == "usage-wait":
            provider, until = self._usage_ready(job, prior, team["lead"])
            why = self._usage_note(prior, until)
        else:
            provider, why = ("local", "") if prior else self.e.capacity.decide(contact)
        if provider is None:
            # A job in usage-wait already says why (_usage_held); rewriting it would flip every tick.
            if job["reason"] != f"waiting for the lead: {why}" and job["state"] != "usage-wait":
                self.store.set_state(job["id"], job["state"], f"waiting for the lead: {why}")
            return
        # Everything that can raise comes before the checkpoints are taken, so a failure keeps them.
        repos = Store.repos(job)
        main = repos[0]
        repo_settings = {r: self._repo_settings(r) for r in repos}
        settings = repo_settings[main]
        for repo in repos:
            self.e.git.ensure_branch(repo, repo_settings[repo]["integration_branch"])
        specs = self.store.team_specs(job["id"])
        if specs and not specs["commit_sha"]:
            sha = spec_uploads.publish(job, json.loads(specs["docs_json"]), git=self.e.git,
                                       token=self.e.token, workspace_root=self.e.workspace_root,
                                       integration_branch=settings["integration_branch"])
            self.store.set_team_specs_commit(job["id"], sha)
        readable = [r for r in json.loads(job["readable_repos_json"] or "[]") if r not in repos]
        rows = self.store.pieces(job["id"])
        reviews = self.store.reviews(job["id"])
        notes = {}
        for r in reviews:
            if r["kind"] == "piece":
                notes.setdefault(r["piece_id"], []).extend(r["notes"])
        extra = [(r, repo_settings[r]["integration_branch"]) for r in repos[1:]]
        extra += [(r, "origin/HEAD") for r in readable]
        clone = self.e.git.clone_url(main)
        # Built once the checkout (workdir, set below) exists and unclonable readable repos drop.
        prompt = lambda: team_prompts.lead_prompt(  # noqa: E731
            main_repo=main, other_repos=repos[1:] + [r for r in readable if r not in self.dropped],
            epic_mode=bool(job["epic_mode"]), ci_commands=project.ci_commands(workdir))
        messages = [m["text"] for m in self.store.messages(job["id"])]
        builders = team_rules.builder_order(team, settings_doc)
        resuming = self._quota_prior(job, "lead") is not None
        n = job["lead_runs"] if resuming else job["lead_runs"] + 1
        # lead_runs resets after each merge; an attempt's checkout never does.
        # Reusing lead1 would trip the reserved .fleet-repos guard on its next run.
        workdir = self.e.workspace_root / f"{job['id']}-lead{len(self._attempts(job, 'lead')) + 1}"
        inbox = self.store.lead_inbox(job["id"], earlier=lead.EARLIER_MESSAGES)
        previous = self._last_batch(job)
        refusals = self.store.lead_message_refusals(job["id"], previous["id"]) if previous else []
        checkpoints = [] if resuming else self.store.take_checkpoints(job["id"])
        try:
            state = lead.lead_state(
                request=self._spec_request(job, lead_role=True), messages=messages, repos=repos, builders=builders,
                pieces=[dict(p, review_notes=notes.get(p["id"], [])) for p in rows],
                final_reviews=[{"kind": r["kind"], "epic_id": r["piece_id"],
                                "verdict": r["verdict"], "gaps": r["notes"]} for r in reviews
                               if r["kind"] in ("final", "epic")],
                epics=self.store.epics(job["id"]) if job["epic_mode"] else [],
                context=json.loads(job["context_json"] or "[]"),
                epic_mode=bool(job["epic_mode"]),
                checkpoint="; ".join(checkpoints), agent_messages=inbox, message_refusals=refusals,
                limits={"pieces_left": self.e.cfg.limit("pieces") - len(lead.unfinished(p["state"] for p in rows)),
                        "parallel_pieces": team_rules.effective_parallel(team, settings_doc),
                        "lead_runs_left": self.e.cfg.limit("lead_runs") - n,
                        "final_reviews_left": self.e.cfg.limit("final_rounds") - job["final_rounds"],
                        "agent_wakes_left": self.store.agent_wakes_left(job["id"], self.e.cfg)})
            self.store.set_state(job["id"], "leading", "", lead_runs=n)
            attempt_id, problem = self._start(
                job, role="lead", agent=team["lead"], provider=provider,
                workdir=workdir, clone=clone,
                source=settings["integration_branch"], branch=f"team/{job['id']}-lead",
                settings=self._budget(settings, provider), prompt=prompt,
                read_only=True, writable=(lead.LEAD_FILE,), extra_repos=extra, optional=readable,
                files={lead.STATE_FILE: json.dumps(state, indent=1)})
        except Exception:
            if resuming and prior["status"] == "usage-wait":
                self._restore_lead(job, checkpoints, job["reason"])  # step() records why; the pause stays
                raise
            if resuming:
                self._needs_you(job, "local fallback lead could not start; retry after checking the local model")
                return
            self._restore_lead(job, checkpoints, job["reason"])  # step() records why
            raise
        if attempt_id is None:
            if problem == capacity_gate.LOCAL_SLOT_WAIT:
                self._restore_lead(job, checkpoints, f"waiting for the lead: {problem}")
                return
            if resuming:
                which = "resumed" if prior["status"] == "usage-wait" else "local fallback"
                self._needs_you(job, f"{which} lead could not start: {problem}")
                return
            if self.no_agent:
                self._needs_you(job, f"the lead cannot start: {problem}; change the team or retry")
                return
            self._restore_lead(job, checkpoints, f"the lead could not start: {problem}")
            return
        if self.dropped:
            # A repository the lead asked to read but that cannot be cloned must not block every lead run.
            kept = [r for r in json.loads(job["readable_repos_json"] or "[]") if r not in self.dropped]
            self.store.set_state(job["id"], "leading", "", readable_repos_json=json.dumps(kept))
            for repo, why in self.dropped.items():
                self.store.add_checkpoint(job["id"], f"read-repos-failed:{repo}: {why}")
        for message in self.store.pending_messages(job["id"]):
            self.store.mark_delivered(message["id"], attempt_id)
        if job["bases_json"] in ("", "{}"):
            bases = {main: self.store.attempt(attempt_id)["starting_sha"]}
            bases.update({r: self.prepared[r] for r in repos[1:]})
            self.store.set_state(job["id"], "leading", "", bases_json=json.dumps(bases))

    def _restore_lead(self, job, checkpoints, reason):
        """Give back a lead start that failed: its checkpoints wake the next tick, its run is not counted."""
        for checkpoint in checkpoints:
            self.store.add_checkpoint(job["id"], checkpoint)
        self.store.set_state(job["id"], "leading", reason, lead_runs=job["lead_runs"])

    def _approved(self, job):
        """An approving final review that saw every piece merged so far."""
        epic = self.store.active_epic(job["id"]) if job["epic_mode"] else None
        return self.store.review_approved(job["id"], epic)

    def _review_scope(self, job, epic):
        return self.store.review_scope(job["id"], epic)

    def _last_batch(self, job):
        """The newest lead run that finished and so left a batch, or None."""
        return next((a for a in reversed(self._attempts(job, "lead")) if a["status"] == "FINISHED"), None)

    def _lead_sent(self, job):
        """(address, text) of the lead's messages within the repeat window: the store refuses those as repeats."""
        since = (datetime.fromisoformat(now()).timestamp() - self.e.cfg.limit("repeat_window_seconds"))
        return {(agent_address(m["to_role"], m["to_piece"]), m["text"]) for m in self.store.agent_messages(job["id"])
                if m["from_role"] == "lead" and datetime.fromisoformat(m["created_at"]).timestamp() >= since}

    @staticmethod
    def _state_message_ids(attempt):
        """The new agent messages the run's state file held. The lead's workspace is read-only but for
        its batch file, so the state is as written; it lives as long as the batch it answers."""
        try:
            state = json.loads((Path(attempt["workspace"]) / lead.STATE_FILE).read_text())
            return [int(m["id"]) for m in state.get("agent_messages", []) if not m.get("earlier")]
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return []

    def _lead_finished(self, job, team, settings_doc, attempt, status):
        if status == "FINISHED":
            actions, problems = lead.read_actions(attempt["workspace"])
        else:
            actions, problems = None, [self._ended(job, attempt, status, "the lead")]
        if actions is not None:
            problems = lead.validate(actions, pieces=self.store.pieces(job["id"]), repos=Store.repos(job),
                                     builders=team["builders"], readable=self._readable(job),
                                     piece_limit=self.e.cfg.limit("pieces"), approved=self._approved(job),
                                     epic_mode=bool(job["epic_mode"]), epics=self.store.epics(job["id"]),
                                     parallel_pieces=team_rules.effective_parallel(
                                         team, settings_doc),
                                     messages_left=self.e.cfg.limit("messages_per_job")
                                     - len(self.store.agent_messages(job["id"])), lead_sent=self._lead_sent(job))
        if problems:
            # A refused batch, or a run that ended without one, leaves its agent messages new for the next run.
            text = "; ".join(problems)
            self.store.update_attempt(attempt["id"], detail=text[:1000])
            return self._refused_batch(job, text)
        # The batch answers the messages its state held; only now have they reached the lead.
        self.store.mark_agent_delivered(self._state_message_ids(attempt), attempt["id"], "lead-state")
        self.store.set_state(job["id"], job["state"], "")
        refused = []
        self._apply(self.store.thread(job["id"]), team, settings_doc, attempt, actions, refused)
        job = self.store.thread(job["id"])
        if job["state"] in FINAL | {"needs-you"}:
            return
        if not refused:
            self.store.set_state(job["id"], job["state"], job["reason"], invalid_batches=0)
            return
        # Refused messages count as a refused batch would, so a lead that keeps sending them stops.
        count = job["invalid_batches"] + 1
        text = "; ".join(f"message to {r['to']} refused: {r['error']}" for r in refused)
        if count >= self.e.cfg.limit("invalid_batches"):
            return self._needs_you(job, f"the lead's plan was refused {count} times: {text[:300]}")
        self.store.set_state(job["id"], job["state"], job["reason"], invalid_batches=count)

    def _refused_batch(self, job, text):
        count = job["invalid_batches"] + 1
        if count >= self.e.cfg.limit("invalid_batches"):
            return self._needs_you(job, f"the lead's plan was refused {count} times: {text[:300]}")
        self.store.add_checkpoint(job["id"], f"rejected: {text[:1500]}")
        self.store.set_state(job["id"], job["state"], f"the lead's plan was refused: {text[:300]}",
                             invalid_batches=count)

    def _readable(self, job):
        """Repositories the lead may read: ones that exist and, for an API client's job, are in its scope."""
        if not job["api_client"]:
            return self.e.git.repo_exists
        client = next((c for c in self.e.cfg.api_clients if c.name == job["api_client"]), None)
        return lambda repo: client is not None and client.may_use_repo(repo) and self.e.git.repo_exists(repo)

    def _apply(self, job, team, settings_doc, attempt, actions, refused=None):
        """Apply a validated batch in order; message actions the store refuses go to *refused*."""
        refused = [] if refused is None else refused
        for index, action in enumerate(actions):
            job = self.store.thread(job["id"])
            if job["state"] in FINAL | {"needs-you"}:
                return  # an earlier action closed the job; the rest of the batch must not reopen it
            if "say" in action:
                self._say(job, action["say"], attempt["id"])
            elif "ask_repo" in action:
                self._say(job, f"Please add {action['ask_repo']} to this job (Change team): {action['why']}",
                          attempt["id"])
            elif "read_repos" in action:
                current = json.loads(job["readable_repos_json"] or "[]")
                wanted = current + [r for r in action["read_repos"] if r not in current]
                self.store.set_state(job["id"], job["state"], "", readable_repos_json=json.dumps(wanted))
                self.store.add_checkpoint(job["id"], "read-repos-ready")
                dropped = [next(iter(rest)) for rest in actions[index + 1:]]
                if dropped:  # the next run, which read-repos-ready starts anyway, is told what to send again
                    self.store.add_checkpoint(job["id"], "read-repos-dropped: not applied after read_repos, send"
                                                         f" again if still wanted: {', '.join(dropped)}")
                return  # the rest of the batch waits for the lead's next run
            elif "add_pieces" in action:
                epic = self.store.active_epic(job["id"]) if job["epic_mode"] else None
                added = [dict(p, epic_id=epic["epic_id"] if epic else "") for p in action["add_pieces"]]
                self.store.add_pieces(job["id"], added)
                self._mirror_pieces(job, action["add_pieces"])
            elif "plan_epics" in action:
                self.store.add_epics(job["id"], action["plan_epics"])
                self.store.update_epic(job["id"], action["plan_epics"][0]["id"], "active")
                self._mirror_epics(job)
                self._say(job, f"Planned {len(action['plan_epics'])} epics; starting {action['plan_epics'][0]['title']}.",
                          attempt["id"])
            elif "reassign" in action:
                for pid, agent in action["reassign"].items():
                    self._supersede_paused(job, pid, f"reassigned to {agent}")
                    self._close_open_pull(job, self.store.piece(job["id"], pid),
                                          f"Reassigned to {agent} by the team lead; the piece is rebuilt.")
                    self.store.update_piece(job["id"], pid, builder=agent, state="pending", note="", failures=0,
                                            review_rounds=0, rebases=0, commit_sha="", checkout="",
                                            pr_number=None, pr_url="", last_failure="")
            elif "cancel_pieces" in action:
                for pid in action["cancel_pieces"]:
                    self._cancel_piece(job, pid, action["why"])
            elif "message" in action:
                refusal = self._lead_message(job, attempt, action["message"])
                if refusal:
                    refused.append(refusal)
            elif "final_review" in action:
                self._start_final(self.store.thread(job["id"]), team, settings_doc)
            elif "done" in action:
                epic = self.store.active_epic(job["id"]) if job["epic_mode"] else None
                if epic:
                    try:
                        following = self.store.finish_epic(job["id"], epic["epic_id"])
                    except ValueError as exc:
                        self.store.add_checkpoint(job["id"], f"recheck epic approval: {exc}")
                        return
                    self._say(job, action["done"], attempt["id"])
                    if not following:
                        self._start_final(self.store.thread(job["id"]), team, settings_doc)
                    return
                try:
                    self.store.set_state(job["id"], "merged", "", require_review=True,
                                         completion_summary=action["done"][:2000], review_pull="pending",
                                         merged_at=now())
                except ValueError as exc:
                    self.store.add_checkpoint(job["id"], f"recheck final approval: {exc}")
                    return
                self.e._drop_wip_refs(self.store.thread(job["id"]))  # paused work is merged or moot now
                try:
                    self._open_review_pulls(self.store.thread(job["id"]))
                except Exception as exc:  # noqa: BLE001 - review PR can be retried after completion
                    self._review_pull_failed(self.store.thread(job["id"]), exc)
                try:
                    self._say(job, action["done"], attempt["id"])
                except Exception as exc:  # noqa: BLE001 - completion still winds down; event is best effort
                    self._log_once(job, f"completion message: {self.e._clean(exc, 300)}")
                self.store.record_team_outcome(job["id"], action["done"])
                self._wind_down(job, "the team job is done")
                return
        job = self.store.thread(job["id"])
        if job["state"] not in FINAL | {"needs-you"}:
            # A lead may submit the epic outline before its pieces. An accepted outline must
            # wake the lead to fill the new active epic; otherwise _settle parks an empty job.
            if any("plan_epics" in action for action in actions):
                epic = self.store.active_epic(job["id"])
                if (epic and not any(p["epic_id"] == epic["epic_id"]
                                     for p in self.store.pieces(job["id"]))
                        and not self.store.checkpoints(job["id"])
                        and not any("ask_repo" in action for action in actions)):
                    self.store.add_checkpoint(job["id"], "epic-start: plan pieces for the active epic")
            self._advance_pieces(job, team, settings_doc)

    def _lead_message(self, job, attempt, message):
        """Send the lead's message action as the run that wrote the batch, through the permission
        matrix and the job's limits, and return its refusal event, or None once sent. A limit
        validation cannot see (the pair counter, a repeat, a teammate taking the job's last
        messages meanwhile) refuses this message only: the rest of the batch goes on. The refusal
        is a fleet.message-refused event, which the next run's state lists as message_refusals,
        and a message-refused checkpoint wakes the lead for it, unless the previous batch had this
        same message refused: then it waits for the lead's next run, whatever starts it."""
        result = team_messages.send(self.store, self.e.cfg, job["id"], attempt["id"], message["to"],
                                    message["text"], urgent=message["urgent"])
        if result["ok"] or result["refused"] == "finished":  # a finished job has no next run
            return None
        stamp = now()
        event = {"id": f"message-refused-{attempt['id']}-{secrets.token_hex(4)}", "type": "fleet.message-refused",
                 "timestamp": stamp, "attempt": attempt["id"], "to": message["to"], "text": message["text"],
                 "refused": result["refused"], "error": result["error"]}
        previous = next((a for a in reversed(self._attempts(job, "lead"))
                         if a["id"] < attempt["id"] and a["status"] == "FINISHED"), None)
        repeated = previous is not None and any(
            (r["to"], r["text"]) == (message["to"], message["text"])
            for r in self.store.lead_message_refusals(job["id"], previous["id"]))
        self.store.add_events(job["id"], [event], role="lead")
        if not repeated:
            self.store.add_checkpoint(job["id"], f"message-refused:{message['to']}: {result['error']}"[:500])
        return event

    # -- pieces: pending -> building -> reviewing -> publishing -> awaiting-ci -> merged | stuck | cancelled
    def _advance_pieces(self, job, team, settings_doc):
        handlers = {"building": self._building, "reviewing": self._reviewing,
                    "publishing": self._publishing, "awaiting-ci": self._awaiting_ci}
        current = self.store.active_epic(job["id"]) if job["epic_mode"] else None
        for p in self.store.pieces(job["id"]):
            if job["epic_mode"] and (current is None or p["epic_id"] != current["epic_id"]):
                continue
            if p["state"] in handlers and handlers[p["state"]](job, p, team, settings_doc) is True:
                return True  # the job settled with a pull request for the owner
        if self._parked:
            return
        rows = self.store.pieces(job["id"])
        startable = self._startable(job, rows)
        parallel = team_rules.effective_parallel(team, settings_doc)
        # A paused piece waiting for a reset holds no slot; one whose usage is back keeps its place in line.
        working = [p for p in pieces.active(rows) if not self._piece_paused(job, p) or self._resume_ready(job, p)]
        free = parallel - len(working)
        for p in startable:
            if free <= 0:
                self._wait_for_piece_slot(job, p, team, settings_doc, p["builder"], team_full=True)
            elif self._start_build(job, p, team, settings_doc):
                free -= 1

    def _piece_paused(self, job, p):
        """Whether the piece's current worker waits for a usage reset (it holds no parallel slot)."""
        role = {"building": "builder", "reviewing": "piece-review"}.get(p["state"])
        prior = self._quota_prior(job, role, p["id"]) if role else None
        return prior is not None and prior["status"] == "usage-wait"

    def _resume_ready(self, job, p):
        """Whether the paused piece's usage has reset, so it resumes before a new piece starts."""
        role = {"building": "builder", "reviewing": "piece-review"}[p["state"]]
        agent = p["builder"] if role == "builder" else self._quota_prior(job, role, p["id"])["agent"]
        return self._usage_ready(job, self._quota_prior(job, role, p["id"]), agent)[0] is not None

    def _startable(self, job, rows):
        team = Store.team(job)
        current = self.store.active_epic(job["id"]) if job["epic_mode"] else None
        return [p for p in pieces.ready(rows, len(rows)) if p["builder"] in team["builders"]
                and (not job["epic_mode"] or current is not None and p["epic_id"] == current["epic_id"])
                and p["note"] != BUILDER_GONE]

    def _wait_for_piece_slot(self, job, p, team, settings_doc, agent_id, *, team_full=False):
        note = self.e.worker_wait(agent_id)
        if not note:
            parallel = team_rules.effective_parallel(team, settings_doc)
            if team_full or sum(bool(a["piece_id"]) for a in self.store.live_attempts(job["id"])) >= parallel:
                note = f"waiting for a free worker (team parallel piece limit {parallel})"
        if note and p["note"] != note:
            self.store.update_piece(job["id"], p["id"], note=note)
        return bool(note)

    def _start_build(self, job, p, team, settings_doc):
        if self._parked:
            return
        contact = self.e.cfg.contact(p["builder"])
        if contact is None or contact.archived or "direct" not in contact.modes or p["builder"] not in team["builders"]:
            if p["note"] != BUILDER_GONE:
                self.store.update_piece(job["id"], p["id"], note=BUILDER_GONE)
                self._wake(job, f"builder-removed:{p['builder']}:{p['id']}")
            return
        if self._wait_for_piece_slot(job, p, team, settings_doc, p["builder"]):
            return
        prior = self._quota_prior(job, "builder", p["id"])
        if prior is not None and prior["status"] == "usage-wait":
            provider, until = self._usage_ready(job, prior, p["builder"])
            if provider is None:
                note = self._usage_note(prior, until)
                if p["note"] != note:
                    self.store.update_piece(job["id"], p["id"], note=note)
                return
        else:
            provider, why = ("local", "") if prior else self.e.capacity.decide(contact)
        if provider is None:
            if p["note"] != f"waiting: {why}":
                self.store.update_piece(job["id"], p["id"], note=f"waiting: {why}")
            return
        settings = self._repo_settings(p["repo"])
        verify_repos = self._verify_repos(job, p, settings)
        branch = p["branch"] or f"team/{job['id']}-{p['id']}" + (f"-{p['rebases'] + 1}" if p["rebases"] else "")
        if p["checkout"] and p["commit_sha"]:
            # Changes requested: the builder continues from the reviewed commit.
            clone, source = p["checkout"], p["commit_sha"]
        else:
            self.e.git.ensure_branch(p["repo"], settings["integration_branch"])
            clone, source = self.e.git.clone_url(p["repo"]), settings["integration_branch"]
        latest = [r for r in self.store.reviews(job["id"]) if r["kind"] == "piece" and r["piece_id"] == p["id"]]
        notes = latest[-1]["notes"] if latest and latest[-1]["verdict"] == "changes" and p["review_rounds"] else []
        failure = p["last_failure"]
        merged = [m for m in self.store.pieces(job["id"]) if m["state"] == "merged"]
        earlier = self._attempts(job, "builder", p["id"])
        n = len(earlier) + 1
        carry = earlier[-1] if earlier and earlier[-1]["status"] in CARRY_STATUSES and earlier[-1]["starting_sha"] \
            and Path(earlier[-1]["workspace"]).is_dir() else None
        workdir = self.e.workspace_root / f"{job['id']}-{p['id']}-build{n}"
        attempt_id, problem = self._start(
            job, role="builder", piece_id=p["id"], agent=p["builder"], provider=provider,
            workdir=workdir, clone=clone, source=source,
            branch=branch, settings=settings, extra_repos=self._spec_read_repos(job, p, verify_repos),
            prompt=lambda: team_prompts.builder_prompt(
                request=job["instruction"], piece=p, merged=merged, verify_command=settings["verify_command"],
                notes=notes, previous_failure=failure, inbox=self.inbox, team_tools=self.team_tools,
                ci_commands=project.ci_commands(workdir), workspace=workdir,
                try_command=try_it.start_command(settings))
                   + ("\n\nRequired verification repositories are available under .fleet-repos/: "
                      + ", ".join(repo_dir(repo) for repo, _ in verify_repos) if verify_repos else "")
                  + self._spec_hint(job, p["repo"])
                  + (team_prompts.CARRIED_WORK if self.carried else ""),
            carry=carry)
        if attempt_id is None:
            if problem == capacity_gate.LOCAL_SLOT_WAIT:
                self.store.update_piece(job["id"], p["id"], note=f"waiting: {problem}")
                return
            if self.no_agent:
                reason = f"piece {p['id']} cannot start: {problem}; change the team or retry"
                self.store.update_piece(job["id"], p["id"], note=reason)
                return self._needs_you(job, reason)
            return self._piece_failed(job, p, f"launch failed: {problem}")
        starting = p["starting_sha"] or self.store.attempt(attempt_id)["starting_sha"]
        self.store.update_piece(job["id"], p["id"], state="building", branch=branch, note="",
                                starting_sha=starting, last_failure="")
        return True

    def _building(self, job, p, team, settings_doc):
        attempt = self._live(job, "builder", p["id"])
        if attempt is None:
            attempts = self._attempts(job, "builder", p["id"])
            previous = attempts[-1] if attempts else None
            # Attempt IDs are monotonic. A reviewer launched after this builder
            # means its output was already gated, even if both timestamps fall
            # in the same second. A newer builder has a larger ID and remains
            # eligible for gate retry after an upstream error.
            reviewed_after = bool(previous and any(
                r["id"] > previous["id"] for r in self._attempts(job, "piece-review", p["id"])))
            if (previous is None or previous["status"] != "FINISHED" or not previous["finished_at"]
                    or reviewed_after):
                self._start_build(job, p, team, settings_doc)  # a restart before launch, or no capacity yet
                return
            # Gitea settings or the publication gate may have failed after the
            # worker finished. Reuse its frozen checkout on the next tick.
            attempt = previous
        else:
            if self._resume_interrupted(job, attempt):
                return
            status = self._worker_status(attempt)
            if not status:
                return
            switched = self.e.finish_worker(job, attempt, status, fallback_agent=p["builder"])
            if switched:
                self.store.update_piece(job["id"], p["id"], note="frontier usage exhausted; continuing builder locally")
                return
            if status != "FINISHED":
                paused = self._usage_pause(job, self.store.attempt(attempt["id"]), "the builder")
                if paused == "":
                    self._start_build(job, self.store.piece(job["id"], p["id"]), team, settings_doc)
                    return
                if paused:
                    reason = f"piece {p['id']}: {paused}; retry to continue"
                    self.store.update_piece(job["id"], p["id"], note=reason)
                    return self._needs_you(job, reason)
                detail = self._ended(job, attempt, status, "the builder")
                self.store.update_attempt(attempt["id"], detail=detail)
                return self._piece_failed(job, p, detail)
        settings = self._repo_settings(p["repo"])
        verify_repos = self._verify_repos(job, p, settings)
        trusted = Path(attempt["workspace"] + "-controller")
        clone = p["checkout"] if p["checkout"] and p["commit_sha"] else self.e.git.clone_url(p["repo"])
        gate_kwargs = {"verify_repos": [(repo_dir(repo), self.e.git.clone_url(repo), source)
                                        for repo, source in verify_repos]} if verify_repos else {}
        gated = self.e.gate(attempt, trusted, clone, settings, base.extract_assumptions, **gate_kwargs)
        if gated.pending:
            if p["note"] != base.VERIFYING:
                self.store.update_piece(job["id"], p["id"], note=base.VERIFYING)
            return
        if gated.no_change:
            done, why = plan.read_bead_note(gated.candidate.workspace if gated.candidate else trusted)
            if not done:
                return self._piece_failed(job, p, gated.reason)
            if p["commit_sha"]:
                # A rebuild that changes nothing disputes the review: the reviewed commit goes back for review.
                self.store.update_piece(job["id"], p["id"], state="reviewing", failures=0)
                return self._start_review(job, self.store.piece(job["id"], p["id"]), team, settings_doc,
                                          note=f"the builder disputes the review: {why or 'no reason given'}")
            # Not progress: no pull request merged, so the lead's run count goes on (only _merged resets it).
            self.store.update_piece(job["id"], p["id"], state="merged", note=why or "done already")
            self._wake(job, f"piece-merged:{p['id']}")
            return
        if gated.reason:
            return self._piece_failed(job, p, gated.reason)
        # The builder's proof, its Tried it record among it, kept outside the commit (vap-faqc).
        evidence.capture_worker(Path(attempt["workspace"]), base.worker_evidence_path(trusted))
        sha = recovery.commit(gated.candidate, f"{base.neutralize(p['title'])} (fleet {job['id']} {p['id']})")
        base._write_private(base.pr_body_path(trusted), piece_pr_body(
            job, p, gated.consumed or "", try_it.read(base.worker_evidence_path(trusted))))
        # failures now counts this round's failed reviewers.
        self.store.update_piece(job["id"], p["id"], state="reviewing", commit_sha=sha, checkout=str(trusted),
                                failures=0, note="")
        self._start_review(job, self.store.piece(job["id"], p["id"]), team, settings_doc)

    def _piece_failed(self, job, p, reason):
        if p["failures"] < 1:
            self.store.update_piece(job["id"], p["id"], state="pending", failures=p["failures"] + 1,
                                    note=f"retrying: {reason[:500]}", last_failure=reason[:500])
        else:
            self._stuck(job, p, reason)

    def _forget_conflict(self, job, p):
        self.e._unmergeable.pop(f"{job['id']}/{p['id']}", None)  # keyed like _awaiting_ci's conflict checks

    def _stuck(self, job, p, reason):
        self._forget_conflict(job, p)
        self._close_open_pull(job, p, f"Vapula piece {p['id']} of job {job['id']} is stuck: {reason}")
        self.store.update_piece(job["id"], p["id"], state="stuck", note=reason[:1000])
        self._wake(job, f"piece-stuck:{p['id']}")

    def _start_review(self, job, p, team, settings_doc, note=""):
        if self._parked:
            return
        reviewer = team["piece_reviewer"]
        builder_models = self._builder_models(job, p["id"])
        same_model = ""  # set when the review runs on the builder's own model
        quota_prior = self._quota_prior(job, "piece-review", p["id"])
        if (quota_prior is not None and quota_prior["status"] == "usage-wait"
                and quota_prior["starting_sha"] != p["commit_sha"]):
            # It paused reviewing an older commit: its verdict must not land on this one.
            self.store.update_attempt(quota_prior["id"], status="superseded",
                                      detail="the piece changed while the review waited")
            quota_prior = None
        if quota_prior is not None and quota_prior["status"] == "usage-wait":
            reviewer = quota_prior["agent"] or reviewer  # the same reviewer, back on its own provider
            provider, until = self._usage_ready(job, quota_prior, reviewer)
            if provider is None:
                note = self._usage_note(quota_prior, until)
                if p["note"] != note:
                    self.store.update_piece(job["id"], p["id"], note=note)
                return
            chosen = self._engine(reviewer, provider)
            if chosen is None:
                reason = (f"piece {p['id']} cannot resume its review: {agent_label(settings_doc, reviewer)} has "
                          f"no engine for {provider}; change the team or retry")
                self.store.update_piece(job["id"], p["id"], note=reason)
                return self._needs_you(job, reason)
            if chosen.model in builder_models:
                same_model = chosen.model
            note = f"resuming review as {agent_label(settings_doc, reviewer)} after the usage reset"
        elif quota_prior is not None:
            reviewer = quota_prior["agent"] or reviewer
            # The same test as a swap's: an archived agent, or one that takes no direct tasks, never resumes.
            chosen = self._local_engine(settings_doc, reviewer)
            if chosen is not None and chosen.model in builder_models:
                same_model = chosen.model  # the chosen reviewer resumes; a shared model is only noted
            elif chosen is None:
                # Another agent resumes only when the chosen one cannot run locally at all.
                swap = self._independent_reviewer(builder_models, settings_doc)
                if swap is not None:
                    substitute, chosen = swap
                    reviewer = substitute.id
                else:
                    reason = (f"piece {p['id']} cannot continue its review locally: "
                              f"{agent_label(settings_doc, reviewer)} is archived, takes no direct tasks or has "
                              "no local model, and no other agent can review; change the team or retry")
                    self.store.update_piece(job["id"], p["id"], note=reason)
                    return self._needs_you(job, reason)
            provider = chosen.provider
            note = f"continuing review as {agent_label(settings_doc, reviewer)} on local model {chosen.model}"
        elif p["failures"]:
            previous = self._attempts(job, "piece-review", p["id"])[-1]
            replacement = team["final_reviewer"]
            candidates = []  # (agent, provider, engine, model): reviewers other than the one that failed
            same_reviewer_retry = False
            if replacement not in (reviewer, p["builder"]):
                other_provider, _ = self.e.capacity.decide(self.e.cfg.contact(replacement))
                if other_provider is not None:
                    other_engine = self._engine(replacement, other_provider)
                    # No engine, no candidate: a review never runs on a runtime default model.
                    if other_engine is not None and \
                            (other_provider, other_engine.model) != (previous["provider"], previous["model"]):
                        candidates.append((replacement, other_provider, other_engine, other_engine.model))
            if not candidates and previous["model"] not in builder_models:
                # The failed reviewer was the only one: once, the builder's own local agent reviews.
                built = self._attempts(job, "builder", p["id"])[-1]
                own = (self._local_engine(settings_doc, built["agent"])
                       if built["provider"] in fleet_settings.LOCAL_PROVIDERS else None)
                if own is not None and own.model != previous["model"]:
                    candidates.append((built["agent"], own.provider, own, own.model))
            if not candidates and previous["status"] == "TIMED_OUT" \
                    and previous["provider"] in fleet_settings.LOCAL_PROVIDERS:
                # A transient local-model stall need not strand a verified piece. Repeat only once,
                # with the same visible agent/model and the unchanged reviewed commit. The next
                # failure reaches _reviewer_failed's terminal path; it never publishes unreviewed work.
                own = self._local_engine(settings_doc, previous["agent"])
                if own is not None and own.model == previous["model"]:
                    candidates.append((previous["agent"], own.provider, own, own.model))
                    same_reviewer_retry = True
            # Prefer a model outside the builder's; the builder's own model reviews when it is all there is.
            pick = next((c for c in candidates if c[3] not in builder_models), candidates[0] if candidates else None)
            provider = chosen = None
            if pick is not None:
                reviewer, provider, chosen, picked_model = pick
                if picked_model in builder_models:
                    same_model = picked_model
            if provider is None:
                failure = "timed out" if previous["status"] == "TIMED_OUT" else "failed"
                reason = (f"piece {p['id']} reviewer {failure}; no other reviewer is available to replace it; "
                          "change the team or Retry")
                self.store.update_piece(job["id"], p["id"], note=reason)
                return self._needs_you(job, reason)
            if same_reviewer_retry:
                note = (f"retrying timed-out review once with {agent_label(settings_doc, reviewer)} "
                        f"on {chosen.model}; no alternate reviewer is available")
            else:
                note = (f"retrying review with {agent_label(settings_doc, reviewer)} "
                        f"on {chosen.model} after reviewer failure")
        else:
            provider, why = self.e.capacity.decide(self.e.cfg.contact(reviewer))
            if provider is None:
                if p["note"] != f"waiting for the reviewer: {why}":
                    self.store.update_piece(job["id"], p["id"], note=f"waiting for the reviewer: {why}")
                return
            chosen = self._engine(reviewer, provider)
            if chosen is None:
                reason = (f"piece {p['id']} cannot be reviewed: {agent_label(settings_doc, reviewer)} has no "
                          f"engine for {provider}, and no review runs on a model without an agent; "
                          "change the team or retry")
                self.store.update_piece(job["id"], p["id"], note=reason)
                return self._needs_you(job, reason)
            # The owner's chosen reviewer always reviews (vap-28n9); a shared model is only noted.
            if chosen.model in builder_models:
                same_model = chosen.model
        if self._wait_for_piece_slot(job, p, team, settings_doc, reviewer):
            return
        settings = self._repo_settings(p["repo"])
        n = len(self._attempts(job, "piece-review", p["id"])) + 1
        detail, notice = "", None
        if same_model:
            # Recorded before the worker spawns, so a later failure cannot leave the review unrecorded.
            detail = same_model_note(same_model, agent_label(settings_doc, reviewer))
            note = f"{note}; {detail}" if note else detail
            self.store.update_piece(job["id"], p["id"], note=note)
            # _start stores it right after the attempt, so the timeline names this attempt's agent.
            notice = {"id": f"same-model-review-{p['id']}-{n}", "timestamp": now(), "type": "tool_call",
                      "tool": NOTICE_TOOL, "status": "noted", "args": {"model": same_model, "agent": reviewer},
                      "output": f"Piece {p['id']} is {detail}."}
        changed = recovery.changed_files(p["checkout"], p["starting_sha"], p["commit_sha"])
        # Data contracts (vap-vzse) from the piece's base, the integration commit it branched from,
        # read in the controller's checkout, never the candidate's .fleet.json.
        contracts = (publication_review.contracts_for(p["checkout"], p["starting_sha"], p["commit_sha"])
                     if p["starting_sha"] and p["commit_sha"] else {"prompt": "", "summary": ""})
        attempt_id, problem = self._start(
            job, role="piece-review", piece_id=p["id"], agent=reviewer, provider=provider, detail=detail,
            notice=notice,
            resolved=chosen, workdir=self.e.workspace_root / f"{job['id']}-{p['id']}-review{n}",
            clone=p["checkout"], source=p["commit_sha"], branch=p["branch"],
            settings=self._budget(settings, provider), read_only=True, writable=(review.PIECE_FILE,),
            extra_repos=self._spec_read_repos(job, p, []),
            prompt=lambda: team_prompts.piece_review_prompt(request=job["instruction"], piece=p,
                                                            starting_sha=p["starting_sha"], lead_note="",
                                                            changed=changed, inbox=self.inbox,
                                                            team_tools=self.team_tools,
                                                            builder_unread=self.store.unread_messages(
                                                                job["id"], "builder", p["id"]),
                                                            contracts=contracts["prompt"],
                                                            tried_it=try_it.read(base.worker_evidence_path(
                                                                p["checkout"])) if p["checkout"] else "")
                          + self._spec_hint(job, p["repo"]))
        if attempt_id is None:
            if problem == capacity_gate.LOCAL_SLOT_WAIT:
                self.store.update_piece(job["id"], p["id"], note=f"waiting for the reviewer: {problem}")
                return
            if self.no_agent:
                reason = f"piece {p['id']} review cannot start: {problem}; change the team or retry"
                self.store.update_piece(job["id"], p["id"], note=reason)
                return self._needs_you(job, reason)
            return self._reviewer_failed(job, p, team, settings_doc, f"the reviewer could not start: {problem}",
                                         chosen.model)
        if contracts["summary"]:
            self.store.update_attempt(attempt_id, review_contracts=json.dumps({p["repo"]: contracts["summary"]}))
        if p["note"] != note and not same_model:
            self.store.update_piece(job["id"], p["id"], note=note)

    def _reviewing(self, job, p, team, settings_doc):
        attempt = self._live(job, "piece-review", p["id"])
        if attempt is None:
            return self._start_review(job, p, team, settings_doc)
        if self._resume_interrupted(job, attempt):
            return
        status = self._worker_status(attempt)
        if not status:
            return
        switched = self.e.finish_worker(job, attempt, status,
                                        fallback_agent=attempt["agent"] or team["piece_reviewer"])
        if switched:
            self.store.update_piece(job["id"], p["id"], note="frontier usage exhausted; continuing review locally")
            return
        if status != "FINISHED":
            paused = self._usage_pause(job, self.store.attempt(attempt["id"]), "the reviewer")
            if paused == "":
                self._review_progress.pop(attempt["id"], None)
                return self._start_review(job, self.store.piece(job["id"], p["id"]), team, settings_doc)
            if paused:
                reason = f"piece {p['id']}: {paused}; retry to continue"
                self.store.update_piece(job["id"], p["id"], note=reason)
                return self._needs_you(job, reason)
        verdict, problem = (review.read_verdict(attempt["workspace"], "piece",
                                                self._final_assistant_text(attempt)) if status == "FINISHED"
                            else (None, self._ended(job, attempt, status, "the reviewer")))
        self._review_progress.pop(attempt["id"], None)
        if verdict is None:
            self.store.update_attempt(attempt["id"], detail=problem)
            return self._reviewer_failed(job, p, team, settings_doc, problem, attempt["model"])
        round_ = p["review_rounds"] + 1
        self.store.add_review(job["id"], p["id"], "piece", round_, attempt["agent"] or team["piece_reviewer"],
                              attempt["model"],
                              verdict["verdict"], verdict["notes"],
                              risk=verdict["risk"], risk_reasons=verdict["risk_reasons"])
        if verdict["verdict"] == "approve":
            self.store.update_piece(job["id"], p["id"], state="publishing", failures=0, note="")
            return self._publishing(job, self.store.piece(job["id"], p["id"]), team, settings_doc)
        if round_ >= self.e.cfg.limit("review_rounds"):
            return self._stuck(job, p, f"the reviewer still asked for changes after {round_} rounds")
        self.store.update_piece(job["id"], p["id"], state="building", review_rounds=round_, failures=0, note="")
        self._start_build(job, self.store.piece(job["id"], p["id"]), team, settings_doc)

    def _reviewer_failed(self, job, p, team, settings_doc, problem, model):
        """Retry once with another reviewer, or the same local reviewer after a timeout."""
        if p["failures"] < 1:
            self.store.update_piece(job["id"], p["id"], failures=p["failures"] + 1)
            return self._start_review(job, self.store.piece(job["id"], p["id"]), team, settings_doc)
        reason = f"piece {p['id']} review failed twice: {problem[:500]}; change the team or retry"
        self.store.update_piece(job["id"], p["id"], failures=p["failures"] + 1, note=reason)
        self._needs_you(job, reason)

    def _publishing(self, job, p, team, settings_doc):
        """Push the reviewed commit and open its pull request; both steps are idempotent."""
        settings = self._repo_settings(p["repo"])
        trusted = Path(p["checkout"])
        # A rebuilt piece's checkout was cloned from the previous round's, so its origin is not Gitea.
        # The verified commit by SHA, so the branch tip after this push is exactly commit_sha.
        if not p["commit_sha"]:
            raise RuntimeError(f"piece {p['id']} has no verified commit to publish")
        recovery.push(trusted, p["branch"], token=self.e.token, remote_url=self.e.git.clone_url(p["repo"]),
                      sha=p["commit_sha"])
        body = (base.read_bookkeeping(trusted, base.pr_body_path(trusted), base.PR_BODY)
                or piece_pr_body(job, p, ""))
        latest = next((r for r in reversed(self.store.reviews(job["id"]))
                       if r["kind"] == "piece" and r["piece_id"] == p["id"]), None)
        risk = latest["risk"] if latest else "high"
        if not body.startswith("**Risk: "):
            body = f"**Risk: {risk}**\n\n" + body
        contracts = self._review_contracts(job, "piece-review", p["repo"], p["id"],
                                           lambda a: a["starting_sha"] == p["commit_sha"])
        body = self._with_contracts(body, contracts)
        checklist = publication_review.unverified_checklist(latest["notes"] if latest else ())
        if checklist and checklist not in body:
            body = body.rstrip() + "\n\n" + checklist
        if RISK_PENDING not in body:
            body = body.rstrip() + "\n\n" + RISK_PENDING
        pull = self.e.git.open_pull(p["repo"], head=p["branch"], base=settings["integration_branch"],
                                    title=f"{base.neutralize(p['title'])} (fleet {job['id']} {p['id']})", body=body)
        existing_body = pull.get("body")
        if isinstance(existing_body, str):
            remaining = (existing_body.split("\n\n", 1)[1]
                         if existing_body.startswith("**Risk: ") and "\n\n" in existing_body
                         else existing_body)
            updated_body = self._with_contracts(f"**Risk: {risk}**\n\n" + remaining, contracts)
            if checklist and checklist not in updated_body:
                updated_body = updated_body.rstrip() + "\n\n" + checklist
            if RISK_PENDING not in updated_body:
                updated_body = updated_body.rstrip() + "\n\n" + RISK_PENDING
            if updated_body != existing_body:
                self.e.git.request(f"/repos/{p['repo']}/pulls/{pull['number']}", "PATCH",
                                   {"body": updated_body})
        self.e.git.set_risk_label(p["repo"], pull["number"], risk)
        if checklist:
            self.e.git.add_label(p["repo"], pull["number"], review.OWNER_CHECK_LABEL)
        builder = (self._attempts(job, "builder", p["id"]) or [{}])[-1]
        try:
            self.store.note_fleet_pull(p["repo"], pull["number"], source="vapula-team",
                                       work_ref=f"{job['id']} {p['id']}", risk=risk,
                                       tier=track_record.fleet_tier(builder.get("provider")),
                                       model=builder.get("model") or "", agent=builder.get("agent") or "",
                                       fleet_sha=p["commit_sha"])
        except Exception as exc:  # noqa: BLE001 - bookkeeping never holds back a published pull request
            print(f"vapula: {job['id']} {p['id']} track record note failed: {self.e._clean(exc)}", file=sys.stderr)
        url = pull.get("html_url") or ""
        self.store.update_piece(job["id"], p["id"], state="awaiting-ci", pr_number=pull["number"], pr_url=url)
        self.store.record_pull(job["id"], 0, pull["number"], url, repo=p["repo"])

    def _review_contracts(self, job, role, repo, piece_id="", reviewed=lambda attempt: True):
        """The PR line naming the data contracts the newest *reviewed* review attempt checked in *repo*."""
        for attempt in reversed(self._attempts(job, role, piece_id)):
            if reviewed(attempt):
                try:
                    found = json.loads(attempt.get("review_contracts") or "{}")
                except ValueError:
                    return ""
                return publication_review.contracts_line(found.get(repo) or "")
        return ""

    @staticmethod
    def _with_contracts(body, line):
        """*body* with the contracts *line* before the risk marker, once, and no earlier review's line."""
        kept, skip_blank = [], False
        for text in body.split("\n"):
            if publication_review.is_contracts_line(text) and text != line:
                skip_blank = True  # the paragraph break _with_contracts put after it goes too
                continue
            if not (skip_blank and not text):
                kept.append(text)
            skip_blank = False
        body = "\n".join(kept)
        if not line or line in body:
            return body
        if RISK_PENDING in body:
            head, tail = body.split(RISK_PENDING, 1)
            return head.rstrip() + "\n\n" + line + "\n\n" + RISK_PENDING + tail
        return body.rstrip() + "\n\n" + line

    def _awaiting_ci(self, job, p, team, settings_doc):
        repo, number = p["repo"], p["pr_number"]
        pull = self.e.git.pull(repo, number)
        if pull.get("merged"):
            return self._merged(job, p)  # the scanner may merge green bot PRs first
        if pull.get("state") == "closed":
            return self._stuck(job, p, f"pull request #{number} was closed unmerged")
        head = (pull.get("head") or {}).get("sha")
        state = self.e.git.check_state(repo, head)
        if state == "red":
            if head and self._changed_outside(p, head):
                return self._outside_change(job, p, team, settings_doc, number, head)
            return self._stuck(job, p, f"CI failed on pull request #{number}")
        if state == "none":
            if head and not self._has_ci(job, p, head):
                return self._fleet_verify(job, p, number, head)
            created = base.datetime.fromisoformat(pull["created_at"].replace("Z", "+00:00")).timestamp()
            if self.e.clock() - created > base.NO_CHECKS_SECONDS:
                why = f"no CI checks reported on pull request #{number} after 30 minutes"
                if head:  # _has_ci answered: a workflow exists, yet nothing reported (Actions off, a filter)
                    why += ": the repo has a workflow file but no CI ran for this commit"
                self._stuck(job, p, why)
            return
        if state != "green":
            return
        if self._unverified_for_piece(job, p["id"]):
            self.e.git.add_label(repo, number, review.OWNER_CHECK_LABEL)
            return self._finish_for_owner(job, p, "review flagged unverified mechanism(s) for owner check")
        key = {"id": f"{job['id']}/{p['id']}"}  # Engine._unmergeable is keyed by thread id; pieces share one
        if pull.get("mergeable") is False:
            try:
                self.e.git.require_merge_authority(repo)
            except merge.MergeDenied as exc:
                return self._finish_for_owner(job, p, exc)
            except merge.AuthorityUnreadable as exc:
                self._log_once(job, f"piece {p['id']}: merge deferred ({exc})")
                return
            if not self.e._conflict_confirmed(key, head):
                return
            self.e._unmergeable.pop(key["id"], None)
            if p["rebases"] >= 1:
                return self._stuck(job, p, f"pull request #{number} conflicted again after a rebuild")
            return self._rebuild(job, p, team, settings_doc, f"Conflicts with {repo}'s integration branch; "
                                               f"Vapula rebuilds piece {p['id']} of job {job['id']}.",
                                 "rebuilding on the new integration after a merge conflict")
        self.e._unmergeable.pop(key["id"], None)
        held_head, refused = self._merge_refusals.get((job["id"], p["id"]), ("", 0))
        if held_head == head and refused >= MERGE_CONFLICTS:
            return  # refused MERGE_CONFLICTS times on this head: the job waits for its owner
        try:
            # Pinned to the head whose checks were just read: a push since then makes Gitea refuse (409).
            self.e.git.merge(repo, number, head=head)
        except merge.MergeDenied as exc:
            return self._finish_for_owner(job, p, exc, head=head)
        except merge.AuthorityUnreadable as exc:
            self._log_once(job, f"piece {p['id']}: merge deferred ({exc})")
            return
        except Exception as exc:  # noqa: BLE001 - only a 409 is examined; anything else raises as before
            if getattr(exc, "status", None) != 409:
                raise
            return self._merge_conflict(job, p, number, head, exc)
        self._merge_refusals.pop((job["id"], p["id"]), None)
        self._merged(job, p)

    def _finish_for_owner(self, job, piece, reason, head=""):
        repo, number = piece["repo"], piece["pr_number"]
        fallback = (self.e.git.pull_url(repo, number) if hasattr(self.e.git, "pull_url")
                    else f"{self.e.git.base}/{repo}/pulls/{number}")
        url = piece["pr_url"] or fallback
        try:
            self.store.queue_owner_merge_pr(repo, number, url, str(reason), head=head, at=self.e.clock())
        except approvals.ApprovalError as exc:
            self._log_once(job, f"piece {piece['id']}: owner Inbox handoff deferred ({exc})")
            return False
        notice = merge.owner_notice(url, reason)
        self._review_event(job, f"owner-merge:{repo}:{number}", notice)
        self.store.set_state(job["id"], "done", notice)
        self.e._drop_wip_refs(job)
        return True

    def _merge_conflict(self, job, p, number, head, exc):
        """A merge 409. Gitea 1.27 answers 409 for a moved head ("head out of date"), a base that
        moved during the merge, merge or rebase conflicts, unrelated histories and a rejected push.
        A moved head is waited out; the rest repeat on an unchanged head and, after MERGE_CONFLICTS,
        the job needs you."""
        try:
            current = ((self.e.git.pull(p["repo"], number) or {}).get("head") or {}).get("sha")
        except Exception as exc2:  # noqa: BLE001 - unknown head: nothing counts, the next tick looks again
            self._log_once(job, f"piece {p['id']}: re-reading pull request #{number} after a 409: "
                                f"{self.e._clean(exc2, 200)}")
            return
        key = (job["id"], p["id"])
        if current != head:
            self._merge_refusals.pop(key, None)
            note = f"pull request #{number} changed while merging; checking its new head"
            if p["note"] != note:
                self.store.update_piece(job["id"], p["id"], note=note)
            return
        seen_head, count = self._merge_refusals.get(key, (head, 0))
        count = count + 1 if seen_head == head else 1
        detail = self.e._clean(exc, 300)
        if count < MERGE_CONFLICTS:
            self._merge_refusals[key] = (head, count)
            note = f"Gitea refused to merge pull request #{number} ({count}/{MERGE_CONFLICTS}): {detail}"
            self.store.update_piece(job["id"], p["id"], note=note)
            return
        self._merge_refusals[key] = (head, count)  # held: no merge is tried until the owner retries (_resume)
        note = f"Gitea refused to merge pull request #{number} {count} times: {detail}"
        self.store.update_piece(job["id"], p["id"], note=note)
        self._needs_you(job, f"piece {p['id']}: {note}; fix it in Gitea, then retry")

    def _rebuild(self, job, p, team, settings_doc, comment, note, last_failure=""):
        """Close the piece's pull request and build it afresh from the integration branch."""
        self.e.git.close_pull(p["repo"], p["pr_number"], comment)
        self.store.record_pull(job["id"], 0, p["pr_number"], p["pr_url"], state="closed", repo=p["repo"])
        # An empty branch makes _start_build derive a fresh one, so the closed PR's branch is never reused.
        self.store.update_piece(job["id"], p["id"], state="building", rebases=p["rebases"] + 1, branch="",
                                commit_sha="", checkout="", starting_sha="", pr_number=None, pr_url="",
                                review_rounds=0, failures=0, note=note, last_failure=last_failure)
        self._start_build(job, self.store.piece(job["id"], p["id"]), team, settings_doc)

    @staticmethod
    def _changed_outside(p, head):
        """The piece is held on a head the fleet did not push (its note names that head)."""
        return head != p["commit_sha"] and p["note"].startswith(OUTSIDE_NOTE) and head[:12] in p["note"]

    def _outside_change(self, job, p, team, settings_doc, number, head):
        """A no-CI piece whose branch changed outside the fleet waits for the owner; a retry rebuilds it."""
        if self._parked or self.store.thread(job["id"])["state"] == "needs-you":
            return
        self._rebuild(job, p, team, settings_doc, f"The branch of piece {p['id']} changed outside Vapula, so the "
                                    f"fleet never verified its head; the owner retried and the piece is rebuilt.",
                      "rebuilding: the branch changed outside the fleet",
                      last_failure=f"pull request #{number}'s branch changed outside the fleet (head {head[:12]}); "
                                   f"it was rebuilt from the integration branch")

    def _has_ci(self, job, p, head):
        """Whether Gitea Actions would check this pull request: a workflow on the integration branch or
        in the head commit (a piece may add one). The integration answer is cached per job and repo
        until a piece merges there or CI_RECHECK_SECONDS pass; a head's answer never changes."""
        repo = p["repo"]
        key = (job["id"], repo)
        cached = self._integration_ci.get(key)
        if cached is None or self.e.clock() - cached[1] > CI_RECHECK_SECONDS:
            branch = self._repo_settings(repo)["integration_branch"]
            cached = (bool(self.e.git.has_workflows(repo, branch)), self.e.clock())
            self._integration_ci[key] = cached
        if cached[0]:
            return True
        if (repo, head) not in self._head_ci:
            self._head_ci[(repo, head)] = bool(self.e.git.has_workflows(repo, head))
        return self._head_ci[(repo, head)]

    def _fleet_verify(self, job, p, number, head):
        """Post the fleet/verify status on a pull request head in a repository without CI.

        Success only when the head is the commit the controller's own verify_command passed:
        _building sets commit_sha only after the gate's verification of exactly that tree, a rebuild
        clears it, and _publishing pushes that SHA itself. Any other head came from outside the fleet
        (a person's push or Update branch): it gets a failure and the job waits for its owner.
        A refused post is retried after STATUS_RETRY_SECONDS; after STATUS_REFUSALS the job needs you.
        """
        retry_key = (job["id"], p["id"], head)
        if self.e.clock() < self._status_retry.get(retry_key, 0):
            return
        command = self._repo_settings(p["repo"])["verify_command"]
        if head == p["commit_sha"]:
            state, description = "success", f"{command} passed on this commit"
            text = (f"{p['repo']} has no CI workflow (.gitea/workflows or .github/workflows), so the fleet "
                    f"posted its own {FLEET_VERIFY_CONTEXT} check on pull request #{number}: success, because "
                    f"`{command}` passed on {head[:12]} when the controller verified this piece.")
        else:
            state, description = "failure", "the fleet did not verify this commit"
            text = (f"{p['repo']} has no CI workflow (.gitea/workflows or .github/workflows), so the fleet "
                    f"posted its own {FLEET_VERIFY_CONTEXT} check on pull request #{number}: failure, because "
                    f"its head {head[:12]} is not the commit the controller verified "
                    f"({(p['commit_sha'] or 'none')[:12]}).")
        try:
            self.e.git.create_status(p["repo"], head, state, FLEET_VERIFY_CONTEXT, description)
        except Exception as exc:  # noqa: BLE001 - shown on the piece, retried, then the job needs you
            refusals = self._status_refusals.get(retry_key, 0) + 1
            note = (f"could not post {FLEET_VERIFY_CONTEXT} on pull request #{number} "
                    f"({refusals}/{STATUS_REFUSALS}): {self.e._clean(exc, 300)}")
            self.store.update_piece(job["id"], p["id"], note=note)
            if refusals >= STATUS_REFUSALS:
                self._status_refusals.pop(retry_key, None)
                self._status_retry[retry_key] = float("inf")  # held until the owner retries (_resume)
                self._needs_you(job, f"piece {p['id']}: {note}; give the bot write access to "
                                     f"{p['repo']}'s commit statuses, then retry")
                return
            self._status_refusals[retry_key] = refusals
            self._status_retry[retry_key] = self.e.clock() + STATUS_RETRY_SECONDS
            return
        self._status_retry.pop(retry_key, None)
        self._status_refusals.pop(retry_key, None)
        self.store.add_events(job["id"], [{
            "id": f"fleet-verify-{p['id']}-{head}", "timestamp": now(), "type": "tool_call",
            "tool": FLEET_VERIFY_NOTICE, "status": "noted",
            "args": {"context": FLEET_VERIFY_CONTEXT, "state": state, "sha": head, "pull": number},
            "output": text}], piece_id=p["id"], role="builder")
        if state == "failure":
            note = (f"{OUTSIDE_NOTE}; not verified: pull request #{number}'s head {head[:12]} is not the commit "
                    f"the fleet verified ({(p['commit_sha'] or 'none')[:12]}), and {p['repo']} has no CI")
            self.store.update_piece(job["id"], p["id"], note=note)
            self._needs_you(job, f"piece {p['id']}: {note}; retry to rebuild the piece from the integration branch")
            return
        self.store.update_piece(job["id"], p["id"], note=f"no CI in {p['repo']}: the fleet posted "
                                                         f"{FLEET_VERIFY_CONTEXT} (success)")

    def _merged(self, job, p):
        self._integration_ci.pop((job["id"], p["repo"]), None)  # the merge may have added a workflow
        self._forget_conflict(job, p)
        self.store.update_piece(job["id"], p["id"], state="merged", note="")
        if p["pr_number"]:
            self.store.record_pull(job["id"], 0, p["pr_number"], p["pr_url"], state="merged", repo=p["repo"])
        self.store.reset_lead_runs(job["id"])
        self._wake(job, f"piece-merged:{p['id']}")

    def _cancel_piece(self, job, pid, why):
        """Stop the piece's live workers and close its open pull request."""
        p = self.store.piece(job["id"], pid)
        self._forget_conflict(job, p)
        self._supersede_paused(job, pid, "cancelled")
        self._stop_live(job, lambda attempt: attempt["piece_id"] == pid, why)
        if p["state"] != "merged":
            self._close_open_pull(job, p, f"Cancelled by the team lead: {why}")
        self.store.update_piece(job["id"], pid, state="cancelled", note=why[:1000])

    def _wind_down(self, job, why):
        """Release fleet slots and preserve published PRs when the owner takes over merging."""
        failures = []
        for attempt in self.store.live_attempts(job["id"]):
            try:
                self._stop_live(job, lambda a: a["id"] == attempt["id"], why)
            except Exception as exc:  # noqa: BLE001 - one stuck worker must not keep the PRs open
                failures.append(f"attempt {attempt['id']}: {self.e._clean(exc, 200)}")
        for p in self.store.pieces(job["id"]):
            self._forget_conflict(job, p)
            if job["state"] == "done" and p["state"] in {"awaiting-ci", "done"}:
                if p["state"] == "awaiting-ci":
                    self.store.update_piece(job["id"], p["id"], state="done", note="open for the owner to merge")
                continue
            if p["state"] != "merged":
                self._close_open_pull(job, p, f"Vapula job {job['id']} finished without this piece.")
            if p["state"] in pieces.ACTIVE or (job["state"] == "done" and p["state"] == "pending"):
                self.store.update_piece(job["id"], p["id"], state="cancelled", note=why[:1000])
        if failures:
            raise RuntimeError(f"worker stop failed: {'; '.join(failures)}")  # the sweep retries it

    def stop_pulls(self, job):
        """Retain merged pieces and close every unfinished piece's merge path."""
        why = f"Vapula job {job['id']} was stopped by its owner."
        failures = []
        for p in self.store.pieces(job["id"]):
            if p["state"] == "merged":
                continue
            try:
                if p["branch"] and not p["pr_number"]:
                    found = self.e.git.pull_for_branch(p["repo"], p["branch"])
                    if found:
                        url = found.get("html_url") or ""
                        self.store.update_piece(job["id"], p["id"], pr_number=found["number"], pr_url=url)
                        p = self.store.piece(job["id"], p["id"])
                pull = self._close_open_pull(job, p, why, verify_closed=True)
                if pull and (pull.get("merged") or pull.get("merged_at")):
                    self.store.record_pull(job["id"], 0, p["pr_number"], p["pr_url"], state="merged", repo=p["repo"])
                    self.store.update_piece(job["id"], p["id"], state="merged", note="")
                else:
                    if pull:
                        self.store.record_pull(job["id"], 0, p["pr_number"], p["pr_url"], state="closed", repo=p["repo"])
                    self.store.update_piece(job["id"], p["id"], state="cancelled", note="Stopped by owner")
            except Exception as exc:  # noqa: BLE001 - continue closing other pieces
                failures.append(f"piece {p['id']}: {self.e._clean(exc)}")
        return failures

    def _stop_live(self, job, which, why):
        for attempt in self.store.live_attempts(job["id"]):
            if which(attempt):
                self.store.set_team_token(attempt["id"], "")  # before the stop, which may fail
                if attempt["container"]:  # an attempt that never named a container has nothing to stop
                    self.e._stop_attempt(attempt)
                self.store.update_attempt(attempt["id"], status="cancelled", detail=why[:1000], finished_at=now())

    def _close_open_pull(self, job, p, why, *, verify_closed=False):
        """Close a piece's pull request that is still open: the scanner would merge it once green."""
        if not p["pr_number"]:
            return None
        pull = self.e.git.pull(p["repo"], p["pr_number"])
        if pull.get("state") == "open" and not pull.get("merged"):
            self.e.git.close_pull(p["repo"], p["pr_number"], why)
            if verify_closed:
                pull = self.e.git.pull(p["repo"], p["pr_number"])
                if pull.get("state") == "open" and not pull.get("merged"):
                    raise RuntimeError(f"piece {p['id']} pull request is still open")
            else:
                pull = {**pull, "state": "closed"}
            if not pull.get("merged") and not pull.get("merged_at"):
                self.store.record_pull(job["id"], 0, p["pr_number"], p["pr_url"], state="closed", repo=p["repo"])
        return pull

    # -- final review
    def _start_final(self, job, team, settings_doc):
        if self._parked:
            return
        reviewer = team["final_reviewer"]
        if wait := self.e.worker_wait(reviewer):
            if job["state"] != "epic-final-pending" or job["reason"] != wait:
                self.store.set_state(job["id"], "epic-final-pending", wait)
            return
        epic = self.store.active_epic(job["id"]) if job["epic_mode"] else None
        current_scope = self._review_scope(job, epic)
        prior = self._quota_prior(job, "final-review")
        if prior is not None and prior["review_scope_hash"] != current_scope:
            # Its checkout predates a merge or owner steering. A quota handoff
            # would import that stale checkout and must not receive a new hash.
            self.store.update_attempt(prior["id"], status="scope-changed",
                                      detail="review inputs changed; restarting from integration branches")
            prior = None
        resuming = prior is not None
        if job["final_rounds"] >= self.e.cfg.limit("final_rounds") and not resuming:
            return self._needs_you(job, f"the final review ran {job['final_rounds']} times; "
                                        f"send a message or retry to continue")
        paused = prior is not None and prior["status"] == "usage-wait"
        if paused:
            provider, until = self._usage_ready(job, prior, reviewer)
            if provider is None:
                reason = f"final review {self._usage_note(prior, until)}"
                if job["reason"] != reason and job["state"] != "usage-wait":
                    self.store.set_state(job["id"], job["state"], reason)
                return
        else:
            provider, why = (("local", "") if prior
                             else self.e.capacity.decide(self.e.cfg.contact(reviewer)))
        if provider is None:
            self.store.add_checkpoint(job["id"], f"final-review-failed: the reviewer is unavailable ({why})")
            if job["state"] == "epic-final-pending":
                self.store.set_state(job["id"], "leading", "the final reviewer is unavailable")
            return
        repos = Store.repos(job)
        bases = json.loads(job["bases_json"] or "{}")
        ordered = {r: bases.get(r, "") for r in repos}  # the prompt takes the main repo from the first key
        settings = self._repo_settings(repos[0])
        n = job["final_rounds"] if resuming else job["final_rounds"] + 1
        workdir = self.e.workspace_root / f"{job['id']}-final{len(self._attempts(job, 'final-review')) + 1}"
        if resuming:
            workdir = self.e.workspace_root / (f"{job['id']}-final{n}-{'resume' if paused else 'local'}-"
                                               f"{len(self._attempts(job, 'final-review')) + 1}")
        merged = [p for p in self.store.pieces(job["id"]) if p["state"] == "merged"
                  and (epic is None or p["epic_id"] == epic["epic_id"])]
        scope_hash = prior["review_scope_hash"] if prior else current_scope
        owner_messages = [m["text"] for m in self.store.messages(job["id"])]
        # The reviewer cannot run git, so its prompt lists each repository's changed files. _start builds
        # the prompt only after cloning every integration branch (full clones) into the workspace, so those
        # clones answer it; the controller keeps no other checkout of the integration branches.
        clones = {r: workdir / repo_dir(r) if r != repos[0] else workdir for r in repos}
        checked = {}  # repo -> the contracts line its PR shows, filled while the prompt is built
        attempt_id, problem = self._start(
            job, role="final-review", agent=reviewer, provider=provider,
            workdir=workdir, clone=self.e.git.clone_url(repos[0]),
            source=settings["integration_branch"], branch=f"team/{job['id']}-final",
            settings=self._budget(settings, provider, "final_review_budget"), read_only=True,
            writable=(review.FINAL_FILE,),
            extra_repos=[(r, self._repo_settings(r)["integration_branch"]) for r in repos[1:]],
            prompt=lambda: team_prompts.final_review_prompt(
                request=(job["instruction"] + f"\n\nCurrent epic: {epic['title']}\n{epic['description']}\n"
                         f"Done when: {epic['acceptance']}") if epic else job["instruction"],
                messages=owner_messages, pieces=merged, bases=ordered, epic=epic, inbox=self.inbox,
                changed={r: recovery.changed_files(clones[r], ordered[r], "HEAD") for r in repos},
                contracts=self._final_contracts(clones, ordered, checked),
                team_tools=self.team_tools) + self._spec_hint(job, repos[0]))
        if attempt_id is None:
            if problem == capacity_gate.LOCAL_SLOT_WAIT:
                # This pending state is also used when the reviewer is at its concurrency limit.
                # It retries the final review on each tick without re-running the lead.
                self.store.set_state(job["id"], "epic-final-pending", f"waiting for final review: {problem}")
                return
            if resuming:
                which = "resumed" if paused else "local fallback"
                self._needs_you(job, f"{which} final review could not start: {problem}")
                return
            if self.no_agent:
                self._needs_you(job, f"the final review cannot start: {problem}; change the team or retry")
                return
            self.store.add_checkpoint(job["id"], f"final-review-failed: {problem}")
            if job["state"] == "epic-final-pending":
                self.store.set_state(job["id"], "leading", f"final review could not start: {problem}")
            return
        self.store.update_attempt(attempt_id, review_scope_hash=scope_hash,
                                  **({"review_contracts": json.dumps(checked)} if checked else {}))
        self.store.set_state(job["id"], "final-review", "", final_rounds=n)

    @staticmethod
    def _final_contracts(clones, bases, checked):
        """{repo: contracts prompt section} for a final review; *checked* gets each repo's PR line.

        Contracts come from the merge base of the integration branch and the default branch (the
        clone's origin/HEAD): the commit the review pull request merges onto, which only the owner's
        merges move. The diff runs from there to the integration head, everything that pull request
        merges. Without a merge base the job's base commit stands in.
        """
        sections = {}
        for repo, clone in clones.items():
            start = publication_review.merge_base(clone, "HEAD", "origin/HEAD") or bases.get(repo)
            if not start:
                continue
            found = publication_review.contracts_for(clone, start, "HEAD")
            sections[repo] = found["prompt"]
            if found["summary"]:
                checked[repo] = found["summary"]
        return sections

    def _advance_final(self, job, team, settings_doc):
        attempt = self._live(job, "final-review")
        if attempt is None:
            if self._quota_prior(job, "final-review"):
                return self._start_final(job, team, settings_doc)
            return
        if self._resume_interrupted(job, attempt):
            return
        status = self._worker_status(attempt)
        if not status:
            return
        switched = self.e.finish_worker(job, attempt, status, fallback_agent=team["final_reviewer"])
        if switched:
            self.store.set_state(job["id"], "final-review",
                                 "frontier usage exhausted; continuing final review locally")
            return
        if status != "FINISHED":
            paused = self._usage_pause(job, self.store.attempt(attempt["id"]), "the final reviewer")
            if paused is not None:
                return self._needs_you(job, f"{paused}; retry to continue") if paused else None
        verdict, problem = (review.read_verdict(attempt["workspace"], "final",
                                                self._final_assistant_text(attempt)) if status == "FINISHED"
                            else (None, self._ended(job, attempt, status, "the final reviewer")))
        if verdict is None:
            self.store.add_checkpoint(job["id"], f"final-review-failed: {problem}")
            return
        epic = self.store.active_epic(job["id"]) if job["epic_mode"] else None
        merged = sum(1 for p in self.store.pieces(job["id"]) if p["state"] == "merged")
        self.store.add_review(job["id"], epic["epic_id"] if epic else "", "epic" if epic else "final",
                              job["final_rounds"], team["final_reviewer"], attempt["model"],
                              verdict["verdict"], verdict["gaps"], merged=merged,
                              scope_hash=attempt["review_scope_hash"],
                              risk=verdict["risk"], risk_reasons=verdict["risk_reasons"])
        self.store.set_reviewed_shas(job["id"], attempt.get("repo_shas_json") or "{}")
        self.store.add_checkpoint(job["id"], "epic-review-done" if epic else "final-review-done")

    # -- beads mirror: a view of the job, never a gate on it
    def _reconcile_mirrors(self, force=False):
        if self.e.mirror is None or not force and self.e.clock() < self._mirror_reconcile_at:
            return
        jobs = self.store.mirror_pending_jobs()
        after = next((i + 1 for i, job in enumerate(jobs) if job["id"] == self._mirror_last_job), 0)
        for job in jobs[after:] + jobs[:after]:
            if self.e.clock() < self._mirror_failed_until.get(job["id"], 0):
                continue
            if self._mirror_missing(job):
                self._mirror_last_job = job["id"]
                break  # At most one external mirror operation per pass, including failures.
        self._mirror_reconcile_at = self.e.clock() + 60

    def mirror_links(self):
        """(bead, [beads it depends on]) for each mirrored piece still open, for Engine's link reconcile."""
        for job in self.store.mirror_pending_jobs():
            if job["state"] in FINAL:
                continue  # its beads are about to close; a missing link no longer matters
            pieces = self.store.pieces(job["id"])
            ids = {p["id"]: p["bd_id"] for p in pieces}
            for piece in pieces:
                deps = [ids[d] for d in piece["depends_on"] if ids.get(d)]
                if (piece["bd_id"] and deps and not piece["bd_closed"]
                        and piece["state"] not in ("merged", "cancelled")):
                    yield piece["bd_id"], deps

    def _ensured_mirror(self):
        """Initialize Vapula bd workspace once, before the first team mirror call; a failure retries."""
        if not self._mirror_ready:
            self.e.mirror.ensure()
            self._mirror_ready = True
        return self.e.mirror

    def _mirror_missing(self, job):
        epics = self.store.epics(job["id"])
        pieces = self.store.pieces(job["id"])
        if not epics and not pieces and not job["bd_parent"]:
            return False  # Nothing to mirror yet. mirror_pending_jobs leaves out jobs from before the mirror.
        try:
            mirror = self._ensured_mirror()
            if not job["bd_parent"]:
                parent = mirror.create_parent(job["instruction"].splitlines()[0][:80], job["id"])
                self.store.set_state(job["id"], job["state"], job["reason"], bd_parent=parent)
                return True
            for epic in epics:
                if not epic["bd_id"]:
                    bead = mirror.create_epic(epic["title"],
                                               f"{epic['description']}\n\nDone when: {epic['acceptance']}",
                                               job["bd_parent"], job["id"], epic["epic_id"])
                    self.store.update_epic(job["id"], epic["epic_id"], bd_id=bead)
                    return True
            ids = {p["id"]: p["bd_id"] for p in pieces}
            for piece in pieces:  # a piece whose first mirror failed, in any job
                if piece["bd_id"]:
                    continue
                epic = next((e for e in epics if e["epic_id"] == piece["epic_id"]), None)
                parent = epic["bd_id"] if epic else job["bd_parent"]
                deps = [ids[d] for d in piece["depends_on"] if ids.get(d)]
                bead = mirror.create_piece(piece["title"],
                                           f"{piece['description']}\n\nDone when: {piece['acceptance']}",
                                           parent, deps, external_ref=f"messenger-{job['id']}-{piece['id']}")
                self.store.update_piece(job["id"], piece["id"], bd_id=bead or "")
                return True
            for piece in pieces:
                if piece["bd_id"] and not piece["bd_closed"] and (piece["state"] in ("merged", "cancelled")
                        or job["state"] in FINAL):
                    mirror.close(piece["bd_id"], piece["state"])
                    self.store.update_piece(job["id"], piece["id"], bd_closed=1)
                    return True
            for epic in epics:
                if epic["bd_id"] and not epic["bd_closed"] and (epic["state"] == "merged"
                        or job["state"] in FINAL):
                    mirror.close(epic["bd_id"], "epic approved" if epic["state"] == "merged"
                                 else f"team job {job['state']}")
                    self.store.update_epic(job["id"], epic["epic_id"], bd_closed=1)
                    return True
            if job["state"] in FINAL and not job["bd_closed"]:
                mirror.close(job["bd_parent"], f"team job {job['state']}")
                self.store.set_state(job["id"], job["state"], job["reason"], bd_closed=1)
                return True
        except Exception as exc:  # noqa: BLE001 - the mirror never gates the job
            self._mirror_failed_until[job["id"]] = self.e.clock() + 60
            print(f"vapula: {job['id']} mirror reconcile failed: {self.e._clean(exc)}", file=sys.stderr)
            return True
        return False

    def _mirror_epics(self, job):
        mirror = self.e.mirror
        if mirror is None or not self.store.epics(job["id"]):
            return
        if self.e.clock() < self._mirror_failed_until.get(job["id"], 0):
            return
        try:
            self._ensured_mirror()
            parent = job["bd_parent"] or mirror.create_parent(job["instruction"].splitlines()[0][:80], job["id"])
            if not job["bd_parent"]:
                self.store.set_state(job["id"], job["state"], job["reason"], bd_parent=parent)
            for epic in self.store.epics(job["id"]):
                if epic["bd_id"]:
                    continue
                bead = mirror.create_epic(epic["title"], f"{epic['description']}\n\nDone when: {epic['acceptance']}",
                                           parent, job["id"], epic["epic_id"])
                self.store.update_epic(job["id"], epic["epic_id"], bd_id=bead)
        except Exception as exc:  # noqa: BLE001 - the mirror is a view
            self._mirror_failed_until[job["id"]] = self.e.clock() + 60
            print(f"vapula: {job['id']} epic mirror failed: {self.e._clean(exc)}", file=sys.stderr)

    def _mirror_pieces(self, job, added):
        mirror = self.e.mirror
        if mirror is None or self.e.clock() < self._mirror_failed_until.get(job["id"], 0):
            return
        try:
            self._ensured_mirror()
            if job["epic_mode"]:
                self._mirror_epics(job)
            parent = job["bd_parent"] or mirror.create_parent(job["instruction"].splitlines()[0][:80], job["id"])
            if not job["bd_parent"]:
                self.store.set_state(job["id"], job["state"], job["reason"], bd_parent=parent)
            ids = {p["id"]: p["bd_id"] for p in self.store.pieces(job["id"])}
            for p in added:
                if ids.get(p["id"]):
                    continue
                epic_id = p.get("epic_id") or self.store.piece(job["id"], p["id"])["epic_id"]
                epic = (next((e for e in self.store.epics(job["id"]) if e["epic_id"] == epic_id), None)
                        if job["epic_mode"] else None)
                piece_parent = epic["bd_id"] if epic and epic["bd_id"] else parent
                # The external ref lets a reconcile after a failed or timed-out create find the bead.
                bead = mirror.create_piece(p["title"], f"{p['description']}\n\nDone when: {p['acceptance']}",
                                           piece_parent, [], external_ref=f"messenger-{job['id']}-{p['id']}")
                # Record the bead before linking it, so a failed dep add never orphans it.
                self.store.update_piece(job["id"], p["id"], bd_id=bead or "")
                ids[p["id"]] = bead
                try:
                    mirror.depend(bead, [ids[d] for d in p["depends_on"] if ids.get(d)])
                except Exception as exc:  # noqa: BLE001 - a missing link must not stop the rest of the batch
                    print(f"vapula: {job['id']} piece {p['id']} dependency mirror failed, the link reconcile"
                          f" retries it: {self.e._clean(exc)}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - the mirror is a view; the job goes on without it
            self._mirror_failed_until[job["id"]] = self.e.clock() + 60
            print(f"vapula: {job['id']} beads mirror failed: {self.e._clean(exc)}", file=sys.stderr)
