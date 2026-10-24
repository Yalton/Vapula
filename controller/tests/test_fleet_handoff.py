"""bin/fleet-handoff (vap-nwzg.4) against a fake bd, a fake Vapula and a real git remote."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

HANDOFF = Path(__file__).resolve().parents[2] / "bin" / "fleet-handoff"

# A bd that keeps beads, labels and kv in $FAKE_BD_STATE and logs every call.
FAKE_BD = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys
    path = os.environ["FAKE_BD_STATE"]
    state = json.load(open(path))
    args = [a for a in sys.argv[1:] if a != "--json"]
    with open(path + ".log", "a") as log:
        log.write(" ".join(sys.argv[1:]) + "\\n")
    def save():
        json.dump(state, open(path, "w"))
    if args[:1] == ["show"]:
        bead = state["beads"].get(args[1])
        if bead is None:
            print("Error: no issue found", file=sys.stderr); sys.exit(1)
        print(json.dumps([bead]))
    elif args[:2] == ["label", "add"]:
        state["beads"][args[2]]["labels"].append(args[3]); save()
    elif args[:2] == ["label", "remove"]:
        state["beads"][args[2]]["labels"].remove(args[3]); save()
    elif args[:2] == ["kv", "list"]:
        print(json.dumps({"schema_version": 1, **state["kv"]}))
    elif args[:2] == ["kv", "set"]:
        state["kv"][args[2]] = args[3]; save()
    else:
        print("fake bd: unexpected " + " ".join(args), file=sys.stderr); sys.exit(2)
""")

AGENTS = [
    {"id": "forge", "name": "Forge", "tier": "local", "modes": ["direct", "tickets"], "archived": False},
    {"id": "nova", "name": "Nova", "tier": "frontier", "modes": ["direct", "tickets"], "archived": False},
    {"id": "clio", "name": "Clio", "tier": "frontier", "modes": ["direct"], "archived": False},
    {"id": "ticket", "name": "Ticket", "tier": "local", "modes": ["tickets"], "archived": False},
    {"id": "old", "name": "Old", "tier": "local", "modes": ["direct"], "archived": True},
]


