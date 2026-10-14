"""Messages between the agents of one team job: addresses, who may send to whom, and sending
(spec 2026-10-12-team-agent-messaging-design: Addressing, Limits, Owner messages to one agent).

Neither the limits nor the permission matrix are checked outside the store. Store.add_agent_message
and Store.add_agent_broadcast count the limits, and apply refusal() to the sender's attempt row,
inside the transaction that stores the row, so two senders cannot both take the last place and the
role checked is the role stored. send() turns a refusal into a result the MCP tools, the lead's
message action and the owner's route can return.
"""

from __future__ import annotations

from messenger.lead import PIECE_ID
from messenger.store import AgentMessageRefused, agent_address

BUILDERS = "builders"  # every builder of an unfinished piece; the lead and the owner only
REVIEWERS = {"piece-review", "final-review"}
CLOSED = ("merged", "cancelled")  # a piece in these states has no address


def parse_address(text):
    """(role, piece) for an address, with the roles attempts use: "lead" -> ("lead", ""),
    "p3" -> ("builder", "p3"), "reviewer:p3" -> ("piece-review", "p3"), "final-reviewer" ->
    ("final-review", ""), "builders" -> ("builders", ""). None for anything else, the owner included:
    nobody sends to the owner this way."""
    if not isinstance(text, str):
        return None
    if text in ("lead", BUILDERS):
        return text, ""
    if text == "final-reviewer":
        return "final-review", ""
    if PIECE_ID.fullmatch(text):
        return "builder", text
    if text.startswith("reviewer:") and PIECE_ID.fullmatch(text[len("reviewer:"):]):
        return "piece-review", text[len("reviewer:"):]
    return None


def format_address(role, piece=""):
    """The address *role* (an attempt role, "owner" or "builders") answers to; parse_address's inverse."""
    return agent_address(role, piece)


def refusal(from_role, from_piece, to_role, to_piece):
    """Why (*from_role*, *from_piece*) may not message (*to_role*, *to_piece*), or None when it may
    (Addressing's table). Whether the address exists is the store's to say, at send time. send()
    hands this to the store as its permit, so the sender checked is the attempt row the sending
    transaction reads, never a row the caller kept."""
    if (from_role, from_piece) == (to_role, to_piece):
        return "that is your own address"
    if from_role == "owner":
        if to_role == "lead":
            return "the job's message box already reaches the lead"
        return None
    if from_role == "lead":
        return None
    if from_role != "builder" and from_role not in REVIEWERS:
        return "not a member of this job"
    if to_role == "lead":
        return None
    if from_role in REVIEWERS:
        return "reviewers message only the lead; notes for the builder go in your verdict"
    if to_role == BUILDERS:
        return "only the lead messages every builder; message the lead or one builder"
    if to_role in REVIEWERS:
        return "builders do not message reviewers; ask the lead, which may pass it on"
    return None


def broadcast_pieces(pieces):
    """The pieces `builders` reaches, from Store.pieces rows: every one not merged or cancelled, in
    plan order. A pending piece's message waits for its first builder and a stuck one's for the
    builder the lead reassigns it to. Store.add_agent_broadcast reads the same set when it sends."""
    return [p["id"] for p in pieces if p["state"] not in CLOSED]


def resolve(store, thread_id, role, piece, *, live=None, held=None):
    """Where a message to (*role*, *piece*) goes now: {"address", "attempt", "delivery"}. *attempt*
    is the live worker holding the address, or None. *delivery* is "held" when the piece is stuck
    (the message waits for whichever builder the lead reassigns it to, if it does), "inbox" when a
    worker is live, and "next-run" when the address's next worker gets it in its prompt. The lead
    always reads its messages in the next run's state, so a message to the lead is "next-run" even
    while it runs. *live* is store.live_attempts(thread_id) and *held* whether the piece is stuck,
    when the caller already has them."""
    live = store.live_attempts(thread_id) if live is None else live
    if held is None:
        held = bool(piece) and (store.piece(thread_id, piece) or {}).get("state") == "stuck"
    holder = next((a for a in reversed(live) if (a["role"], a["piece_id"]) == (role, piece)), None)
    delivery = "held" if held else "inbox" if holder and role != "lead" else "next-run"
    return {"address": format_address(role, piece), "attempt": holder["id"] if holder else None,
            "delivery": delivery}


