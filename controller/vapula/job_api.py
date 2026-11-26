"""Bearer-token job API routes. Browser session routing stays in server.App."""

import json
import re

from fleet import project
from vapula import agents as agent_rules
from vapula import approvals, compute, jobs, orchestrator_budget, orchestrator_handoff, track_record
from vapula.gitea import GiteaError
from vapula.store import JobLimit
from vapula.http_errors import BadInput

JOB_LIMIT_RETRY_SECONDS = 60
JOB_LIST_LIMIT = 100
LIVE_STATES = {"starting", "planning", "running"}


class JobApiRoutes(compute.ComputeRoutes):
    # -- job API (bearer token)
    def bearer_client(self, headers):
        """The ApiClient whose token *headers* (lowercased names) carry, or None."""
        scheme, _, token = (headers.get("authorization") or "").partition(" ")
        return self.cfg.api_client(token.strip()) if scheme.lower() == "bearer" else None

    def unauthorized(self):
        return self._json(401, {"error": "a valid bearer token is required"},
                          {"WWW-Authenticate": 'Bearer realm="vapula"'})

    def _job_api(self, method, path, query, headers, body, connected=None):
        h = {k.lower(): v for k, v in headers.items()}
        client = self.bearer_client(h)
        # A pool host's runner token (compute offload, experimental) is a token only on the three
        # runner routes, and only while compute is on; everywhere else it is refused like any other.
        runner = self.compute_runner(h, method, path) if client is None else None
        if client is None and runner is None:
            return self.unauthorized()
        if method == "POST" and not (h.get("content-type") or "").lower().startswith("application/json"):
            return self._json(415, {"error": "Content-Type must be application/json"})
        try:
            payload = json.loads(body or b"null")
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})
        routes = [
            ("GET", r"/api/v1/agents", self._job_agents),
            ("GET", r"/api/v1/jobs", self._job_list),
            ("POST", r"/api/v1/jobs", self._job_create),
            ("GET", r"/api/v1/jobs/([A-Za-z0-9_.-]+)", self._job_get),
            ("POST", r"/api/v1/jobs/([A-Za-z0-9_.-]+)/messages", self._job_message),
            ("POST", r"/api/v1/jobs/([A-Za-z0-9_.-]+)/stop", self._job_stop),
            ("GET", r"/api/v1/track-record", self._track_record),
            ("GET", r"/api/v1/track-record/pulls", self._track_record_pulls),
            ("POST", r"/api/v1/track-record/pulls", self._track_record_report),
            ("POST", r"/api/v1/owner-merge", self._owner_merge_queue),
            ("GET", r"/api/v1/orchestrator/budget", self._orchestrator_budget_status),
        ]
        # /api/v1/compute/...: POST runs, GET runs, GET runs/{id}, POST runs/{id}/stop, GET pool
        # (clients with may_run_compute); POST hosts/register, hosts/heartbeat, runs/{id}/result
        # (runners). vapula/compute.py lists them, and lists none while compute.enabled is false.
        compute_routes = self.compute_routes(connected)
        routes = compute_routes if runner is not None else routes + compute_routes
        for verb, pattern, handler in routes:
            match = re.fullmatch(pattern, path)
            if match and verb == method:
                try:
                    return handler(client or runner, *match.groups(), payload=payload, query=query)
                except BadInput as exc:
                    return self._json(400, {"error": exc.message, "field": exc.field})
        return self._json(404, {"error": "not found"})

    def _job(self, row):
        return self._jobs([row])[0]

    def _jobs(self, rows):
        pieces = self.store.pieces_of([row["id"] for row in rows if row.get("kind") == "team"])
        return [jobs.view(row, gitea_url=self.gitea_url, public_url=self.cfg.public_url,
                         pieces=pieces.get(row["id"], ()))
                for row in self.store.job_details(rows)]

    def _owned(self, client, job_id):
        """The client's own job thread, or None: another client's job reads as missing."""
        row = self.store.thread(job_id)
        if row is None or row.get("kind") not in ("direct", "team") or row.get("api_client") != client.name:
            return None
        return row

    def _job_create(self, client, payload=None, query=None):
        if not client.may_submit_jobs:
            return self._json(403, {"error": "this token may not submit jobs (may_submit_jobs is false)"})
        if not isinstance(payload, dict):
            return self._json(400, {"error": "body must be a JSON object"})
        contact_id, ref = payload.get("contact"), payload.get("client_ref", "")
        callback = payload.get("callback_url", "")
        kind = payload.get("kind", "direct")
        if kind not in ("direct", "team", "goal"):
            return self._json(400, {"error": "kind must be direct, team or goal"})
        team_job = kind == "team"  # a team job names repos and a team, not a contact
        if kind == "goal" and not client.may_submit_goal_jobs:
            return self._json(403, {"error": "goal jobs need may_submit_goal_jobs"})
        if kind != "goal" and payload.get("goal") is not None:
            raise BadInput("goal", "goal goes with kind goal")
        merge_review = payload.get("merge_review", False)
        if not isinstance(merge_review, bool):
            return self._json(400, {"error": "merge_review must be true or false"})
        if merge_review and not (team_job and client.may_merge_review):
            return self._json(403, {"error": "merge_review needs a team job and may_merge_review"})
        past_gate = self._past_gate_input(payload)
        if team_job and past_gate != "inherit":
            raise BadInput("past_usage_gate", "past_usage_gate applies to direct jobs only")
        if past_gate == "on" and not client.may_pass_usage_gate:
            return self._json(403, {"error": "past_usage_gate on needs may_pass_usage_gate"})
        if not team_job and not isinstance(contact_id, str):
            return self._json(400, {"error": "contact must be a string"})
        if not isinstance(ref, str) or len(ref) > jobs.CLIENT_REF_LIMIT or not ref.isprintable():
            return self._json(400, {"error": f"client_ref must be a printable string of at most "
                                             f"{jobs.CLIENT_REF_LIMIT} characters"})
        handoff_flag = payload.get("handoff", False)
        if not isinstance(handoff_flag, bool):
            raise BadInput("handoff", "handoff must be true or false")
        handoff_order = None
        if handoff_flag:
            raw_instruction = payload.get("instruction") if isinstance(payload.get("instruction"), str) else payload.get("task")
            try:
                handoff_order = orchestrator_handoff.extract_work_order(raw_instruction)
            except orchestrator_handoff.HandoffError as exc:
                raise BadInput(exc.field, exc.message) from None
            if handoff_order is None:
                raise BadInput("handoff", "handoff: true requires a fenced json opmodel-handoff work order")
            if ref and ref != handoff_order["work_id"]:
                raise BadInput("client_ref", "client_ref must match handoff work_id")
            ref = handoff_order["work_id"]
        retire_id = None
        if ref:
            existing = self.store.job_for(client.name, ref)
            if existing is not None:
                # Re-issued handoff for a cancelled/stopped/failed job starts a new job
                # when it carries a new approval_id; retirement happens inside create_job
                # AFTER all remaining validation and JobLimit checks pass.
                if handoff_order is not None and existing.get("state") in ("stopped", "cancelled", "failed"):
                    try:
                        old_order = orchestrator_handoff.extract_work_order(existing.get("instruction"))
                    except orchestrator_handoff.HandoffError:
                        old_order = None
                    if old_order is None or old_order.get("approval_id") != handoff_order["approval_id"]:
                        retire_id = existing["id"]
                        existing = None
            if existing is not None:  # a retried submission: the job it already made
                return self._json(200, self._job(existing))
        if not isinstance(callback, str) or len(callback) > jobs.CALLBACK_URL_LIMIT:
            return self._json(400, {"error": "callback_url must be a string"})
        if callback and not client.may_call_back(callback):
            return self._json(400, {"error": "callback_url must be an http(s) URL on an allowed host"})
        if callback and not client.callback_secret:
            return self._json(400, {"error": "this client has no callback secret; mint one with vapula.apitoken"})
        base_branch = payload.get("base_branch", "")
        if "base_branch" in payload and not project.valid_base_branch(base_branch):
            raise BadInput("base_branch", "base_branch must be a valid Git branch name")
        if team_job:
            if base_branch:
                raise BadInput("base_branch", "base_branch applies to direct and goal jobs")
            return self._job_create_team(client, payload, ref, callback, merge_review,
                                         handoff=handoff_flag, retire_id=retire_id)
        new_repo, repo = payload.get("new_repo", False), payload.get("repo")
        if not isinstance(new_repo, bool):
            return self._json(400, {"error": "new_repo must be true or false"})
        if new_repo == (isinstance(repo, str) and bool(repo.strip())):
            return self._json(400, {"error": "give exactly one of repo or new_repo: true"})
        if base_branch and new_repo:
            raise BadInput("base_branch", "base_branch needs an existing repository")
        goal = None
        if kind == "goal":
            if payload.get("goal") is None:
                raise BadInput("goal", "a goal job needs goal")
            goal = self._goal_input(payload, past_gate)
        if new_repo:
            # The owner's form reads a missing repo as "create one"; here it must be asked for.
            payload = {key: value for key, value in payload.items() if key != "repo"}
        checked = self._direct_task(contact_id, payload, scope=client)
        if not isinstance(checked[1], str):
            return checked
        repo, instruction = checked
        if base_branch:
            try:
                exists = self.engine.git.branch_exists(repo, base_branch)
            except (GiteaError, OSError):
                exists = None
            if not exists:
                # A concurrent submission may have committed during the branch check.
                existing = self.store.job_for(client.name, ref) if ref else None
                if existing is not None:
                    return self._json(200, self._job(existing))
                if exists is None:
                    return self._json(503, {"error": f"Could not verify base branch {base_branch!r} in {repo}",
                                            "field": "base_branch"})
                raise BadInput("base_branch", f"Unknown base branch {base_branch!r} in {repo}")
        try:
            tid, created = self.store.create_job(client.name, ref, contact_id, repo, instruction, callback,
                                                 max_open=client.max_open_jobs, past_gate=past_gate,
                                                 goal=goal, base_branch=base_branch,
                                                 handoff=handoff_flag, retire_id=retire_id)
        except JobLimit as exc:
            return self._job_limit(exc)
        if created:
            self.wake.set()
        return self._json(201 if created else 200, self._job(self.store.thread(tid)))

    def _job_create_team(self, client, payload, ref, callback, merge_review=False, *,
                         handoff=False, retire_id=None):
        instruction, repos, chosen = self._team_input(payload, scope=client)
        epic_mode, standing_team_id = self._orchestration_input(payload)
        try:
            tid, created = self.store.create_team_job(repos[0], instruction, chosen, repos, api_client=client.name,
                                                      client_ref=ref, callback_url=callback,
                                                      max_open=client.max_open_jobs, epic_mode=epic_mode,
                                                      standing_team_id=standing_team_id,
                                                      merge_review=merge_review,
                                                      handoff=handoff, retire_id=retire_id)
        except JobLimit as exc:
            return self._job_limit(exc)
        if created:
            self.wake.set()
        return self._json(201 if created else 200, self._job(self.store.thread(tid)))

    def _job_limit(self, exc):
        return self._json(429, {"error": f"this client already has {exc.open_jobs} jobs that are not done"
                                         f" (max_open_jobs {exc.limit}); retry once one finishes"},
                          {"Retry-After": str(JOB_LIMIT_RETRY_SECONDS)})

    def _job_list(self, client, payload=None, query=None):
        """The client's own jobs, newest first: ?done=true|false filters, ?limit= caps (1-100, default 20)."""
        query = query or {}
        done, limit = (query.get("done") or [""])[0], (query.get("limit") or ["20"])[0]
        if done not in ("", "true", "false"):
            return self._json(400, {"error": "done must be true or false"})
        if not limit.isdigit() or not 1 <= int(limit) <= JOB_LIST_LIMIT:
            return self._json(400, {"error": f"limit must be 1-{JOB_LIST_LIMIT}"})
        rows = self.store.client_jobs(client.name, done={"": None, "true": True, "false": False}[done],
                                      limit=int(limit))
        return self._json(200, {"jobs": self._jobs(rows)})

    def _job_agents(self, client, payload=None, query=None):
        """The agents the client may submit to, in its token's order; ?archived=true adds archived ones.

        available says whether a direct job given to the agent now would start rather than wait, and
        waiting why not. free_workers is a per-visible-agent hint summing remaining max_concurrent
        slots across the token's visible direct agents; it ignores capacity and usage gates. The
        counts are a snapshot and reserve no slots. A separate planner and a local model's free slots
        are checked at launch.
        """
        archived = ((query or {}).get("archived") or [""])[0]
        if archived not in ("", "true", "false"):
            return self._json(400, {"error": "archived must be true or false"})
        running = self.store.running_by_agent()
        free = 0
        agents = []
        for contact_id in client.contacts:
            c = self.cfg.contact(contact_id)
            if c is None or c.archived and archived != "true":
                continue
            count = running.get(c.id, 0)
            if c.archived:
                waiting = "archived"
            elif "direct" not in c.modes:
                waiting = "works tickets only"
            else:
                free += max(0, agent_rules.worker_limit(c) - count)
                waiting = agent_rules.worker_wait(c, count)
                if not waiting:
                    provider, reason = self.engine.capacity.decide(c)
                    waiting = "" if provider is not None else reason
            agents.append({"id": c.id, "name": c.name, "handle": c.handle or c.id, "tier": c.tier,
                           "provider": c.provider, "engine": c.engine, "modes": list(c.modes),
                           "archived": c.archived, "running": count, "available": not waiting,
                           "waiting": waiting})
        return self._json(200, {"agents": agents, "free_workers": free})

    def _job_get(self, client, job_id, payload=None, query=None):
        row = self._owned(client, job_id)
        if row is None:
            return self._json(404, {"error": "no such job"})
        return self._json(200, self._job(row))

    def _job_message(self, client, job_id, payload=None, query=None):
        """Steer the client's own job, exactly as the owner's message box does."""
        if not client.may_submit_jobs:
            return self._json(403, {"error": "this token may not modify jobs (may_submit_jobs is false)"})
        if self._owned(client, job_id) is None:
            return self._json(404, {"error": "no such job"})
        return self._message(job_id, payload=payload)

    def _job_stop(self, client, job_id, payload=None, query=None):
        if not client.may_submit_jobs:
            return self._json(403, {"error": "this token may not modify jobs (may_submit_jobs is false)"})
        row = self._owned(client, job_id)
        if row is None:
            return self._json(404, {"error": "no such job"})
        # §3 Cancel Request (handoff jobs only): cancelling a job already done/merged is a no-op
        # and reports clearly that it was not stopped.
        job_view = self._job(row)
        if "handoff" in job_view and job_view["handoff"]["state"] == "done":
            return self._json(200, {
                **job_view,
                "stopped": False,
                "stop_result": f"not stopped: already {row['state']}",
            })
        result = self._stop(job_id, payload=payload)
        return self._json(200, self._job(self.store.thread(job_id))) if result[0] == 200 else result

    # -- track record (vap-ec0r.6)
    def _track_record(self, client, payload=None, query=None):
        """Counts and rates per risk level, tier and model; read-only, for any client."""
        return self._json(200, self.store.track_record())

    def _orchestrator_budget_status(self, client, payload=None, query=None):
        """Current orchestrator daily cap and per-provider 7-day weekly slice status (vap-9tdg)."""
        budget = getattr(self, "orchestrator_budget", None)
        if budget is None:
            budget = orchestrator_budget.OrchestratorBudget(
                self.store, self.cfg, capacity=getattr(self.engine, "capacity", None),
            )
        return self._json(200, budget.status())

    def _track_record_pulls(self, client, payload=None, query=None):
        """?repo=: the numbers already settled and the open ones Vapula noted, with their pushed commit.
        Without repo: the repositories where Vapula noted a pull request still open."""
        if not client.may_report_outcomes:
            return self._json(403, {"error": "this client may not report pull request outcomes"})
        if "repo" not in (query or {}):
            return self._json(200, {"repos": self.store.fleet_pull_repos_open()})
        repo = ((query or {}).get("repo") or [""])[0]
        if not track_record.REPO.fullmatch(repo):
            return self._json(400, {"error": "repo must be owner/name"})
        found = self.store.fleet_pulls_to_settle(repo)
        return self._json(200, {"settled": found["settled"],
                                "open": {str(number): pushed for number, pushed in found["open"].items()}})

    def _track_record_report(self, client, payload=None, query=None):
        """{reports: [...]}: settle closed pull requests. Each report stands alone: a bad one gets
        'rejected: <reason>' in its slot and the rest are kept, so it cannot hold them back."""
        if not client.may_report_outcomes:
            return self._json(403, {"error": "this client may not report pull request outcomes"})
        reports = (payload or {}).get("reports") if isinstance(payload, dict) else None
        if not isinstance(reports, list) or len(reports) > track_record.REPORTS_LIMIT:
            return self._json(400, {"error": f"reports must be a list of at most {track_record.REPORTS_LIMIT}"})
        return self._json(200, {"results": [self._settle(report) for report in reports]})

    def _settle(self, report):
        try:
            track_record.validate(report)
        except ValueError as exc:
            return f"rejected: {str(exc)[:200]}"
        return self.store.settle_fleet_pull(report)

    def _owner_merge_queue(self, client, payload=None, query=None):
        """Queue a PR left to the owner into Vapula's Inbox (vap-b526.4)."""
        if not client.may_report_outcomes:
            return self._json(403, {"error": "this client may not queue owner-merge items"})
        if not isinstance(payload, dict):
            return self._json(400, {"error": "body must be a JSON object"})
        repo = payload.get("repo")
        number = payload.get("number")
        url = payload.get("url")
        reason = payload.get("reason")
        head = payload.get("head") or ""
        if not isinstance(repo, str) or not track_record.REPO.fullmatch(repo):
            return self._json(400, {"error": "repo must be owner/name"})
        if type(number) is not int or number <= 0:
            return self._json(400, {"error": "number must be a positive integer"})
        if not isinstance(url, str) or not url.strip():
            return self._json(400, {"error": "url must be non-empty text"})
        if not isinstance(reason, str) or not reason.strip():
            return self._json(400, {"error": "reason must be non-empty text"})
        if not isinstance(head, str):
            return self._json(400, {"error": "head must be text"})
        try:
            batch = self.store.queue_owner_merge_pr(
                repo, number, url.strip(), reason.strip(), head=head.strip(), at=self.coord_clock(),
            )
        except approvals.ApprovalError as exc:
            code = 429 if "too many" in str(exc) else 400
            return self._json(code, {"error": str(exc)})
        return self._json(200, {"id": batch["id"]})
