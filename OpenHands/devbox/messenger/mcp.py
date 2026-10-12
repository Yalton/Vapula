"""The job API as an MCP server: POST /mcp on Messenger's own port, for agents on other machines.

Streamable HTTP transport, stateless and JSON only: every POST carries one
JSON-RPC message and gets one application/json reply (202 and no body for a
notification), so there is no Mcp-Session-Id and no SSE stream; GET and DELETE
get 405, which the spec allows. Written by hand rather than with the `mcp` SDK:
the SDK is ASGI (Starlette, uvicorn, pydantic) and would need its own server
beside Messenger's http.server, while the five methods used here are a few
dozen lines.

Auth is the job API's: a client's bearer token, the same scopes, and every
tool calls the App method behind the matching /api/v1/ route, so validation
and refusals cannot drift. A refusal comes back as an isError tool result
holding the route's error text. An Origin header must be public_url's or one
of mcp_origins (DNS rebinding); a request without one, as from Claude Code, passes.

wait_for_job is a long poll: the request's own thread (http.server runs one
per request) sleeps in Store.wait, which wakes on each committed thread write, never
on the engine's thread.
"""

from __future__ import annotations

import json
import math
import sys
import threading
from collections import Counter

from messenger import config
from messenger.store import JOB_DONE

PATH = "/mcp"
# Newest first: an initialize asking for another version is answered with the first.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "vapula-jobs", "title": "Vapula fleet jobs", "version": "1.0.0"}
WAIT_DEFAULT, WAIT_LIMIT = 60, 300  # seconds
WAITS_PER_CLIENT = 4  # concurrent wait_for_job calls, each holding a request thread
TITLE_LIMIT = 80  # the PR title is the instruction's first line, cut to this

INSTRUCTIONS = (
    "Submit coding jobs to the Vapula agent fleet and follow them to a merged pull request. "
    "submit_job queues one (pass a client_ref so a retry cannot queue it twice); wait_for_job blocks until it "
    "is done or needs input; job_status shows where the code went (branch, pr_url, pr_state). A stalled job "
    "takes a send_message to continue. You see only the jobs this token submitted.")

