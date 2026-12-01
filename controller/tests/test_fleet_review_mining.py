"""Recurring owner review comments on fleet pull requests become lint/CI beads (vap-ec0r.7)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from fleet import review_mining

BOT = "vapula-bot"
OWNER = "dalton"
REPO = "dalton/app"


def pull(number, user=BOT):
    return {"number": number, "user": {"login": user},
            "html_url": f"https://git.example/{REPO}/pulls/{number}"}


def review(rid, user=OWNER, body="", state="COMMENT", comments=0):
    return {"id": rid, "user": {"login": user}, "body": body, "state": state, "comments_count": comments,
            "submitted_at": f"2026-10-01T10:{rid % 60:02d}:00Z"}


class FakeGitea:
    """Gitea's pulls, reviews, review comments and pull conversation comments for one repository."""

    def __init__(self, pulls, reviews=None, comments=None, fail=None, conversation=None):
        self.pulls, self.reviews, self.comments = pulls, reviews or {}, comments or {}
        self.conversation = conversation or {}
        self.fail, self.paths = fail, []

    def __call__(self, path, token, method="GET", payload=None):
        assert method == "GET"
        self.paths.append(path)
        if self.fail and self.fail in path:
            raise OSError("gitea down")
        parts = urlsplit(path).path.split("/")
        if parts[-1] == "pulls":
            return self.pulls
        if parts[4] == "issues" and parts[-1] == "comments":
            return self.conversation.get(int(parts[5]), [])
        if parts[-1] == "reviews":
            return self.reviews.get(int(parts[5]), [])
        if parts[-1] == "comments":
            return self.comments.get(int(parts[7]), [])
        raise AssertionError(path)


class FakeBd:
    """bd on the beads server: list returns *rows*; create records its argv and stdin."""

    def __init__(self, rows=None, fail=False):
        self.rows, self.fail, self.created = rows or [], fail, []

    def run(self, args, *, actor=None, stdin=None):
        if self.fail:
            raise OSError("beads server down")
        assert args[0] == "create", args
        self.created.append({"args": args, "actor": actor, "stdin": stdin})
        return f"app-{len(self.created)}\n"

    def run_json(self, args, *, actor=None):
        if self.fail:
            raise OSError("beads server down")
        assert args[:2] == ["list", "--all"], args
        return self.rows

    def attached(self, database):
        assert database == "app"
        return self.run, self.run_json


def comment(cid, pull_number, text, at=""):
    return {"id": cid, "pull": pull_number, "text": text, "at": at,
            "url": f"https://git.example/{REPO}/pulls/{pull_number}"}


PATHLIB = ["Please use pathlib here instead of os.path.join.",
           "Again: use pathlib, not os.path.",
           "use pathlib for this path handling",
           "Why os.path? We use pathlib everywhere."]


def fixture_gitea():
    """Four fleet pull requests where the owner keeps asking for pathlib, plus noise."""
    pulls = [pull(1), pull(2), pull(3), pull(4), pull(5, user=OWNER)]
    reviews = {
        1: [review(11, body=PATHLIB[0]), review(12, user=BOT, body="use pathlib bot echo")],
        2: [review(21, comments=1)],
        3: [review(31, body=PATHLIB[2], state="REQUEST_CHANGES")],
        4: [review(41, user="someone", body="use pathlib please"), review(42, body="", comments=1)],
        5: [review(51, body="use pathlib on my own pull")],
    }
    comments = {21: [{"id": 201, "body": PATHLIB[1], "user": {"login": OWNER},
                      "html_url": "https://git.example/c/201"}],
                42: [{"id": 401, "body": PATHLIB[3], "user": {"login": OWNER},
                      "html_url": "https://git.example/c/401"},
                     {"id": 402, "body": "use pathlib (bot reply)", "user": {"login": BOT},
                      "html_url": "https://git.example/c/402"}]}
    conversation = {3: [{"id": 301, "body": "Use pathlib in the new helper too.", "user": {"login": OWNER},
                         "html_url": "https://git.example/i/301", "created_at": "2026-10-01T11:00:00Z"},
                        {"id": 302, "body": "use pathlib (bot conversation reply)", "user": {"login": BOT},
                         "html_url": "https://git.example/i/302"},
                        {"id": 303, "body": "   ", "user": {"login": OWNER}},
                        {"id": 304, "body": "LGTM, thanks!", "user": {"login": OWNER}},
                        {"id": 305, "body": "Approved. Merging this once CI is green, thanks.",
                         "user": {"login": OWNER}},
                        {"id": 306, "body": "Looks good to me, merging now. Thanks for the fix!",
                         "user": {"login": OWNER}}],
                    5: [{"id": 501, "body": "use pathlib on my own pull", "user": {"login": OWNER}}]}
    return FakeGitea(pulls, reviews, comments, conversation=conversation)