def _refused(kind, reason, **details):
    return {"ok": False, "refused": kind, "error": reason,
            **{k: v for k, v in details.items() if v is not None}}


def send(store, limits, thread_id, sender, to, text, *, urgent=False, tool=False):
    """Send *text* from *sender* to the address *to* of the job *thread_id*, with *limits* the
    Config whose team limits apply. *sender* is the sending attempt's id, or its row, of which only
    the id is read: the store reads the role and piece that refusal() checks inside the sending
    transaction. 0 or None is the owner. *tool* marks a send_to_agent call (Store.add_agent_message).

    On success {"ok": True, "messages": [{"id", "to", "delivery"}], "skipped", "left", "woke",
    "wakes_left"}: one entry per recipient (`builders` gives one per builder of an unfinished
    piece) with its delivery (see resolve), *skipped* the broadcast's recipients left out as
    [{"to", "reason": "repeat"}], *left* the sending worker's remaining messages (None for the
    lead and the owner), *woke* whether an urgent message started a lead run, *wakes_left* the
    urgent wakes left until the next merge.

    Otherwise {"ok": False, "refused", "error"} and nothing is stored: *refused* is "address" (no
    such address, whatever the reason, so nothing is learnt about other jobs), "not-allowed" (the
    permission matrix; *error* says why), "text", "finished" (the job), "sender" (the sending run
    has finished), or the limit reached ("message_chars", "messages_per_attempt",
    "message_interval_seconds", "messages_per_job", "pair_exchanges", "repeat", "message_bytes",
    "lead_tool_messages"),
    with "count", "cap" and "retry_after" when the store gave them.

    A broadcast skips the builders that already have this text from this sender, and is refused
    as a repeat only when all of them do. Any other limit is all or nothing:
    Store.add_agent_broadcast stores every builder's row in one transaction, so a broadcast that
    would pass the job total or a pair counter part way through stores none and is refused."""
    address = parse_address(to)
    if address is None:
        return _refused("address", "no such address")
    to_role, to_piece = address
    from_attempt = (sender["id"] if isinstance(sender, dict) else sender) or 0
    try:
        if to_role == BUILDERS:
            stored = store.add_agent_broadcast(thread_id, from_attempt, text, urgent=urgent, limits=limits,
                                               permit=refusal, tool=tool)
            sent = [(i, ("builder", piece), piece in stored["held"]) for i, piece in zip(stored["ids"], stored["to"])]
        else:
            stored = store.add_agent_message(thread_id, from_attempt, to_role, to_piece, text, urgent=urgent,
                                             limits=limits, permit=refusal, tool=tool)
            sent = [(stored["id"], (to_role, to_piece), stored["held"])]
    except AgentMessageRefused as error:
        return _refused(error.limit, str(error), count=error.count, cap=error.cap, retry_after=error.retry_after)
    except PermissionError:
        return _refused("finished", "this job has finished")
    except KeyError:
        return _refused("sender", "your run has finished; a later run may send")
    except ValueError:  # the address was parsed above, so only the text is left to be wrong
        return _refused("text", "a message needs text")
    live = store.live_attempts(thread_id)
    messages = []
    for message_id, (role, piece), held in sent:
        where = resolve(store, thread_id, role, piece, live=live, held=held)
        messages.append({"id": message_id, "to": where["address"], "delivery": where["delivery"]})
    skipped = [{"to": format_address("builder", piece), "reason": "repeat"} for piece in stored.get("skipped", [])]
    return {"ok": True, "messages": messages, "skipped": skipped, "left": stored["left"], "woke": stored["woke"],
            "wakes_left": stored["wakes_left"]}