class FakeMessenger(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server's name
        self.server.paths.append(self.path)
        if self.headers.get("Authorization") != "Bearer vap_test":
            self.send_response(401)
            self.end_headers()
            return
        body = json.dumps({"agents": AGENTS, "free_workers": 2}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("git"), "git required")
class FleetHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        self.remote = root / "remote.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote), cwd=root)
        self.clone = root / "clone"
        self.git("clone", "-q", str(self.remote), str(self.clone), cwd=root)
        (self.clone / "README").write_text("x\n")
        (self.clone / ".gitignore").write_text(".beads/\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "init")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("remote", "set-head", "origin", "main")
        (self.clone / ".beads").mkdir()
        (self.clone / ".beads" / "metadata.json").write_text(json.dumps(
            {"dolt_mode": "server", "dolt_server_host": "h", "dolt_database": "vap"}))
        self.state = root / "bd-state.json"
        self.state.write_text(json.dumps({"beads": {
            "vap-1": {"id": "vap-1", "issue_type": "task", "status": "open", "labels": ["agent:old", "size:l"]},
            "vap-2": {"id": "vap-2", "issue_type": "task", "status": "open", "labels": []},
            "vap-e": {"id": "vap-e", "issue_type": "epic", "status": "open", "labels": ["team:other"]},
            "vap-9": {"id": "vap-9", "issue_type": "task", "status": "closed", "labels": []}}, "kv": {}}))
        fake = root / "bd"
        fake.write_text(FAKE_BD)
        fake.chmod(0o755)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeMessenger)
        self.server.paths = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.env = {**self.git_env, "BD_BIN": str(fake), "FAKE_BD_STATE": str(self.state),
                    "VAPULA_TOKEN": "vap_test", "VAPULA_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
                    "HOME": str(root)}

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.clone, env=self.git_env, check=True,
                              capture_output=True, text=True).stdout

    def handoff(self, *args, env=None):
        result = subprocess.run([sys.executable, str(HANDOFF), *args], cwd=self.clone, text=True,
                                capture_output=True, env={**self.env, **(env or {})}, stdin=subprocess.DEVNULL,
                                timeout=60)
        return result.returncode, result.stdout, result.stderr

    def beads(self):
        return json.loads(self.state.read_text())

    def pushed_config(self):
        return json.loads(self.git("show", "origin/main:.fleet.json") if self.git("fetch", "-q") == "" else "")

    def test_an_agent_handoff_marks_the_beads_and_pushes_the_config(self):
        code, out, err = self.handoff("--agent", "forge", "--bead", "vap-1", "--epic", "vap-e",
                                      "--verify", "make test", "--yes")
        self.assertEqual(code, 0, err)
        state = self.beads()["beads"]
        self.assertEqual(state["vap-1"]["labels"], ["size:l", "agent:forge"])  # agent:old replaced
        self.assertEqual(state["vap-e"]["labels"], ["agent:forge"])  # a team mark replaced too
        self.assertEqual(self.pushed_config(), {"verify_command": "make test",
                                                "beads": {"database": "vap", "intake": "marked"}})
        self.assertIn("+  \"verify_command\": \"make test\"", out)
        self.assertEqual(self.server.paths, ["/api/v1/agents?archived=true"])

    def test_a_rerun_changes_nothing(self):
        args = ("--agent", "forge", "--bead", "vap-2", "--verify", "make test", "--yes")
        self.assertEqual(self.handoff(*args)[0], 0)
        head = self.git("rev-parse", "HEAD")
        log_lines = len(Path(f"{self.state}.log").read_text().splitlines())
        code, out, _ = self.handoff(*args)
        self.assertEqual(code, 0)
        self.assertIn("vap-2: already agent:forge", out)
        self.assertIn(".fleet.json already says this", out)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        writes = [line for line in Path(f"{self.state}.log").read_text().splitlines()[log_lines:]
                  if line.startswith(("label", "kv set"))]
        self.assertEqual(writes, [])

    def test_a_team_handoff_stores_the_roster_and_marks_the_epic(self):
        code, _, err = self.handoff("--team", "reporting", "--lead", "nova", "--builder", "forge",
                                    "--builder", "clio", "--reviewer", "clio", "--epic", "vap-e",
                                    "--verify", "make test", "--yes")
        self.assertEqual(code, 0, err)
        state = self.beads()
        self.assertEqual(json.loads(state["kv"]["team.reporting"]),
                         {"lead": "nova", "builders": ["forge", "clio"], "piece_reviewer": "clio",
                          "final_reviewer": "nova", "max_parallel": 2})
        self.assertEqual(state["beads"]["vap-e"]["labels"], ["team:reporting"])
        # Later beads for the same team reuse the stored roster.
        code, out, err = self.handoff("--team", "reporting", "--bead", "vap-2", "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn("team reporting: roster unchanged", out)
        self.assertEqual(self.beads()["beads"]["vap-2"]["labels"], ["team:reporting"])

    def test_a_team_without_a_roster_or_with_a_ticket_only_member_is_refused(self):
        code, _, err = self.handoff("--team", "reporting", "--bead", "vap-2", "--verify", "x")
        self.assertEqual(code, 1)
        self.assertIn("has no stored roster", err)
        code, _, err = self.handoff("--team", "reporting", "--lead", "nova", "--builder", "ticket",
                                    "--reviewer", "clio", "--bead", "vap-2", "--verify", "x")
        self.assertEqual(code, 1)
        self.assertIn("ticket does not take direct work", err)
        self.assertEqual(self.beads()["kv"], {})

    def test_an_unknown_or_archived_agent_is_refused_with_the_list(self):
        for agent, said in (("ghost", "no agent ghost"), ("old", "old is archived")):
            with self.subTest(agent=agent):
                code, _, err = self.handoff("--agent", agent, "--bead", "vap-2", "--verify", "x")
                self.assertEqual(code, 1)
                self.assertIn(said, err)
                self.assertIn("Agents this token may use:", err)
                self.assertIn("forge", err)
        self.assertEqual(self.beads()["beads"]["vap-2"]["labels"], [])

    def test_bad_beads_are_refused(self):
        for args, said in ((("--bead", "vap-404"), "no bead vap-404"), (("--epic", "vap-2"), "not an epic"),
                           (("--bead", "vap-9"), "vap-9 is closed")):
            with self.subTest(args=args):
                code, _, err = self.handoff("--agent", "forge", *args, "--verify", "x")
                self.assertEqual(code, 1)
                self.assertIn(said, err)

    def test_no_verify_command_is_never_guessed(self):
        code, _, err = self.handoff("--agent", "forge", "--bead", "vap-2", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("has no verify_command; pass --verify", err)

    def test_an_existing_config_keeps_its_keys_and_an_all_repo_stays_all(self):
        (self.clone / ".fleet.json").write_text(json.dumps(
            {"tier": "frontier", "verify_command": "go test ./...", "beads": {"database": "vap", "intake": "all"}}))
        self.git("add", ".fleet.json")
        self.git("commit", "-q", "-m", "config")
        self.git("push", "-q", "origin", "HEAD:main")
        code, out, err = self.handoff("--agent", "forge", "--bead", "vap-2", "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn(".fleet.json already says this", out)

    def test_dry_run_changes_nothing(self):
        before = self.state.read_text()
        code, out, err = self.handoff("--agent", "forge", "--bead", "vap-1", "--verify", "make test", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("would label vap-1 agent:forge (dropping agent:old)", out)
        self.assertIn("would commit and push .fleet.json to main", out)
        self.assertEqual(self.state.read_text(), before)
        self.assertFalse((self.clone / ".fleet.json").exists())

    def test_an_unenrolled_clone_in_dry_run_says_it_would_enroll(self):
        shutil.rmtree(self.clone / ".beads")
        (self.clone / ".beads").mkdir()
        (self.clone / ".beads" / "config.yaml").write_text("issue-prefix: lab\n")
        code, out, err = self.handoff("--all", "--verify", "x", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("would enroll the clone as lab", out)
        self.assertIn('"database": "lab"', out)
        self.assertIn('"intake": "all"', out)

    def test_an_unenrolled_clone_with_a_hyphenated_prefix_would_enroll_in_its_underscored_database(self):
        shutil.rmtree(self.clone / ".beads")
        (self.clone / ".beads").mkdir()
        (self.clone / ".beads" / "config.yaml").write_text('issue-prefix: "Ancilla-Suite"\n')
        code, out, err = self.handoff("--all", "--verify", "x", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("would enroll the clone as Ancilla-Suite in database Ancilla_Suite", out)
        self.assertIn('"database": "Ancilla_Suite"', out)
        code, out, err = self.handoff("--all", "--verify", "x", "--database", "Suite", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("in database Suite", out)
        self.assertIn('"database": "Suite"', out)

    def test_an_enrolled_clone_uses_its_metadata_database_not_its_prefix(self):
        (self.clone / ".beads" / "metadata.json").write_text(json.dumps(
            {"dolt_mode": "server", "dolt_server_host": "h", "dolt_database": "Ancilla_Suite"}))
        (self.clone / ".beads" / "config.yaml").write_text("issue-prefix: Ancilla-Suite\n")
        code, out, err = self.handoff("--all", "--verify", "x", "--prefix", "Ancilla-Suite", "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.pushed_config()["beads"], {"database": "Ancilla_Suite", "intake": "all"})
        self.assertIn("hand beads (Ancilla_Suite)", self.git("log", "-1", "--format=%s"))
        for args, said in ((("--prefix", "other"), "issue prefix is Ancilla-Suite, not other"),
                           (("--database", "Other"), "enrolled in database Ancilla_Suite, not Other")):
            with self.subTest(args=args):
                code, _, err = self.handoff("--all", "--verify", "x", *args, "--dry-run")
                self.assertEqual(code, 1)
                self.assertIn(said, err)

    def test_an_enrolled_database_fleet_json_would_reject_is_refused(self):
        (self.clone / ".beads" / "metadata.json").write_text(json.dumps(
            {"dolt_mode": "server", "dolt_server_host": "h", "dolt_database": "Mixed-Case"}))
        code, _, err = self.handoff("--all", "--verify", "x", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("Mixed-Case is not a name .fleet.json's beads.database accepts", err)

    def test_enrolling_passes_the_prefix_and_the_database_separately(self):
        # A copy of fleet-handoff beside a fake beads-enroll and beads-migrate.
        bin_dir = Path(self.temp.name) / "bin"
        bin_dir.mkdir()
        shutil.copy(HANDOFF, bin_dir / "fleet-handoff")
        calls = Path(self.temp.name) / "enroll-calls"
        (bin_dir / "beads-enroll").write_text(textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import json, sys
            open({str(calls)!r}, "a").write(json.dumps(["beads-enroll", *sys.argv[1:]]) + "\\n")
            args = sys.argv[1:]
            database = args[args.index("--database") + 1] if "--database" in args else args[0].replace("-", "_")
            json.dump({{"dolt_mode": "server", "dolt_server_host": "h", "dolt_database": database}},
                      open(".beads/metadata.json", "w"))
        """))
        (bin_dir / "beads-migrate").write_text(textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import json, sys
            open({str(calls)!r}, "a").write(json.dumps(["beads-migrate", *sys.argv[1:]]) + "\\n")
        """))
        for name in ("beads-enroll", "beads-migrate"):
            (bin_dir / name).chmod(0o755)
        for extra, prefix, database in (((), "Ancilla-Suite", "Ancilla_Suite"),
                                        (("--database", "Suite_DB"), "Ancilla-Suite", "Suite_DB"),
                                        ((), "AlephNought", "AlephNought")):
            with self.subTest(prefix=prefix, database=database):
                shutil.rmtree(self.clone / ".beads")
                (self.clone / ".beads").mkdir()
                (self.clone / ".beads" / "config.yaml").write_text(f"issue-prefix: {prefix}\n")
                calls.write_text("")
                result = subprocess.run([sys.executable, str(bin_dir / "fleet-handoff"), "--all", "--verify", "x",
                                         *extra, "--dry-run"], cwd=self.clone, text=True, capture_output=True,
                                        env=self.env, stdin=subprocess.DEVNULL, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls.read_text(), "")  # a dry run enrolls nothing
                result = subprocess.run([sys.executable, str(bin_dir / "fleet-handoff"), "--all", "--verify", "x",
                                         *extra], cwd=self.clone, text=True, capture_output=True,
                                        env=self.env, stdin=subprocess.DEVNULL, timeout=60)
                self.assertIn('"database": "' + database + '"', result.stdout)
                self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()],
                                 [["beads-enroll", prefix, *extra],
                                  ["beads-migrate", "--compare", prefix, "--database", database]])

    def test_without_a_terminal_it_asks_for_yes(self):
        code, _, err = self.handoff("--agent", "forge", "--bead", "vap-2", "--verify", "x")
        self.assertEqual(code, 1)
        self.assertIn("rerun in a terminal or with --yes", err)

    def test_the_clone_must_be_clean_pushed_and_on_the_default_branch(self):
        (self.clone / "README").write_text("changed\n")
        self.assertIn("uncommitted changes", self.handoff("--all", "--verify", "x")[2])
        self.git("commit", "-q", "-am", "local only")
        self.assertIn("differ; pull or push first", self.handoff("--all", "--verify", "x")[2])
        self.git("checkout", "-q", "-b", "feature")
        self.assertIn("check out the default branch main", self.handoff("--all", "--verify", "x")[2])

    def test_a_bad_token_or_a_down_messenger_stops_before_any_change(self):
        code, _, err = self.handoff("--agent", "forge", "--bead", "vap-2", "--verify", "x",
                                    env={"VAPULA_TOKEN": "vap_wrong"})
        self.assertEqual((code, "refused the agent list (401)" in err), (1, True))
        code, _, err = self.handoff("--agent", "forge", "--bead", "vap-2", "--verify", "x",
                                    env={"VAPULA_TOKEN": "", "HOME": self.temp.name})
        self.assertEqual((code, "no job API token" in err), (1, True))
        self.assertEqual(self.beads()["beads"]["vap-2"]["labels"], [])

    def test_flag_mistakes_are_usage_errors(self):
        for args in (("--bead", "vap-1"), ("--agent", "forge"), (), ("--agent", "forge", "--team", "t", "--bead", "x"),
                     ("--lead", "nova", "--all"), ("--team", "Bad", "--bead", "x"),
                     ("--team", "t", "--bead", "x", "--max-parallel", "9"),
                     ("--all", "--prefix", "vap-"), ("--all", "--prefix", "9x"),
                     ("--all", "--database", "Ancilla-Suite"), ("--all", "--database", "a;b")):
            with self.subTest(args=args):
                self.assertEqual(self.handoff(*args)[0], 2)


if __name__ == "__main__":
    unittest.main()