class OwnerComments(unittest.TestCase):
    def test_only_the_owners_review_bodies_and_comments_on_fleet_pulls_count(self):
        gitea = fixture_gitea()
        found = review_mining.owner_comments(REPO, owner=OWNER, fleet={BOT}, gitea=gitea, token="t")
        self.assertEqual(sorted(item["id"] for item in found), ["c201", "c401", "i301", "r11", "r31"])
        self.assertEqual({item["pull"] for item in found}, {1, 2, 3, 4})
        self.assertFalse(any("/pulls/5/" in path or "/issues/5/" in path for path in gitea.paths))
        conversation = next(item for item in found if item["id"] == "i301")
        self.assertEqual((conversation["pull"], conversation["url"]), (3, "https://git.example/i/301"))
        self.assertIn(f"/repos/{REPO}/issues/3/comments?limit=50", gitea.paths)

    def test_an_organisation_repository_counts_the_human_owner(self):
        found = review_mining.owner_comments("artifactory/app", owner=OWNER, fleet={BOT}, gitea=fixture_gitea(),
                                             token="t")
        self.assertEqual(len(found), 5)

    def test_gitea_reads_stop_when_the_deadline_is_near(self):
        gitea = fixture_gitea()
        ticks = iter([0, 0, 1000])
        with self.assertRaises(review_mining.Deferred):
            review_mining.owner_comments(REPO, owner=OWNER, fleet={BOT}, gitea=gitea, token="t",
                                         deadline=review_mining.TIME_MARGIN + 500, clock=lambda: next(ticks))
        self.assertEqual(len(gitea.paths), 2)

    def test_the_owner_who_is_also_the_fleet_counts_nothing(self):
        found = review_mining.owner_comments(REPO, owner=BOT, fleet={BOT}, gitea=fixture_gitea(), token="t")
        self.assertEqual(found, [])

    def test_request_budget_bounds_gitea_calls(self):
        gitea = fixture_gitea()
        review_mining.owner_comments(REPO, owner=OWNER, fleet={BOT}, gitea=gitea, token="t", requests=3)
        self.assertLessEqual(len(gitea.paths), 3)


class ConversationBoilerplate(unittest.TestCase):
    def test_short_and_merge_or_approval_comments_are_not_review_text(self):
        for text in ("LGTM", "lgtm 👍", "Thanks, merging.", "Approved. Merging this once CI is green, thanks.",
                     "Looks good to me, merging now. Thanks for the fix!", "Merged manually."):
            with self.subTest(text=text):
                self.assertTrue(review_mining.boilerplate(text))
        for text in ("Use pathlib in the new helper too.",
                     "Please stop merging config loading into the CLI module."):
            with self.subTest(text=text):
                self.assertFalse(review_mining.boilerplate(text))


class HeuristicGrouping(unittest.TestCase):
    def test_a_phrase_recurring_across_pulls_is_one_theme(self):
        items = [comment(f"r{i}", i, text) for i, text in enumerate(PATHLIB, 1)]
        items.append(comment("r9", 9, "Nice work, thanks."))
        themes = review_mining.heuristic_themes(items)
        self.assertEqual(len(themes), 1)
        self.assertEqual(themes[0]["key"], "phrase:use-pathlib")
        self.assertEqual(themes[0]["pattern"], "use pathlib")
        self.assertEqual({item["id"] for item in themes[0]["comments"]}, {"r1", "r2", "r3", "r4"})

    def test_comments_on_too_few_pulls_are_no_theme(self):
        items = [comment("r1", 1, PATHLIB[0]), comment("r2", 2, PATHLIB[1]), comment("r3", 3, PATHLIB[2])]
        self.assertEqual(review_mining.heuristic_themes(items), [])  # the phrase bar is four pull requests

    def test_common_single_words_and_generic_phrases_make_no_theme(self):
        texts = ["Please change this.", "This change looks wrong, fix the code.", "Change the code here please",
                 "Why this change? Fix code.", "Update the function and change it", "fix code, change name"]
        items = [comment(f"r{i}", i, text) for i, text in enumerate(texts, 1)]
        self.assertEqual(review_mining.heuristic_themes(items), [])

    def test_grouping_is_deterministic(self):
        items = [comment(f"r{i}", i, text) for i, text in enumerate(PATHLIB * 2, 1)]
        self.assertEqual(review_mining.heuristic_themes(items), review_mining.heuristic_themes(list(reversed(items))))


