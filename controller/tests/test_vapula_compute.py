"""Compute offload groundwork (vap-oq6f.6): the compute.enabled flag, the compute tables,
the may_run_compute scope with its limits, and runner tokens. All of it inert while off."""

from __future__ import annotations

import hashlib
import io
import json
import os
import queue
import sqlite3
import sys
import tarfile
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from vapula import __main__ as entry, apitoken, compute, compute_admin, config, server
from vapula.config import ComputeConfig, ComputeRunner, Config, Contact
from vapula.store import ComputeDisabled, ComputeLimit, Store
from test_vapula_jobapi import OTHER_TOKEN, TOKEN, client, sha

RUNNER_TOKEN = "vaprun_test-runner-token"
TICKET_SECRET, OTHER_TICKET_SECRET = "5" * 64, "6" * 64


def schema(path):
    """{name: sql} of every table and index in the database at *path*."""
    db = sqlite3.connect(path)
    try:
        return dict(db.execute("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall())
    finally:
        db.close()


class Clock:
    def __init__(self, at=1000.0):
        self.at = at

    def __call__(self):
        return self.at


class ComputeConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "config.json"
        self.data = {
            "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]}],
            "password_scrypt": config.hash_password("pw"),
            "api_clients": [{"name": "ancilla", "token_sha256": sha(TOKEN), "contacts": ["local"],
                             "repos": ["yalt/*"]}],
        }

    def load(self):
        self.path.write_text(json.dumps(self.data))
        return config.load(self.path)

    @staticmethod
    def runner(**changes):
        return {"name": "mlbox", "token_sha256": sha(RUNNER_TOKEN), "ticket_secret": TICKET_SECRET, **changes}

    def test_compute_is_off_and_the_scope_ungranted_unless_set(self):
        cfg = self.load()
        self.assertEqual(cfg.compute, ComputeConfig(False, (), ()))
        found = cfg.api_client(TOKEN)
        self.assertFalse(found.may_run_compute)
        self.assertEqual((found.max_compute_runs, found.max_compute_cores, found.max_compute_runs_per_hour),
                         (config.MAX_COMPUTE_RUNS, config.MAX_COMPUTE_CORES, config.MAX_COMPUTE_RUNS_PER_HOUR))
        self.assertFalse(cfg.may_run_compute(found))

    def test_scope_and_limits_load(self):
        self.data["api_clients"][0].update(may_run_compute=True, max_compute_runs=4, max_compute_cores=16,
                                           max_compute_runs_per_hour=7)
        found = self.load().api_client(TOKEN)
        self.assertTrue(found.may_run_compute)
        self.assertEqual((found.max_compute_runs, found.max_compute_cores, found.max_compute_runs_per_hour),
                         (4, 16, 7))

    def test_reference_archive_budget_defaults_and_validates(self):
        self.assertEqual(self.load().compute.reference_archive_budget_bytes, 2 << 30)
        self.data["compute"] = {"reference_archive_budget_bytes": 128 << 10}
        self.assertEqual(self.load().compute.reference_archive_budget_bytes, 128 << 10)
        for value in (0, -1, True, 1.5, "1024", None):
            with self.subTest(value=value), self.assertRaisesRegex(config.ConfigError,
                                                                 "compute.reference_archive_budget_bytes"):
                self.data["compute"] = {"reference_archive_budget_bytes": value}
                self.load()

    def test_a_client_runs_compute_only_with_the_scope_and_the_feature_on(self):
        granted = {**self.data["api_clients"][0], "may_run_compute": True}
        for enabled, scoped, allowed in ((False, False, False), (False, True, False),
                                         (True, False, False), (True, True, True)):
            with self.subTest(enabled=enabled, scoped=scoped):
                self.data["compute"] = {"enabled": enabled}
                self.data["api_clients"] = [granted if scoped else {**granted, "may_run_compute": False}]
                cfg = self.load()
                self.assertEqual(cfg.may_run_compute(cfg.api_client(TOKEN)), allowed)
        self.assertFalse(cfg.may_run_compute(None))

    def test_invalid_scope_limits_and_compute_settings_refuse_startup(self):
        good = self.data["api_clients"][0]
        for bad in ({**good, "may_run_compute": "yes"}, {**good, "may_run_compute": 1},
                    {**good, "max_compute_runs": 0}, {**good, "max_compute_cores": True},
                    {**good, "max_compute_runs_per_hour": "5"}):
            with self.subTest(bad=bad):
                self.data["api_clients"] = [bad]
                with self.assertRaises(config.ConfigError):
                    self.load()
        self.data["api_clients"] = [good]
        runner = {"name": "mlbox", "token_sha256": sha(RUNNER_TOKEN), "ticket_secret": TICKET_SECRET}
        other = {"name": "mediahost", "token_sha256": sha("x"), "ticket_secret": OTHER_TICKET_SECRET}
        self.data["compute"] = {"runners": [runner, other]}
        self.load()  # the two entries the cases below break are sound
        self.data["compute"] = {"images": ["gitea.example/fleet/run-python:latest", "run-python:local"]}
        self.assertEqual(self.load().compute.images, ("gitea.example/fleet/run-python:latest", "run-python:local"))
        self.assertEqual(self.load().compute.exclusive_labels, ())
        self.data["compute"] = {"exclusive_labels": ["gpu", "big.box"]}
        self.assertEqual(self.load().compute.exclusive_labels, ("big.box", "gpu"))
        for bad in ([], {"enabled": "yes"}, {"enabled": True, "extra": 1}, {"runners": {}},
                    {"exclusive_labels": "gpu"}, {"exclusive_labels": ["GPU"]}, {"exclusive_labels": ["gpu", "gpu"]},
                    {"exclusive_labels": [""]}, {"exclusive_labels": [7]}, {"exclusive_labels": [["gpu"]]},
                    {"exclusive_labels": [f"l{n}" for n in range(33)]},
                    {"images": "run-python"}, {"images": ["a", "a"]}, {"images": [""]}, {"images": ["a b"]},
                    {"images": [7]}, {"images": [["a"]]},
                    {"runners": ["mlbox"]}, {"runners": [{**runner, "name": "ML Box"}]},
                    {"runners": [{**runner, "token_sha256": "abc"}]}, {"runners": [{**runner, "scopes": []}]},
                    {"runners": [runner, runner]},
                    {"runners": [runner, {**other, "token_sha256": sha(RUNNER_TOKEN)}]},
                    {"runners": [runner, {**other, "name": "mlbox"}]},
                    {"runners": [runner, {**other, "ticket_secret": TICKET_SECRET}]}):
            with self.subTest(bad=bad):
                self.data["compute"] = bad
                with self.assertRaises(config.ConfigError):
                    self.load()

    def test_a_runner_token_is_found_only_as_a_runner_and_only_while_compute_is_on(self):
        self.data["compute"] = {"enabled": True, "runners": [self.runner()]}
        cfg = self.load()
        self.assertEqual(cfg.compute.runner(RUNNER_TOKEN), ComputeRunner("mlbox", sha(RUNNER_TOKEN), TICKET_SECRET))
        self.assertIsNone(cfg.api_client(RUNNER_TOKEN))  # never a job API client
        for bad in ("", None, TOKEN, RUNNER_TOKEN + "x", sha(RUNNER_TOKEN)):
            self.assertIsNone(cfg.compute.runner(bad))
        self.data["compute"]["enabled"] = False
        self.assertIsNone(self.load().compute.runner(RUNNER_TOKEN))

    def test_a_runner_may_not_share_a_token_with_a_client_or_principal(self):
        self.data["compute"] = {"runners": [self.runner(token_sha256=sha(TOKEN))]}
        with self.assertRaisesRegex(config.ConfigError, "shares a token"):
            self.load()
        self.data["compute"] = {"runners": [self.runner()]}
        self.data["coordination"] = {"principals": [{"id": "codex", "token_sha256": sha(RUNNER_TOKEN),
                                                     "repos": ["yalt/*"], "scopes": ["register"]}]}
        with self.assertRaisesRegex(config.ConfigError, "shares a token"):
            self.load()

    def test_a_runner_carries_its_ticket_secret_and_never_shows_it(self):
        self.data["compute"] = {"enabled": True, "runners": [self.runner()]}
        cfg = self.load()
        self.assertEqual(cfg.compute.runner(RUNNER_TOKEN).ticket_secret, TICKET_SECRET)
        for shown in (repr(cfg.compute.runners[0]), repr(cfg.compute), repr(cfg), str(cfg.compute.runners[0])):
            self.assertNotIn(TICKET_SECRET, shown)

    def test_a_runner_entry_without_a_ticket_secret_refuses_startup_and_names_the_fix(self):
        """What master wrote before the secret existed: name and token_sha256 only."""
        for entry in (self.runner(ticket_secret=None), self.runner(ticket_secret="")):
            with self.subTest(entry=entry):
                self.data["compute"] = {"runners": [{k: v for k, v in entry.items() if v is not None}]}
                with self.assertRaisesRegex(
                        config.ConfigError,
                        "compute runner mlbox: ticket_secret missing; run: python3 -m vapula.apitoken --runner mlbox"):
                    self.load()

    def test_a_malformed_ticket_secret_refuses_startup_without_being_quoted(self):
        for bad in ("short-secret", "x" * 31, "x" * 257, "has a space " + "x" * 32, "x" * 40 + "\n", 12345,
                    ["x" * 40], True):
            with self.subTest(bad=bad):
                self.data["compute"] = {"runners": [self.runner(ticket_secret=bad)]}
                with self.assertRaises(config.ConfigError) as caught:
                    self.load()
                self.assertIn("compute runner mlbox: ticket_secret must be 32-256 printable characters",
                              str(caught.exception))
                self.assertNotIn(str(bad), str(caught.exception))
        self.data["compute"] = {"runners": [self.runner(ticket_secret="!" * 32)]}
        self.assertEqual(self.load().compute.runners[0].ticket_secret, "!" * 32)

    def test_a_ticket_secret_may_not_be_a_token_or_shared_and_the_refusal_does_not_quote_it(self):
        other = {"name": "mediahost", "token_sha256": sha("x"), "ticket_secret": OTHER_TICKET_SECRET}
        secret_token = "vaprun_" + "t" * 40  # a bearer token pasted in as the secret would sit in the clear
        for runners in ([self.runner(), {**other, "ticket_secret": TICKET_SECRET}],
                        [self.runner(token_sha256=sha(secret_token), ticket_secret=secret_token)],
                        [self.runner(ticket_secret=secret_token), {**other, "token_sha256": sha(secret_token)}]):
            with self.subTest(runners=runners):
                self.data["compute"] = {"runners": runners}
                with self.assertRaises(config.ConfigError) as caught:
                    self.load()
                for secret in (TICKET_SECRET, OTHER_TICKET_SECRET, secret_token):
                    self.assertNotIn(secret, str(caught.exception))
        self.data["api_clients"][0]["token_sha256"] = sha(secret_token)
        self.data["compute"] = {"runners": [self.runner(ticket_secret=secret_token)]}
        with self.assertRaisesRegex(config.ConfigError, "ticket_secret is a bearer token"):
            self.load()


class ComputeSchemaTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "m.db"

    def test_with_the_flag_off_there_is_no_compute_table_and_the_methods_refuse(self):
        store = Store(self.path)
        self.assertFalse(store.compute)
        self.assertEqual([name for name in schema(self.path) if "compute" in name], [])
        for call in (store.compute_hosts, lambda: store.compute_host("mlbox"), store.compute_runs,
                     lambda: store.compute_run("r-1"),
                     lambda: store.compute_register_host("mlbox", labels=[], cores=1, memory_mb=1,
                                                         runner_version="1", data_url="http://mlbox:1"),
                     lambda: store.compute_heartbeat("mlbox", pressure=0.0, running_runs=[]),
                     lambda: store.compute_set_host_enabled("mlbox", False),
                     lambda: store.compute_create_run("ancilla", ["true"], cores=1),
                     lambda: store.compute_start_run("r-1", "mlbox"),
                     lambda: store.compute_end_run("r-1", "cancelled")):
            with self.assertRaises(ComputeDisabled):
                call()
        self.assertEqual([name for name in schema(self.path) if "compute" in name], [])

    def test_turning_the_flag_on_adds_only_the_compute_tables_to_an_existing_database(self):
        store = Store(self.path)
        tid, _ = store.create_job("ancilla", "ref", "local", "o/r", "do it")
        before = schema(self.path)
        store.close()
        on = Store(self.path, compute=True)
        after = schema(self.path)
        added = set(after) - set(before)
        self.assertEqual(added, {"compute_hosts", "compute_runs", "compute_runs_client", "compute_runs_state"})
        self.assertEqual({name: sql for name, sql in after.items() if name not in added}, before)
        self.assertEqual(on.thread(tid)["instruction"], "do it")  # existing rows untouched
        run = on.compute_create_run("ancilla", ["true"], cores=1)
        on.close()
        Store(self.path, compute=True).close()  # reopening is a no-op
        self.assertEqual(schema(self.path), after)
        # Off again: the tables and their rows stay, unread; nothing else changes.
        off = Store(self.path)
        self.assertEqual(schema(self.path), after)
        with self.assertRaises(ComputeDisabled):
            off.compute_run(run)
        self.assertEqual(Store(self.path, compute=True).compute_run(run)["state"], "queued")

    def test_a_compute_table_from_an_earlier_release_gains_later_columns(self):
        Store(self.path, compute=True).close()
        later = {"compute_hosts": {"later_json": "TEXT NOT NULL DEFAULT '{}'"}, "compute_runs": {}}
        with patch("vapula.store_schema.COMPUTE_MIGRATIONS", later):
            Store(self.path, compute=True).close()
            Store(self.path, compute=True).close()
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertIn("later_json", {row[1] for row in db.execute("PRAGMA table_info(compute_hosts)")})


    def test_tables_from_before_the_runners_limits_gain_them_and_old_rows_have_none(self):
        """vap-oq6f.34: a host and a run recorded before the columns existed read as no limit said."""
        from vapula import store_schema
        earlier = {"compute_hosts": {"disk_json": "TEXT NOT NULL DEFAULT '{}'"},
                   "compute_runs": {"queue_until": "REAL", "pinned_host": "TEXT NOT NULL DEFAULT ''",
                                    "stop_requested_at": "REAL", "timings_json": "TEXT NOT NULL DEFAULT '{}'"}}
        with patch("vapula.store_schema.COMPUTE_MIGRATIONS", earlier):
            Store(self.path, compute=True).close()
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertNotIn("max_runs", {row[1] for row in db.execute("PRAGMA table_info(compute_hosts)")})
        with db:
            db.execute("INSERT INTO compute_hosts (name, cores, registered_at) VALUES ('oldbox', 8, 1.0)")
            db.execute("INSERT INTO compute_runs (id, client, command_json, cores, queued_at) "
                       "VALUES ('r-old', 'ancilla', '[\"x\"]', 4, 1.0)")
        for _ in range(2):      # and opening it again changes nothing
            store = Store(self.path, compute=True)
            self.addCleanup(store.close)
            host, run = store.compute_host("oldbox"), store.compute_run("r-old")
            self.assertEqual((host["cores"], host["max_runs"], host["max_run_cpus"], host["max_run_memory_bytes"]),
                             (8, None, None, None))
            self.assertEqual((run["cores"], run["cpus"], run["memory_bytes"]), (4, None, None))
        for table, columns in store_schema.COMPUTE_MIGRATIONS.items():
            self.assertLessEqual(set(columns), {row[1] for row in db.execute(f"PRAGMA table_info({table})")})


    def test_tables_from_before_a_host_could_say_not_now_gain_the_columns_and_old_rows_are_not_busy(self):
        """vap-oq6f.54: a host recorded before the columns existed is not busy and has no reason."""
        from vapula import store_schema
        earlier = {table: {name: decl for name, decl in columns.items()
                           if name not in ("busy", "busy_reason", "disabled_reason")}
                   for table, columns in store_schema.COMPUTE_MIGRATIONS.items()}
        with patch("vapula.store_schema.COMPUTE_MIGRATIONS", earlier):
            Store(self.path, compute=True).close()
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertNotIn("busy", {row[1] for row in db.execute("PRAGMA table_info(compute_hosts)")})
        with db:
            db.execute("INSERT INTO compute_hosts (name, cores, enabled, registered_at) VALUES ('oldbox', 8, 0, 1.0)")
        for _ in range(2):
            store = Store(self.path, compute=True)
            self.addCleanup(store.close)
            host = store.compute_host("oldbox")
            self.assertEqual((host["enabled"], host["disabled_reason"], host["busy"], host["busy_reason"]),
                             (False, "", False, ""))


class ComputeStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db", compute=True)
        self.clock = Clock()

    def register(self, name="mlbox", **facts):
        facts = {"labels": ["dotnet8", "gpu"], "cores": 16, "memory_mb": 64000, "runner_version": "0.1",
                 "data_url": "http://mlbox:8810", **facts}
        self.store.compute_register_host(name, clock=self.clock, **facts)

    def test_a_host_registers_heartbeats_and_keeps_the_owners_enabled_flag(self):
        self.assertEqual(self.store.compute_hosts(), [])
        self.assertIsNone(self.store.compute_host("mlbox"))
        self.assertFalse(self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], clock=self.clock))
        self.register()
        host = self.store.compute_host("mlbox")
        self.assertEqual(host, {"name": "mlbox", "labels": ["dotnet8", "gpu"], "cores": 16, "memory_mb": 64000,
                                "runner_version": "0.1", "data_url": "http://mlbox:8810",
                                "last_heartbeat_at": 1000.0, "pressure": None, "running_runs": [],
                                "enabled": True, "registered_at": 1000.0, "disk": {},
                                "max_runs": None, "max_run_cpus": None, "max_run_memory_bytes": None,
                                "warm_slots": False, "slots": [],
                                "busy": False, "busy_reason": "", "disabled_reason": "",
                                "host_cores": None, "cores_in_use_elsewhere": None})
        self.clock.at = 1010.0
        self.assertTrue(self.store.compute_heartbeat("mlbox", pressure=12.5, running_runs=["r-1"],
                                                     disk={"warm_bytes": 7}, clock=self.clock))
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["last_heartbeat_at"], host["pressure"], host["running_runs"], host["disk"]),
                         (1010.0, 12.5, ["r-1"], {"warm_bytes": 7}))
        # A heartbeat that reports no disk use keeps the last figure.
        self.assertTrue(self.store.compute_heartbeat("mlbox", pressure=12.5, running_runs=["r-1"],
                                                     clock=self.clock))
        self.assertEqual(self.store.compute_host("mlbox")["disk"], {"warm_bytes": 7})
        self.assertTrue(self.store.compute_set_host_enabled("mlbox", False))
        self.assertFalse(self.store.compute_set_host_enabled("nobody", False))
        self.clock.at = 1020.0
        self.register(cores=12, labels=["dotnet8"], runner_version="0.2")  # the runner restarted
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["cores"], host["labels"], host["runner_version"], host["enabled"],
                          host["registered_at"], host["last_heartbeat_at"]),
                         (12, ["dotnet8"], "0.2", False, 1000.0, 1020.0))
        self.register("mediahost")
        self.assertEqual([h["name"] for h in self.store.compute_hosts()], ["mediahost", "mlbox"])
        # What the runner takes is kept as it says it, and forgotten when it registers without.
        self.register(max_runs=2, max_run_cpus=2.5, max_run_memory_bytes=8 << 30)
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["cores"], host["max_runs"], host["max_run_cpus"], host["max_run_memory_bytes"]),
                         (16, 2, 2.5, 8 << 30))
        self.register()
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["max_runs"], host["max_run_cpus"], host["max_run_memory_bytes"]), (None, None, None))
        # Whether it takes warm requests likewise. The slots are what its last heartbeat listed:
        # kept by a heartbeat that lists none, forgotten when the runner registers.
        self.register(warm_slots=True)
        slots = [{"key": "0123456789abcdef" * 2, "free": True}]
        self.assertTrue(self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], slots=slots,
                                                     clock=self.clock))
        self.assertTrue(self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], clock=self.clock))
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["warm_slots"], host["slots"]), (True, slots))
        self.assertTrue(self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], slots=[],
                                                     clock=self.clock))
        self.assertEqual(self.store.compute_host("mlbox")["slots"], [])
        self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], slots=slots, clock=self.clock)
        self.register(warm_slots=True)
        self.assertEqual(self.store.compute_host("mlbox")["slots"], [])
        self.register()
        self.assertFalse(self.store.compute_host("mlbox")["warm_slots"])

    def test_a_host_is_busy_as_its_last_word_says_and_disabled_with_the_owners_reason(self):
        """vap-oq6f.54, vap-oq6f.31."""
        self.register(busy=True, busy_reason="another process holds the lock file /x")
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["busy"], host["busy_reason"]), (True, "another process holds the lock file /x"))
        # Not kept from an earlier heartbeat: each one says how things are now, and one that does
        # not say (an older runner) is not busy.
        self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], clock=self.clock)
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["busy"], host["busy_reason"]), (False, ""))
        self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], busy=True, busy_reason="lock",
                                     clock=self.clock)
        self.assertEqual(self.store.compute_host("mlbox")["busy_reason"], "lock")
        self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], busy=False, busy_reason="lock",
                                     clock=self.clock)
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["busy"], host["busy_reason"]), (False, ""))
        self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], busy=True, busy_reason="lock",
                                     clock=self.clock)
        self.register()         # registering without saying is not busy either
        self.assertFalse(self.store.compute_host("mlbox")["busy"])
        # The owner's switch, with the owner's words, which a heartbeat and a registration keep.
        self.assertTrue(self.store.compute_set_host_enabled("mlbox", False, "benchmarks until Friday"))
        self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], clock=self.clock)
        self.register()
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["enabled"], host["disabled_reason"]), (False, "benchmarks until Friday"))
        self.assertTrue(self.store.compute_set_host_enabled("mlbox", True, "ignored"))
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["enabled"], host["disabled_reason"]), (True, ""))
        self.assertFalse(self.store.compute_set_host_enabled("nobody", False, "x"))

    def test_a_run_is_recorded_from_queue_to_exit_status(self):
        run_id = self.store.compute_create_run("ancilla", ["dotnet", "test"], cores=8, labels=["dotnet8"],
                                               repo_hint="yalt/sundering", clock=self.clock)
        self.assertEqual(self.store.compute_run(run_id), {
            "id": run_id, "client": "ancilla", "repo_hint": "yalt/sundering", "command": ["dotnet", "test"],
            "labels": ["dotnet8"], "cores": 8, "host": "", "state": "queued", "queued_at": 1000.0,
            "started_at": None, "finished_at": None, "exit_status": None, "failure_reason": "",
            "queue_until": None, "pinned_host": "", "stop_requested_at": None, "timings": {},
            "cpus": None, "memory_bytes": None, "warm_key": ""})
        self.assertEqual(self.store.compute_run(self.store.compute_create_run(
            "ancilla", ["x"], cores=1, warm_key="0123456789abcdef" * 2, clock=self.clock))["warm_key"], "0123456789abcdef" * 2)
        sized = self.store.compute_run(self.store.compute_create_run(
            "ancilla", ["x"], cores=3, cpus=2.5, memory_bytes=4 << 30, clock=self.clock))
        self.assertEqual((sized["cores"], sized["cpus"], sized["memory_bytes"]), (3, 2.5, 4 << 30))
        self.assertRegex(run_id, r"\Ar-[0-9a-f]{32}\Z")  # 128 random bits, in the runner's run-id alphabet
        self.assertFalse(self.store.compute_request_stop(run_id, clock=self.clock))  # not running yet
        self.clock.at = 1005.0
        self.assertTrue(self.store.compute_start_run(run_id, "mlbox", clock=self.clock))
        self.assertTrue(self.store.compute_request_stop(run_id, clock=self.clock))
        self.clock.at = 1006.0
        self.assertTrue(self.store.compute_request_stop(run_id, clock=self.clock))
        self.assertEqual(self.store.compute_run(run_id)["stop_requested_at"], 1005.0)  # the first request's time
        self.assertFalse(self.store.compute_start_run(run_id, "mediahost", clock=self.clock))  # already placed
        self.clock.at = 1060.0
        self.assertTrue(self.store.compute_end_run(run_id, "finished", exit_status=3, clock=self.clock))
        self.assertFalse(self.store.compute_end_run(run_id, "failed", failure_reason="runner lost",
                                                    clock=self.clock))  # the first result stands
        run = self.store.compute_run(run_id)
        self.assertEqual((run["host"], run["state"], run["started_at"], run["finished_at"], run["exit_status"],
                          run["failure_reason"]), ("mlbox", "finished", 1005.0, 1060.0, 3, ""))
        self.assertIsNone(self.store.compute_run("r-nope"))

    def test_a_result_replaces_only_the_failures_it_is_told_it_may(self):
        run_id = self.store.compute_create_run("ancilla", ["true"], cores=1, queue_until=1100.0,
                                               pinned_host="mlbox", clock=self.clock)
        run = self.store.compute_run(run_id)
        self.assertEqual((run["queue_until"], run["pinned_host"]), (1100.0, "mlbox"))
        self.store.compute_start_run(run_id, "mlbox", clock=self.clock)
        self.assertTrue(self.store.compute_end_run(run_id, "failed", failure_reason="runner lost",
                                                   clock=self.clock))
        self.assertFalse(self.store.compute_end_run(run_id, "finished", exit_status=0, clock=self.clock))
        self.assertFalse(self.store.compute_end_run(run_id, "finished", exit_status=0,
                                                    replace_failures=("another reason",), clock=self.clock))
        self.clock.at = 1050.0
        self.assertTrue(self.store.compute_end_run(run_id, "finished", exit_status=2, timings={"run": 1.5},
                                                   replace_failures=("runner lost",), clock=self.clock))
        run = self.store.compute_run(run_id)
        self.assertEqual((run["state"], run["exit_status"], run["failure_reason"], run["finished_at"],
                          run["timings"]), ("finished", 2, "", 1050.0, {"run": 1.5}))
        # A result that came from the runner is never replaced.
        self.assertFalse(self.store.compute_end_run(run_id, "failed", failure_reason="x",
                                                    replace_failures=("runner lost", ""), clock=self.clock))

    def test_a_run_fails_with_a_reason_or_is_cancelled_while_queued(self):
        lost = self.store.compute_create_run("ancilla", ["make"], cores=1, clock=self.clock)
        self.store.compute_start_run(lost, "mlbox", clock=self.clock)
        self.assertTrue(self.store.compute_end_run(lost, "failed", failure_reason="runner lost", clock=self.clock))
        queued = self.store.compute_create_run("ancilla", ["make"], cores=1, clock=self.clock)
        self.assertTrue(self.store.compute_end_run(queued, "cancelled", clock=self.clock))
        self.assertEqual([(self.store.compute_run(r)["state"], self.store.compute_run(r)["failure_reason"])
                          for r in (lost, queued)], [("failed", "runner lost"), ("cancelled", "")])
        for bad in (lambda: self.store.compute_end_run(lost, "running"),
                    lambda: self.store.compute_end_run(lost, "finished"),
                    lambda: self.store.compute_create_run("ancilla", [], cores=1),
                    lambda: self.store.compute_create_run("ancilla", ["a", 1], cores=1)):
            with self.assertRaises(ValueError):
                bad()

    def test_runs_list_newest_first_by_client_and_state(self):
        ids = []
        for at, who in ((1000.0, "ancilla"), (1001.0, "other"), (1002.0, "ancilla")):
            self.clock.at = at
            ids.append(self.store.compute_create_run(who, ["true"], cores=1, clock=self.clock))
        self.store.compute_start_run(ids[0], "mlbox", clock=self.clock)
        self.assertEqual([r["id"] for r in self.store.compute_runs()], ids[::-1])
        self.assertEqual([r["id"] for r in self.store.compute_runs(client="ancilla")], [ids[2], ids[0]])
        self.assertEqual([r["id"] for r in self.store.compute_runs(states=("running",))], [ids[0]])
        self.assertEqual([r["id"] for r in self.store.compute_runs(client="ancilla", limit=1)], [ids[2]])

    def test_a_client_is_held_to_its_concurrent_and_hourly_caps(self):
        def create(who="ancilla"):
            return self.store.compute_create_run(who, ["true"], cores=1, max_concurrent=2, max_per_hour=3,
                                                 clock=self.clock)
        first, second = create(), create()
        with self.assertRaises(ComputeLimit) as raised:
            create()
        self.assertEqual((raised.exception.limit, raised.exception.count, raised.exception.cap),
                         ("concurrent", 2, 2))
        create("other")  # another client's runs do not count
        for run_id in (first, second):
            self.store.compute_start_run(run_id, "mlbox", clock=self.clock)
            self.store.compute_end_run(run_id, "finished", exit_status=0, clock=self.clock)
        third = create()  # the third this hour: one still queued counts
        with self.assertRaises(ComputeLimit) as raised:
            create()
        self.assertEqual((raised.exception.limit, raised.exception.count, raised.exception.cap), ("hourly", 3, 3))
        self.assertEqual(len(self.store.compute_runs(client="ancilla")), 3)  # a refused run is not recorded
        self.store.compute_end_run(third, "cancelled", clock=self.clock)     # it never had a host
        create()
        self.clock.at += 3601
        create()

    def test_a_run_that_never_had_a_host_is_not_in_the_hour_but_such_runs_are_bounded(self):
        def attempt(who="ancilla", reason="no host free", **caps):
            caps = caps or {"max_concurrent": 2, "max_per_hour": 3}
            run_id = self.store.compute_create_run(who, ["true"], cores=1, clock=self.clock, **caps)
            if reason:
                self.store.compute_end_run(run_id, "failed", failure_reason=reason, clock=self.clock)
            else:
                self.store.compute_end_run(run_id, "cancelled", clock=self.clock)
            return run_id

        for reason in ("no host free", "no host can take the run", "") * 3 + ("no host free",):
            attempt(reason=reason)          # ten, three times the hourly cap, and none of them counts
            self.clock.at += 1
        with self.assertRaises(ComputeLimit) as raised:
            attempt()
        self.assertEqual((raised.exception.limit, raised.exception.count, raised.exception.cap), ("attempts", 10, 10))
        attempt("other")                    # each client has its own count
        self.assertEqual(len(self.store.compute_runs(client="ancilla")), 10)
        # A caller that names no cap (the store's own tests, a tool) is not held to this either.
        self.store.compute_end_run(self.store.compute_create_run("ancilla", ["true"], cores=1, clock=self.clock),
                                   "cancelled", clock=self.clock)
        self.clock.at += 50                 # the first of them is now 60 seconds old; the newest is not
        with self.assertRaises(ComputeLimit):
            attempt()
        self.clock.at += 11
        started = self.store.compute_create_run("ancilla", ["true"], cores=1, max_concurrent=2, max_per_hour=3,
                                                clock=self.clock)
        self.assertTrue(self.store.compute_start_run(started, "mlbox", clock=self.clock))
        # A run that was given a host is in the hour whatever became of it, and is no attempt.
        self.store.compute_end_run(started, "failed", failure_reason="runner lost", clock=self.clock)
        for _ in range(2):
            run_id = self.store.compute_create_run("ancilla", ["true"], cores=1, max_concurrent=2, max_per_hour=3,
                                                   clock=self.clock)
            self.store.compute_start_run(run_id, "mlbox", clock=self.clock)
            self.store.compute_end_run(run_id, "cancelled", clock=self.clock)
        with self.assertRaises(ComputeLimit) as raised:
            attempt()
        self.assertEqual(raised.exception.limit, "hourly")

    def test_a_request_that_waited_longer_than_the_window_counts_from_when_it_ended(self):
        caps = {"max_concurrent": 20, "max_per_hour": 30}
        waiting = [self.store.compute_create_run("ancilla", ["true"], cores=1, clock=self.clock, **caps)
                   for _ in range(10)]
        self.clock.at += 90                 # each waited a minute and a half for a host
        for run_id in waiting:
            self.store.compute_end_run(run_id, "failed", failure_reason="no host free", clock=self.clock)
        self.clock.at += 1
        with self.assertRaises(ComputeLimit) as raised:
            self.store.compute_create_run("ancilla", ["true"], cores=1, clock=self.clock, **caps)
        self.assertEqual((raised.exception.limit, raised.exception.count), ("attempts", 10))
        self.clock.at += 60                 # a minute after they ended, not after they were asked
        self.store.compute_create_run("ancilla", ["true"], cores=1, clock=self.clock, **caps)


