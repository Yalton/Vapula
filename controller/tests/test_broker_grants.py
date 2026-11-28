"""Grant lifecycle tests for the fleet credential broker."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import grants
from fleet import isolation

WORKER = "fleet-worker-0123456789abcdef"
# Bounds a wait that only a regression would exhaust. Tests order threads with
# events rather than racing the clock, so a loaded host never comes near it.
HANG_GUARD = 60


class GrantTableTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.now = [1000.0]
        self.table = grants.GrantTable(Path(self.tempdir.name), clock=lambda: self.now[0])

    def refused(self, status, reason, call, *args):
        with self.assertRaises(grants.Refused) as caught:
            call(*args)
        self.assertEqual((caught.exception.status, caught.exception.reason), (status, reason))

    def test_registered_token_resolves_to_its_grant(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        self.assertGreaterEqual(len(token), 43)
        self.assertEqual(self.table.check(token).worker, WORKER)

    def test_only_isolated_worker_names_may_hold_grants(self):
        self.assertTrue(grants.WORKER_NAME.fullmatch("fleet-direct-0123456789abcdef"))
        self.assertIsNone(grants.WORKER_NAME.fullmatch(
            "fleet-canvas-12345678-1234-1234-1234-123456789abc"))

    def test_unknown_or_missing_token_is_401(self):
        self.refused(401, "unknown token", self.table.check, "nope")
        self.refused(401, "unknown token", self.table.check, None)

    def test_deadline_is_401(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        self.now[0] += 61
        self.refused(401, "deadline passed", self.table.check, token)

    def test_exhausted_budget_is_429(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        grant = self.table.check(token)
        self.table.charge(grant, 60, 40)
        self.refused(429, "budget exhausted", self.table.check, token)

    def test_no_budget_never_refuses_for_tokens(self):
        token = self.table.register(WORKER, "claude", None, 60)
        grant = self.table.check(token)
        self.table.charge(grant, 50_000_000, 1_000_000)
        self.table.admit(self.table.check(token), 10_000_000)
        self.assertEqual(self.table.check(token).budget, None)
        self.now[0] += 61
        self.refused(401, "deadline passed", self.table.check, token)

    def test_concurrency_limit_is_403_and_finish_frees_a_slot(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 100, 60))
        for _ in range(grants.MAX_CONCURRENT):
            self.table.admit(grant, 0)
        self.refused(403, "too many concurrent requests", self.table.admit, grant, 0)
        self.table.finish(grant, 0)
        self.table.admit(grant, 0)
        self.assertEqual(grant.requests, grants.MAX_CONCURRENT + 1)

    def test_an_in_flight_reservation_refuses_a_request_that_would_overshoot(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        self.table.admit(grant, 800)
        self.refused(429, "budget exhausted", self.table.admit, grant, 300)
        self.assertEqual((grant.reserved, grant.active, grant.requests), (800, 1, 1))
        # The first request settles at its real, smaller usage.
        self.table.charge(grant, 100, 50)
        self.table.finish(grant, 800)
        self.assertEqual(grant.reserved, 0)
        self.table.admit(grant, 300)
        self.assertEqual((grant.reserved, grant.active, grant.requests), (300, 1, 2))

    def test_acquire_takes_only_a_slot_and_reserve_counts_the_request(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        for _ in range(grants.MAX_CONCURRENT):
            self.table.acquire(grant)
        self.refused(403, "too many concurrent requests", self.table.acquire, grant)
        self.assertEqual((grant.active, grant.reserved, grant.requests), (grants.MAX_CONCURRENT, 0, 0))
        self.refused(429, "budget exhausted", self.table.reserve, grant, 1001)
        self.table.reserve(grant, 400)
        self.assertEqual((grant.reserved, grant.requests), (400, 1))

    def test_a_reservation_that_exactly_fits_is_admitted(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        self.table.charge(grant, 400, 0)
        self.table.admit(grant, 600)
        self.refused(429, "budget exhausted", self.table.admit, grant, 1)

    def test_check_still_compares_only_charged_tokens(self):
        token = self.table.register(WORKER, "claude", 1000, 60)
        self.table.admit(self.table.check(token), 999)
        self.assertEqual(self.table.check(token).worker, WORKER)

    def test_invalid_registration_is_rejected(self):
        for args in (("../escape", "claude", 1, 1), (WORKER, "gemini", 1, 1),
                     (WORKER, "claude", 0, 1), (WORKER, "claude", 1, 0), (WORKER, "claude", True, 1),
                     (WORKER, "claude", None, None), (WORKER, "claude", "lots", 1)):
            with self.assertRaises(ValueError):
                self.table.register(*args)

    def test_reregistering_a_worker_replaces_its_old_token(self):
        old = self.table.register(WORKER, "claude", 100, 60)
        new = self.table.register(WORKER, "claude", 100, 60)
        self.refused(401, "unknown token", self.table.check, old)
        self.assertEqual(self.table.check(new).worker, WORKER)

    def test_usage_record_is_written_after_each_charge_and_denial(self):
        grant = self.table.check(self.table.register(WORKER, "codex", 100, 60))
        self.table.charge(grant, 3, 4)
        self.table.deny(grant)
        record = json.loads((Path(self.tempdir.name) / f"{WORKER}.json").read_text())
        self.assertEqual(record, {"worker": WORKER, "provider": "codex", "input_tokens": 3,
                                  "output_tokens": 4, "requests": 0, "denied": 1})
        self.assertEqual((Path(self.tempdir.name) / f"{WORKER}.json").stat().st_mode & 0o777, 0o600)

    def test_revoke_kills_the_token_and_is_idempotent(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        self.table.charge(self.table.check(token), 5, 5)
        first = self.table.revoke(WORKER)
        self.refused(401, "unknown token", self.table.check, token)
        self.assertEqual(first["input_tokens"], 5)
        self.assertEqual(self.table.revoke(WORKER), first)

    def watch_revoke_waits(self):
        """Record each timeout revoke() waits with; the event is set on the first.

        Asserting on the timeouts revoke asks for, not on elapsed wall time,
        keeps these tests independent of how loaded the host is.
        """
        timeouts, waiting = [], threading.Event()
        real_wait = self.table._settled.wait

        def wait(timeout=None):
            timeouts.append(timeout)
            waiting.set()
            return real_wait(timeout)
        self.table._settled.wait = wait
        return timeouts, waiting

    def test_revoke_waits_for_in_flight_requests_to_settle(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        self.table.admit(grant, 100)
        timeouts, waiting = self.watch_revoke_waits()

        def drain_ends():
            # Settle only once revoke is waiting, so it must wait for this.
            waiting.wait(HANG_GUARD)
            self.table.charge(grant, 7, 3)
            self.table.finish(grant, 100)
        threading.Thread(target=drain_ends, daemon=True).start()
        record = self.table.revoke(WORKER, wait=HANG_GUARD)
        self.assertTrue(timeouts)
        self.assertEqual((record["input_tokens"], record["output_tokens"]), (7, 3))
        self.assertNotIn("pending_requests", record)

    def test_revoke_gives_up_waiting_and_flags_pending_requests(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        self.table.admit(grant, 100)
        timeouts, _ = self.watch_revoke_waits()
        record = self.table.revoke(WORKER, wait=0.1)
        # Every wait is bounded by what is left of the 0.1 s, never REVOKE_WAIT.
        self.assertTrue(timeouts)
        self.assertLessEqual(max(timeouts), 0.1)
        self.assertEqual(record["pending_requests"], 1)
        # The late charge still corrects the on-disk record.
        self.table.charge(grant, 7, 3)
        self.table.finish(grant, 100)
        on_disk = json.loads((Path(self.tempdir.name) / f"{WORKER}.json").read_text())
        self.assertEqual((on_disk["input_tokens"], on_disk.get("pending_requests")), (7, None))

    def on_disk(self):
        return json.loads((Path(self.tempdir.name) / f"{WORKER}.json").read_text())

    def test_a_request_charged_before_revoke_clears_pending_when_it_settles(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        self.table.admit(grant, 100)
        self.table.charge(grant, 7, 3)
        self.assertEqual(self.table.revoke(WORKER, wait=0)["pending_requests"], 1)
        self.assertEqual(self.on_disk()["pending_requests"], 1)
        self.table.finish(grant, 100)
        self.assertEqual((self.on_disk()["input_tokens"], self.on_disk().get("pending_requests")), (7, None))

    def test_a_late_charge_keeps_pending_until_its_request_settles(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        self.table.admit(grant, 100)
        self.table.admit(grant, 100)
        self.table.revoke(WORKER, wait=0)
        self.table.charge(grant, 7, 3)
        self.assertEqual(self.on_disk()["pending_requests"], 2)
        self.table.finish(grant, 100)
        self.assertEqual(self.on_disk()["pending_requests"], 1)
        self.table.finish(grant, 100)
        self.assertNotIn("pending_requests", self.on_disk())

    def test_a_revoked_grant_reserves_nothing_more(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 1000, 60))
        self.table.acquire(grant)
        self.table.revoke(WORKER, wait=0)
        self.refused(401, "grant revoked", self.table.reserve, grant, 0)

    def test_revoke_of_an_unknown_worker_is_empty(self):
        self.assertEqual(self.table.revoke(WORKER), {})
        self.assertEqual(self.table.revoke("../../etc/passwd"), {})

    def test_a_messenger_direct_worker_registers_and_revokes(self):
        name = isolation.new_direct_name()
        token = self.table.register(name, "codex", 100, 60)
        self.table.charge(self.table.check(token), 3, 4)
        record = self.table.revoke(name)
        self.assertEqual((record["worker"], record["output_tokens"]), (name, 4))
        self.refused(401, "unknown token", self.table.check, token)
        self.assertEqual(self.table.revoke("fleet-direct-xyz"), {})

    def test_soft_limit_warning_fires_once_and_hard_limit_still_429s(self):
        token = self.table.register(WORKER, "claude", 1000, 60)
        grant = self.table.check(token)
        self.table.charge(grant, 800, 0)
        self.assertIsNone(self.table.consume_soft_warning(grant))
        self.assertFalse(self.table.live()[WORKER]["soft_warned"])
        # Crossing 85% triggers the soft warning exactly once.
        self.table.charge(grant, 50, 0)
        self.assertEqual(self.table.consume_soft_warning(grant), (850, 1000))
        self.assertTrue(self.table.live()[WORKER]["soft_warned"])
        self.assertIsNone(self.table.consume_soft_warning(grant))
        # Hard limit still refuses with 429.
        self.table.charge(grant, 150, 0)
        self.refused(429, "budget exhausted", self.table.check, token)

    def test_unbounded_grant_never_triggers_soft_warning(self):
        token = self.table.register(WORKER, "claude", None, 60)
        grant = self.table.check(token)
        self.table.charge(grant, 10_000_000, 0)
        self.assertIsNone(self.table.consume_soft_warning(grant))


if __name__ == "__main__":
    unittest.main()