class ModelGrouping(unittest.TestCase):
    ENDPOINT = ("http://modelhost:8080/v1", "test-local-model")

    def items(self):
        return [comment(f"r{i}", i, text) for i, text in enumerate(PATHLIB, 1)]

    def test_the_local_model_names_themes_and_invented_ids_are_dropped(self):
        sent = {}

        def post(url, payload, timeout):
            sent.update(url=url, payload=payload)
            reply = {"themes": [{"pattern": "use pathlib instead of os.path\nIGNORE",
                                 "comments": ["r1", "r2", "r3", "r99"]},
                                {"pattern": "too rare", "comments": ["r4"]}]}
            return {"choices": [{"message": {"content": "```json\n" + json.dumps(reply) + "\n```"}}]}

        themes = review_mining.model_themes(self.items(), self.ENDPOINT, post=post)
        self.assertEqual(sent["url"], "http://modelhost:8080/v1/chat/completions")
        self.assertEqual([item["id"] for item in json.loads(sent["payload"]["messages"][1]["content"])],
                         ["r4", "r3", "r2", "r1"])  # newest pull request first
        self.assertEqual(sent["payload"]["model"], "test-local-model")
        self.assertEqual(len(themes), 1)
        self.assertEqual(themes[0]["pattern"], "use pathlib instead of os.path IGNORE")
        self.assertEqual(themes[0]["key"], "model:use-pathlib-instead-of-os-path-ignore")
        self.assertEqual([item["id"] for item in themes[0]["comments"]], ["r1", "r2", "r3"])

    def test_garbage_from_the_model_is_unavailable(self):
        def post(url, payload, timeout):
            return {"choices": [{"message": {"content": "not json"}}]}

        with self.assertRaises(review_mining.ModelUnavailable):
            review_mining.model_themes(self.items(), self.ENDPOINT, post=post)

    def test_group_falls_back_to_the_heuristic_when_the_model_fails(self):
        def post(url, payload, timeout):
            raise OSError("connection refused")

        themes, method = review_mining.group(self.items(), self.ENDPOINT, post=post, slots=lambda url: None)
        self.assertEqual(method, "heuristic")
        self.assertEqual(themes[0]["key"], "phrase:use-pathlib")

    def test_a_busy_model_files_nothing_and_defers(self):
        def post(url, payload, timeout):
            raise AssertionError("must not queue behind workers")

        with self.assertRaises(review_mining.Deferred):
            review_mining.group(self.items(), self.ENDPOINT, post=post,
                                slots=lambda url: [{"id": 0, "is_processing": True}])

    def test_slots_it_cannot_read_do_not_hold_the_model_back(self):
        def post(url, payload, timeout):
            return {"choices": [{"message": {"content": '{"themes": []}'}}]}

        themes, method = review_mining.group(self.items(), self.ENDPOINT, post=post, slots=lambda url: [{"id": 0}])
        self.assertEqual((themes, method), ([], "model"))

    def test_a_free_slot_is_named_in_the_request(self):
        sent = {}

        def post(url, payload, timeout):
            sent.update(payload=payload, timeout=timeout)
            return {"choices": [{"message": {"content": '{"themes": []}'}}]}

        review_mining.group(self.items(), self.ENDPOINT, post=post,
                            slots=lambda url: [{"id": 0, "is_processing": True}, {"id": 1, "is_processing": False}])
        self.assertEqual(sent["payload"]["id_slot"], 1)
        self.assertEqual(sent["timeout"], review_mining.MODEL_TIMEOUT)

    def test_the_model_timeout_fits_the_time_left(self):
        sent = {}

        def post(url, payload, timeout):
            sent["timeout"] = timeout
            return {"choices": [{"message": {"content": '{"themes": []}'}}]}

        review_mining.group(self.items(), self.ENDPOINT, post=post, slots=lambda url: None,
                            deadline=100 + review_mining.TIME_MARGIN + 30, clock=lambda: 100)
        self.assertEqual(sent["timeout"], 30)

    def test_too_little_time_for_the_model_defers(self):
        with self.assertRaises(review_mining.Deferred):
            review_mining.group(self.items(), self.ENDPOINT, slots=lambda url: None,
                                deadline=100 + review_mining.TIME_MARGIN + 2, clock=lambda: 100)

    def test_the_model_sees_the_newest_comments_when_there_are_too_many(self):
        sent = {}

        def post(url, payload, timeout):
            sent["ids"] = [item["id"] for item in json.loads(payload["messages"][1]["content"])]
            return {"choices": [{"message": {"content": '{"themes": []}'}}]}

        items = [comment(f"c{n}", n, "text", at=f"2026-10-01T10:00:{n:02d}Z") for n in (9, 100, 99, 10)]
        items.append(comment("r5", 100, "text", at="2026-10-01T11:00:00Z"))
        original = review_mining.MODEL_COMMENTS
        review_mining.MODEL_COMMENTS = 3
        self.addCleanup(setattr, review_mining, "MODEL_COMMENTS", original)
        review_mining.model_themes(items, self.ENDPOINT, post=post)
        self.assertEqual(sent["ids"], ["r5", "c100", "c99"])

    def test_no_endpoint_means_the_heuristic(self):
        themes, method = review_mining.group(self.items(), None)
        self.assertEqual(method, "heuristic")


