import unittest

from messenger import pieces


def P(pid, state="pending", deps=()):
    return {"id": pid, "state": state, "depends_on": list(deps)}


class ReadyTests(unittest.TestCase):
    def test_ready_needs_every_dependency_merged_and_keeps_creation_order(self):
        rows = [P("p1", "merged"), P("p2", deps=["p1"]), P("p3", deps=["p4"]), P("p4"), P("p5")]
        self.assertEqual([p["id"] for p in pieces.ready(rows, 5)], ["p2", "p4", "p5"])

    def test_ready_respects_cap_and_free_slots(self):
        rows = [P("p1", "building"), P("p2"), P("p3"), P("p4")]
        self.assertEqual([p["id"] for p in pieces.ready(rows, 2)], ["p2", "p3"])
        self.assertEqual(pieces.ready(rows, 0), [])

    def test_stuck_and_cancelled_dependencies_block(self):
        rows = [P("p1", "stuck"), P("p2", deps=["p1"]), P("p3", "cancelled"), P("p4", deps=["p3"])]
        self.assertEqual(pieces.ready(rows, 5), [])
        self.assertTrue(pieces.idle(rows))

    def test_finished_ignores_cancelled_pieces(self):
        self.assertTrue(pieces.finished([P("p1", "merged"), P("p2", "cancelled")]))
        self.assertFalse(pieces.finished([P("p1", "merged"), P("p2", "stuck")]))
        self.assertFalse(pieces.finished([]))
