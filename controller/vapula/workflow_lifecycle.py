"""Direct and team scheduling, state advancement, and restart recovery."""

import sys

from vapula.store import Store, now


class DirectLifecycle:
    def tick(self):
        with self.lock:
            self.store.coordination_help_reconcile(clock=self.clock)
            self.capacity.begin_tick()
            self._start_follow_ups()
            for thread in self.store.open_direct():
                self.step(thread)
            self._reconcile_open_pulls()
            self._reconcile_mirror_links()  # first, so the team mirror's creates reuse its bd listing
            self.team.tick()

    def recover(self):
        """Resume every unfinished thread after a restart; never drop a candidate."""
        with self.lock:
            if self.opencode_runtime is not None:
                for attempt in self.store.unfinished_opencode_attempts():
                    self.opencode_runtime.recover_attempt(attempt)
            for thread in self.store.open_direct():
                if thread["state"] == "starting":
                    self._resume_starting(thread, self.store.current_attempt(thread["id"]))
                elif thread["state"] == "planning":
                    self._on_planning(thread)
            self._reconcile_mirror_links(force=True)
            self.team.recover()


class TeamLifecycle:
    def tick(self):
        self._retry_stopping()
        self._reconcile_mirrors()
        for job in self.store.team_threads_in({"needs-you"}):
            if self.store.checkpoints(job["id"]):
                self._resume(job)
            else:
                self._drain(job)
        for job in self.store.ended_team_holding_work():
            try:
                self._wind_down(job, f"the team job {job['state']}")
            except Exception as exc:  # noqa: BLE001 - retried next tick; one job must not block the rest
                self._log_once(job, f"{job['state']} wind-down: {self.e._clean(exc, 300)}")
            else:
                self._repeating.pop(job["id"], None)
        for job in self.store.team_threads_in({"merged"}):
            if job["review_pull"] == "pending" and self.e.clock() >= self._review_pull_retry.get(job["id"], 0):
                try:
                    self._open_review_pulls(job)
                except Exception as exc:  # noqa: BLE001 - another job can still advance this tick
                    self._review_pull_failed(job, exc)
        for job in self.store.open_team():
            self._push_urgent_messages(job)
            self.step(job)

    def recover(self):
        """After a restart: unlaunched workers are finished (their pieces restart);
        an unfinished lead run is run again. Fleet workers keep running and are watched again,
        so their team tokens keep working; every finished attempt's token is revoked."""
        self._retry_stopping()
        self.store.revoke_finished_team_tokens()
        self.store.release_ended_pushes()
        self.store.reconcile_team_outcomes()
        self._reconcile_mirrors(force=True)
        for job in self.store.open_team():
            for attempt in self.store.live_attempts(job["id"]):
                launched = attempt["container"] and attempt["endpoint"] and attempt["conversation"]
                if launched and (attempt["runtime"] != "opencode" or
                                 (self.e.opencode_runtime is not None and
                                  not self.e.opencode_runtime.interrupted_by_restart(attempt))):
                    continue
                if attempt["runtime"] == "opencode" and attempt["status"] in {"FINISHED", "ERROR"}:
                    continue  # a settled turn still needs its normal role handler; settling revoked its token
                self.store.set_team_token(attempt["id"], "")  # it is being ended, even if its stop fails
                if attempt["container"]:
                    try:
                        self.e._stop_attempt(attempt)
                    except Exception as exc:  # noqa: BLE001 - one stuck stop must not keep Vapula down
                        print(f"vapula: {job['id']} could not stop {attempt['container']}: "
                              f"{self.e._clean(exc)}", file=sys.stderr)
                        continue  # the live attempt still owns its checkout
                # Keep any container name: the reaper stops a half-started worker.
                restart_status = self.e._restart_status(attempt)
                self.store.update_attempt(attempt["id"], status=restart_status, finished_at=now())
                if attempt["continuation_of"]:
                    continue
                if attempt["role"] == "lead":
                    self.store.add_checkpoint(job["id"], "restarted")
                elif attempt["role"] == "final-review":
                    self.store.add_checkpoint(job["id"], "final-review-failed: interrupted by a restart")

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

    def _advance(self, job):
        settings = self.e.cfg.settings()
        team = Store.team(job)
        if job["state"] == "epic-final-pending":
            # A pending final review can share a job with still-live piece
            # workers. Settle those attempts so their fleet slots can free.
            if self._roles_missing(job, team, settings):
                return
            self._advance_pieces(job, team, settings)
            job = self.store.thread(job["id"])
            if job["state"] != "epic-final-pending":
                return  # Piece failure may have parked the job for its owner.
            self._start_final(job, team, settings)
            return
        if job["state"] == "queued":
            if not job["repo"]:
                job = self.e._ensure_repo(job, team=True)
            self.store.add_checkpoint(job["id"], "start")
            self.store.set_state(job["id"], "leading", "")
            job = self.store.thread(job["id"])
        if self._roles_missing(job, team, settings):
            return
        if self._advance_pieces(job, team, settings):
            return
        self._advance_lead(self.store.thread(job["id"]), team, settings)
        self._advance_final(self.store.thread(job["id"]), team, settings)
        self._settle(self.store.thread(job["id"]))