class ComputeApiTests(unittest.TestCase):
    """Compute API feature gating, token isolation, and the shared reference archive budget."""

    def app(self, compute):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(directory.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),), (),
                     config.hash_password("pw"), 2,
                     api_clients=(client(may_run_compute=True), client("other", OTHER_TOKEN)),
                     public_url="http://devhost:8800",
                     compute=ComputeConfig(compute, (ComputeRunner("mlbox", sha(RUNNER_TOKEN), TICKET_SECRET),)))
        engine = MagicMock()
        engine.running_count.return_value = 0
        engine.capacity.decide.return_value = ("local", "")
        return server.App(cfg, Store(Path(directory.name) / "m.db", compute=compute), engine,
                          wake=threading.Event(), ui_dir=None, gitea_url="https://repo.example/")

    @staticmethod
    def call(app, method, path, body=None, token=TOKEN, *, raw=False):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {token}"}
        status, response_headers, payload = app.handle(method, path, headers,
                                                       json.dumps(body).encode() if body is not None else b"")
        if raw:
            return status, response_headers, json.loads(payload or b"null")
        return status, json.loads(payload or b"null")

    def test_with_the_flag_off_no_compute_route_or_tool_exists(self):
        app = self.app(False)
        for method, path in (("GET", "/api/v1/compute/pool"), ("GET", "/api/v1/compute/runs"),
                             ("POST", "/api/v1/compute/runs"), ("POST", "/api/v1/compute/runs/by-reference"),
                             ("POST", "/api/v1/compute/hosts/register"),
                             ("POST", "/api/v1/compute/hosts/heartbeat")):
            with self.subTest(path=path):
                self.assertEqual(self.call(app, method, path, {} if method == "POST" else None),
                                 (404, {"error": "not found"}))
        status, body = self.call(app, "POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 200)
        names = {tool["name"] for tool in body["result"]["tools"]}
        self.assertEqual({name for name in names if "run" in name or "compute" in name or "pool" in name}, set())

    def test_the_job_api_answers_as_before_for_a_client_with_the_scope(self):
        app = self.app(False)
        status, body = self.call(app, "GET", "/api/v1/jobs")
        self.assertEqual((status, body), (200, {"jobs": []}))
        status, body = self.call(app, "GET", "/api/v1/agents")
        self.assertEqual((status, [agent["id"] for agent in body["agents"]]), (200, ["local"]))

    def test_a_runner_token_is_refused_on_every_job_route(self):
        for compute in (False, True):
            app = self.app(compute)
            for method, path in (("GET", "/api/v1/agents"), ("GET", "/api/v1/jobs"), ("POST", "/api/v1/jobs"),
                                 ("GET", "/api/v1/jobs/d-1"), ("POST", "/api/v1/jobs/d-1/messages"),
                                 ("POST", "/api/v1/jobs/d-1/stop"), ("GET", "/api/v1/track-record"),
                                 ("GET", "/api/v1/track-record/pulls"), ("POST", "/api/v1/track-record/pulls"),
                                 ("POST", "/api/v1/compute/runs"), ("POST", "/mcp")):
                with self.subTest(compute=compute, method=method, path=path):
                    body = {"contact": "local", "repo": "yalt/lab", "instruction": "x"}
                    status, _ = self.call(app, method, path, body if method == "POST" else None,
                                          token=RUNNER_TOKEN)
                    self.assertEqual(status, 401)
            self.assertEqual(app.store.client_jobs("mlbox"), [])
            self.assertEqual(self.call(app, "GET", "/api/v1/jobs")[0], 200)  # a client's token still works

    @staticmethod
    def archive(commit, size):
        compressed = io.BytesIO()
        with tarfile.open(fileobj=compressed, mode="w:gz", format=tarfile.PAX_FORMAT,
                          pax_headers={"comment": commit}) as tar:
            root = tarfile.TarInfo("lab")
            root.type = tarfile.DIRTYPE
            tar.addfile(root)
            member = tarfile.TarInfo("lab/data")
            member.size = size
            tar.addfile(member, io.BytesIO(hashlib.shake_256(b"snapshot").digest(size)))
        return compressed.getvalue()

    def test_reference_archive_budget_is_shared_and_released_after_failed_upload(self):
        app = self.app(True)
        budget = 128 << 10
        app.cfg = replace(app.cfg, compute=replace(app.cfg.compute, reference_archive_budget_bytes=budget),
                          api_clients=(app.cfg.api_client(TOKEN), client("other", OTHER_TOKEN, may_run_compute=True)))
        call = self.call
        status, body = call(app, "POST", "/api/v1/compute/hosts/register",
                            {"labels": [], "cores": 4, "memory_mb": 4096, "version": "0.1",
                             "data_url": "http://mlbox.lan:8787"}, token=RUNNER_TOKEN)
        self.assertEqual(status, 200, body)
        payload = {"repository": "yalt/lab", "commit": "a" * 40, "command": ["true"]}
        archive = self.archive(payload["commit"], 96 << 10)
        app.engine.git.open_commit_archive.side_effect = lambda *_: io.BytesIO(archive)
        uploads = queue.Queue()
        release = threading.Event()

        def hold_upload(_url, _run_id, _signed, _request, _archive, size, _expires):
            uploads.put((threading.current_thread(), size))
            release.wait(5)
            raise OSError("test upload failure")

        path = "/api/v1/compute/runs/by-reference"
        with patch.object(app.compute_router, "_upload_reference", side_effect=hold_upload):
            status, first = call(app, "POST", path, payload)
            self.assertEqual(status, 202, first)
            worker, size = uploads.get(timeout=5)
            try:
                self.assertLessEqual(size, budget)
                self.assertGreater(2 * size, budget)
                status, headers, refusal = call(app, "POST", path, payload, token=OTHER_TOKEN, raw=True)
                self.assertEqual(status, 429, refusal)
                self.assertEqual(headers["Retry-After"], "60")
                self.assertEqual(refusal["limit"], "reference_archive_budget")
                self.assertEqual(call(app, "GET", "/api/v1/compute/runs", token=OTHER_TOKEN),
                                 (200, {"runs": []}))
                app.engine.git.open_commit_archive.assert_called_once()
            finally:
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(app.store.compute_run(first["run_id"])["state"], "failed")

            status, retry = call(app, "POST", path, payload, token=OTHER_TOKEN)
            self.assertEqual(status, 202, retry)
            worker, _ = uploads.get(timeout=5)
            worker.join(5)
            self.assertFalse(worker.is_alive())

    def test_archive_gzip_trailer_cannot_write_past_its_reservation(self):
        commit = "a" * 40
        archive = self.archive(commit, 96 << 10)
        router = self.app(True).compute_router
        complete = io.BytesIO()
        args = {"repo_name": "lab", "commit": commit, "expires": router.clock() + 5}
        router._prepare_archive(io.BytesIO(archive), complete, **args)
        limit = complete.tell() - 1
        bounded = io.BytesIO()
        with self.assertRaisesRegex(compute.Refused, "commit archive is too large"):
            router._prepare_archive(io.BytesIO(archive), bounded, **args, limit=limit)
        self.assertLessEqual(bounded.tell(), limit)


class ComputeStartupTests(unittest.TestCase):
    def test_main_opens_the_store_with_the_configured_flag(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                token = Path(tmp) / "token"
                token.write_text("t\n")
                cfg = MagicMock()
                cfg.compute.enabled = enabled
                stack.enter_context(patch.dict(os.environ, {"FLEET_GITEA_TOKEN_FILE": str(token),
                                                            "VAPULA_DB": str(Path(tmp) / "m.db"),
                                                            "GITEA_URL": "https://repo.example"}))
                stack.enter_context(patch.object(entry, "load_config", return_value=cfg))
                opened = stack.enter_context(patch.object(entry, "Store"))
                for name in ("OpenCodeRuntime", "start_worker_listener", "stop_worker_listener", "run"):
                    stack.enter_context(patch.object(entry, name))
                stack.enter_context(patch.object(entry.gitea, "Client"))
                entry.main()
                opened.assert_called_once_with(Path(tmp) / "m.db", compute=enabled)


class ComputeTokenCliTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(Path(tempfile.gettempdir()) / "no-such-fleet-settings.json")})
        env.start()
        self.addCleanup(env.stop)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "config.json"
        self.path.write_text(json.dumps({
            "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]}],
            "password_scrypt": config.hash_password("pw")}))

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            apitoken.main(list(argv), path=self.path)
        return out.getvalue()

    def mint(self, *argv):
        return self.run_cli(*argv).strip().splitlines()[-1]

    def test_may_run_compute_defaults_false_is_granted_and_kept(self):
        token = self.mint("ancilla", "--contact", "local", "--repo", "yalt/*")
        self.assertFalse(config.load(self.path).api_client(token).may_run_compute)
        self.assertFalse(json.loads(self.path.read_text())["api_clients"][0]["may_run_compute"])
        self.assertNotIn("compute", json.loads(self.path.read_text()))  # minting a client turns nothing on
        token = self.mint("ancilla", "--may-run-compute")
        self.assertTrue(config.load(self.path).api_client(token).may_run_compute)
        token = self.mint("ancilla")
        self.assertTrue(config.load(self.path).api_client(token).may_run_compute)  # kept on rotation
        token = self.mint("ancilla", "--no-may-run-compute")
        self.assertFalse(config.load(self.path).api_client(token).may_run_compute)

    def test_compute_limits_are_set_kept_and_validated(self):
        token = self.mint("ancilla", "--contact", "local", "--repo", "yalt/*", "--may-run-compute",
                          "--max-compute-runs", "4", "--max-compute-cores", "16",
                          "--max-compute-runs-per-hour", "20")
        found = config.load(self.path).api_client(token)
        self.assertEqual((found.max_compute_runs, found.max_compute_cores, found.max_compute_runs_per_hour),
                         (4, 16, 20))
        token = self.mint("ancilla", "--max-compute-cores", "2")  # the others are kept on rotation
        found = config.load(self.path).api_client(token)
        self.assertEqual((found.max_compute_runs, found.max_compute_cores, found.max_compute_runs_per_hour),
                         (4, 2, 20))
        before = self.path.read_text()
        for flag in ("--max-compute-runs", "--max-compute-cores", "--max-compute-runs-per-hour"):
            with self.assertRaises(SystemExit):
                self.run_cli("ancilla", flag, "0")
            self.assertEqual(self.path.read_text(), before)

    def test_a_runner_token_is_minted_replaced_and_revoked(self):
        client_token = self.mint("ancilla", "--contact", "local", "--repo", "yalt/*", "--may-run-compute")
        out = self.run_cli("--runner", "mlbox")
        token = out.strip().splitlines()[-1]
        self.assertTrue(token.startswith(config.RUNNER_TOKEN_PREFIX))
        self.assertFalse(client_token.startswith(config.RUNNER_TOKEN_PREFIX))
        raw = self.path.read_text()
        self.assertNotIn(token, raw)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        data = json.loads(raw)
        secret = data["compute"]["runners"][0]["ticket_secret"]
        self.assertEqual(data["compute"], {"runners": [{"name": "mlbox", "token_sha256": sha(token),
                                                        "ticket_secret": secret}]})
        self.assertRegex(secret, r"\A[0-9a-f]{64}\Z")  # 256 random bits
        self.assertEqual(out.count(secret), 1)  # printed once, next to the token
        self.assertEqual(out.strip().splitlines()[-3:], [secret, "runner token (shown once; for the runner on "
                                                         "that host only):", token])
        cfg = config.load(self.path)
        self.assertFalse(cfg.compute.enabled)  # minting a runner does not turn the feature on
        self.assertIsNone(cfg.compute.runner(token))
        self.assertIsNone(cfg.api_client(token))
        data["compute"]["enabled"] = True
        self.path.write_text(json.dumps(data))
        cfg = config.load(self.path)
        self.assertEqual(cfg.compute.runner(token).name, "mlbox")
        self.assertEqual(cfg.compute.runner(token).ticket_secret, secret)
        self.assertIsNone(cfg.api_client(token))  # a runner can never submit jobs
        self.assertIsNone(cfg.compute.runner(client_token))  # nor a client act as a runner
        out = self.run_cli("--runner", "mlbox")
        replaced = out.strip().splitlines()[-1]
        cfg = config.load(self.path)
        self.assertIsNone(cfg.compute.runner(token))
        self.assertEqual(cfg.compute.runner(replaced).name, "mlbox")
        new_secret = cfg.compute.runner(replaced).ticket_secret
        self.assertNotEqual(new_secret, secret)  # a replaced token takes a new ticket secret with it
        self.assertIn(new_secret, out)
        self.assertNotIn(secret, out)
        self.assertTrue(cfg.compute.enabled)  # the owner's setting is kept
        self.assertEqual(cfg.api_client(client_token).name, "ancilla")  # clients untouched
        self.assertIn("revoked", self.run_cli("--runner", "mlbox", "--revoke"))
        self.assertEqual(config.load(self.path).compute.runners, ())
        with self.assertRaises(SystemExit):
            self.run_cli("--runner", "mlbox", "--revoke")

    def legacy(self, *names):
        """Runner entries as master wrote them before the ticket secret: name and token_sha256 only."""
        data = json.loads(self.path.read_text())
        data["compute"] = {"runners": [{"name": name, "token_sha256": sha("vaprun_old-" + name)} for name in names]}
        self.path.write_text(json.dumps(data))

    def test_minting_again_repairs_a_runner_entry_written_before_the_ticket_secret(self):
        self.legacy("mlbox")
        with self.assertRaisesRegex(config.ConfigError, "apitoken --runner mlbox"):
            config.load(self.path)
        with self.assertRaisesRegex(SystemExit, "apitoken --runner mlbox"):  # nothing else can be minted meanwhile
            self.mint("ancilla", "--contact", "local", "--repo", "yalt/*")
        token = self.mint("--runner", "mlbox")
        runner = config.load(self.path).compute.runners[0]
        self.assertEqual((runner.name, runner.token_sha256), ("mlbox", sha(token)))
        self.assertRegex(runner.ticket_secret, r"\A[0-9a-f]{64}\Z")

    def test_two_runner_entries_from_before_the_ticket_secret_are_repaired_one_at_a_time(self):
        """Each is refused by config.load until minted again, so the save is checked without the others."""
        self.legacy("mlbox", "mediahost")
        out = self.run_cli("--runner", "mlbox")
        self.assertIn("mediahost", out)  # the owner is told which runner still needs minting
        self.assertIn("python3 -m vapula.apitoken --runner mediahost", out)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["compute"]["runners"][1], {"name": "mediahost", "token_sha256": sha("vaprun_old-mediahost")})
        with self.assertRaisesRegex(config.ConfigError, "apitoken --runner mediahost"):
            config.load(self.path)  # still refused: the second runner has no secret yet
        out = self.run_cli("--runner", "mediahost")
        self.assertNotIn("still", out)
        self.assertEqual([r.name for r in config.load(self.path).compute.runners], ["mlbox", "mediahost"])

    def test_a_runner_mint_is_still_refused_for_any_other_fault_in_the_config(self):
        data = json.loads(self.path.read_text())
        data["compute"] = {"enabled": "yes"}
        self.path.write_text(json.dumps(data))
        before = self.path.read_text()
        with self.assertRaisesRegex(SystemExit, "refused, nothing changed"):
            self.run_cli("--runner", "mlbox")
        self.assertEqual(self.path.read_text(), before)

    def test_a_bad_runner_name_or_a_client_name_beside_it_changes_nothing(self):
        before = self.path.read_text()
        with self.assertRaises(SystemExit):
            self.run_cli("--runner", "ML Box")
        with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
            self.run_cli("ancilla", "--runner", "mlbox")
        self.assertEqual(self.path.read_text(), before)


