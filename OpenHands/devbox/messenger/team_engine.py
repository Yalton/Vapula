"""Drive team jobs: a lead plans pieces, builders build them, reviewers check them.

Every tick advances each piece one step, then the lead, then the final
review, then derives the job's state from what is live. Each step records its
effect before the next, so a restart resumes rather than repeats (Task 12).
"""

from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path

from fleet import isolation, launch, project, recovery, usage
from messenger import engine as base
from messenger import lead, pieces, review, team as team_rules, team_prompts  # noqa: F401 - review: Task 10
from messenger.store import FINAL, Store, now

SAY_TYPE = "fleet.say"
BUILDER_GONE = "its builder left the team; waiting for the lead"
FRONTIER = {"claude", "codex"}


def repo_dir(repo):
    return f".fleet-repos/{repo.replace('/', '__')}"


class TeamRunner:
    def __init__(self, engine):
        self.e = engine
        self.store = engine.store

    # -- the loop
    def tick(self):
        for job in self.store.team_threads_in({"needs-you"}):
            if self.store.checkpoints(job["id"]):
                self._resume(job)
        for job in self.store.open_team():
            self.step(job)

    def step(self, job):
        try:
            self._advance(job)
        except Exception as exc:  # noqa: BLE001 - a job's failure is its own state
            try:
                self._failed(job, exc)
            except Exception:  # noqa: BLE001 - step never raises
                pass
        else:
            self.e._failures.pop(job["id"], None)

    def _failed(self, job, exc):
        detail = self.e._clean(exc, 300)
        print(f"messenger: {job['id']} {job['state']}: {detail}", file=sys.stderr)
        count, first_at = self.e._failures.get(job["id"], (0, self.e.clock()))
        count += 1
        self.e._failures[job["id"]] = (count, first_at)
        if count >= base.MAX_STEP_FAILURES and self.e.clock() - first_at >= base.GIVE_UP_AFTER_SECONDS:
            self.e._failures.pop(job["id"], None)
            self._needs_you(job, f"stopped after repeated errors: {detail}")
        else:
            # The step may have moved the job (queued -> leading) before it raised.
            self.store.set_state(job["id"], self.store.thread(job["id"])["state"], f"waiting: {detail}")

    def _resume(self, job):
        """A message, a retry or a team change wakes a job that needs you; its counters start afresh."""
        self.store.set_state(job["id"], "leading", "", lead_runs=0, invalid_batches=0, final_rounds=0)

    def _advance(self, job):
        settings = self.e.cfg.settings()
        team = Store.team(job)
        if job["state"] == "queued":
            self.store.add_checkpoint(job["id"], "start")
            self.store.set_state(job["id"], "leading", "")
            job = self.store.thread(job["id"])
        if self._roles_missing(job, team, settings):
            return
        self._advance_pieces(job, team, settings)
        self._advance_lead(self.store.thread(job["id"]), team, settings)
        self._advance_final(self.store.thread(job["id"]), team, settings)
        self._settle(self.store.thread(job["id"]))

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
        if job["state"] in FINAL | {"needs-you"}:
            return
        rows = self.store.pieces(job["id"])
        if self._live(job, "lead"):
            state = "leading"
        elif self._live(job, "final-review"):
            state = "final-review"
        elif pieces.active(rows) or self._startable(job, rows):
            state = "running"
        elif self.store.checkpoints(job["id"]):
            state = "leading"
        else:
            return self._needs_you(job, "the lead finished with nothing left to run; send a message or retry")
        if state != job["state"]:
            self.store.set_state(job["id"], state, job["reason"])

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

    def _repo_settings(self, repo):
        return self.e._settings({"repo": repo, "repo_created": 0})

    def _budget(self, settings, provider):
        if provider not in FRONTIER:
            return settings
        cap = self.e.cfg.limit("budget")
        return dict(settings, broker_budget=min(settings.get("broker_budget", project.DEFAULTS["broker_budget"]), cap))

    def _start(self, job, *, role, agent, provider, workdir, clone, source, branch, prompt, settings,
               piece_id="", resolved=None, read_only=False, writable=(), extra_repos=(), files=None):
        """Prepare a checkout (plus read-only *extra_repos* inside it) and start one worker.

        Returns (attempt id, "") or (None, why it could not start). *extra_repos* are
        (repo, source) pairs, checked out under .fleet-repos/; their starting shas
        are returned through self.prepared.
        """
        use_opencode = (not read_only and provider in usage.LOCAL_TIERS and self.e.opencode_runtime is not None)
        attempt_id = name = None
        self.prepared = {}
        try:
            resolved = resolved or self.e.cfg.engine_for(agent, provider)
            model = (resolved.model if resolved else
                     self.e.opencode_runtime.model if use_opencode else launch.launched_model(provider))
            attempt_id = self.store.new_attempt(job["id"], branch, str(workdir), provider,
                                                runtime="opencode" if use_opencode else "openhands", model=model,
                                                piece_id=piece_id, role=role)
            name = isolation.new_direct_name()
            self.store.update_attempt(attempt_id, container=name)  # before Docker can run it
            _, sha = recovery.prepare(workdir, clone, branch, token=self.e.token, source=source)
            self.store.update_attempt(attempt_id, starting_sha=sha)
            for repo, repo_source in extra_repos:
                _, self.prepared[repo] = recovery.prepare(Path(workdir) / repo_dir(repo), self.e.git.clone_url(repo),
                                                          branch, token=self.e.token, source=repo_source)
            for file_name, text in (files or {}).items():
                (Path(workdir) / file_name).write_text(text)
            # Team workers are one turn each: never resumed, so no Claude session is kept.
            worker = self.e.spawn(attempt_id, workdir, name, prompt, provider, resolved, settings,
                                  use_opencode=use_opencode, resumable=False, read_only=read_only,
                                  writable=writable)
        except Exception as exc:  # noqa: BLE001 - the caller decides what a failed start means
            if name is None:  # no container was named, so there is nothing to stop
                if attempt_id is not None:
                    self.store.update_attempt(attempt_id, status="launch-failed", detail=self.e._clean(exc),
                                              finished_at=now())
                return None, self.e._clean(exc, 300)
            return None, self.e.abort_spawn(attempt_id, name, exc, use_opencode=use_opencode)
        if not use_opencode:
            self.e.record_worker(attempt_id, worker)
        return attempt_id, ""

    def _say(self, job, text, attempt_id):
        stamp = now()
        self.store.add_events(job["id"], [{"id": f"say-{attempt_id}-{secrets.token_hex(4)}", "timestamp": stamp,
                                           "type": SAY_TYPE, "text": text}], role="lead")

    # -- the lead
    def _advance_lead(self, job, team, settings):
        attempt = self._live(job, "lead")
        if attempt is not None:
            status = self.e.worker_status(attempt)
            if not status:
                return
            self.e.finish_worker(job, attempt, status)
            return self._lead_finished(self.store.thread(job["id"]), team, settings, attempt, status)
        if self._live(job, "final-review") or not self.store.checkpoints(job["id"]):
            return
        if job["lead_runs"] >= self.e.cfg.limit("lead_runs"):
            return self._needs_you(job, f"the lead used all {self.e.cfg.limit('lead_runs')} runs")
        self._start_lead(job, team, settings)

    def _start_lead(self, job, team, settings_doc):
        contact = self.e.cfg.contact(team["lead"])
        provider, why = self.e.capacity.decide(contact)
        if provider is None:
            if job["reason"] != f"waiting for the lead: {why}":
                self.store.set_state(job["id"], job["state"], f"waiting for the lead: {why}")
            return
        # Everything that can raise comes before the checkpoints are taken, so a failure keeps them.
        repos = Store.repos(job)
        main = repos[0]
        repo_settings = {r: self._repo_settings(r) for r in repos}
        settings = repo_settings[main]
        for repo in repos:
            self.e.git.ensure_branch(repo, repo_settings[repo]["integration_branch"])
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
        prompt = team_prompts.lead_prompt(main_repo=main, other_repos=repos[1:] + readable)
        messages = [m["text"] for m in self.store.messages(job["id"])]
        builders = team_rules.builder_order(team, settings_doc)
        n = job["lead_runs"] + 1
        checkpoints = self.store.take_checkpoints(job["id"])
        try:
            state = lead.lead_state(
                request=job["instruction"], messages=messages, repos=repos, builders=builders,
                pieces=[dict(p, review_notes=notes.get(p["id"], [])) for p in rows],
                final_reviews=[{"verdict": r["verdict"], "gaps": r["notes"]} for r in reviews
                               if r["kind"] == "final"],
                checkpoint="; ".join(checkpoints),
                limits={"pieces_left": self.e.cfg.limit("pieces") - len(rows),
                        "lead_runs_left": self.e.cfg.limit("lead_runs") - n,
                        "final_reviews_left": self.e.cfg.limit("final_rounds") - job["final_rounds"]})
            self.store.set_state(job["id"], "leading", "", lead_runs=n)
            attempt_id, problem = self._start(
                job, role="lead", agent=team["lead"], provider=provider,
                workdir=self.e.workspace_root / f"{job['id']}-lead{n}", clone=clone,
                source=settings["integration_branch"], branch=f"team/{job['id']}-lead",
                settings=self._budget(settings, provider), prompt=prompt,
                read_only=True, writable=(lead.LEAD_FILE,), extra_repos=extra,
                files={lead.STATE_FILE: json.dumps(state, indent=1)})
        except Exception:
            self._restore_lead(job, checkpoints, job["reason"])  # step() records why
            raise
        if attempt_id is None:
            self._restore_lead(job, checkpoints, f"the lead could not start: {problem}")
            return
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
        finals = [r for r in self.store.reviews(job["id"]) if r["kind"] == "final"]
        merged = sum(1 for p in self.store.pieces(job["id"]) if p["state"] == "merged")
        return bool(finals) and finals[-1]["verdict"] == "approve" and finals[-1]["merged"] == merged

    def _lead_finished(self, job, team, settings_doc, attempt, status):
        if status == "FINISHED":
            actions, problems = lead.read_actions(attempt["workspace"])
        else:
            actions, problems = None, [f"the lead ended {status}"]
        if actions is not None:
            problems = lead.validate(actions, pieces=self.store.pieces(job["id"]), repos=Store.repos(job),
                                     builders=team["builders"], readable=self.e.git.repo_exists,
                                     piece_limit=self.e.cfg.limit("pieces"), approved=self._approved(job))
        if problems:
            text = "; ".join(problems)
            self.store.update_attempt(attempt["id"], detail=text[:1000])
            count = job["invalid_batches"] + 1
            if count >= self.e.cfg.limit("invalid_batches"):
                return self._needs_you(job, f"the lead's plan was refused {count} times: {text[:300]}")
            self.store.add_checkpoint(job["id"], f"rejected: {text[:1500]}")
            self.store.set_state(job["id"], job["state"], f"the lead's plan was refused: {text[:300]}",
                                 invalid_batches=count)
            return
        self.store.set_state(job["id"], job["state"], "", invalid_batches=0)
        self._apply(self.store.thread(job["id"]), team, settings_doc, attempt, actions)

    def _apply(self, job, team, settings_doc, attempt, actions):
        for action in actions:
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
                return  # the rest of the batch waits for the lead's next run
            elif "add_pieces" in action:
                self.store.add_pieces(job["id"], action["add_pieces"])
                self._mirror_pieces(job, action["add_pieces"])
            elif "reassign" in action:
                for pid, agent in action["reassign"].items():
                    self.store.update_piece(job["id"], pid, builder=agent, state="pending", note="", failures=0,
                                            review_rounds=0, rebases=0, commit_sha="", checkout="",
                                            pr_number=None, pr_url="")
            elif "cancel_pieces" in action:
                for pid in action["cancel_pieces"]:
                    self._cancel_piece(job, pid, action["why"])
            elif "final_review" in action:
                self._start_final(self.store.thread(job["id"]), team, settings_doc)
            elif "done" in action:
                self._say(job, action["done"], attempt["id"])
                self._close_mirror(job)
                self.store.set_state(job["id"], "merged", "")
                return
        self._advance_pieces(self.store.thread(job["id"]), team, settings_doc)

    # -- stubs, replaced by later tasks
    def _advance_pieces(self, job, team, settings):
        """Stub: Task 9 builds, reviews and merges pieces."""

    def _startable(self, job, rows):
        """Stub: Task 9 returns the pieces that may start now."""
        return []

    def _advance_final(self, job, team, settings):
        """Stub: Task 11 runs the final review."""

    def _start_final(self, job, team, settings):
        """Stub: Task 11 starts the final review."""

    def _cancel_piece(self, job, piece_id, why):
        """Stub: Task 10 also stops the piece's live workers and closes its pull request."""
        self.store.update_piece(job["id"], piece_id, state="cancelled", note=why)

    def _mirror_pieces(self, job, added):
        """Stub: Task 14 mirrors new pieces into beads."""

    def _close_mirror(self, job):
        """Stub: Task 14 closes the job's mirrored beads."""