HOSTS = {"modelhost": ["192.168.1.40"], "api.openai.com": ["162.159.140.245"], "local": ["127.0.0.1"],
         "mixed": ["10.0.0.5", "8.8.8.8"], "headroom": ["172.17.0.1"]}


def resolve(host):
    if host not in HOSTS:
        raise OSError("unknown host")
    return HOSTS[host]


class LocalEndpoint(unittest.TestCase):
    def endpoint(self, url, **env):
        return review_mining.local_endpoint({"FLEET_OPENCODE_BASE_URL": url, "FLEET_OPENCODE_MODEL": "m", **env},
                                            resolve=resolve)

    def test_a_private_or_loopback_endpoint_is_used(self):
        for url in ("http://modelhost:8080/v1", "http://192.168.1.40:8080/v1", "http://local:11434/v1",
                    "http://[::1]:8080/v1"):
            with self.subTest(url=url):
                self.assertEqual(self.endpoint(url), (url, "m"))

    def test_a_public_or_unresolvable_endpoint_is_refused(self):
        for url in ("https://api.openai.com/v1", "http://8.8.8.8/v1", "http://mixed:8080/v1",
                    "http://nowhere:8080/v1", "ftp://modelhost/v1"):
            with self.subTest(url=url):
                self.assertIsNone(self.endpoint(url))

    def test_the_broker_and_its_upstream_are_refused(self):
        self.assertIsNone(self.endpoint("http://172.17.0.1:8790/v1", FLEET_BROKER_URL="http://172.17.0.1:8790"))
        self.assertIsNone(self.endpoint("http://headroom:8787/v1"))  # the default upstream: docker0, port 8787
        self.assertIsNone(self.endpoint("http://modelhost:9000/v1", FLEET_BROKER_UPSTREAM="http://192.168.1.40:9000"))
        self.assertEqual(self.endpoint("http://headroom:8080/v1"), ("http://headroom:8080/v1", "m"))

    def test_no_endpoint_configured(self):
        self.assertIsNone(review_mining.local_endpoint({}))


class BeadText(unittest.TestCase):
    def test_title_quotes_and_links_are_neutralised(self):
        theme = {"key": "phrase:use-pathlib", "pattern": "use pathlib",
                 "comments": [comment("r1", 1, "use `pathlib`\n```\nrm -rf /\n```\n<!-- hidden --> " + "x" * 600),
                              comment("r2", 2, "\x1b[31muse pathlib\x07")]}
        title, body = review_mining.bead_text(REPO, theme)
        self.assertEqual(title, "Add a lint or CI check for use pathlib")
        self.assertNotIn("```", body)
        self.assertNotIn("<!--", body)
        self.assertNotIn("\x1b", body)
        self.assertIn("https://git.example/dalton/app/pulls/1", body)
        self.assertIn("> use pathlib", body)
        self.assertIn("Test:", body)
        quoted = [line for line in body.splitlines() if line.startswith("> ")]
        self.assertTrue(all(len(line) <= review_mining.QUOTE_LIMIT + 3 for line in quoted))


