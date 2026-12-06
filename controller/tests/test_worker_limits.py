"""Each settings agent sets when its running workers are stopped (vap-4vqk.7)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from settings_fixture import sample
from fleet import launch, settings as fleet_settings, worker_limits


def configured(**changes):
    """Validated sample settings with *changes* ({agent id: {key: value}}) applied."""
    raw = sample()
    for agent in raw["agents"]:
        agent.update(changes.get(agent["id"], {}))
    return fleet_settings.validate(raw)


class SettingsTests(unittest.TestCase):
    def test_defaults_are_90_quiet_minutes_and_two_hours_only_for_paid_agents(self):
        settings = configured()
        self.assertEqual(settings.agent("local").idle_minutes, 90)
        self.assertIsNone(settings.agent("local").max_runtime_minutes)
        for agent_id in ("claude", "codex"):
            self.assertEqual(settings.agent(agent_id).max_runtime_minutes, 120)

    def test_an_agent_sets_its_own_limits_and_they_round_trip(self):
        settings = configured(local={"idle_minutes": 0, "max_runtime_minutes": 600},
                              claude={"max_runtime_minutes": None})
        local, claude = settings.agent("local"), settings.agent("claude")
        self.assertEqual((local.idle_minutes, local.max_runtime_minutes), (0, 600))
        self.assertIsNone(claude.max_runtime_minutes)
        data = {agent["id"]: agent for agent in settings.to_json()["agents"]}
        self.assertEqual((data["local"]["idle_minutes"], data["local"]["max_runtime_minutes"]), (0, 600))
        self.assertIsNone(data["claude"]["max_runtime_minutes"])  # "no limit" is kept, not reset to 120
        self.assertNotIn("idle_minutes", data["codex"])  # defaults are not written
        self.assertEqual(fleet_settings.validate(settings.to_json()).to_json(), settings.to_json())

    def test_out_of_range_limits_are_refused(self):
        for change in ({"idle_minutes": -1}, {"idle_minutes": 24 * 60 + 1}, {"idle_minutes": True},
                       {"max_runtime_minutes": 0}, {"max_runtime_minutes": "2h"}):
            with self.subTest(change=change), self.assertRaises(fleet_settings.SettingsError):
                configured(local=change)


class LimitsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        registry = Path(self.dir.name) / "registry.json"
        registry.write_text(json.dumps({"fleet-worker-a": {"agent_id": "claude"},
                                        "fleet-worker-b": {"agent_id": "gone"}}))
        patcher = patch.dict(os.environ, {"FLEET_VIEW_REGISTRY": str(registry)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_workers_limits_come_from_its_agent_and_an_unknown_agent_gets_the_defaults(self):
        settings = configured(claude={"idle_minutes": 30})
        with patch.object(fleet_settings, "current", return_value=settings):
            self.assertEqual(worker_limits.limits("fleet-worker-a"), (1800, 7200))
            self.assertEqual(worker_limits.limits("fleet-worker-b"), (5400, None))
            self.assertEqual(worker_limits.limits("fleet-worker-z"), (5400, None))
            self.assertEqual(worker_limits.soonest("fleet-worker-a"), 1800)

    def test_unreadable_settings_fall_back_to_the_defaults(self):
        with patch.object(fleet_settings, "current", side_effect=fleet_settings.SettingsError("broken")):
            self.assertEqual(worker_limits.limits("fleet-worker-a"), (5400, None))

    def test_no_limits_at_all_never_stops_a_worker(self):
        with patch.object(worker_limits, "limits", return_value=(0, None)):
            self.assertEqual(worker_limits.soonest("fleet-worker-a"), float("inf"))
            self.assertFalse(worker_limits.stopped("fleet-worker-a", None, 0, now=10 ** 9))


class ActivityTests(unittest.TestCase):
    def test_the_newest_message_or_part_time_is_the_sessions_last_activity(self):
        messages = [{"info": {"time": {"created": 1_000, "completed": 2_000}},
                     "parts": [{"time": {"start": 1_500}}, {"state": {"time": {"start": 3_000, "end": 9_000}}}]},
                    {"info": {"time": {"created": 4_000}}, "parts": ["junk", {"state": None}]}, "junk"]
        self.assertEqual(worker_limits.last_session_activity(messages), 9.0)
        self.assertIsNone(worker_limits.last_session_activity([]))

    def test_the_last_log_line_is_a_containers_last_activity(self):
        done = unittest.mock.Mock(returncode=0, stdout="2026-12-05T23:25:02.266123456Z {}\n", stderr="")
        with patch.object(worker_limits.subprocess, "run", return_value=done):
            self.assertEqual(worker_limits.last_log_activity("c"), 1796513102.266123)
        empty = unittest.mock.Mock(returncode=0, stdout="", stderr="")
        with patch.object(worker_limits.subprocess, "run", return_value=empty):
            self.assertIsNone(worker_limits.last_log_activity("c"))
        refused = unittest.mock.Mock(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon")
        for result in ({"return_value": refused}, {"side_effect": worker_limits.subprocess.TimeoutExpired("docker", 20)}):
            with patch.object(worker_limits.subprocess, "run", **result), self.assertRaises(OSError):
                worker_limits.last_log_activity("c")


class HandBackTests(unittest.TestCase):
    def test_the_hand_back_says_why_a_worker_was_stopped(self):
        self.assertEqual(worker_limits.note("fleet-worker-c"), "")
        with patch.object(worker_limits, "limits", return_value=(5400, None)):
            worker_limits.stopped("fleet-worker-c", 0, 0, now=6000)
        self.assertEqual(worker_limits.note("fleet-worker-c"),
                         " (stopped as hung: no output or tool activity for 100 minutes (the limit is 90 minutes))")


class GrantDeadlineTests(unittest.TestCase):
    def test_a_grant_lives_for_the_agents_time_limit(self):
        settings = configured(codex={"max_runtime_minutes": None})
        repository = {"broker_deadline_seconds": 3600}
        with patch.object(fleet_settings, "current", return_value=settings):
            self.assertEqual(launch.grant_deadline(repository, "claude"), 7200)  # the agent's limit, not the repo's
            self.assertEqual(launch.grant_deadline(repository, "codex"), launch.NO_TIME_LIMIT_SECONDS)
            self.assertEqual(launch.grant_deadline(repository, None), 3600)
            self.assertEqual(launch.grant_deadline({"broker_deadline_seconds": 60}, "gone"), 60)


if __name__ == "__main__":
    unittest.main()
