"""Test-only: write the scratch config for the Playwright run, then exec the backend.

VAPULA_UI_TEST_ROOT (scratch dir) and VAPULA_UI_TEST_PORT let suites run side by side; the
default root is already unique per checkout and port (see scratch_root.py).
"""
import json, os, shutil, socket, sys
from pathlib import Path

here = Path(__file__).resolve().parent.parent          # vapula-ui
ctrlhost = here.parent
sys.path.insert(0, str(here / "scripts"))
from scratch_root import resolve  # noqa: E402

root, port = resolve(os.environ, here)                 # default: /tmp/claude-<uid>/fm-<port>-<checkout hash>
root.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ctrlhost))
from vapula import config  # noqa: E402
from fleet import install_config  # noqa: E402

# Test values for every key an install must choose (install.env.example).
INSTALL = {"FLEET_HOST": "fleet@fleet-host.test", "GITEA_URL": "https://gitea.test",
           "FLEET_CATALOG_OWNERS": "example-owner", "FLEET_OPS_REPO": "example-bot/fleet-ops",
           "BEADS_BACKUP_GIT_URL": "git@gitea.test:example-owner/beads-backup.git",
           "FLEET_OPENCODE_BASE_URL": "http://model-host.test:8080/v1", "FLEET_OPENCODE_MODEL": "example-model",
           "BEADS_SERVER_HOST": "192.0.2.10"}
(root / "install.env").write_text(install_config.render(install_config.host_env(install_config.resolve(INSTALL))))