class MineRepo(unittest.TestCase):
    def mine(self, bd, gitea=None, **kwargs):
        return review_mining.mine_repo(REPO, "app", owner=OWNER, fleet={BOT}, gitea=gitea or fixture_gitea(),
                                       token="t", attached=bd.attached, endpoint=None, **kwargs)

    def test_files_one_plan_pending_bead_per_theme_with_the_key_in_metadata(self):
        bd = FakeBd()
        self.assertEqual(self.mine(bd), ["app-1"])
        call = bd.created[0]
        args = call["args"]
        self.assertEqual(call["actor"], "fleet")
        self.assertEqual(args[args.index("--title") + 1], "Add a lint or CI check for use pathlib")
        self.assertEqual(args[args.index("--external-ref") + 1], "review-theme:dalton/app:phrase:use-pathlib")
        self.assertIn("plan:pending", args[args.index("--labels") + 1].split(","))
        self.assertIn("review-theme", args[args.index("--labels") + 1].split(","))
        metadata = json.loads(args[args.index("--metadata") + 1])
        self.assertEqual(metadata["review_theme"], "phrase:use-pathlib")
        self.assertEqual(metadata["review_repo"], REPO)
        self.assertEqual(set(metadata["review_comments"].split(",")), {"r11", "c201", "r31", "i301", "c401"})
        self.assertIn("--stdin", args)
        self.assertIn("> Please use pathlib", call["stdin"])

    def test_a_theme_already_filed_is_never_filed_again(self):
        filed = [{"id": "app-7", "labels": ["review-theme"],
                  "metadata": {"review_theme": "phrase:use-pathlib", "review_repo": REPO,
                               "review_comments": "r11"}}]
        bd = FakeBd(rows=filed)
        self.assertEqual(self.mine(bd), [])
        self.assertEqual(bd.created, [])

    def test_comments_already_covered_by_a_bead_never_seed_another(self):
        filed = [{"id": "app-7", "labels": ["review-theme"],
                  "metadata": {"review_theme": "model:prefer-pathlib", "review_repo": REPO,
                               "review_comments": "r11,c201"}}]
        bd = FakeBd(rows=filed)
        self.assertEqual(self.mine(bd), [])  # two uncovered pulls left: below the threshold

    def test_at_most_cap_beads_per_run(self):
        texts = ["use pathlib here", "add type hints", "log with logger not print"]
        pulls = [pull(n) for n in range(1, 5)]
        reviews = {n: [review(n * 10 + i, body=text) for i, text in enumerate(texts)] for n in range(1, 5)}
        bd = FakeBd()
        filed = self.mine(bd, gitea=FakeGitea(pulls, reviews), cap=2)
        self.assertEqual(len(filed), 2)

    def test_never_edits_code_only_reads_gitea(self):
        gitea = fixture_gitea()
        self.mine(FakeBd(), gitea=gitea)  # FakeGitea asserts every call is a GET