class ComputeAdminCliTests(unittest.TestCase):
    """python3 -m vapula.compute_admin (vap-oq6f.31): the owner, on the controller's machine,
    takes a pool host out of host choice and puts it back, in the database the service uses."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.config_path = Path(self.dir.name) / "config.json"
        self.db_path = Path(self.dir.name) / "vapula.db"
        self.write_config(enabled=True)
        self.clock = Clock()
        self.store = Store(self.db_path, compute=True)      # the running service's
        self.addCleanup(self.store.close)
        for name in ("mlbox", "mediahost"):
            self.store.compute_register_host(name, labels=["python"], cores=16, memory_mb=64000,
                                             runner_version="0.1", data_url=f"http://{name}:8787",
                                             clock=self.clock)

    def write_config(self, **settings):
        runners = [{"name": "mlbox", "token_sha256": sha(RUNNER_TOKEN), "ticket_secret": TICKET_SECRET},
                   {"name": "mediahost", "token_sha256": sha("vaprun_other"), "ticket_secret": OTHER_TICKET_SECRET,
                    "high_pressure": 50},
                   {"name": "newbox", "token_sha256": sha("vaprun_new"), "ticket_secret": "7" * 64}]
        self.config_path.write_text(json.dumps({"compute": {"runners": runners, **settings}}))

    def cli(self, *argv, **more):
        """(what it printed, the refusal it exited with or "")."""
        out, refusal = io.StringIO(), ""
        more = {"config_path": self.config_path, "db_path": self.db_path, "clock": self.clock, **more}
        try:
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                compute_admin.main(list(argv), **more)
        except SystemExit as exc:
            refusal = str(exc.code)
            self.assertNotIn(refusal, ("0", "None"))
        return out.getvalue(), refusal

    def host(self, name="mlbox"):
        host = self.store.compute_host(name)
        return host["enabled"], host["disabled_reason"]

    def test_disable_and_enable_change_the_database_the_service_reads(self):
        out, refusal = self.cli("disable", "mlbox", "--reason", "benchmarks until Friday")
        self.assertEqual(refusal, "")
        self.assertIn("mlbox", out)
        self.assertIn("disabled", out)
        self.assertEqual(self.host(), (False, "benchmarks until Friday"))
        self.assertEqual(self.host("mediahost"), (True, ""))
        # The runner goes on heartbeating and registering; neither undoes the owner's switch.
        self.store.compute_heartbeat("mlbox", pressure=0.0, running_runs=[], clock=self.clock)
        self.assertEqual(self.host(), (False, "benchmarks until Friday"))
        out, refusal = self.cli("enable", "mlbox")
        self.assertEqual((refusal, self.host()), ("", (True, "")))
        self.assertIn("enabled", out)

    def test_doing_it_twice_is_said_and_harmless_and_a_new_reason_replaces_the_old(self):
        self.assertIn("already enabled", self.cli("enable", "mlbox")[0])
        self.cli("disable", "mlbox")
        self.assertEqual(self.host(), (False, ""))
        self.assertEqual(self.cli("disable", "mlbox", "--reason", "now with a reason")[1], "")
        self.assertEqual(self.host(), (False, "now with a reason"))

    def test_runs_on_the_host_are_left_to_finish(self):
        run_id = self.store.compute_create_run("ancilla", ["x"], cores=4, clock=self.clock)
        self.store.compute_start_run(run_id, "mlbox", clock=self.clock)
        out, _ = self.cli("disable", "mlbox")
        self.assertIn("1 run", out)
        self.assertEqual(self.store.compute_run(run_id)["state"], "running")

    def test_an_unknown_host_changes_nothing_and_the_refusal_names_the_hosts(self):
        out, refusal = self.cli("disable", "nobody")
        self.assertIn("mediahost, mlbox", refusal)
        _, refusal = self.cli("disable", "newbox")      # has a runner token, and has never registered
        self.assertIn("has not registered", refusal)
        self.assertEqual(self.store.compute_host("newbox"), None)
        self.assertEqual((self.host(), self.host("mediahost")), ((True, ""), (True, "")))

    def test_a_reason_is_one_short_printable_line(self):
        for bad in ("a\nb", "x" * 201, "tab\there"):
            with self.subTest(bad=bad):
                self.assertIn("--reason", self.cli("disable", "mlbox", "--reason", bad)[1])
        self.assertEqual(self.host(), (True, ""))
        self.assertNotEqual(self.cli("enable", "mlbox", "--reason", "x")[1], "")    # enabling takes none

    def test_with_compute_off_or_no_database_it_refuses_and_creates_nothing(self):
        self.write_config(enabled=False)
        before = schema(self.db_path)
        self.assertIn("compute.enabled", self.cli("disable", "mlbox")[1])
        self.assertIn("compute.enabled", self.cli("list")[1])
        self.assertEqual(schema(self.db_path), before)
        self.write_config(enabled=True)
        missing = Path(self.dir.name) / "elsewhere" / "vapula.db"
        self.assertIn("no database", self.cli("disable", "mlbox", db_path=missing)[1])
        self.assertFalse(missing.parent.exists())
        self.assertIn("config", self.cli("list", config_path=Path(self.dir.name) / "no-config.json")[1])

    def test_the_defaults_are_the_services_own_files(self):
        with patch.dict(os.environ, {"VAPULA_DB": str(self.db_path), "VAPULA_CONFIG": str(self.config_path)}):
            out, refusal = self.cli("disable", "mediahost", config_path=None, db_path=None)
        self.assertEqual((refusal, self.host("mediahost")), ("", (False, "")))

    def test_list_shows_each_host_with_its_state_and_the_reason(self):
        self.clock.at += 5
        self.store.compute_heartbeat("mlbox", pressure=3.5, running_runs=[], busy=True,
                                     busy_reason="another process holds the lock file /home/b/sundering-eval/lock",
                                     clock=self.clock)
        out, refusal = self.cli("list")
        self.assertEqual(refusal, "")
        rows = {line.split()[0]: line for line in out.splitlines()[1:]}
        self.assertEqual(set(rows), {"mlbox", "mediahost"})
        self.assertRegex(rows["mlbox"], r"busy .*another process holds the lock file /home/b/sundering-eval/lock")
        self.assertRegex(rows["mediahost"], r"^mediahost +open\b")
        self.cli("disable", "mlbox", "--reason", "benchmarks until Friday")
        self.store.compute_heartbeat("mediahost", pressure=45.0, running_runs=[], clock=self.clock)
        rows = {line.split()[0]: line for line in self.cli("list")[0].splitlines()[1:]}
        self.assertRegex(rows["mlbox"], r"disabled .*benchmarks until Friday")      # the owner's word comes first
        self.assertRegex(rows["mediahost"], r"^mediahost +open\b")                               # its own threshold is 50
        self.store.compute_heartbeat("mediahost", pressure=55.0, running_runs=[], clock=self.clock)
        self.assertRegex(self.cli("list")[0], r"mediahost +loaded .*55.*50")
        self.clock.at += 60
        self.assertRegex(self.cli("list")[0], r"mediahost +silent\b")
        # A host whose runner is no longer in config.json is given no run whatever its row says.
        self.config_path.write_text(json.dumps({"compute": {"enabled": True, "runners": []}}))
        self.assertRegex(self.cli("list")[0], r"mediahost +no runner\b")

    def test_list_shows_the_idle_cores_and_a_host_whose_cores_other_work_is_using(self):
        """vap-oq6f.58: next to no CPU pressure, and almost every core in use."""
        self.clock.at += 5
        self.store.compute_heartbeat("mlbox", pressure=0.45, running_runs=[], host_cores=12,
                                     cores_in_use_elsewhere=9.6, clock=self.clock)
        self.store.compute_heartbeat("mediahost", pressure=0.0, running_runs=[], clock=self.clock)
        out, refusal = self.cli("list")
        self.assertEqual(refusal, "")
        heading, *lines = out.splitlines()
        self.assertEqual(heading.split(), ["HOST", "STATE", "RUNS", "PRESSURE", "IDLE", "WHY"])
        rows = {line.split()[0]: line for line in lines}
        # Still open, for a run that fits in what is idle; the line says how much that is.
        self.assertRegex(rows["mlbox"], r"^mlbox +open +0 +0\.45 +2\.4/12 +9\.6 of 12 cores are in use by other work$")
        self.assertRegex(rows["mediahost"], r"^mediahost +open +0 +0 +-$")        # its runner does not say
        # With a pool run of two cores on it there is not one core left: no run of any size.
        run_id = self.store.compute_create_run("ancilla", ["x"], cores=2, clock=self.clock)
        self.store.compute_start_run(run_id, "mlbox", clock=self.clock)
        rows = {line.split()[0]: line for line in self.cli("list")[0].splitlines()[1:]}
        self.assertRegex(rows["mlbox"], r"^mlbox +in use +1 +0\.45 +0\.4/12 +9\.6 of 12 cores are in use by other "
                                        r"work and 2 by pool runs$")
        # Being busy by the runner's own word, and the owner's switch, come first.
        self.store.compute_heartbeat("mlbox", pressure=0.45, running_runs=[], host_cores=12,
                                     cores_in_use_elsewhere=9.6, busy=True, busy_reason="a lock", clock=self.clock)
        self.assertRegex(self.cli("list")[0], r"mlbox +busy +1 +0\.45 +0\.4/12 +a lock")
        # Noise of under half a core is not a reason, and is not given as one.
        self.store.compute_heartbeat("mediahost", pressure=0.0, running_runs=[], host_cores=16,
                                     cores_in_use_elsewhere=0.3, clock=self.clock)
        self.assertRegex(self.cli("list")[0], r"(?m)^mediahost +open +0 +0 +15\.7/16$")


if __name__ == "__main__":
    unittest.main()
