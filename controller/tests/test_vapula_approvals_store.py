"""Owner approvals: batches of questions agents queue for the owner, and when a notice is due."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from vapula.approvals import ApprovalError
from vapula.store import Store

SESSION = {"id": "cs-a", "instance_id": "inst-a", "principal_id": "claude", "repo": "o/r"}


def question(title="Keep the flash?", **extra):
    return {"title": title, "body": ["Look at the hit."],
            "options": [{"key": "keep", "label": "Keep", "rec": True},
                        {"key": "tone", "label": "Tone down"}], **extra}


class ApprovalStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "messenger.db")

    def create(self, items=None, ref="r1", session=SESSION, label="combat-pass", at=100.0):
        items = [question(), question("Second?")] if items is None else items
        return self.store.approval_create(session, items,
                                          client_ref=ref, label=label, at=at)

    def test_create_reads_back_and_a_retry_returns_the_same_batch(self):
        image = self.store.approval_add_image("claude", b"png-bytes", "the hit flash", at=90.0)
        status, batch = self.create([question(images=[image], hands=True)])
        self.assertEqual(status, "created")
        self.assertTrue(batch["id"].startswith("ab-"))
        self.assertEqual((batch["repo"], batch["session_label"], batch["instance_id"]),
                         ("o/r", "combat-pass", "inst-a"))
        item = batch["items"][0]
        self.assertTrue(item["id"].startswith("ai-"))
        self.assertEqual((item["title"], item["body"], item["hands"], item["answer"], item["note"]),
                         ("Keep the flash?", ["Look at the hit."], True, "", ""))
        self.assertEqual(item["options"][0], {"key": "keep", "label": "Keep", "rec": True})
        self.assertEqual(item["images"], [{"id": image, "alt": "the hit flash"}])
        self.assertEqual(self.store.approval_image(image), b"png-bytes")
        again, same = self.create([question(images=[image], hands=True)])
        self.assertEqual((again, same["id"]), ("existing", batch["id"]))

    def test_limits_and_foreign_or_reused_images_are_refused(self):
        mine = self.store.approval_add_image("claude", b"x", "", at=1.0)
        theirs = self.store.approval_add_image("codex", b"x", "", at=1.0)
        bad = [
            [],
            [question()] * 21,
            [question(title="")],
            [question(title="t" * 201)],
            [question(body=["b" * 4001])],
            [question(options=[{"key": str(n), "label": "x"} for n in range(9)])],
            [question(options=[{"key": "a", "label": "A", "rec": True},
                               {"key": "b", "label": "B", "rec": True}])],
            [question(options=[{"key": "a", "label": "A"}, {"key": "a", "label": "B"}])],
            [question(images=[theirs])],
            [question(images=[mine] * 5)],
            [question(images=["am-missing"])],
        ]
        for number, items in enumerate(bad):
            with self.subTest(number), self.assertRaises(ApprovalError):
                self.create(items, ref=f"bad{number}")
        with self.assertRaises(ApprovalError):
            self.create(label="l" * 41, ref="label")
        self.create([question(images=[mine])], ref="first")
        with self.assertRaises(ApprovalError):
            self.create([question(images=[mine])], ref="second")

    def test_notice_is_due_sixty_seconds_after_the_batch_is_complete(self):
        _, batch = self.create()
        first, second = (item["id"] for item in batch["items"])
        self.assertEqual(self.store.approval_answer(first, answer="keep", at=200.0), "ok")
        self.assertEqual(self.store.approval_due_notices(1000.0), [])
        self.assertEqual(self.store.approval_answer(second, answer="nope", at=201.0), "invalid")
        self.assertEqual(self.store.approval_answer(second, note="neither, ask me later", at=210.0), "ok")
        self.assertEqual(self.store.approval_due_notices(269.0), [])
        self.assertEqual(self.store.approval_answer(first, note="obviously", at=230.0), "ok")
        self.assertEqual(self.store.approval_due_notices(280.0), [])
        due = self.store.approval_due_notices(290.0)
        self.assertEqual([(row["id"], row["instance_id"], row["principal_id"]) for row in due],
                         [(batch["id"], "inst-a", "claude")])
        self.store.approval_mark_notified(batch["id"], at=290.0)
        self.assertEqual(self.store.approval_due_notices(9999.0), [])

    def test_a_change_after_the_notice_sends_one_more_and_a_cleared_answer_sends_none(self):
        _, batch = self.create([question()])
        item = batch["items"][0]["id"]
        self.store.approval_answer(item, answer="keep", at=200.0)
        self.store.approval_mark_notified(batch["id"], at=260.0)
        self.store.approval_answer(item, answer="", at=300.0)
        self.assertEqual(self.store.approval_due_notices(9999.0), [])
        self.store.approval_answer(item, answer="keep", at=310.0)
        self.assertEqual(self.store.approval_due_notices(9999.0), [])  # same as what the agent was told
        self.store.approval_answer(item, answer="tone", at=320.0)
        self.assertEqual(len(self.store.approval_due_notices(380.0)), 1)

    def test_acted_locks_the_answer_and_only_the_asking_agent_may_mark_it(self):
        _, batch = self.create([question()])
        item = batch["items"][0]["id"]
        self.store.approval_answer(item, answer="keep", at=200.0)
        self.assertEqual(self.store.approval_acted(item, "codex", "o/r", "did it", at=210.0), "missing")
        self.assertEqual(self.store.approval_acted(item, "claude", "o/other", "did it", at=210.0), "missing")
        with self.assertRaises(ApprovalError):
            self.store.approval_acted(item, "claude", "o/r", "x" * 501, at=210.0)
        self.assertEqual(self.store.approval_acted(item, "claude", "o/r", "kept the flash", at=210.0), "ok")
        self.assertEqual(self.store.approval_answer(item, answer="tone", at=220.0), "acted")
        read = self.store.approval_batch(batch["id"])["items"][0]
        self.assertEqual((read["answer"], read["acted"]), ("keep", "kept the flash"))
        self.assertEqual(self.store.approval_batches_for("claude", "o/r"), [])

    def test_agent_list_is_scoped_to_principal_and_repository(self):
        _, batch = self.create()
        nowhere = dict(SESSION, id="cs-n", repo="")
        _, loose = self.create(session=nowhere, ref="r2")
        self.assertEqual([b["id"] for b in self.store.approval_batches_for("claude", "o/r")], [batch["id"]])
        self.assertEqual([b["id"] for b in self.store.approval_batches_for("claude", "")], [loose["id"]])
        self.assertEqual(self.store.approval_batches_for("codex", "o/r"), [])

    def test_owner_view_has_open_batches_and_recent_answers_and_drops_withdrawn(self):
        _, open_batch = self.create(ref="open", at=100.0)
        _, done = self.create([question("Done?")], ref="done", at=101.0)
        _, gone = self.create([question("Gone?")], ref="gone", at=102.0)
        self.store.approval_answer(done["items"][0]["id"], answer="keep", note="yes", at=200.0)
        self.store.approval_answer(open_batch["items"][0]["id"], answer="tone", at=201.0)
        self.assertEqual(self.store.approval_withdraw(gone["id"], "codex", "o/r", at=202.0), "missing")
        self.assertEqual(self.store.approval_withdraw(gone["id"], "claude", "o/r", at=202.0), "ok")
        view = self.store.approvals_for_owner()
        self.assertEqual([b["id"] for b in view["open"]], [open_batch["id"]])
        self.assertEqual(len(view["open"][0]["items"]), 2)
        self.assertEqual([(i["title"], i["answer"], i["note"], i["repo"], i["session_label"])
                          for i in view["answered"]],
                         [("Done?", "keep", "yes", "o/r", "combat-pass")])
        self.assertEqual(self.store.approval_answer(gone["items"][0]["id"], answer="keep", at=300.0),
                         "missing")
        self.assertEqual(self.store.approval_due_notices(9999.0)[0]["id"], done["id"])

    def test_unattached_images_are_pruned_after_a_day_and_never_served(self):
        loose = self.store.approval_add_image("claude", b"a", "", at=0.0)
        kept = self.store.approval_add_image("claude", b"b", "", at=0.0)
        self.create([question(images=[kept])])
        self.assertIsNone(self.store.approval_image(loose))
        self.store.approval_prune_images(86400.0 + 1)
        with self.assertRaises(ApprovalError):
            self.create([question(images=[loose])], ref="late")
        self.assertEqual(self.store.approval_image(kept), b"b")


    def test_one_agent_cannot_flood_the_owner_or_the_image_table(self):
        for number in range(40):
            self.store.approval_add_image("claude", b"x", "", at=1.0)
        with self.assertRaises(ApprovalError):
            self.store.approval_add_image("claude", b"x", "", at=2.0)
        self.store.approval_add_image("codex", b"x", "", at=2.0)
        self.store.approval_add_image("claude", b"x", "", at=86400.0 + 2)  # the stale ones were dropped
        for number in range(50):
            self.create([question()], ref=f"flood{number}")
        with self.assertRaises(ApprovalError):
            self.create([question()], ref="one-more")
        self.assertEqual(self.create([question()], ref="flood0")[0], "existing")


if __name__ == "__main__":
    unittest.main()
