"""Antigravity's credential home, usage poll and per-worker home copies (vap-ysdr).

No test runs agy: the poll's runner is a fake, and the /usage shapes below are
written from the documented retrieveUserQuota fields (per-model remainingFraction
and resetTime), not from a real sample.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fleet import antigravity, subscription, usage

NOW = datetime(2026, 11, 3, 12, tzinfo=timezone.utc).timestamp()


def signed_in(root: Path) -> Path:
    home = root / "antigravity"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (home / ".gemini" / "oauth_creds.json").write_text('{"refresh_token": "1//secret-refresh"}')
    (home / ".gemini" / "antigravity-cli" / "settings.json").write_text('{"model": "gemini-4-argon"}')
    return home


def credits_reply(balance):
    return json.dumps({"status": "SUCCESS", "command": {"name": "credits", "data": {
        "remaining_credits": balance, "upgrade_uri": "https://antigravity.google/g1-upgrade"}}})


class FakeRun:
    """agy's runner: *out* answers /usage; /credits answers *credits* (agy 1.4.12's real shape)."""

    def __init__(self, code=0, out="", err="", credits=None):
        self.reply, self.calls = (code, out, err), []
        self.credits = (0, credits_reply(0), "") if credits is None else credits

    def __call__(self, argv, env, cwd, timeout):
        self.calls.append((argv, env, cwd, timeout))
        return self.credits if "/credits" in argv else self.reply


class ParseUsageTests(unittest.TestCase):
    def test_camel_case_buckets_gate_on_the_worst_one(self):
        body = {"buckets": [
            {"modelId": "gemini-4-argon", "tokenType": "REQUESTS", "remainingFraction": 0.75,
             "resetTime": "2026-11-04T00:00:00Z"},
            {"modelId": "gemini-3.7-flash", "remainingFraction": 0.2, "resetTime": "2026-11-03T17:00:00Z"}]}
        window = antigravity.parse_usage(json.dumps(body), NOW)
        self.assertAlmostEqual(window["quota"], 80.0)
        self.assertEqual(window["resets_at"], {"quota": datetime(2026, 11, 3, 17, tzinfo=timezone.utc).timestamp()})
        self.assertEqual(window["buckets"], {"gemini-4-argon": 25.0, "gemini-3.7-flash": 80.0})
        self.assertTrue(usage.measured(window, "antigravity"))

    def test_snake_case_percentages_nested_anywhere(self):
        body = {"plan": "pro", "quota": {"models": [
            {"model_id": "gemini-4-argon", "remaining_percent": 40, "reset_in_seconds": 600}]}}
        window = antigravity.parse_usage(json.dumps(body), NOW)
        self.assertAlmostEqual(window["quota"], 60.0)
        self.assertEqual(window["resets_at"], {"quota": NOW + 600})

    def test_a_json_line_after_other_output(self):
        out = "Fetching quota...\n" + json.dumps({"remaining_fraction": 1.0}) + "\n"
        self.assertEqual(antigravity.parse_usage(out, NOW)["quota"], 0.0)

    def test_the_watched_models_narrow_the_gate(self):
        body = {"buckets": [{"modelId": "gemini-4-argon", "remainingFraction": 0.9},
                            {"modelId": "gemini-3-pro-image", "remainingFraction": 0.0}]}
        window = antigravity.parse_usage(json.dumps(body), NOW, models=("argon",))
        self.assertAlmostEqual(window["quota"], 10.0)

    # agy 1.4.12's real `/usage --output-format json` reply on a Google AI Pro account (2026-11-03).
    REAL = {"conversation_id": "", "status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "description": "Models within this group: Gemini Flash, Gemini Pro", "buckets": [
            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.7268294095993042, "reset_time": "2026-11-09T23:56:22Z"},
            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 0.5050865411758423, "reset_time": "2026-11-03T22:29:47Z"}]},
        {"name": "Claude and GPT models", "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
         "buckets": [
            {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 1, "reset_time": "2026-11-10T20:22:13Z"},
            {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 1, "reset_time": "2026-11-04T01:22:13Z"}]},
        {"name": "Gemini 4 Argon", "description": "For paid Pro plans, Argon quota is separate.", "buckets": [
            {"id": "gemini-argon-wtu-weekly", "name": "Gemini 4 Argon Weekly Limit", "window": "weekly",
             "remaining_fraction": 0.12910786271095276, "reset_time": "2026-11-09T23:54:35Z"}]}]}}}

    def test_the_real_reply_names_each_bucket_by_its_group(self):
        window = antigravity.parse_usage(json.dumps(self.REAL), NOW)
        self.assertEqual(set(window["buckets"]), {
            "Gemini Models: Weekly Limit Remaining", "Gemini Models: Five Hour Limit Remaining",
            "Claude and GPT models: Weekly Limit Remaining", "Claude and GPT models: Five Hour Limit Remaining",
            "Gemini 4 Argon: Gemini 4 Argon Weekly Limit"})
        # Watching everything, the nearly spent Argon bucket gates all of it.
        self.assertAlmostEqual(window["quota"], 87.089214, places=3)

    def test_watching_flash_gates_on_the_gemini_group_only(self):
        window = antigravity.parse_usage(json.dumps(self.REAL), NOW, models=("flash",))
        self.assertAlmostEqual(window["quota"], 49.491346, places=3)
        self.assertEqual(window["resets_at"], {"quota": datetime(2026, 11, 3, 22, 29, 47, tzinfo=timezone.utc).timestamp()})

    def test_watching_argon_still_gates_on_argon(self):
        window = antigravity.parse_usage(json.dumps(self.REAL), NOW, models=("argon",))
        self.assertAlmostEqual(window["quota"], 87.089214, places=3)

    def test_unusable_output_is_a_poll_error(self):
        for out in ("", "not json", json.dumps({"plan": "pro"}), json.dumps({"remainingFraction": 1.7}),
                    json.dumps({"remainingFraction": "half"}), json.dumps([{"remaining_percent": None}])):
            with self.subTest(out=out), self.assertRaises(subscription.PollError):
                antigravity.parse_usage(out, NOW)

    def test_a_bad_reset_time_is_only_advisory(self):
        body = {"buckets": [{"modelId": "m", "remainingFraction": 0.0, "resetTime": "soon"}]}
        window = antigravity.parse_usage(json.dumps(body), NOW)
        self.assertEqual(window["quota"], 100.0)
        self.assertNotIn("resets_at", window)


class PollTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_sign_in_is_not_configured_and_runs_nothing(self):
        run = FakeRun()
        with self.assertRaises(antigravity.NotConfigured):
            antigravity.usage_window(self.root / "antigravity", run=run, now=NOW, binary="/bin/agy")
        self.assertEqual(run.calls, [])
        self.assertTrue(issubclass(antigravity.NotConfigured, subscription.CredentialMissing))

    def test_the_poll_runs_agy_usage_on_the_master_home_with_credits_off(self):
        home = signed_in(self.root)
        run = FakeRun(out=json.dumps({"buckets": [{"modelId": "m", "remainingFraction": 0.5}]}))
        window = antigravity.usage_window(home, run=run, now=NOW, binary="/opt/agy")
        self.assertEqual(window["quota"], 50.0)
        self.assertEqual(window["credits"], 0.0)
        (argv, env, cwd, timeout), credits = run.calls
        self.assertEqual(credits[0][:3], ["/opt/agy", "-p", "/credits"])
        self.assertEqual(json.loads(credits[0][credits[0].index("--settings") + 1]), {"useG1Credits": False})
        self.assertEqual(argv[:5], ["/opt/agy", "-p", "/usage", "--output-format", "json"])
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"useG1Credits": False})
        self.assertEqual(env["HOME"], str(home))
        self.assertEqual(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
        # No D-Bus: agy keeps the token in its file storage, never the host keyring.
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", env)
        self.assertEqual(cwd, str(home))
        self.assertGreater(timeout, 0)

    def test_an_expired_sign_in_needs_the_owner(self):
        home = signed_in(self.root)
        for err in (
            "error: Authentication expired. Please log back in.",
            "Error: authentication required. Run 'agy' to log in, then retry.",
            "error: authentication failed or timed out",
        ):
            with self.subTest(err=err):
                run = FakeRun(code=1, err=err)
                with self.assertRaises(subscription.CredentialMissing):
                    antigravity.usage_window(home, run=run, now=NOW, binary="/bin/agy")

    def test_default_poll_timeout_stays_under_http_client_budget_timeout(self):
        home = signed_in(self.root)
        run = FakeRun(out=json.dumps({"buckets": [{"modelId": "m", "remainingFraction": 0.5}]}))
        antigravity.usage_window(home, run=run, now=NOW, binary="/opt/agy")
        self.assertEqual(antigravity.POLL_TIMEOUT, 12)
        self.assertEqual(run.calls[0][3], 12)

    def test_a_failed_run_is_a_redacted_poll_error(self):
        home = signed_in(self.root)
        run = FakeRun(code=3, err='AGY_ERROR: {"status": "UNAVAILABLE"} Bearer ya29.secret-token')
        with self.assertRaises(subscription.PollError) as caught:
            antigravity.usage_window(home, run=run, now=NOW, binary="/bin/agy")
        self.assertNotIsInstance(caught.exception, subscription.CredentialMissing)
        self.assertNotIn("ya29.secret-token", str(caught.exception))
        self.assertIn("exited 3", str(caught.exception))

    def test_a_credit_balance_keeps_antigravity_gated(self):
        home = signed_in(self.root)
        run = FakeRun(out=json.dumps({"buckets": [{"modelId": "m", "remainingFraction": 1.0}]}),
                      credits=(0, credits_reply(250), ""))
        with self.assertRaises(subscription.PollError) as caught:
            antigravity.usage_window(home, run=run, now=NOW, binary="/bin/agy")
        self.assertIn("250 AI credits", str(caught.exception))

    def test_an_unreadable_balance_keeps_antigravity_gated(self):
        home = signed_in(self.root)
        usage_ok = json.dumps({"buckets": [{"modelId": "m", "remainingFraction": 1.0}]})
        for reply in ((0, "Remaining credits\t0\n", ""), (0, credits_reply(-1), ""), (0, credits_reply("0"), ""),
                      (2, "", "boom")):
            with self.subTest(reply=reply), self.assertRaises(subscription.PollError):
                antigravity.usage_window(home, run=FakeRun(out=usage_ok, credits=reply), now=NOW, binary="/bin/agy")

    def test_a_missing_binary_is_a_poll_error(self):
        home = signed_in(self.root)
        with self.assertRaises(subscription.PollError):
            antigravity.usage_window(home, now=NOW, binary=str(self.root / "no-agy"))


class WorkerHomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = signed_in(self.root)
        self.copies = self.root / "copies"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_copy_is_group_readable_and_turns_credits_off(self):
        copy = antigravity.copy_home(self.home, self.copies, "fleet-direct-0123456789abcdef")
        self.assertEqual(copy, self.copies / "fleet-direct-0123456789abcdef")
        token = copy / ".gemini" / "oauth_creds.json"
        self.assertEqual(token.read_text(), '{"refresh_token": "1//secret-refresh"}')
        # The worker runs as 10001:1000: it reads the copy through the group.
        self.assertTrue(token.stat().st_mode & 0o040)
        self.assertFalse(token.stat().st_mode & 0o007)
        settings = json.loads((copy / ".gemini" / "antigravity-cli" / "settings.json").read_text())
        self.assertIs(settings["useG1Credits"], False)
        self.assertEqual(settings["trustedWorkspaces"], ["/workspace"])
        self.assertEqual(settings["model"], "gemini-4-argon")  # the owner's other settings stay
        # The master is never changed.
        master = json.loads((self.home / ".gemini" / "antigravity-cli" / "settings.json").read_text())
        self.assertNotIn("useG1Credits", master)

    def test_the_session_settings_sit_outside_the_home_the_agent_can_write(self):
        copy = antigravity.copy_home(self.home, self.copies, "fleet-direct-0123456789abcdef",
                                     read_only=True, writable=("PLAN.md",))
        # Outside .gemini: the worker copies .gemini into its writable home; this file it
        # only reads, from the read-only mount, through --settings.
        session = copy / antigravity.SESSION_SETTINGS
        self.assertEqual(session.parent, copy)
        loaded = json.loads(session.read_text())
        self.assertIs(loaded["useG1Credits"], False)
        self.assertEqual(loaded["permissions"]["deny"][0], "command(*)")
        self.assertFalse(session.stat().st_mode & 0o222 & ~0o200)

    def test_a_read_only_copy_allows_only_reading_and_the_named_files(self):
        copy = antigravity.copy_home(self.home, self.copies, "fleet-direct-0123456789abcdef",
                                     read_only=True, writable=("PLAN.md",))
        settings = json.loads((copy / ".gemini" / "antigravity-cli" / "settings.json").read_text())
        self.assertEqual(settings["permissions"]["allow"], ["read_file(/workspace)", "write_file(/workspace/PLAN.md)"])
        self.assertIn("command(*)", settings["permissions"]["deny"])
        self.assertEqual(settings["permissions"]["ask"], [])

    def test_a_read_only_team_copy_allows_the_team_tools_by_name(self):
        copy = antigravity.copy_home(self.home, self.copies, "fleet-direct-0123456789abcdef",
                                     read_only=True, team=True)
        permissions = json.loads((copy / ".gemini" / "antigravity-cli" / "settings.json").read_text())["permissions"]
        self.assertEqual(permissions["allow"], ["read_file(/workspace)", "mcp(team/send_to_agent)",
                                                "mcp(team/read_inbox)", "mcp(team/list_team)"])
        # No blanket mcp(*) deny, which would refuse the team tools too; headless agy denies the rest.
        self.assertEqual(permissions["deny"], ["command(*)", "read_url(*)", "execute_url(*)"])
        solo = antigravity.worker_settings({}, read_only=True)
        self.assertIn("mcp(*)", solo["permissions"]["deny"])

    def test_no_sign_in_refuses_a_copy(self):
        with self.assertRaises(antigravity.NotConfigured):
            antigravity.copy_home(self.root / "nobody", self.copies, "fleet-direct-0123456789abcdef")

    def test_links_and_foreign_names_are_refused_or_skipped(self):
        (self.home / ".gemini" / "elsewhere").symlink_to("/etc")
        copy = antigravity.copy_home(self.home, self.copies, "fleet-worker-0123456789abcdef")
        self.assertFalse(os.path.lexists(copy / ".gemini" / "elsewhere"))
        with self.assertRaises(ValueError):
            antigravity.copy_home(self.home, self.copies, "../escape")

    def test_a_claim_counts_and_copies_under_one_lock(self):
        import fcntl
        import os
        held = []

        def copy(*args, **kwargs):
            fd = os.open(self.copies / antigravity.CAP_LOCK, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(fd)
            return real(*args, **kwargs)

        real = antigravity.copy_home
        with patch.object(antigravity, "copy_home", side_effect=copy):
            antigravity.claim_home(self.home, self.copies, "fleet-direct-0123456789abcdef",
                                   limit=1, states=lambda names: {})
        self.assertEqual(held, [True])
        # The first claim's copy counts (young, its container not created yet): a second waits.
        with self.assertRaises(antigravity.Busy):
            antigravity.claim_home(self.home, self.copies, "fleet-worker-0123456789abcdef",
                                   limit=1, states=lambda names: {})
        self.assertFalse((self.copies / "fleet-worker-0123456789abcdef").exists())

    def test_the_reapers_sweep_removes_copies_whose_container_is_gone(self):
        antigravity.copy_home(self.home, self.copies, "fleet-direct-0123456789abcdef")
        antigravity.copy_home(self.home, self.copies, "fleet-worker-0123456789abcdef")
        old = time.time() - antigravity.SWEEP_GRACE - 10
        for name in ("fleet-direct-0123456789abcdef", "fleet-worker-0123456789abcdef"):
            os.utime(self.copies / name, (old, old))
        states = lambda names: {"fleet-worker-0123456789abcdef": "running"}
        self.assertEqual(antigravity.sweep(self.copies, states), ["fleet-direct-0123456789abcdef"])
        self.assertTrue((self.copies / "fleet-worker-0123456789abcdef").exists())

        def down(names):
            raise RuntimeError("docker is not answering")
        self.assertEqual(antigravity.sweep(self.copies, down), [])  # nothing removed blind
        self.assertEqual(antigravity.sweep(self.root / "none", states), [])

    def test_a_copy_is_private_to_the_owner_and_the_workers_group(self):
        copy = antigravity.copy_home(self.home, self.copies, "fleet-direct-0123456789abcdef")
        for path in [copy, *copy.rglob("*")]:
            self.assertFalse(path.stat().st_mode & 0o007, path)  # no other user reads the token
            self.assertFalse(path.stat().st_mode & 0o020, path)  # and the group writes nothing

    def test_remove_home_drops_the_copy(self):
        antigravity.copy_home(self.home, self.copies, "fleet-direct-0123456789abcdef")
        antigravity.remove_home(self.copies, "fleet-direct-0123456789abcdef")
        self.assertFalse((self.copies / "fleet-direct-0123456789abcdef").exists())
        antigravity.remove_home(self.copies, "fleet-direct-0123456789abcdef")  # idempotent
        antigravity.remove_home(self.copies, "not a worker")  # never outside the copies

    def test_sweep_removes_copies_whose_container_is_gone(self):
        for name in ("fleet-direct-000000000000000a", "fleet-direct-000000000000000b"):
            antigravity.copy_home(self.home, self.copies, name)
        states = lambda names: {"fleet-direct-000000000000000a": "running", "fleet-direct-000000000000000b": ""}
        # A fresh copy may be a launch whose container does not exist yet: kept, and counted.
        self.assertEqual(antigravity.sweep_homes(self.copies, states),
                         {"fleet-direct-000000000000000a": "running", "fleet-direct-000000000000000b": "created"})
        self.assertEqual(antigravity.running(self.copies, states), 2)
        live = antigravity.sweep_homes(self.copies, states, now=time.time() + antigravity.SWEEP_GRACE + 1)
        self.assertEqual(live, {"fleet-direct-000000000000000a": "running"})
        self.assertTrue((self.copies / "fleet-direct-000000000000000a").exists())
        self.assertFalse((self.copies / "fleet-direct-000000000000000b").exists())
        self.assertEqual(antigravity.sweep_homes(self.root / "none", lambda names: {}), {})

    def test_parse_models_reads_tab_separated_lines_and_deduplicates(self):
        out = (
            "Fetching available models...\n"
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-neon-high\tDuplicate Ignored\n"
            "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
            "\n"
        )
        self.assertEqual(antigravity.parse_models(out), [
            {"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
            {"id": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"},
        ])
        with self.assertRaises(subscription.PollError):
            antigravity.parse_models("Fetching available models...\n")

    def test_list_models_runs_agy_models_and_handles_auth_and_errors(self):
        seen = []

        def fake_run(argv, env, cwd, timeout):
            seen.append(argv)
            return 0, "Fetching available models...\ngemini-4-neon-high\tGemini 4 Neon (High)\n", ""

        found = antigravity.list_models(self.home, run=fake_run, binary="agy")
        self.assertEqual(seen, [["agy", "models"]])
        self.assertEqual(found, [{"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"}])

        with self.assertRaises(antigravity.NotConfigured):
            antigravity.list_models(self.root / "unsigned", run=fake_run)
        with self.assertRaises(subscription.CredentialMissing):
            antigravity.list_models(self.home, run=lambda *a: (1, "", "Please sign in again"))
        with self.assertRaises(subscription.PollError):
            antigravity.list_models(self.home, run=lambda *a: (1, "", "boom"))


if __name__ == "__main__":
    unittest.main()
