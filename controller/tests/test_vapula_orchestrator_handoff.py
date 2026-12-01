"""Conformance tests for Vapula's operation-map orchestrator handoff contract v1.0 (vap-b526.1).

Covers specs/orchestrator-handoff.md §3, §4.1, §5.1–5.2, §6.1, §6.3, and §7.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from vapula import config, engine, gitea, mcp, orchestrator_handoff, server
from vapula.config import ApiClient, Config, Contact
from vapula.store import Store

TOKEN = "vap_handoff-test-token"

# Exact §3 example Work Order from specs/orchestrator-handoff.md
EXAMPLE_WORK_ORDER = {
    "contract_version": "1.0",
    "work_id": "mission.ops.factory.fixAnalyticsMcp",
    "approval_id": "apr-2026-11-23-fixAnalyticsMcp",
    "title": "Serve shortform-analytics MCP over HTTP on LLCBox",
    "description": (
        "Replace stdio-only MCP transport with Streamable HTTP on /mcp serving "
        "list_content, get_content, and account_analytics on LLCBox."
    ),
    "repo": "example-owner/example-app",
    "repos": ["example-owner/example-app"],
    "tracker_ref": {
        "kind": "forgejo_issue",
        "id": "13",
        "url": "https://gitea.example/example-owner/example-app/issues/13",
    },
    "done_when": {
        "command": "cd shortform-analytics && npm run typecheck && npx vitest run",
        "live_check": "POST http://192.168.1.41:5010/mcp serves all 3 tools with bearer auth",
    },
    "goals": [
        "mission.chainshot.attention",
        "mission.sephira.publish",
    ],
    "budget_class": "frontier",
    "git_authority_source": ".fleet.json",
    "created_at": "2026-11-23T20:00:00Z",
}

# Exact §3 example Cancel Request from specs/orchestrator-handoff.md
EXAMPLE_CANCEL_REQUEST = {
    "contract_version": "1.0",
    "work_id": "mission.ops.factory.fixAnalyticsMcp",
    "approval_id": "apr-2026-11-23-fixAnalyticsMcp",
    "reason": "approval_withdrawn",
    "requested_at": "2026-11-23T20:15:00Z",
}


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class HandoffSchemaTests(unittest.TestCase):
    def test_parses_spec_example_work_order_and_ignores_unknown_minor_fields(self):
        extended = {**EXAMPLE_WORK_ORDER, "contract_version": "1.2", "future_optional_flag": True}
        parsed = orchestrator_handoff.parse_work_order(extended)
        self.assertEqual(parsed["contract_version"], "1.2")
        self.assertEqual(parsed["work_id"], EXAMPLE_WORK_ORDER["work_id"])
        self.assertEqual(parsed["done_when"]["command"], EXAMPLE_WORK_ORDER["done_when"]["command"])
        self.assertNotIn("future_optional_flag", parsed)

    def test_rejects_unsupported_major_version_and_invalid_fields(self):
        for bad in (
            {**EXAMPLE_WORK_ORDER, "contract_version": "2.0"},
            {**EXAMPLE_WORK_ORDER, "work_id": "x" * 201},
            {**EXAMPLE_WORK_ORDER, "work_id": "bad\nwork-id"},
            {**EXAMPLE_WORK_ORDER, "budget_class": "unlimited"},
            {**EXAMPLE_WORK_ORDER, "git_authority_source": "README.md"},
            {**EXAMPLE_WORK_ORDER, "done_when": {}},
            {**EXAMPLE_WORK_ORDER, "goals": []},
            {**EXAMPLE_WORK_ORDER, "repo": "not-a-repo"},
            {**EXAMPLE_WORK_ORDER, "created_at": "not-a-date"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(orchestrator_handoff.HandoffError):
                    orchestrator_handoff.parse_work_order(bad)

    def test_stopping_maps_to_cancelled_and_done_when_passed_requires_merge_or_met_goal(self):
        self.assertEqual(orchestrator_handoff.map_job_state({"state": "stopping"}), "cancelled")
        # Plain "done" without a merged PR or met goal must NOT claim done_when_passed=True.
        unverified_done = orchestrator_handoff.project_status({
            "id": "j-1", "state": "done", "updated_at": "2026-11-24T00:00:00Z", "url": "http://ctrlhost/j-1",
        })
        self.assertEqual(unverified_done["state"], "done")
        self.assertFalse(unverified_done["done_when_passed"])
        merged = orchestrator_handoff.project_status({
            "id": "j-2", "state": "merged", "pr_state": "merged",
            "updated_at": "2026-11-24T00:00:00Z", "url": "http://ctrlhost/j-2",
        })
        self.assertTrue(merged["done_when_passed"])

    def test_parses_spec_example_cancel_request_and_rejects_bad_reason(self):
        parsed = orchestrator_handoff.parse_cancel_request(EXAMPLE_CANCEL_REQUEST)
        self.assertEqual(parsed["work_id"], EXAMPLE_WORK_ORDER["work_id"])
        self.assertEqual(parsed["reason"], "approval_withdrawn")
        with self.assertRaises(orchestrator_handoff.HandoffError):
            orchestrator_handoff.parse_cancel_request({**EXAMPLE_CANCEL_REQUEST, "reason": "bored"})

    def test_format_and_extract_round_trip(self):
        task = orchestrator_handoff.format_work_order_task(EXAMPLE_WORK_ORDER)
        extracted = orchestrator_handoff.extract_work_order(task)
        self.assertEqual(extracted, orchestrator_handoff.parse_work_order(EXAMPLE_WORK_ORDER))
        self.assertIsNone(orchestrator_handoff.extract_work_order("plain task without handoff block"))


class HandoffRoundTripTests(unittest.TestCase):
    """§7 Conformance tests against Vapula's real Store, App, JobApiRoutes, MCP, and Engine."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "vapula.db")
        self.client = ApiClient(
            "opmodel", _sha(TOKEN), ("local", "claude"), ("example-owner/*",),
            False, (), "s" * 40, config.MAX_OPEN_JOBS,
            False, False, False, False, False, False,
        )
        self.cfg = Config(
            (
                Contact("local", "Local", "local", None, ("direct",)),
                Contact("claude", "Claude", "frontier", "claude", ("direct",)),
            ),
            ("example-owner/*",),
            config.hash_password("pw"),
            api_clients=(self.client,),
            public_url="http://controller.example:8080",
        )
        self.git = MagicMock(spec=gitea.Client)
        self.git.base = "https://gitea.example"
        self.eng = engine.Engine(
            self.store, self.cfg, self.git, MagicMock(),
            workspace_root=self.root, token="gitea-tok",
        )
        self.app = server.App(
            self.cfg, self.store, self.eng, wake=threading.Event(), ui_dir=self.root,
            gitea_url="https://gitea.example",
        )
        self.mcp = mcp.Server(self.app)

    def _call_mcp(self, name: str, arguments: dict):
        return getattr(self.mcp, f"_{name}")(self.client, arguments)

    def test_conformance_1_idempotent_intake_and_validation(self):
        """§7.1: submitting the same Work Order twice creates one job and returns created=False;
        ordinary jobs quoting an opmodel-handoff fence are NOT treated as handoffs."""
        task = orchestrator_handoff.format_work_order_task(EXAMPLE_WORK_ORDER)
        first = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": task,
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })
        second = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": task,
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["job"]["id"], second["job"]["id"])
        self.assertEqual(first["job"]["handoff"]["state"], "claimed")
        self.assertEqual(first["job"]["handoff"]["work_id"], EXAMPLE_WORK_ORDER["work_id"])
        self.assertEqual(first["job"]["handoff"]["orchestrator"], "vapula")

        # Ordinary job quoting a broken opmodel-handoff fence (handoff omitted/False) succeeds untouched.
        quoted = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "local",
            "task": "Quote this example:\n```json opmodel-handoff\n{\"contract_version\": \"2.0\"}\n```",
            "client_ref": "ordinary-ref-1",
        })
        self.assertTrue(quoted["created"])
        self.assertEqual(quoted["job"]["client_ref"], "ordinary-ref-1")
        self.assertNotIn("handoff", quoted["job"])

        # Ordinary job quoting a valid opmodel-handoff fence with matching client_ref (handoff omitted)
        # still does NOT get a handoff projection (strictly opt-in via stored handoff flag).
        quoted_valid = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "local",
            "task": orchestrator_handoff.format_work_order_task(
                {**EXAMPLE_WORK_ORDER, "work_id": "mission.ops.factory.notOptedIn"}
            ),
            "client_ref": "mission.ops.factory.notOptedIn",
        })
        self.assertTrue(quoted_valid["created"])
        self.assertNotIn("handoff", quoted_valid["job"])

        # MCP submit_job inputSchema advertises handoff (required because additionalProperties is False).
        submit_schema = next(t["inputSchema"] for t in mcp.TOOLS if t["name"] == "submit_job")
        self.assertIn("handoff", submit_schema["properties"])
        self.assertEqual(submit_schema["properties"]["handoff"]["type"], "boolean")

        # Unsupported contract major version is rejected when handoff=True.
        bad_task = orchestrator_handoff.format_work_order_task(EXAMPLE_WORK_ORDER).replace('"1.0"', '"2.0"', 1)
        with self.assertRaises(mcp.ToolError):
            self._call_mcp("submit_job", {
                "repo": EXAMPLE_WORK_ORDER["repo"],
                "tier": "frontier",
                "task": bad_task,
                "client_ref": "other-work-id",
                "handoff": True,
            })

    def test_conformance_2_full_round_trip_claimed_working_pr_open_done(self):
        """§7.2: claimed -> working -> pr_open (with pr_url) -> done (with done_when_passed=True)."""
        task = orchestrator_handoff.format_work_order_task(EXAMPLE_WORK_ORDER)
        created = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": task,
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })
        jid = created["job"]["id"]

        # 1. claimed
        report = self._call_mcp("job_status", {"job_id": jid})["handoff"]
        self.assertEqual(report["state"], "claimed")
        self.assertFalse(report["done_when_passed"])
        self.assertIsNone(report["pr_url"])
        self.assertIsNone(report["reason"])
        self.assertTrue(report["updated_at"])

        # 2. working
        self.store.set_state(jid, "running")
        report = self._call_mcp("job_status", {"job_id": jid})["handoff"]
        self.assertEqual(report["state"], "working")
        self.assertFalse(report["done_when_passed"])
        self.assertIn("http://controller.example:8080/", report["url"])

        # 3. pr_open
        pr_url = "https://gitea.example/example-owner/example-app/pulls/23"
        self.store.set_state(jid, "awaiting-ci", pr_number=23, pr_url=pr_url)
        report = self._call_mcp("job_status", {"job_id": jid})["handoff"]
        self.assertEqual(report["state"], "pr_open")
        self.assertEqual(report["pr_url"], pr_url)
        self.assertFalse(report["done_when_passed"])

        # 4. done
        self.store.set_state(jid, "merged", pr_number=23, pr_url=pr_url)
        report = self._call_mcp("job_status", {"job_id": jid})["handoff"]
        self.assertEqual(report["state"], "done")
        self.assertTrue(report["done_when_passed"])
        self.assertEqual(report["pr_url"], pr_url)
        self.assertIsNone(report["reason"])

        # Visible in list_my_jobs too
        listed = self._call_mcp("list_my_jobs", {"done": True})["jobs"]
        self.assertEqual(listed[0]["handoff"]["work_id"], EXAMPLE_WORK_ORDER["work_id"])
        self.assertEqual(listed[0]["handoff"]["state"], "done")

    def test_conformance_3_cancellation_reissue_and_done_noop(self):
        """§7.3: stop_job halts active work; a re-issued order with a new approval_id starts a new job;
        cancelling an already-merged handoff job reports clearly that it was not stopped."""
        task = orchestrator_handoff.format_work_order_task(EXAMPLE_WORK_ORDER)
        jid = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": task,
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })["job"]["id"]
        self.store.set_state(jid, "running")
        stopped = self._call_mcp("stop_job", {"job_id": jid})
        self.assertEqual(stopped["handoff"]["state"], "cancelled")
        self.assertTrue(stopped["handoff"]["reason"])

        # Re-submitting with the SAME approval_id returns the cancelled job (idempotent).
        same = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": task,
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })
        self.assertFalse(same["created"])
        self.assertEqual(same["job"]["id"], jid)

        # A rejected re-issue (e.g. invalid callback_url) must NOT clear the dead job's client_ref.
        reissued_order = {**EXAMPLE_WORK_ORDER, "approval_id": "apr-2026-11-24-fixAnalyticsMcp-v2"}
        with self.assertRaises(mcp.ToolError):
            self._call_mcp("submit_job", {
                "repo": EXAMPLE_WORK_ORDER["repo"],
                "tier": "frontier",
                "task": orchestrator_handoff.format_work_order_task(reissued_order),
                "client_ref": EXAMPLE_WORK_ORDER["work_id"],
                "callback_url": "http://forbidden.example/hook",
                "handoff": True,
            })
        self.assertEqual(self.store.thread(jid)["client_ref"], EXAMPLE_WORK_ORDER["work_id"])

        # Re-issuing with a NEW approval_id and valid fields starts a fresh job for the same work_id.
        reissued = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": orchestrator_handoff.format_work_order_task(reissued_order),
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })
        self.assertTrue(reissued["created"])
        self.assertNotEqual(reissued["job"]["id"], jid)
        self.assertEqual(reissued["job"]["handoff"]["state"], "claimed")

        # A handoff job already merged stays done on stop_job and clearly reports stopped=False.
        jid2 = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": orchestrator_handoff.format_work_order_task(
                {**EXAMPLE_WORK_ORDER, "work_id": "mission.ops.factory.alreadyDone"}
            ),
            "client_ref": "mission.ops.factory.alreadyDone",
            "handoff": True,
        })["job"]["id"]
        self.store.set_state(jid2, "merged", pr_number=24, pr_url="https://gitea.example/example-owner/example-app/pulls/24")
        after = self._call_mcp("stop_job", {"job_id": jid2})
        self.assertEqual(after["handoff"]["state"], "done")
        self.assertFalse(after["stopped"])
        self.assertIn("not stopped: already merged", after["stop_result"])

    def test_conformance_5_blocked_path(self):
        """§7.5: stalled/failed/usage-wait transitions to blocked with a non-empty reason."""
        task = orchestrator_handoff.format_work_order_task(EXAMPLE_WORK_ORDER)
        jid = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": task,
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })["job"]["id"]
        self.store.set_state(jid, "stalled", "missing Forgejo write permission")
        report = self._call_mcp("job_status", {"job_id": jid})["handoff"]
        self.assertEqual(report["state"], "blocked")
        self.assertEqual(report["reason"], "missing Forgejo write permission")
        self.assertFalse(report["done_when_passed"])

    def test_conformance_6_git_authority_pr_stays_pr_open(self):
        """§7.6: a repo with git_authority.merge='pr' hands the PR to the owner and stays pr_open."""
        task = orchestrator_handoff.format_work_order_task(EXAMPLE_WORK_ORDER)
        jid = self._call_mcp("submit_job", {
            "repo": EXAMPLE_WORK_ORDER["repo"],
            "tier": "frontier",
            "task": task,
            "client_ref": EXAMPLE_WORK_ORDER["work_id"],
            "handoff": True,
        })["job"]["id"]
        pr_url = "https://gitea.example/example-owner/example-app/pulls/25"
        self.store.set_state(jid, "awaiting-ci", pr_number=25, pr_url=pr_url)

        real_git = gitea.Client("https://gitea.example", "tok")
        eng = engine.Engine(self.store, self.cfg, real_git, MagicMock(), workspace_root=self.root, token="tok")

        def fake_request(path, method="GET", payload=None):
            if path == "/repos/example-owner/example-app/pulls/25":
                return {"number": 25, "state": "open", "head": {"sha": "abc123"},
                        "mergeable": True, "html_url": pr_url}
            if path == "/repos/example-owner/example-app/commits/abc123/status":
                return {"statuses": [{"status": "success"}]}
            if path == "/repos/example-owner/example-app/contents/.fleet.json":
                cfg_bytes = json.dumps({"git_authority": {"merge": "pr"}}).encode()
                return {"encoding": "base64", "content": base64.b64encode(cfg_bytes).decode()}
            self.fail(f"unexpected Gitea API call: {method} {path}")

        with patch.object(real_git, "request", side_effect=fake_request):
            eng.step(self.store.thread(jid))

        status = self._call_mcp("job_status", {"job_id": jid})
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["pr_state"], "open")
        self.assertEqual(status["handoff"]["state"], "pr_open")
        self.assertEqual(status["handoff"]["pr_url"], pr_url)
        self.assertFalse(status["handoff"]["done_when_passed"])

    def test_signed_orchestrator_order_verifies_with_mail_signing(self):
        """§6.3: orchestrator orders signed via mail_signing.py verify as role='orchestrator'."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        key_dir = self.root / "keys"
        key_dir.mkdir(mode=0o700)
        key_path = key_dir / "orch.pem"
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ))
        os.chmod(key_path, 0o600)
        pub_b64 = base64.b64encode(
            key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        ).decode("ascii")
        trust_path = key_dir / "trusted-signers.json"
        trust_path.write_text(json.dumps({"orch-main": {"role": "orchestrator", "publicKey": pub_b64}}))
        os.chmod(trust_path, 0o600)

        env = {
            "VAPULA_MAIL_SIGNING_KEY_FILE": str(key_path),
            "VAPULA_MAIL_SIGNING_KEY_ID": "orch-main",
            "VAPULA_MAIL_TRUSTED_SIGNERS": str(trust_path),
        }
        with patch.dict(os.environ, env, clear=False):
            signed = orchestrator_handoff.sign_orchestrator_order(
                "cs-orch01", "cs-worker02", EXAMPLE_WORK_ORDER
            )
            mail_signing = orchestrator_handoff._load_mail_signing()
            role, key_id = mail_signing.verify(
                {"from": {"sessionId": "cs-orch01"}, "body": signed["body"], "metadata": signed["metadata"]},
                "cs-worker02",
                now=int(time.time()),
            )
        self.assertEqual((role, key_id), ("orchestrator", "orch-main"))
        self.assertEqual(
            orchestrator_handoff.extract_work_order(signed["body"])["work_id"],
            EXAMPLE_WORK_ORDER["work_id"],
        )

        # Missing signing config fails closed.
        with patch.dict(os.environ, {"VAPULA_MAIL_SIGNING_KEY_FILE": "", "VAPULA_MAIL_SIGNING_KEY_ID": ""}):
            with self.assertRaises(orchestrator_handoff.HandoffError):
                orchestrator_handoff.sign_orchestrator_order("cs-orch01", "cs-worker02", EXAMPLE_WORK_ORDER)


if __name__ == "__main__":
    unittest.main()
