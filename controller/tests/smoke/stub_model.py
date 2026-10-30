#!/usr/bin/env python3
"""A canned OpenAI-compatible model server for the clean-install smoke test.

The smoke test (clean_install.sh) runs this on the throwaway fleet host, where
worker containers reach it on docker0, as they would a real llama-server. It
answers just enough of the API for an OpenCode worker (opencode-ai with the
@ai-sdk/openai-compatible provider, see fleet/opencode_config.py) to finish a
direct job in a few requests:

- GET /v1/models lists the one model; GET /slots reports one idle llama-server
  slot, so vapula/capacity.py admits the launch.
- POST /v1/chat/completions, streamed (SSE) or not. The first turn of a session
  calls OpenCode's `write` tool once, chosen from the prompt:
    planner  (asks for .fleet-plan.json)    writes a one-bead plan
    reviewer (asks for .fleet-review.json)  writes an approving verdict
    builder  (anything else)                writes smoke.txt
  Once the conversation holds a tool result, or when no `write` tool is
  offered (OpenCode's title request), it answers with plain text and stops.

Standard library only: the host's /usr/bin/python3 runs it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SMOKE_FILE = "smoke.txt"
SMOKE_TEXT = "Vapula smoke OK\n"
PLAN_FILE = ".fleet-plan.json"  # vapula/plan.py PLAN_FILE
REVIEW_FILE = ".fleet-review.json"  # vapula/review.py PIECE_FILE
DEFAULT_WORKDIR = "/workspace"  # where fleet/isolation.py mounts the checkout
WORKDIR = re.compile(r"(?:checked out at|[Ww]orking directory:)\s*(/[^\s`'\"]*?)[.,]?(?:\s|$)")

PLAN = {"beads": [{"title": "Add smoke.txt",
                   "description": f"Add {SMOKE_FILE} at the repository root containing 'Vapula smoke OK'.",
                   "acceptance": "smoke.txt exists with that line and the existing tests pass."}]}
VERDICT = {"verdict": "approve", "notes": [], "risk": "low", "risk_reasons": ["adds one text file"]}


def _text(content) -> str:
    """A message's content as text: a string, or the text parts of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def workdir(messages) -> str:
    """The checkout path the prompts name, else the fleet's /workspace."""
    for message in messages:
        found = WORKDIR.search(_text(message.get("content")))
        if found and found.group(1) != "/":
            return found.group(1).rstrip("/")
    return DEFAULT_WORKDIR


def offers(body, name) -> bool:
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and (tool.get("function") or {}).get("name") == name:
            return True
    return False


def reply(body) -> dict:
    """What the model says next: {"text": ...} or {"tool": name, "arguments": {...}}."""
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    if not messages or messages[-1].get("role") == "tool" or not offers(body, "write"):
        return {"text": "Done. I wrote the requested file; the controller runs the tests."}
    prompt = "\n".join(_text(m.get("content")) for m in messages if m.get("role") in ("user", "system"))
    root = workdir(messages)
    if REVIEW_FILE in prompt:
        path, content = REVIEW_FILE, json.dumps(VERDICT)
    elif PLAN_FILE in prompt:
        path, content = PLAN_FILE, json.dumps(PLAN)
    else:
        path, content = SMOKE_FILE, SMOKE_TEXT
    return {"tool": "write", "arguments": {"filePath": f"{root}/{path}", "content": content}}


def _usage():
    return {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def completion(body, answer, *, created=None, call_id="call_smoke_1") -> dict:
    """A non-streamed chat.completion for *answer*."""
    message = {"role": "assistant", "content": answer.get("text")}
    finish = "stop"
    if "tool" in answer:
        message["tool_calls"] = [{"id": call_id, "type": "function", "function": {
            "name": answer["tool"], "arguments": json.dumps(answer["arguments"])}}]
        finish = "tool_calls"
    return {"id": "chatcmpl-smoke", "object": "chat.completion", "created": created or int(time.time()),
            "model": body.get("model", ""), "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": _usage()}


def chunks(body, answer, *, created=None, call_id="call_smoke_1") -> list:
    """The chat.completion.chunk objects of a streamed reply, in order (then [DONE])."""
    base = {"id": "chatcmpl-smoke", "object": "chat.completion.chunk", "created": created or int(time.time()),
            "model": body.get("model", "")}
    if "tool" in answer:
        delta = {"role": "assistant", "content": None, "tool_calls": [{
            "index": 0, "id": call_id, "type": "function",
            "function": {"name": answer["tool"], "arguments": json.dumps(answer["arguments"])}}]}
        finish = "tool_calls"
    else:
        delta = {"role": "assistant", "content": answer["text"]}
        finish = "stop"
    out = [dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}]),
           dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": finish}])]
    if (body.get("stream_options") or {}).get("include_usage"):
        out.append(dict(base, choices=[], usage=_usage()))
    return out


class Handler(BaseHTTPRequestHandler):
    model = "smoke-model"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # one line per request on stderr, for the journal
        sys.stderr.write("stub-model: " + (fmt % args) + "\n")

    def _json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802 - http.server's name
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": [{"id": self.model, "object": "model", "owned_by": "smoke"}]})
        elif path == "/slots":
            self._json(200, [{"id": 0, "is_processing": False}])
        elif path in ("/health", ""):
            self._json(200, {"status": "ok"})
        else:
            self._json(404, {"error": {"message": f"no route {path}"}})

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/")
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": {"message": "invalid JSON"}})
        if path not in ("/v1/chat/completions", "/chat/completions") or not isinstance(body, dict):
            return self._json(404, {"error": {"message": f"no route {path}"}})
        answer = reply(body)
        self.log_message("%s", json.dumps({"answer": answer.get("tool") or "text",
                                          "path": (answer.get("arguments") or {}).get("filePath")}))
        if not body.get("stream"):
            return self._json(200, completion(body, answer))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for chunk in chunks(body, answer):
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--model", default="smoke-model")
    args = parser.parse_args(argv)
    Handler.model = args.model
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"stub-model: serving {args.model} on {args.host}:{args.port}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
