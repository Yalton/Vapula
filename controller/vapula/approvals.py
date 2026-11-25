"""Owner approvals: questions an agent session queues for the owner (vap-zm2c).

A session submits a batch of questions. The owner answers each in the Inbox by picking an option
or writing a note. Once every question in a batch is answered, the asking session is due a notice
NOTICE_DELAY seconds after the owner's last change, and reads the answers itself; a later change
makes it due again. Store inherits these methods.

Nothing is kept for long (vap-lb7i). A batch with a question still unanswered EXPIRE_AFTER seconds
after it was asked expires: it leaves the Inbox and its session is told at once, and the answers the
owner did give stay readable. The owner may also dismiss a question instead of answering it, which
counts as answered. A batch that is done (every question answered or dismissed, expired, or
withdrawn) is deleted with its questions and images RETAIN_AFTER seconds after it was done.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from contextlib import closing

MAX_ITEMS = 20
MAX_IMAGES = 4
MAX_OPTIONS = 8
MAX_TITLE = 200
MAX_BODY = 4000
MAX_LABEL = 40
MAX_OPTION_KEY = 40
MAX_OPTION_LABEL = 200
MAX_NOTE = 4000
MAX_ACTED = 500
MAX_ALT = 300
NOTICE_DELAY = 60.0
IMAGE_GRACE = 86400.0
RECENT_ANSWERED = 20
EXPIRE_AFTER = 86400.0
RETAIN_AFTER = 86400.0
# Sender of the notice mail. A colon cannot occur in a configured principal id, so no agent's
# credentials can send mail that shows this sender; such mail has no sender session.
NOTICE_SENDER = "vapula:owner"
MAX_LOOSE_IMAGES = 40  # uploaded by one agent and not yet named by a batch
MAX_OPEN_BATCHES = 50  # one agent's batches still waiting on the owner
OWNER_MERGE_PREFIX = "owner-merge:"
ORCH_BLOCK_PREFIX = "orch-block:"
ORCH_DIGEST_PREFIX = "orch-digest:"
NON_EXPIRING_PREFIXES = (OWNER_MERGE_PREFIX, ORCH_BLOCK_PREFIX, ORCH_DIGEST_PREFIX)


class ApprovalError(ValueError):
    """A submission or change the caller must correct; the message says what."""


def _text(value, limit, what, *, required=False):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ApprovalError(f"{what} must be {'non-empty ' if required else ''}text of at most {limit} characters")
    return value


def _clean(items):
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ApprovalError(f"a batch has 1 to {MAX_ITEMS} questions")
    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            raise ApprovalError("each question is an object")
        body = item.get("body") or []
        if isinstance(body, str):
            body = [body]
        if not isinstance(body, list) or not all(isinstance(p, str) for p in body) \
                or sum(len(p) for p in body) > MAX_BODY:
            raise ApprovalError(f"body is paragraphs of text, at most {MAX_BODY} characters in total")
        options = item.get("options") or []
        if not isinstance(options, list) or len(options) > MAX_OPTIONS:
            raise ApprovalError(f"a question has at most {MAX_OPTIONS} options")
        kept = []
        for option in options:
            if not isinstance(option, dict):
                raise ApprovalError("each option is an object")
            kept.append({"key": _text(option.get("key"), MAX_OPTION_KEY, "option key", required=True),
                         "label": _text(option.get("label"), MAX_OPTION_LABEL, "option label", required=True),
                         "rec": bool(option.get("rec"))})
        if len({o["key"] for o in kept}) != len(kept):
            raise ApprovalError("option keys must differ")
        if sum(o["rec"] for o in kept) > 1:
            raise ApprovalError("at most one option may be recommended")
        images = item.get("images") or []
        if not isinstance(images, list) or len(images) > MAX_IMAGES \
                or not all(isinstance(i, str) for i in images):
            raise ApprovalError(f"a question has at most {MAX_IMAGES} images")
        cleaned.append({"title": _text(item.get("title"), MAX_TITLE, "title", required=True),
                        "body": body, "options": kept, "hands": bool(item.get("hands")),
                        "images": images})
    return cleaned


def _item(row, images):
    return {"id": row["id"], "batch_id": row["batch_id"], "title": row["title"],
            "body": json.loads(row["body"]), "options": json.loads(row["options"]),
            "hands": bool(row["hands"]), "answer": row["answer"], "note": row["note"],
            "answered_at": row["answered_at"], "acted": row["acted"], "acted_at": row["acted_at"],
            "dismissed": row["dismissed_at"] is not None, "images": images.get(row["id"], [])}


def _batches(db, where, args=()):
    """Batches matching *where* (over alias b), oldest first, each with its items and image ids."""
    rows = db.execute(f"SELECT b.* FROM approval_batches b WHERE {where} ORDER BY b.created_at, b.id",
                      args).fetchall()
    out = []
    for row in rows:
        images = {}
        for image in db.execute(
                "SELECT m.id, m.alt, m.item_id FROM approval_images m JOIN approval_items i "
                "ON i.id = m.item_id WHERE i.batch_id = ? ORDER BY m.position", (row["id"],)):
            images.setdefault(image["item_id"], []).append({"id": image["id"], "alt": image["alt"]})
        items = db.execute("SELECT * FROM approval_items WHERE batch_id = ? ORDER BY position",
                           (row["id"],)).fetchall()
        out.append({**{key: row[key] for key in row.keys()}, "items": [_item(i, images) for i in items]})
    return out


_ANSWERED = "(i.answer != '' OR i.note != '' OR i.dismissed_at IS NOT NULL)"
_OPEN = f"EXISTS (SELECT 1 FROM approval_items i WHERE i.batch_id = b.id AND NOT {_ANSWERED})"
_LIVE = "b.withdrawn_at IS NULL AND b.expired_at IS NULL"
# When a batch was done, over alias b; NULL while the owner still has a question to answer.
_DONE_AT = (f"CASE WHEN b.withdrawn_at IS NOT NULL THEN b.withdrawn_at WHEN b.expired_at IS NOT NULL "
            f"THEN b.expired_at WHEN NOT {_OPEN} THEN (SELECT MAX(i.answered_at) FROM approval_items i "
            "WHERE i.batch_id = b.id) END")


class ApprovalsMixin:
    def approval_add_image(self, principal_id, png, alt, *, at):
        """Hold one already validated PNG until a batch from the same principal names it."""
        image_id = f"am-{secrets.token_hex(12)}"
        _text(alt, MAX_ALT, "alt text")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM approval_images WHERE item_id IS NULL AND created_at < ?",
                       (at - IMAGE_GRACE,))
            loose = db.execute("SELECT COUNT(*) FROM approval_images WHERE principal_id = ? AND item_id IS NULL",
                               (principal_id,)).fetchone()[0]
            if loose >= MAX_LOOSE_IMAGES:
                raise ApprovalError("too many uploaded images are not yet attached to a question")
            db.execute("INSERT INTO approval_images (id, principal_id, alt, png, created_at) "
                       "VALUES (?, ?, ?, ?, ?)",
                       (image_id, principal_id, alt, png, at))
        return image_id

    def _approval_create_in_tx(self, db, session, items, *, client_ref, label="", at):
        """Insert an approval batch inside an already-started BEGIN IMMEDIATE transaction."""
        items = _clean(items)
        _text(label, MAX_LABEL, "label")
        _text(client_ref, 80, "client_ref", required=True)
        old = db.execute("SELECT id FROM approval_batches WHERE principal_id = ? AND client_ref = ?",
                         (session["principal_id"], client_ref)).fetchone()
        if old is not None:
            return "existing", _batches(db, "b.id = ?", (old["id"],))[0]
        waiting = db.execute(f"SELECT COUNT(*) FROM approval_batches b WHERE b.principal_id = ? "
                             f"AND {_LIVE} AND {_OPEN}", (session["principal_id"],)).fetchone()[0]
        if waiting >= MAX_OPEN_BATCHES:
            raise ApprovalError("too many batches are already waiting on the owner; withdraw some")
        batch_id = f"ab-{secrets.token_hex(12)}"
        db.execute("INSERT INTO approval_batches (id, session_id, instance_id, principal_id, repo, "
                   "session_label, client_ref, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (batch_id, session["id"], session["instance_id"], session["principal_id"],
                    session["repo"], label, client_ref, at))
        for position, item in enumerate(items):
            item_id = f"ai-{secrets.token_hex(12)}"
            db.execute("INSERT INTO approval_items (id, batch_id, position, title, body, options, hands) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (item_id, batch_id, position, item["title"], json.dumps(item["body"]),
                        json.dumps(item["options"]), int(item["hands"])))
            for place, image_id in enumerate(item["images"]):
                taken = db.execute("UPDATE approval_images SET item_id = ?, position = ? WHERE id = ? "
                                   "AND principal_id = ? AND item_id IS NULL",
                                   (item_id, place, image_id, session["principal_id"]))
                if not taken.rowcount:
                    # Leaving the with block on an exception rolls the whole batch back.
                    raise ApprovalError(f"image {image_id} is unknown or already used")
        return "created", _batches(db, "b.id = ?", (batch_id,))[0]

    def approval_create(self, session, items, *, client_ref, label="", at):
        """Queue a batch for the owner: ('created' | 'existing', batch). Retrying client_ref is safe."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._approval_create_in_tx(db, session, items, client_ref=client_ref, label=label, at=at)

    def queue_owner_merge_pr(self, repo, number, url, reason, *, head="", at=None):
        """Queue an informational PR review/merge item for the owner in the Vapula Inbox (vap-b526.4).

        Idempotent per (repo, number, head); a new head SHA queues a fresh Inbox item. Raises
        ApprovalError (e.g. at MAX_OPEN_BATCHES) so callers can log and keep the thread retryable.
        """
        ts = time.time() if at is None else at
        key = f"{repo}#{int(number)}@{head}" if head else f"{repo}#{int(number)}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        session = {
            "id": "orchestrator",
            "instance_id": "orchestrator",
            "principal_id": "orchestrator",
            "repo": repo,
        }
        item = {
            "title": f"Please review/merge {repo}#{int(number)}"[:MAX_TITLE],
            "body": [
                f"Please review and merge {url} ({reason}).",
                "Vapula left this pull request open for the owner.",
            ],
            "options": [],
            "hands": True,
        }
        _, batch = self.approval_create(
            session, [item], client_ref=f"{OWNER_MERGE_PREFIX}{digest}", label="merge-review", at=ts,
        )
        return batch

    def approval_batch(self, batch_id):
        with closing(self._connect()) as db:
            found = _batches(db, "b.id = ?", (batch_id,))
        return found[0] if found else None

    def approval_batches_for(self, principal_id, repo):
        """This agent's batches in this repository with a question it still has to act on: one not
        dismissed by the owner and, in an expired batch, one the owner answered."""
        with closing(self._connect()) as db:
            return _batches(db, "b.principal_id = ? AND b.repo = ? AND b.withdrawn_at IS NULL AND EXISTS "
                                "(SELECT 1 FROM approval_items i WHERE i.batch_id = b.id AND i.acted_at IS NULL "
                                "AND i.dismissed_at IS NULL AND (b.expired_at IS NULL OR "
                                "i.answer != '' OR i.note != ''))",
                            (principal_id, repo))

    def approvals_for_owner(self):
        """{'open': batches with an unanswered question, 'answered': recent answers of the others}."""
        with closing(self._connect()) as db:
            open_batches = _batches(db, f"{_LIVE} AND {_OPEN}")
            rows = db.execute(
                "SELECT i.*, b.repo, b.session_label FROM approval_items i JOIN approval_batches b "
                f"ON b.id = i.batch_id WHERE {_LIVE} AND NOT {_OPEN} "
                "ORDER BY i.answered_at DESC, i.id LIMIT ?", (RECENT_ANSWERED,)).fetchall()
            images = {}
            for row in rows:
                images[row["id"]] = [{"id": image["id"], "alt": image["alt"]} for image in db.execute(
                    "SELECT id, alt FROM approval_images WHERE item_id = ? ORDER BY position", (row["id"],))]
            answered = [{**_item(row, images), "repo": row["repo"], "session_label": row["session_label"]}
                        for row in rows]
        return {"open": open_batches, "answered": answered}

    def approval_answer(self, item_id, *, answer=None, note=None, dismissed=None, at):
        """The owner picks an option ('' clears it) and/or sets the note; None leaves a field alone.
        dismissed True dismisses the question unanswered, clearing both; False takes that back, and
        giving an answer or a note does too.

        Returns 'ok', 'missing' (unknown, withdrawn or expired), 'acted' (the agent already acted on
        it) or 'invalid' (not one of the options).
        """
        if note is not None:
            _text(note, MAX_NOTE, "note")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT i.*, b.withdrawn_at, b.expired_at FROM approval_items i JOIN "
                             "approval_batches b ON b.id = i.batch_id WHERE i.id = ?", (item_id,)).fetchone()
            if row is None or row["withdrawn_at"] is not None or row["expired_at"] is not None:
                return "missing"
            if row["acted_at"] is not None:
                return "acted"
            if answer and answer not in {o["key"] for o in json.loads(row["options"])}:
                return "invalid"
            answer = row["answer"] if answer is None else answer
            note = row["note"] if note is None else note.strip()
            gone = row["dismissed_at"] is not None if dismissed is None else dismissed
            if dismissed:
                answer, note = "", ""
            elif answer or note:
                gone = False
            db.execute("UPDATE approval_items SET answer = ?, note = ?, answered_at = ?, dismissed_at = ? "
                       "WHERE id = ?", (answer, note, at if answer or note or gone else None,
                                        (row["dismissed_at"] or at) if gone else None, item_id))
            # Due only when every question is answered and something differs from what the agent
            # was last told; each change pushes the notice back so one notice covers the sitting.
            due = db.execute(
                "SELECT NOT EXISTS (SELECT 1 FROM approval_items i WHERE i.batch_id = ? AND NOT "
                f"{_ANSWERED}) AND EXISTS (SELECT 1 FROM approval_items i WHERE i.batch_id = ? AND "
                "(i.answer != i.notified_answer OR i.note != i.notified_note "
                "OR (i.dismissed_at IS NOT NULL) != i.notified_dismissed))",
                (row["batch_id"], row["batch_id"])).fetchone()[0]
            db.execute("UPDATE approval_batches SET notify_due_at = ? WHERE id = ?",
                       (at + NOTICE_DELAY if due else None, row["batch_id"]))
            return "ok"

    def approval_due_notices(self, at):
        """Batches whose asking session should now be told to read its answers."""
        return self._rows("SELECT * FROM approval_batches WHERE notify_due_at <= ? AND withdrawn_at IS NULL "
                          "ORDER BY notify_due_at", (at,))

    @staticmethod
    def _approval_mark_notified(db, batch_id, at):
        db.execute("UPDATE approval_items SET notified_answer = answer, notified_note = note, "
                   "notified_dismissed = (dismissed_at IS NOT NULL) WHERE batch_id = ?", (batch_id,))
        db.execute("UPDATE approval_batches SET notify_due_at = NULL, notified_at = ? WHERE id = ?",
                   (at, batch_id))

    def approval_mark_notified(self, batch_id, *, at):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._approval_mark_notified(db, batch_id, at)

    def approval_send_notices(self, at):
        """Mail each due batch's asking session that its answers are ready: [(batch id, message id)].

        The mail goes to the live session of the harness that asked (same principal and instance,
        whatever its session id is now) and only says to read the answers; they are never in the
        mail, which every client shows as untrusted text. With no such session the message id is
        None and nothing is sent, least of all to the agent's shared mailbox, where another session
        would take it: the answers wait to be read. Either way the batch is no longer due.
        """
        sent = []
        for due in self.approval_due_notices(at):
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                batch = db.execute("SELECT * FROM approval_batches WHERE id = ? AND notify_due_at <= ? "
                                   "AND withdrawn_at IS NULL", (due["id"], at)).fetchone()
                if batch is None:  # the owner changed something meanwhile, or it was withdrawn
                    continue
                target = db.execute("SELECT id, repo FROM coordination_sessions WHERE principal_id = ? "
                                    "AND instance_id = ? AND ended_at IS NULL AND expires_at > ? "
                                    "ORDER BY generation DESC LIMIT 1",
                                    (batch["principal_id"], batch["instance_id"], at)).fetchone()
                message_id = None
                if target is not None:
                    body = self._approval_notice(db, batch)
                    message_id, key = f"cm-{secrets.token_hex(12)}", f"s:{target['id']}"
                    # The recipient's current repository, so its inbox shows the mail whatever it is.
                    db.execute("INSERT INTO coordination_mail (id, sender_session, sender_principal, repo, body, "
                               "priority, client_ref, thread_id, created_at, expires_at) "
                               "VALUES (?, '', ?, ?, ?, 'normal', ?, '', ?, ?)",
                               (message_id, NOTICE_SENDER, target["repo"], body,
                                f"approval:{batch['id']}:{batch['notify_due_at']}", at, at + 30 * 86400))
                    db.execute("INSERT INTO coordination_mail_recipients (message_id, recipient_key) "
                               "VALUES (?, ?)", (message_id, key))
                    db.execute("INSERT OR IGNORE INTO coordination_mail_cursors (recipient_key) VALUES (?)", (key,))
                self._approval_mark_notified(db, batch["id"], at)
                sent.append((batch["id"], message_id))
        return sent

    @staticmethod
    def _approval_notice(db, batch):
        """The mail that tells the asking session what became of its batch."""
        items = db.execute("SELECT answer, note, dismissed_at FROM approval_items WHERE batch_id = ?",
                           (batch["id"],)).fetchall()
        count = len(items)
        given = sum(1 for i in items if i["answer"] or i["note"])
        dismissed = sum(1 for i in items if i["dismissed_at"] is not None)
        read = (f"Call the vapula-mail check_answers tool with batch_id {batch['id']} to read the answers, "
                "and mark_acted for each one once you have acted on it.")
        if batch["expired_at"] is not None:
            left = count - given - dismissed
            text = (f"Your approval batch {batch['id']} expired: the owner had not answered "
                    f"{left} of its {count} questions a day after you asked, so it was taken out of the "
                    "Inbox. If you still need an answer, ask again with ask_owner.")
            return f"{text} {read}" if given else text
        if dismissed == count:
            return (f"The owner dismissed your approval batch {batch['id']} without answering, most likely "
                    "because it was settled some other way, such as in your chat. Do not ask it again "
                    "unless something changed.")
        what = ("changed an answer in" if batch["notified_at"] is not None
                else f"answered all {count} questions in" if count > 1 else "answered")
        return f"The owner {what} your approval batch {batch['id']}. {read}"

    def approval_expire(self, at, *, after=EXPIRE_AFTER):
        """Take batches still waiting on the owner *after* seconds out of the Inbox; their sessions
        are due a notice at once. Returns the ids of the batches that expired."""
        exempt = " AND ".join("b.client_ref NOT LIKE ?" for _ in NON_EXPIRING_PREFIXES)
        params = (at - after, *(f"{prefix}%" for prefix in NON_EXPIRING_PREFIXES))
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            ids = [row["id"] for row in db.execute(
                f"SELECT b.id FROM approval_batches b WHERE {_LIVE} AND b.created_at <= ? AND {_OPEN} AND {exempt}",
                params)]
            for batch_id in ids:
                db.execute("UPDATE approval_batches SET expired_at = ?, notify_due_at = ? WHERE id = ?",
                           (at, at, batch_id))
        return ids

    def approval_prune(self, at, *, after=RETAIN_AFTER):
        """Delete batches done over *after* seconds ago, with their questions and images, and images
        never attached to a question. Returns the ids of the batches deleted."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # A notice still due is sent first; the next pass deletes the batch.
            ids = [row["id"] for row in db.execute(
                f"SELECT b.id FROM approval_batches b WHERE b.notify_due_at IS NULL AND ({_DONE_AT}) <= ?",
                (at - after,))]
            for batch_id in ids:
                db.execute("DELETE FROM approval_images WHERE item_id IN "
                           "(SELECT id FROM approval_items WHERE batch_id = ?)", (batch_id,))
                db.execute("DELETE FROM approval_items WHERE batch_id = ?", (batch_id,))
                db.execute("DELETE FROM approval_batches WHERE id = ?", (batch_id,))
            db.execute("DELETE FROM approval_images WHERE item_id IS NULL AND created_at < ?",
                       (at - IMAGE_GRACE,))
        return ids

    def approval_sweep(self, at):
        """One pass of the approvals loop: expire, notify, then delete what is done."""
        self.approval_expire(at)
        sent = self.approval_send_notices(at)
        self.approval_prune(at)
        return sent

    def approval_acted(self, item_id, principal_id, repo, text, *, at):
        """The asking agent records what it did with an answer, which locks it: 'ok' | 'missing'."""
        _text(text, MAX_ACTED, "acted text", required=True)
        with closing(self._connect()) as db, db:
            done = db.execute("UPDATE approval_items SET acted = ?, acted_at = ? WHERE id = ? AND batch_id IN "
                              "(SELECT id FROM approval_batches WHERE principal_id = ? AND repo = ? "
                              "AND withdrawn_at IS NULL)", (text, at, item_id, principal_id, repo))
            return "ok" if done.rowcount else "missing"

    def approval_withdraw(self, batch_id, principal_id, repo, *, at):
        with closing(self._connect()) as db, db:
            done = db.execute("UPDATE approval_batches SET withdrawn_at = ?, notify_due_at = NULL WHERE id = ? "
                              "AND principal_id = ? AND repo = ? AND withdrawn_at IS NULL",
                              (at, batch_id, principal_id, repo))
            return "ok" if done.rowcount else "missing"

    def approval_image(self, image_id):
        """PNG bytes of an image attached to a question, else None."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT png FROM approval_images WHERE id = ? AND item_id IS NOT NULL",
                             (image_id,)).fetchone()
        return bytes(row["png"]) if row else None