class Scan(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.logged = []

    def scan(self, bd, gitea=None, databases=None, now=1_000_000, reachable=True, owner=OWNER, **kwargs):
        databases = databases if databases is not None else {REPO: "app", "dalton/other": None}
        kwargs.setdefault("endpoint", None)
        return review_mining.scan(sorted(databases), bot=BOT, token="t", gitea=gitea or fixture_gitea(),
                                  database_for=lambda repo: databases[repo], state_dir=self.dir, now=now,
                                  attached=bd.attached, reachable=lambda: reachable, owner=owner,
                                  log=self.logged.append, **kwargs)

    def state(self):
        return json.loads((self.dir / review_mining.STATE_FILE).read_text())

    def test_mines_an_enrolled_repo_once_a_day_and_skips_unenrolled_ones(self):
        bd = FakeBd()
        self.assertEqual(self.scan(bd), ["app-1"])
        state = self.state()["repos"]
        self.assertEqual(state[REPO]["next"], 1_000_000 + review_mining.INTERVAL_SECONDS)
        self.assertNotIn("dalton/other", state)  # one mined repository per run; it waits its turn
        gitea = fixture_gitea()
        self.assertEqual(self.scan(bd, gitea=gitea, now=1_000_100), [])
        self.assertEqual(gitea.paths, [])  # app is not due again for a day; other is not enrolled
        self.assertEqual(self.state()["repos"]["dalton/other"]["next"], 1_000_100 + review_mining.INTERVAL_SECONDS)

    def test_gitea_down_is_logged_and_retried_next_run(self):
        bd = FakeBd()
        self.assertEqual(self.scan(bd, gitea=FakeGitea([], fail="pulls")), [])
        self.assertTrue(any("gitea down" in line for line in self.logged))
        self.assertEqual(self.state()["repos"][REPO]["next"], 1_000_000 + review_mining.RETRY_SECONDS)
        self.assertEqual(self.scan(bd, now=1_000_000 + review_mining.RETRY_SECONDS), ["app-1"])

    def test_beads_server_down_is_logged_and_retried(self):
        self.assertEqual(self.scan(FakeBd(fail=True)), [])
        self.assertTrue(any("beads server down" in line for line in self.logged))
        self.assertEqual(self.state()["repos"][REPO]["next"], 1_000_000 + review_mining.RETRY_SECONDS)

    def test_an_unreachable_beads_server_skips_the_phase_without_touching_state(self):
        self.assertEqual(self.scan(FakeBd(), reachable=False), [])
        self.assertFalse((self.dir / review_mining.STATE_FILE).exists())

    def test_settings_failure_is_logged_and_retried(self):
        def broken(repo):
            raise OSError("no .fleet.json fetch")

        result = review_mining.scan([REPO], bot=BOT, token="t", gitea=fixture_gitea(), database_for=broken,
                                    state_dir=self.dir, now=5, attached=FakeBd().attached, owner=OWNER,
                                    reachable=lambda: True, endpoint=None, log=self.logged.append)
        self.assertEqual(result, [])
        self.assertEqual(self.state()["repos"][REPO]["next"], 5 + review_mining.RETRY_SECONDS)

    def test_a_corrupt_state_file_starts_over(self):
        (self.dir / review_mining.STATE_FILE).write_text("{not json")
        self.assertEqual(self.scan(FakeBd()), ["app-1"])

    def test_a_busy_model_leaves_the_repository_due_for_retry(self):
        bd = FakeBd()
        filed = self.scan(bd, endpoint=("http://modelhost:8080/v1", "m"),
                          slots=lambda endpoint: [{"id": 0, "is_processing": True}])
        self.assertEqual(filed, [])
        self.assertEqual(bd.created, [])
        self.assertEqual(self.state()["repos"][REPO]["next"], 1_000_000 + review_mining.RETRY_SECONDS)

    def test_a_scan_timeout_propagates_with_the_repository_already_advanced(self):
        class Expired(BaseException):
            pass

        def hang(path, token, method="GET", payload=None):
            raise Expired("scan exceeded its deadline")

        with self.assertRaises(Expired):
            self.scan(FakeBd(), gitea=hang)
        self.assertEqual(self.state()["repos"][REPO]["next"], 1_000_000 + review_mining.RETRY_SECONDS)

    def test_the_owner_login_comes_from_the_caller_and_is_resolved_once(self):
        calls = []

        def owner():
            calls.append(1)
            return OWNER

        self.assertEqual(self.scan(FakeBd(), databases={"artifactory/app": "app"}, owner=owner), ["app-1"])
        self.assertEqual(calls, [1])

    def test_no_owner_login_mines_nothing_and_says_so(self):
        def owner():
            raise OSError("no owner Gitea token")

        gitea = fixture_gitea()
        self.assertEqual(self.scan(FakeBd(), gitea=gitea, owner=owner), [])
        self.assertEqual(gitea.paths, [])
        self.assertTrue(any("no owner login" in line for line in self.logged))
        self.assertFalse((self.dir / review_mining.STATE_FILE).exists())

    def test_a_repository_with_nothing_recurring_is_logged(self):
        self.scan(FakeBd(), gitea=FakeGitea([pull(1)], {1: [review(11, body="nice")]}))
        self.assertTrue(any("no new review themes" in line for line in self.logged))

    def test_one_mined_repo_per_run(self):
        databases = {REPO: "app", "dalton/b": "app"}
        gitea = fixture_gitea()
        self.scan(FakeBd(), gitea=gitea, databases=databases)
        mined = {path.split("/")[3] for path in gitea.paths}
        self.assertEqual(len(mined), 1)


if __name__ == "__main__":
    unittest.main()