(root / "config.json").write_text(json.dumps({
    "contacts": [
        {"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
        {"id": "claude", "name": "Claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
        {"id": "codex", "name": "Codex", "tier": "frontier", "provider": "codex", "modes": ["direct"]},
        {"id": "frontier", "name": "Frontier", "tier": "frontier", "provider": None, "modes": ["tickets", "direct"]},
    ],
    "repos": ["acme/agent-integration-lab"],
    "max_direct_workers": 1,
    "password_scrypt": config.hash_password("pw"),
}))
# Fleet settings: migrated afresh from config.json on every run (portraits copied
# from dist/avatars), with today's default models whatever the developer's env says.
settings_file = root / "fleet-settings.json"
for stale in (settings_file, settings_file.with_name(settings_file.name + ".last-good")):
    stale.unlink(missing_ok=True)
shutil.rmtree(root / "avatars", ignore_errors=True)
for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL", "FLEET_USAGE_THRESHOLD"):
    os.environ.pop(name, None)
# There is no built-in endpoint or local model: the install's test values stand in for both.
os.environ["FLEET_OPENCODE_BASE_URL"] = INSTALL["FLEET_OPENCODE_BASE_URL"]
os.environ["FLEET_OPENCODE_MODEL"] = INSTALL["FLEET_OPENCODE_MODEL"]
(root / "token").write_text("dummy-token\n")
(root / "vapula.db").unlink(missing_ok=True)
(root / "ws").mkdir(exist_ok=True)

# Pre-seed the store (agent-server event shapes) so the UI tests exercise the real renderer.
from vapula.store import Store  # noqa: E402

TS = "2026-10-01T10:00:0%dZ"
text = lambda t: [{"type": "text", "text": t}]
store = Store(root / "vapula.db")
# The track record (vap-ec0r.6): two settled fleet pull requests and one still open.
for number, risk, tier, model, extra in ((101, "low", "local", "seed-local-model", {}),
                                         (102, "high", "frontier", "seed-frontier-model", {"owner_commits": True})):
    store.note_fleet_pull("acme/agent-integration-lab", number, source="vapula-direct", risk=risk, tier=tier,
                          model=model, fleet_sha="seed")
    store.settle_fleet_pull({"repo": "acme/agent-integration-lab", "number": number, "merged": True,
                             "opened_at": "2026-10-01T10:00:00Z", "closed_at": "2026-10-01T10:45:00Z",
                             "lines_changed": 24, "evidence": number == 101, **extra})
store.note_fleet_pull("acme/agent-integration-lab", 103, source="vapula-direct", fleet_sha="seed")
seeded = store.create_direct("local", "acme/agent-integration-lab", "Seeded direct task")
store.set_state(seeded, "stalled", "seeded stall reason")
store.mark_delivered(store.add_message(seeded, "seeded-delivered-message"),
                     store.new_attempt(seeded, f"direct/{seeded}", str(root / "ws" / "seeded"), "local"))
store.add_events(seeded, [
    {"id": "ev-msg", "timestamp": TS % 1, "source": "agent", "kind": "MessageEvent",
     "llm_message": {"role": "assistant", "content": text("seeded-agent-text")},
     "activated_skills": [], "extended_content": []},
    {"id": "ev-act", "timestamp": TS % 2, "source": "agent", "kind": "ActionEvent",
     "thought": text("run it"), "thinking_blocks": [], "reasoning_content": None,
     "action": {"kind": "TerminalAction", "command": "echo seeded-command", "is_input": False,
                "timeout": None, "reset": False},
     "tool_name": "terminal", "tool_call_id": "call-1",
     "tool_call": {"id": "call-1", "name": "terminal",
                   "arguments": "{\"command\": \"echo seeded-command\"}", "origin": "completion"},
     "llm_response_id": "resp-1", "security_risk": "LOW", "summary": None},
    {"id": "ev-obs", "timestamp": TS % 3, "source": "environment", "kind": "ObservationEvent",
     "tool_name": "terminal", "tool_call_id": "call-1", "action_id": "ev-act",
     "observation": {"kind": "TerminalObservation", "content": text("seeded-output"),
                     "command": "echo seeded-command", "exit_code": 0, "is_error": False,
                     "timeout": False, "metadata": {}}},
])
store.add_events(seeded, [{
    "id": "ev-fallback", "timestamp": TS % 4, "source": "agent", "kind": "ActionEvent",
    "thought": [], "thinking_blocks": [],
    "action": {"kind": "FinishAction", "message":
               "Warning: Falling back from WebSockets to HTTPS transport. "
               "unexpected status 403 Forbidden: protocol upgrade not allowed, "
               "url: ws://172.17.0.1:8790/v1/responses\n\nPlanner finished safely."},
    "tool_name": "finish", "tool_call_id": "call-fallback",
    "tool_call": {"id": "call-fallback", "name": "finish", "arguments": "{}",
                  "origin": "completion"},
    "llm_response_id": "resp-fallback", "security_risk": "LOW",
}])
store.add_events(seeded, [{"id": "ev-opencode-error", "timestamp": TS % 5,
                           "source": "agent", "type": "error", "error": "seeded-opencode-error"}])
store.add_events(seeded, [
    {"id": "ev-agent-error", "timestamp": TS % 6, "source": "agent",
     "kind": "AgentErrorEvent", "error": "seeded-agent-error"},
    {"id": "ev-stream", "timestamp": TS % 7, "source": "agent",
     "kind": "StreamingDeltaEvent", "content": "seeded-streaming-text", "reasoning_content": None},
    {"id": "ev-rich", "timestamp": TS % 8, "source": "agent", "kind": "MessageEvent",
     "llm_message": {"role": "assistant", "content": [
         {"type": "text", "text": "seeded-image-caption"},
         {"type": "image", "image_urls": ["data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lAAAAABJRU5ErkJggg=="]},
     ]}, "activated_skills": [], "extended_content": []},
    {"id": "ev-user", "timestamp": TS % 9, "source": "user", "kind": "MessageEvent",
     "llm_message": {"role": "user", "content": text("seeded-user-event")},
     "activated_skills": [], "extended_content": []},
    # The agent's echo of the delivered owner message above.
    {"id": "ev-echo", "timestamp": TS % 9, "source": "user", "kind": "MessageEvent",
     "llm_message": {"role": "user", "content": text("seeded-delivered-message")},
     "activated_skills": [], "extended_content": []},
])
# A finished OpenCode turn that delegated to a Task subagent: the real capture in
# tests/fixtures/opencode/task-tool, replayed through the harness translator.
from fleet.harness_contract import stable_event_id  # noqa: E402
from fleet.opencode_harness import OpenCodeEventTranslator  # noqa: E402

task_fixture = ctrlhost / "tests" / "fixtures" / "opencode" / "task-tool"
task_meta = json.loads((task_fixture / "meta.json").read_text())
translator = OpenCodeEventTranslator(task_meta["session"], task_meta["prompt_user_id"], "subagent-turn",
                                     prompt_started_epoch_ms=task_meta["prompt_started_epoch_ms"])
subagent_events = []
for line in (task_fixture / "sse.jsonl").read_text().splitlines():
    for source_id, activity in translator.feed(json.loads(line))[0]:
        subagent_events.append({**activity, "id": stable_event_id("subagent-turn", source_id),
                                "messageId": "subagent-turn", "source": "agent",
                                "timestamp": f"2026-10-01T11:00:{len(subagent_events):02d}Z"})
subagent = store.create_direct("local", "acme/agent-integration-lab", "Seeded subagent task")
store.add_events(subagent, subagent_events)
store.set_state(subagent, "done")
# A separate active bead run exercises plan rendering and per-bead timeline markers.
beaded = store.create_direct("local", "acme/agent-integration-lab", "Beaded progress task")
store.set_plan(beaded, 0, [
    {"title": "Core", "description": "Implement core", "acceptance": "Core passes"},
    {"title": "UI", "description": "Implement UI", "acceptance": "UI renders"},
], "claude")
store.update_bead(beaded, 0, 1, state="done")
store.set_state(beaded, "running", bead_seq=2)
for seq, bead_seq in enumerate((0, 1, 2), 1):
    store.add_events(beaded, [{
        "id": f"bead-event-{seq}", "timestamp": TS % seq, "source": "agent", "kind": "MessageEvent",
        "llm_message": {"role": "assistant", "content": text(f"bead-progress-{seq}")},
        "activated_skills": [], "extended_content": [],
    }], bead_seq=bead_seq)
store.set_plan(beaded, 1, [
    {"title": "Current Core", "description": "Implement core", "acceptance": "Core passes"},
    {"title": "Current UI", "description": "Implement UI", "acceptance": "UI renders"},
], "claude")
store.set_state(beaded, "running", followups=1, bead_seq=2)
for seq, bead_seq in enumerate((0, 1, 2), 4):
    store.add_events(beaded, [{
        "id": f"followup-event-{seq}", "timestamp": TS % seq, "source": "agent", "kind": "MessageEvent",
        "llm_message": {"role": "assistant", "content": text(f"followup-progress-{seq}")},
        "activated_skills": [], "extended_content": [],
    }], bead_seq=bead_seq, series=1)
# Its bead 2 worker: a Claude Code attempt the stand-in docker below reports as running,
# so the engine leaves the thread running instead of failing every tick.
BEADED_WORKER = "fleet-direct-seededbeaded0000"
beaded_attempt = store.new_attempt(beaded, f"direct/{beaded}", str(root / "ws" / "beaded"), "local",
                                   bead_seq=2, runtime="claude-code", model="seeded-model:7b")
store.update_attempt(beaded_attempt, container=BEADED_WORKER, endpoint="claude-code",
                     conversation="seeded-session", stage="launched")
stalled_beads = store.create_direct("local", "acme/agent-integration-lab", "Stalled bead task")
store.set_plan(stalled_beads, 0, [
    {"title": "Recovery core", "description": "core", "acceptance": "passes"},
    {"title": "Recovery UI", "description": "ui", "acceptance": "renders"},
], "codex")
store.set_state(stalled_beads, "stalled", bead_seq=2)
# A repository the fleet created, renamed when it landed; merged, so the engine leaves it alone.
created = store.create_direct("local", "", "Seeded created repository")
store.set_repo(created, "fleet/kindling-dating-app", created=True)
store.set_state(created, "merged")
# A goal job mid-loop: two settled iterations and a third paused; stalled so the engine leaves it alone.
goal_job = store.create_direct("local", "acme/agent-integration-lab", "Seeded goal job",
                               goal={"mode": "metric", "command": "python bench.py", "target": 120.0,
                                     "direction": "min", "max_iterations": 4, "max_minutes": 480,
                                     "token_budget": 3000000, "check_timeout_seconds": 600, "keep": "best"})
for seq in (0, 1, 2, 3, 4):
    store.goal_iteration_start(goal_job, 0, seq, 0)
store.goal_iteration_finish(goal_job, 0, 0, "baseline", commit_sha="0f1e2d3c4b5a6978", check_result="failed",
                            metric=180.0)
store.goal_iteration_finish(goal_job, 0, 1, "committed", commit_sha="a1b2c3d4e5f60718", check_result="failed",
                            metric=150.0)
store.goal_iteration_finish(goal_job, 0, 2, "failed", detail="the agent finished with no change")
store.goal_iteration_finish(goal_job, 0, 3, "discarded", check_result="failed", metric=160.0)
store.set_state(goal_job, "stalled", "seeded goal stall", bead_seq=4)
# A job an API client submitted; stalled so the engine leaves it alone.
api_job, _ = store.create_job("cibot", "seeded-ref", "local", "acme/agent-integration-lab", "Seeded API job")
store.set_state(api_job, "stalled", "seeded api stall")
# A finished team job, so the Team jobs list has piece counts to show; failed, so the engine leaves it alone.
team_job = store.create_team("acme/agent-integration-lab", "Seeded team job",
                             {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
                              "final_reviewer": "frontier", "max_parallel": 1}, ["acme/agent-integration-lab"])
store.add_pieces(team_job, [{"id": f"p{n}", "repo": "acme/agent-integration-lab", "title": f"Seeded piece {n}",
                             "description": "seeded", "acceptance": "seeded", "builder": "local", "depends_on": []}
                            for n in (1, 2)])
store.update_piece(team_job, "p1", state="merged")
store.update_piece(team_job, "p2", state="cancelled")
store.set_state(team_job, "failed", "seeded team failure")
# A completed epic whose approval became stale after owner steering, followed by whole-job gaps.
epic_job = store.create_team("acme/agent-integration-lab", "Seeded epic review",
                             {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
                              "final_reviewer": "frontier", "max_parallel": 1},
                             ["acme/agent-integration-lab"], epic_mode=True)
store.add_epics(epic_job, [{"id": "e1", "title": "First epic", "description": "Build one feature",
                            "acceptance": "Feature works"}])
saved_epic = store.active_epic(epic_job)
store.add_review(epic_job, "e1", "epic", 1, "frontier", "seeded", "approve", [],
                 scope_hash=store.review_scope(epic_job, saved_epic))
store.update_epic(epic_job, "e1", "merged")
store.add_review(epic_job, "", "final", 1, "frontier", "seeded", "gaps", ["missing docs"])
store.add_message(epic_job, "Include the missing docs")
store.set_state(epic_job, "needs-you", "whole-job review found gaps")
# A team job that needs you, for the job view: two pieces, a lead and a builder event.
# needs-you with no checkpoint, so the engine leaves it alone until a retry, message or team change.
TEAM = {"lead": "frontier", "builders": ["local", "codex"], "piece_reviewer": "claude",
        "final_reviewer": "frontier", "max_parallel": 3}  # TEAM in tests/team_fixture.py
coop = store.create_team("acme/agent-integration-lab", "Add co-op mode\nwith a lobby", dict(TEAM),
                         ["acme/agent-integration-lab"])
store.add_pieces(coop, [
    {"id": "p1", "repo": "acme/agent-integration-lab", "title": "Netcode", "description": "sync",
     "acceptance": "syncs", "builder": "local", "depends_on": []},
    {"id": "p2", "repo": "acme/agent-integration-lab", "title": "Lobby", "description": "lobby",
     "acceptance": "joins", "builder": "codex", "depends_on": ["p1"]}])
store.update_piece(coop, "p1", state="merged", pr_number=7, pr_url="https://g/o/r/pulls/7")
store.update_piece(coop, "p2", state="building")
store.add_events(coop, [{"id": "s1", "timestamp": "2026-10-07T10:00:00", "type": "fleet.say",
                         "text": "Two pieces: netcode first."}], role="lead")
store.add_events(coop, [{"id": "b1", "timestamp": "2026-10-07T10:05:00", "source": "agent", "kind": "MessageEvent",
                         "llm_message": {"role": "assistant", "content": text("Writing the lobby screen")},
                         "activated_skills": [], "extended_content": []}], piece_id="p2", role="builder")
store.set_state(coop, "needs-you", "the lead used all 25 runs")
# A second one for Change team: a team change wakes the job, which would move the co-op job's pieces.
retune = store.create_team("acme/agent-integration-lab", "Tune the matchmaking", dict(TEAM),
                           ["acme/agent-integration-lab"])
store.set_state(retune, "needs-you", "seeded: waiting for a new team")
# One only refused team changes reach: no checkpoint ever wakes it, so its state never depends on engine timing.
refused = store.create_team("acme/agent-integration-lab", "Keep the old team", dict(TEAM),
                            ["acme/agent-integration-lab"])
store.set_state(refused, "needs-you", "seeded: team changes are refused here")
# A job mid-flow for the graph: two parallel pieces (one in review by a recorded reviewer, one merged)
# feeding a third, and a final review that found gaps. needs-you, so the engine leaves it alone.
arcade = store.create_team("acme/agent-integration-lab", "Build the arcade", dict(TEAM),
                           ["acme/agent-integration-lab"])
store.add_pieces(arcade, [
    {"id": "a1", "repo": "acme/agent-integration-lab", "title": "Scoreboard", "description": "scores",
     "acceptance": "shows scores", "builder": "local", "depends_on": []},
    {"id": "a2", "repo": "acme/agent-integration-lab", "title": "Joystick", "description": "input",
     "acceptance": "moves", "builder": "local", "depends_on": []},
    {"id": "a3", "repo": "acme/agent-integration-lab", "title": "Cabinet", "description": "shell",
     "acceptance": "boots", "builder": "codex", "depends_on": ["a1", "a2"]}])
store.update_piece(arcade, "a1", state="reviewing")
store.update_piece(arcade, "a2", state="merged", pr_number=12, pr_url="https://g/o/r/pulls/12")
store.add_review(arcade, "a1", "piece", 1, "codex", "", "changes", ["fix the font"])
# Round 1 ran as Codex; round 2 runs as Frontier, a same-model swap: neither is the team's piece reviewer
# (Claude), so the card shows only what the attempts recorded. Each round has one event of its own.
store.update_attempt(store.new_attempt(arcade, "team/a1", str(root / "ws" / "a1-review1"), "codex", piece_id="a1",
                                       role="piece-review", agent="codex"), status="FINISHED",
                     finished_at="2026-10-07T09:50:00+00:00")
store.add_events(arcade, [{"id": "a1-r1", "timestamp": "2026-10-07T09:55:00", "type": "fleet.say",
                           "text": "Round one: the font is wrong."}], piece_id="a1", role="piece-review")
store.update_attempt(store.new_attempt(arcade, "team/a1", str(root / "ws" / "a1-review2"), "local", piece_id="a1",
                                       role="piece-review", agent="frontier"), status="")
store.add_events(arcade, [{"id": "a1-r2", "timestamp": "2026-10-07T10:01:00", "type": "fleet.say",
                           "text": "Round two: checking the font fix."}], piece_id="a1", role="piece-review")
# A review that never launched names no one.
store.update_attempt(store.new_attempt(arcade, "team/a1", str(root / "ws" / "a1-review3"), "claude", piece_id="a1",
                                       role="piece-review", agent="claude"), status="launch-failed",
                     finished_at="2026-10-07T10:02:00+00:00")
store.update_piece(arcade, "a1", note="reviewed by Frontier (@frontier) instead of Claude: same model as the builder")
store.add_review(arcade, "", "final", 1, "frontier", "", "gaps", ["no cabinet yet"])
# Fixed times the spec's fake clock reads "reviewing · 4m" against.
with store._connect() as db:
    db.execute("UPDATE pieces SET state_changed_at = '2026-10-07T10:00:00+00:00' WHERE thread_id = ?", (arcade,))
store.set_state(arcade, "needs-you", "seeded: the final review found gaps")
# For the graph's dependency view: five pieces in two chains (loader -> saves -> level select,
# input -> controller), one long title, and a piece reviewed by a recorded reviewer. needs-you, left alone.
launcher = store.create_team("acme/agent-integration-lab", "Ship the launcher", dict(TEAM),
                             ["acme/agent-integration-lab"])
LONG_TITLE = "Level select screen with keyboard and gamepad navigation for every world"
store.add_pieces(launcher, [
    {"id": "l1", "repo": "acme/agent-integration-lab", "title": "Asset loader", "description": "load assets",
     "acceptance": "loads", "builder": "retired", "depends_on": []},
    {"id": "l2", "repo": "acme/agent-integration-lab", "title": "Save system", "description": "saves",
     "acceptance": "saves", "builder": "codex", "depends_on": ["l1"]},
    {"id": "l3", "repo": "acme/agent-integration-lab", "title": LONG_TITLE, "description": "levels",
     "acceptance": "selects", "builder": "local", "depends_on": ["l2"]},
    {"id": "l4", "repo": "acme/agent-integration-lab", "title": "Input mapping", "description": "input",
     "acceptance": "maps", "builder": "codex", "depends_on": []},
    {"id": "l5", "repo": "acme/agent-integration-lab", "title": "Controller support", "description": "pads",
     "acceptance": "rumbles", "builder": "local", "depends_on": ["l4"]}])
store.update_piece(launcher, "l1", state="merged", pr_number=21, pr_url="https://g/o/r/pulls/21")
# l1's builder id is no agent's (a deleted one); the graph names the agent its builder attempt recorded.
store.update_attempt(store.new_attempt(launcher, "team/l1", str(root / "ws" / "l1"), "local", piece_id="l1",
                                       role="builder", agent="local"),
                     finished_at="2026-10-07T09:00:00+00:00", status="done")
store.update_piece(launcher, "l2", state="reviewing")
store.update_piece(launcher, "l4", state="building")
store.add_review(launcher, "l2", "piece", 1, "local", "", "changes", ["handle a full disk"])
store.update_attempt(store.new_attempt(launcher, "team/l2", str(root / "ws" / "l2-review"), "local", piece_id="l2",
                                       role="piece-review", agent="local"), status="")
store.set_state(launcher, "needs-you", "seeded: the launcher waits for you")
# One piece, and the most a job may have (TEAM_LIMITS pieces: 12), for the graph's edge cases.
solo = store.create_team("acme/agent-integration-lab", "Fix the one bug", dict(TEAM), ["acme/agent-integration-lab"])
# Its piece is named like the graph's final review node and has no builder: neither may confuse the graph.
# Stuck, so the engine never looks for its (missing) builder.
store.add_pieces(solo, [{"id": "final", "repo": "acme/agent-integration-lab", "title": "The bug", "description": "fix",
                         "acceptance": "fixed", "builder": "", "depends_on": []}])
store.update_piece(solo, "final", state="stuck")
store.set_state(solo, "needs-you", "seeded: one piece")
# Two pieces waiting on each other (the lead's plan had a cycle): the graph parks them in one column.
loop = store.create_team("acme/agent-integration-lab", "Untangle the loop", dict(TEAM), ["acme/agent-integration-lab"])
store.add_pieces(loop, [{"id": pid, "repo": "acme/agent-integration-lab", "title": f"Loop {pid}", "description": "x",
                         "acceptance": "x", "builder": "local", "depends_on": deps}
                        for pid, deps in (("c1", []), ("c2", ["c3"]), ("c3", ["c2"]))])
store.set_state(loop, "needs-you", "seeded: a cycle")
dozen = store.create_team("acme/agent-integration-lab", "Build the whole game", dict(TEAM),
                          ["acme/agent-integration-lab"])
store.add_pieces(dozen, [{"id": f"d{n}", "repo": "acme/agent-integration-lab", "title": f"Game part {n}",
                          "description": "part", "acceptance": "works", "builder": ("local", "codex")[n % 2],
                          # Six independent parts, then six that each wait on one or two earlier parts.
                          "depends_on": [] if n <= 6 else [f"d{n - 6}"] + ([f"d{n - 5}"] if n % 3 == 0 else [])}
                         for n in range(1, 13)])
store.set_state(dozen, "needs-you", "seeded: twelve pieces")
# Every later piece waits on every earlier one: valid, but intentionally dense enough
# to catch routes that place more arrows in a gap than the stroke spacing allows.
dense = store.create_team("acme/agent-integration-lab", "Wire every system", dict(TEAM),
                          ["acme/agent-integration-lab"])
store.add_pieces(dense, [{"id": f"p{n}", "repo": "acme/agent-integration-lab", "title": f"System {n}",
                          "description": "part", "acceptance": "works", "builder": "local",
                          "depends_on": [f"p{k}" for k in range(n)]}
                         for n in range(12)])
store.set_state(dense, "needs-you", "seeded: dense dependencies")
# Multiple roots feeding a dense chain put exits and entries from different boxes in the same gap.
mixed = store.create_team("acme/agent-integration-lab", "Join the three roots", dict(TEAM),
                          ["acme/agent-integration-lab"])
store.add_pieces(mixed, [{"id": f"p{n}", "repo": "acme/agent-integration-lab", "title": f"Part {n}",
                          "description": "part", "acceptance": "works", "builder": "local",
                          "depends_on": ([] if n < 3 else [f"p{k}" for k in range(3)] +
                                         ([] if n == 3 else [f"p{n - 1}"]) +
                                         (["p3"] if n == 11 else []))}
                         for n in range(12)])
store.set_state(mixed, "needs-you", "seeded: mixed dense dependencies")
store.upsert_ticket("t-seeded", contact_tier="local", repo="acme/agent-integration-lab",
                    title="Seeded ticket", issue=7, container="fleet-worker-seeded",
                    started_at="2026-10-01T09:00:00Z", stopped_at="2026-10-01T09:30:00Z")
# One fleet bead run four times across two agents (vap-z0az): the list shows one ticket with stages.
for n, (tid, contact, tier, attempt, outcome, spent) in enumerate((
        ("t-stage-build", "local", "local", "normal", "finished; Candidate needs repair", None),
        ("t-stage-repair", "frontier", "frontier", "repair", "finished", 1_082_000),
        ("t-stage-review", "frontier", "frontier", "review", "finished", 156_000),
        ("t-stage-review-repair", "frontier", "frontier", "review-repair",
         "error; broker refused 11 requests", 2_778_000))):
    store.upsert_ticket(tid, contact_tier=tier, contact_id=contact, repo="acme/agent-integration-lab",
                        title="Staged ticket", issue=21, container=f"fleet-worker-{tid}",
                        started_at=f"2026-10-01T0{n}:00:00Z", stopped_at=f"2026-10-01T0{n}:30:00Z",
                        bead="fleet-stage", attempt=attempt, outcome=outcome, tokens=spent)
# Deleted by its own spec, so it must not be one another spec opens.
store.upsert_ticket("t-deletable", contact_tier="local", repo="acme/agent-integration-lab",
                    title="Deletable finished ticket", issue=11, container="fleet-worker-deletable",
                    started_at="2026-10-01T08:00:00Z", stopped_at="2026-10-01T08:30:00Z")

# Controller alerts, one naming the seeded ticket so the UI can link it.
os.environ["FLEET_VIEW_REGISTRY"] = str(root / "view" / "registry.json")
# A running ticket whose worker holds a broker grant; a stand-in broker reports its usage.
LIVE_WORKER = "fleet-worker-live"
store.upsert_ticket(f"t-{LIVE_WORKER}", contact_tier="local", repo="acme/agent-integration-lab",
                    title="Live usage ticket", issue=8, container=LIVE_WORKER,
                    started_at="2026-10-01T09:50:00Z", stopped_at=None)
broker_socket = root / "broker.sock"
broker_socket.unlink(missing_ok=True)
os.environ["FLEET_BROKER_SOCKET"] = str(broker_socket)
listener = socket.socket(socket.AF_UNIX)
listener.bind(str(broker_socket))
listener.listen()
parent = os.getpid()
if os.fork() == 0:
    # Child: answer the broker's read-only 'usage' and 'models' ops until the backend (our exec'd parent) exits.
    listener.settimeout(1)
    calls = 0
    while os.getppid() == parent:
        try:
            client, _ = listener.accept()
        except socket.timeout:
            continue
        with client:
            request = json.loads(client.makefile().readline() or "null") or {}
            if request.get("op") == "usage":
                calls += 1
                reply = {"ok": True, "grants": {LIVE_WORKER: {
                    "worker": LIVE_WORKER, "provider": "claude", "input_tokens": 12000 * calls,
                    "output_tokens": 3400, "requests": 9, "denied": 0, "budget": 500000, "active": 1}}}
            elif request.get("op") == "models" and request.get("provider") == "claude":
                # Vapula adds the alias entries ("Latest Opus (now Claude Opus 5.5)") itself.
                reply = {"ok": True, "models": [
                    {"id": "claude-opus-5-5", "name": "Claude Opus 5.5"},
                    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"},
                    {"id": "claude-haiku-4-5-20251001", "name": "Claude Haiku 4.5"}]}
            elif request.get("op") == "models" and request.get("provider") == "codex":
                reply = {"ok": True, "models": [
                    {"id": "gpt-6-sol", "name": "GPT-6-Sol"},
                    {"id": "gpt-5.6-terra", "name": "GPT-5.6-Terra"}]}
            else:
                reply = {"ok": False, "error": "unknown op"}
            client.sendall(json.dumps(reply).encode() + b"\n")
    broker_socket.unlink(missing_ok=True)
    os._exit(0)
listener.close()
from fleet import view_registry  # noqa: E402

view_registry.alert_path().unlink(missing_ok=True)
view_registry.record_alert("Could not publish acme/agent-integration-lab#7: seeded-push-rejected",
                           at="2026-10-01T09:40:00+00:00")
view_registry.record_alert("Watchdog could not publish to Gitea (seeded-alert)", at="2026-10-01T09:45:00+00:00")

# Two finished scanner workers in the registry, mirrored the way Vapula does, each
# with the prompt it was started on: a long one (folded) and a short one (shown whole).
from fleet import isolation  # noqa: E402
from vapula import tickets  # noqa: E402

view_registry.path().unlink(missing_ok=True)
LONG_PROMPT = ("You are working on issue #9 in acme/agent-integration-lab: Add Public Holidays capability\n"
               + "".join(f"{n}. seeded fleet instruction {n}\n" for n in range(1, 25))
               + "Report with seeded-worker-key when done.\nprompt-final-line")
for container, issue, title, prompt in (
        ("fleet-worker-prompted", 9, "Add Public Holidays capability", LONG_PROMPT),
        ("fleet-worker-short", 10, "Short prompt ticket", "Fix the typo in README.md, then run the tests.")):
    view_registry.record(isolation.Worker(container, "http://127.0.0.1:1", "seeded-worker-key", "c",
                                          isolation.OPENCODE),
                         tier="local", broker_token="", repo="acme/agent-integration-lab", issue=issue,
                         title=title, bead=f"seeded-{issue}", attempt="normal", prompt=prompt,
                         prompt_at="2026-10-01T08:00:00+00:00")
    view_registry.stopped(container)
tickets.sync(store)
store.add_events("t-fleet-worker-prompted", [{
    "id": "prompted-token", "timestamp": "2026-10-01T08:00:02+00:00", "source": "agent", "type": "token",
    "messageId": "turn-1", "partId": "p1", "content": "I'll start by exploring the workspace."}])

# Stand-in docker: only the seeded bead worker exists, and it is running; every other
# command succeeds with no output, so the test never touches the host's Docker.
fake_docker = root / "docker"
fake_docker.write_text(f"""#!{sys.executable}
import sys, time
args = sys.argv[1:]
if args[:1] == ["inspect"]:
    if args[-1] != {BEADED_WORKER!r}:
        sys.exit("Error: No such object: " + args[-1])
    fmt = args[args.index("--format") + 1] if "--format" in args else "{{{{.State.Status}}}}"
    for key, value in (("Status", "running"), ("ExitCode", "0"),
                       ("StartedAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))):
        fmt = fmt.replace("{{{{.State." + key + "}}}}", value)
    print(fmt)
""")
fake_docker.chmod(0o755)

os.environ.update({
    "VAPULA_CONFIG": str(root / "config.json"),
    "VAPULA_INSTALL_ENV": str(root / "install.env"),
    "VAPULA_DB": str(root / "vapula.db"),
    "FLEET_GITEA_TOKEN_FILE": str(root / "token"),
    "FLEET_WORKSPACE_ROOT": str(root / "ws"),
    "VAPULA_UI": str(here / "dist"),
    "VAPULA_HOST": "127.0.0.1",
    "VAPULA_PORT": port,
    "VAPULA_SKIP_WRITE_CHECK": "1",   # test only: dummy token cannot reach Gitea
    "GITEA_URL": "http://127.0.0.1:1",
    "FLEET_DOCKER": str(fake_docker),
    "FLEET_SETTINGS": str(settings_file),
    "FLEET_AVATARS_DIR": str(root / "avatars"),
})
os.chdir(ctrlhost)
os.execvp(sys.executable, [sys.executable, "-m", "vapula"])
