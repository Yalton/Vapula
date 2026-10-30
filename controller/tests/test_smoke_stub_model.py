"""The clean-install smoke test's canned model server (tests/smoke/stub_model.py)."""

import json
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "smoke"))
import stub_model  # noqa: E402

from vapula import plan, prompts, review  # noqa: E402

WRITE_TOOL = {"type": "function", "function": {"name": "write", "parameters": {"type": "object"}}}


def body(prompt, *, tools=(WRITE_TOOL,), after=(), stream=False):
    messages = [{"role": "system", "content": "You are OpenCode."}, {"role": "user", "content": prompt}, *after]
    return {"model": "smoke-model", "messages": messages, "tools": list(tools), "stream": stream,
            **({"stream_options": {"include_usage": True}} if stream else {})}


class ReplyTests(unittest.TestCase):
    def test_file_names_match_the_controller(self):
        self.assertEqual(stub_model.PLAN_FILE, plan.PLAN_FILE)
        self.assertEqual(stub_model.REVIEW_FILE, review.PIECE_FILE)

    def test_planner_writes_a_plan_the_controller_reads(self):
        prompt = prompts.planning_prompt(repo="o/scratch", instruction="Add smoke.txt", follow_ups=[],
                                         existing_work=False)
        answer = stub_model.reply(body(prompt))
        self.assertEqual(answer["tool"], "write")
        self.assertEqual(answer["arguments"]["filePath"], "/workspace/.fleet-plan.json")
        workspace = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        (workspace / plan.PLAN_FILE).write_text(answer["arguments"]["content"])
        beads, note = plan.read_plan(workspace)
        self.assertEqual(len(beads), 1, note)

    def test_reviewer_writes_an_approving_verdict(self):
        prompt = ("Review the verified candidate at /workspace in a fresh context. "
                  f"Write only `{review.PIECE_FILE}` at the repository root as JSON")
        answer = stub_model.reply(body(prompt))
        self.assertEqual(answer["arguments"]["filePath"], "/workspace/.fleet-review.json")
        workspace = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        (workspace / review.PIECE_FILE).write_text(answer["arguments"]["content"])
        verdict, problem = review.read_verdict(workspace, "piece")
        self.assertEqual((verdict or {}).get("verdict"), "approve", problem)

    def test_builder_writes_smoke_txt_in_the_named_checkout(self):
        answer = stub_model.reply(body("You are working unattended on the repository o/s, checked out at /work/x.\n"))
        self.assertEqual(answer["arguments"], {"filePath": "/work/x/smoke.txt", "content": "Vapula smoke OK\n"})

    def test_text_after_a_tool_result_or_without_tools(self):
        after = [{"role": "assistant", "content": None, "tool_calls": []},
                 {"role": "tool", "tool_call_id": "call_smoke_1", "content": "ok"}]
        self.assertIn("text", stub_model.reply(body("anything", after=after)))
        self.assertIn("text", stub_model.reply(body("Generate a title", tools=())))

    def test_stream_chunks_carry_the_tool_call_and_usage(self):
        request = body("checked out at /workspace.", stream=True)
        chunks = stub_model.chunks(request, stub_model.reply(request))
        call = chunks[0]["choices"][0]["delta"]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "write")
        self.assertEqual(json.loads(call["function"]["arguments"])["filePath"], "/workspace/smoke.txt")
        self.assertEqual(chunks[1]["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertIn("usage", chunks[-1])


class ServerTests(unittest.TestCase):
    def setUp(self):
        stub_model.Handler.model = "smoke-model"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), stub_model.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=5) as response:
            return json.load(response)

    def post(self, payload):
        request = urllib.request.Request(self.url + "/v1/chat/completions", data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.headers.get("Content-Type"), response.read().decode()

    def test_models_and_slots(self):
        self.assertEqual(self.get("/v1/models")["data"][0]["id"], "smoke-model")
        self.assertEqual(self.get("/slots?model=smoke-model"), [{"id": 0, "is_processing": False}])

    def test_streamed_completion_is_server_sent_events(self):
        kind, text = self.post(body("checked out at /workspace.", stream=True))
        self.assertEqual(kind, "text/event-stream")
        events = [line[len("data: "):] for line in text.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        first = json.loads(events[0])
        self.assertEqual(first["choices"][0]["delta"]["tool_calls"][0]["function"]["name"], "write")

    def test_plain_completion(self):
        kind, text = self.post(body("Generate a title", tools=()))
        self.assertEqual(kind, "application/json")
        reply = json.loads(text)
        self.assertEqual(reply["choices"][0]["finish_reason"], "stop")
        self.assertTrue(reply["choices"][0]["message"]["content"])


if __name__ == "__main__":
    unittest.main()