_JOB_ID = {"type": "string", "description": "The job id submit_job returned, e.g. d-3f2a9c1b7e04"}
TOOLS = [
    {"name": "submit_job", "title": "Submit a fleet job",
     "description": "Queue a coding task for a fleet agent in one repository. The agent works on a branch, opens a "
                    "PR and merges it when checks pass. Name the agent with contact, or a tier (local, frontier) "
                    "to take the first of this token's agents in it. Returns the job (see job_status); created is "
                    "false when client_ref named a job this token already submitted.",
     "inputSchema": {"type": "object", "properties": {
         "repo": {"type": "string", "description": "owner/name, within this token's repos"},
         "new_repo": {"type": "boolean", "description": "Create a new repository instead of repo (needs "
                                                        "may_create_repo)"},
         "contact": {"type": "string", "description": "Agent id, within this token's contacts"},
         "tier": {"type": "string", "description": "Instead of contact: local or frontier, or an agent id"},
         "task": {"type": "string", "description": "What to do, 1-8000 characters"},
         "title": {"type": "string", "description": f"Optional one-line summary, up to {TITLE_LIMIT} characters; "
                                                    "it becomes the PR title"},
         "client_ref": {"type": "string", "description": "Your id for this job; resubmitting it returns the "
                                                         "existing job"},
         "callback_url": {"type": "string", "description": "Optional signed webhook for completion, within this "
                                                           "token's callback_hosts"}},
         "required": ["task"], "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
                     "openWorldHint": True}},
    {"name": "job_status", "title": "Job status",
     "description": "The job's state, whether it is done, its thread link (url), branch, current PR (pr_url, "
                    "pr_state: open, merged or closed), every PR it opened (prs), and reason or summary.",
     "inputSchema": {"type": "object", "properties": {"job_id": _JOB_ID}, "required": ["job_id"],
                     "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "wait_for_job", "title": "Wait for a job",
     "description": f"Block until the job is done (merged, failed, stopped) or needs input (stalled, needs-you), "
                    f"or until timeout_seconds (default {WAIT_DEFAULT}, at most {WAIT_LIMIT}) pass; then return "
                    f"job_status with timed_out. Call it again to keep waiting.",
     "inputSchema": {"type": "object", "properties": {
         "job_id": _JOB_ID,
         "timeout_seconds": {"type": "integer", "minimum": 0, "maximum": WAIT_LIMIT, "default": WAIT_DEFAULT}},
         "required": ["job_id"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "send_message", "title": "Message a job",
     "description": "Steer a job as the owner's message box does: a running agent gets it on the next tick; a "
                    "finished or stalled job takes it as a follow-up and runs again.",
     "inputSchema": {"type": "object", "properties": {
         "job_id": _JOB_ID, "text": {"type": "string", "description": "1-8000 characters"}},
         "required": ["job_id", "text"], "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}},
    {"name": "stop_job", "title": "Stop a job",
     "description": "Stop the job and its workers; it takes no further work. Repeating it is safe.",
     "inputSchema": {"type": "object", "properties": {"job_id": _JOB_ID}, "required": ["job_id"],
                     "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True,
                     "openWorldHint": True}},
    {"name": "list_my_jobs", "title": "List my jobs",
     "description": "This token's jobs, newest first. done: true for finished or stalled ones only, false for "
                    "those still in progress.",
     "inputSchema": {"type": "object", "properties": {
         "done": {"type": "boolean"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}},
         "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
]
_TOOL_NAMES = {tool["name"] for tool in TOOLS}

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603


class ToolError(Exception):
    """A tool refusal: an isError result carrying this text."""


def _rpc(status, message_id, *, result=None, error=None):
    body = {"jsonrpc": "2.0", "id": message_id}
    body.update({"error": error} if error is not None else {"result": result})
    return status, {"Content-Type": "application/json"}, json.dumps(body).encode()


def _http_error(status, message, headers=None):
    """A refusal before any JSON-RPC message is read: an error with no id, as the transport spec allows."""
    reply = _rpc(status, None, error={"code": INVALID_REQUEST, "message": message})
    return reply[0], {**reply[1], **(headers or {})}, reply[2]


def describe(job):
    """One line saying where the job is and where its code went."""
    parts = [f"Job {job['id']} is {job['state']}" + (f" ({job['reason']})" if job.get("reason") else "") + "."]
    if job.get("pr_url"):
        parts.append(f"PR #{job['pr_number']} {job['pr_url']} is {job.get('pr_state') or 'open'}.")
    elif job.get("prs"):
        last = job["prs"][-1]
        parts.append(f"Last PR #{last['pr_number']}{' ' + last['pr_url'] if last['pr_url'] else ''} is {last['state']}.")
    if job.get("branch"):
        parts.append(f"Branch {job['branch']}.")
    parts.append(f"Thread: {job['url']}")
    return " ".join(parts)


class Server:
    def __init__(self, app):
        self.app = app
        self.waits, self.waits_lock = Counter(), threading.Lock()  # client name -> wait_for_job calls running

    # -- transport
    def handle(self, method, headers, body):
        h = {k.lower(): v for k, v in headers.items()}
        if not self._origin_allowed(h.get("origin")):
            return _http_error(403, "origin not allowed")
        if method != "POST":
            return _http_error(405, "POST JSON-RPC messages to this endpoint; it opens no SSE stream",
                               {"Allow": "POST"})
        client = self.app.bearer_client(h)
        if client is None:
            return self.app.unauthorized()
        if not (h.get("content-type") or "").lower().startswith("application/json"):
            return _http_error(415, "Content-Type must be application/json")
        accept = (h.get("accept") or "").lower()
        if accept and not any(kind in accept for kind in ("application/json", "application/*", "*/*")):
            return _http_error(406, "this server answers with application/json")
        version = h.get("mcp-protocol-version")
        if version is not None and version not in PROTOCOL_VERSIONS:
            return _http_error(400, f"unsupported MCP-Protocol-Version {version}")
        try:
            message = json.loads(body or b"")
        except ValueError:
            return _rpc(400, None, error={"code": PARSE_ERROR, "message": "invalid JSON"})
        if isinstance(message, list):  # batches left the spec in 2025-06-18
            return _http_error(400, "send one JSON-RPC message per request")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _http_error(400, "not a JSON-RPC 2.0 message")
        if "id" not in message or "method" not in message:
            return 202, {}, b""  # a notification, or a response to a request this server never sends
        message_id = message["id"]
        if not isinstance(message_id, (str, int)) or isinstance(message_id, bool):
            return _http_error(400, "id must be a string or an integer")
        params = message.get("params", {})
        if not isinstance(message["method"], str) or not isinstance(params, dict):
            return _rpc(200, message_id, error={"code": INVALID_REQUEST, "message": "invalid request"})
        return self._request(client, message_id, message["method"], params)

    def _origin_allowed(self, origin):
        if origin is None:
            return True  # not a browser: no rebinding to defend against
        allowed = set(self.app.cfg.mcp_origins)
        public = config.origin(self.app.cfg.public_url or "")
        if public:
            allowed.add(public)
        found = config.origin(origin)
        return found != "" and found in allowed  # an empty or opaque one ("null") never passes

    def _request(self, client, message_id, method, params):
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _rpc(200, message_id, result={
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS})
        if method == "ping":
            return _rpc(200, message_id, result={})
        if method == "tools/list":
            return _rpc(200, message_id, result={"tools": TOOLS})
        if method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            if not isinstance(name, str) or name not in _TOOL_NAMES:
                return _rpc(200, message_id, error={"code": INVALID_PARAMS, "message": f"unknown tool: {name}"})
            if not isinstance(arguments, dict):
                return _rpc(200, message_id, error={"code": INVALID_PARAMS, "message": "arguments must be an object"})
            try:
                result = self.call(client, name, arguments)
            except Exception as exc:  # noqa: BLE001 - a bug in one tool is a JSON-RPC error, not a dropped request
                print(f"messenger: mcp {name} failed ({type(exc).__name__})", file=sys.stderr)
                return _rpc(200, message_id, error={"code": INTERNAL_ERROR, "message": "internal error"})
            return _rpc(200, message_id, result=result)
        return _rpc(200, message_id, error={"code": METHOD_NOT_FOUND, "message": f"method not found: {method}"})

    # -- tools
    def call(self, client, name, arguments):
        """A tools/call result: structured content mirrored as JSON text, or an isError text."""
        try:
            data = getattr(self, f"_{name}")(client, arguments)
        except ToolError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        content = [{"type": "text", "text": json.dumps(data)}]
        job = data.get("job") if isinstance(data.get("job"), dict) else data if "state" in data else None
        if job is not None:
            content.insert(0, {"type": "text", "text": describe(job)})
        return {"content": content, "structuredContent": data, "isError": False}

    def _route(self, response, ok=(200,)):
        """The JSON body of an App job route's response; its error as a ToolError otherwise."""
        status, headers, raw = response
        body = json.loads(raw or b"null")
        if status not in ok:
            error = body.get("error") if isinstance(body, dict) else None
            retry = f"; retry after {headers['Retry-After']} s" if "Retry-After" in headers else ""
            raise ToolError(f"{error or 'refused'} (HTTP {status}{retry})")
        return status, body

    @staticmethod
    def _text(arguments, key, *, required=False):
        value = arguments.get(key)
        if value is None and not required:
            return None
        if not isinstance(value, str):
            raise ToolError(f"{key} must be a string")
        return value

    def _job_id(self, arguments):
        return self._text(arguments, "job_id", required=True)

    def _contact_for(self, client, tier):
        """The first of the client's contacts, in its token's order, that takes direct tasks and is
        *tier* by id or by tier."""
        usable = [c for c in (self.app.cfg.contact(cid) for cid in client.contacts)
                  if c is not None and not c.archived and "direct" in c.modes]
        found = next((c for c in usable if c.id == tier), None) or next((c for c in usable if c.tier == tier), None)
        if found is None:
            raise ToolError(f"this client has no agent of tier {tier} that takes direct tasks")
        return found.id

    def _submit_job(self, client, arguments):
        contact, tier = self._text(arguments, "contact"), self._text(arguments, "tier")
        if (contact is None) == (tier is None):
            raise ToolError("give exactly one of contact or tier")
        task, title = self._text(arguments, "task", required=True), self._text(arguments, "title")
        if not task.strip():
            raise ToolError("task must be 1-8000 characters")
        instruction = task
        if title is not None:
            title = title.strip()
            if not title or len(title) > TITLE_LIMIT or not title.isprintable():
                raise ToolError(f"title must be one line of 1-{TITLE_LIMIT} characters")
            instruction = f"{title}\n\n{task.strip()}"  # the engine titles the PR with the first line
        payload = {"contact": contact if contact is not None else self._contact_for(client, tier),
                   "instruction": instruction}
        for key in ("repo", "new_repo", "client_ref", "callback_url"):
            if key in arguments:
                payload[key] = arguments[key]
        status, job = self._route(self.app._job_create(client, payload), ok=(200, 201))
        return {"created": status == 201, "job": job}

    def _job_status(self, client, arguments):
        return self._route(self.app._job_get(client, self._job_id(arguments)))[1]

    def _wait_for_job(self, client, arguments):
        job_id, timeout = self._job_id(arguments), arguments.get("timeout_seconds", WAIT_DEFAULT)
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout)
                or timeout < 0):
            raise ToolError("timeout_seconds must be a number of seconds")
        timeout = min(timeout, WAIT_LIMIT)
        if self.app._owned(client, job_id) is None:
            raise ToolError("no such job (HTTP 404)")
        with self.waits_lock:
            if self.waits[client.name] >= WAITS_PER_CLIENT:
                raise ToolError(f"this client already has {WAITS_PER_CLIENT} waits running; "
                                f"use job_status or wait for one to return")
            self.waits[client.name] += 1
        try:
            def settled():  # a job gone missing (deleted) ends the wait too
                row = self.app._owned(client, job_id)
                return row is None or row["state"] in JOB_DONE
            self.app.store.wait(settled, timeout)
        finally:
            with self.waits_lock:
                self.waits[client.name] -= 1
        job = self._job_status(client, arguments)
        return {**job, "timed_out": not job["done"]}

    def _send_message(self, client, arguments):
        text = self._text(arguments, "text", required=True)
        _, body = self._route(self.app._job_message(client, self._job_id(arguments), payload={"text": text}),
                              ok=(202,))
        return {"job_id": arguments["job_id"], "result": body["result"]}

    def _stop_job(self, client, arguments):
        return self._route(self.app._job_stop(client, self._job_id(arguments), payload={}))[1]

    def _list_my_jobs(self, client, arguments):
        query = {}
        if "done" in arguments:
            if not isinstance(arguments["done"], bool):
                raise ToolError("done must be true or false")
            query["done"] = ["true" if arguments["done"] else "false"]
        if "limit" in arguments:
            limit = arguments["limit"]
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise ToolError("limit must be an integer")
            query["limit"] = [str(limit)]
        return self._route(self.app._job_list(client, query=query))[1]
