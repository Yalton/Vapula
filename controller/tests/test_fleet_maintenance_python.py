"""Python maintenance adapter: inventory, advisories and the lockfile gap."""

from datetime import datetime, timezone
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import maintenance, maintenance_ecosystems, maintenance_python, maintenance_upkeep, project
from test_fleet_maintenance import GiteaFixture

FIXTURES = Path(__file__).parent / "fixtures" / "python"
PYTHON = maintenance_ecosystems.get("python")


def reader(name):
    root = FIXTURES / name

    def read_file(path):
        file = root / path
        return file.read_text() if file.is_file() else None
    return read_file


def files(mapping):
    return lambda path: mapping.get(path)


def modules(raw):
    return {row["name"]: (row["version"], row["indirect"], row["test_only"])
            for row in raw["modules"]}


class PythonInventoryTests(unittest.TestCase):
    def test_registered_as_python_with_pypi_advisories(self):
        self.assertIsInstance(PYTHON, maintenance_python.PythonEcosystem)
        self.assertEqual(PYTHON.osv_ecosystem, "PyPI")
        self.assertIsNone(PYTHON.reachability_tool)
        self.assertEqual(PYTHON.reachability(Path("/nonexistent")), {})
        policy = json.dumps({"maintenance": {"enabled": True, "ecosystems": ["python"]}})
        self.assertEqual(project.maintenance_policy(policy)["ecosystem"], "python")

    def test_uv_lock_resolves_versions_and_skips_the_project_itself(self):
        inventory = PYTHON.inventory(reader("uv"))
        self.assertTrue(inventory.raw["resolved"])
        self.assertEqual(inventory.raw["source"], "uv.lock")
        self.assertEqual(modules(inventory.raw), {
            "certifi": ("2024.2.2", True, False),
            "pytest": ("8.1.1", False, True),
            "requests": ("2.31.0", False, False)})
        self.assertEqual(inventory.gaps, [])
        direct = {c.name: (c.direct, c.test_only) for c in inventory.components}
        self.assertEqual(direct["requests"], (True, False))
        self.assertEqual(direct["certifi"], (False, False))

    def test_poetry_lock_normalizes_names_and_reads_groups(self):
        raw = PYTHON.inventory(reader("poetry")).raw
        self.assertEqual(raw["source"], "poetry.lock")
        self.assertEqual(modules(raw), {"flask": ("2.3.2", False, False),
                                        "pytest": ("8.1.1", False, True),
                                        "werkzeug": ("2.3.3", True, False)})

    def test_pipfile_lock_marks_develop_only_packages_test_only(self):
        raw = PYTHON.inventory(reader("pipenv")).raw
        self.assertEqual(raw["source"], "Pipfile.lock")
        self.assertEqual(modules(raw), {"asgiref": ("3.7.2", True, False),
                                        "django": ("4.2.1", False, False),
                                        "pytest": ("8.1.1", False, True)})
        self.assertEqual(PYTHON.lockfile_gap(raw), [])

    def test_lockfile_wins_over_requirements(self):
        read = reader("uv")
        raw = PYTHON.inventory(lambda path: "flask\n" if path == "requirements.txt"
                               else read(path)).raw
        self.assertEqual(raw["source"], "uv.lock")
        self.assertTrue(raw["resolved"])
        self.assertNotIn("flask", modules(raw))

    def test_fully_pinned_requirements_are_resolved(self):
        raw = PYTHON.inventory(reader("pinned")).raw
        self.assertTrue(raw["resolved"])
        self.assertEqual(raw["source"], "requirements-dev.txt, requirements.txt")
        self.assertEqual(modules(raw), {"gradio": ("3.50.0", False, False),
                                        "pytest": ("8.1.1", False, True),
                                        "pyyaml": ("6.0.1", False, False),
                                        "requests": ("2.31.0", False, False)})
        self.assertEqual(raw["gaps"], [])
        self.assertEqual(PYTHON.lockfile_gap(raw), [])

    def test_partly_pinned_requirements_are_a_gap_but_pins_still_match(self):
        # The pilot, yalt/MassTranscribeGradio.
        raw = PYTHON.inventory(reader("partial")).raw
        self.assertFalse(raw["resolved"])
        self.assertEqual(modules(raw), {"gradio": ("3.50.0", False, False)})
        self.assertEqual([row["name"] for row in raw["unpinned"]], ["requests", "configparser"])
        self.assertIn("unpinned requirement requests in requirements.txt", raw["gaps"])
        self.assertIn("unpinned requirement configparser in requirements.txt", raw["gaps"])
        self.assertIn("no lockfile and not every requirement is pinned with ==", raw["gaps"])

    def test_listing_globs_every_root_requirements_file(self):
        listing = {"": ["requirements-gpu.txt", "README.md", "app.py", "sub/requirements.txt"],
                   "requirements": None}
        read = files({"requirements-gpu.txt": "torch==2.2.0\n"})
        raw = PYTHON.inventory(read, lambda directory: listing[directory]).raw
        self.assertTrue(raw["resolved"])
        self.assertEqual(modules(raw), {"torch": ("2.2.0", False, False)})
        self.assertEqual(raw["source"], "requirements-gpu.txt")
        # Without a lister the fixed names cannot see it.
        with self.assertRaisesRegex(ValueError, "no Python dependency manifest"):
            PYTHON.inventory(read)
        nested = {"": ["pyproject.toml"], "requirements": ["requirements/web.txt"]}
        raw = PYTHON.inventory(files({"pyproject.toml": "", "requirements/web.txt": "rich\n"}),
                               lambda directory: nested[directory]).raw
        self.assertEqual(raw["unpinned"][0]["file"], "requirements/web.txt")

    def test_include_forms_without_a_space_are_followed(self):
        read = files({"requirements.txt": "-rbase.txt\n--requirement=extra.txt\n"
                                          "-r more.txt\n--requirement other.txt\n",
                      "base.txt": "a==1.0\n", "extra.txt": "b==2.0\n",
                      "more.txt": "c==3.0\n", "other.txt": "d==4.0\n"})
        raw = PYTHON.inventory(read).raw
        self.assertEqual(sorted(modules(raw)), ["a", "b", "c", "d"])
        self.assertTrue(raw["resolved"])

    def test_references_take_their_project_name(self):
        raw = PYTHON.inventory(files({"requirements.txt": "\n".join([
            "-e git+https://example.test/g.git#egg=Gradio", "-egit+https://x.test/r.git#egg=rich",
            "httpx @ https://example.test/httpx.whl", "https://example.test/anon.whl", ""])})).raw
        self.assertEqual([row["name"] for row in raw["unpinned"]],
                         ["gradio", "rich", "httpx", None])

    def test_requirement_forms(self):
        parse = maintenance_python.parse_requirement
        self.assertEqual(parse("Foo_Bar[extra] == 1.2.3 ; python_version<'3.12'"),
                         ("foo-bar", "1.2.3"))
        self.assertEqual(parse("foo===1.0"), ("foo", "1.0"))
        for text in ("foo>=1.0", "foo==1.*", "foo~=1.2", "foo", "foo @ https://x.test/f.whl",
                     "foo==1.0,<2"):
            self.assertIsNone(parse(text)[1], text)
        raw = PYTHON.inventory(files({"requirements.txt": "\n".join([
            "-e git+https://example.test/x.git#egg=x", "./vendor/pkg", "-c constraints.txt",
            "--extra-index-url https://example.test/simple", "ok==1.0", ""])})).raw
        self.assertEqual(modules(raw), {"ok": ("1.0", False, False)})
        self.assertEqual(len(raw["unpinned"]), 2)
        self.assertFalse(raw["resolved"])

    def test_pyproject_ranges_without_lockfile_are_unresolved(self):
        raw = PYTHON.inventory(files({"pyproject.toml": (
            '[project]\nname = "x"\ndependencies = ["requests>=2", "click==8.1.7"]\n')})).raw
        self.assertFalse(raw["resolved"])
        self.assertEqual(modules(raw), {"click": ("8.1.7", False, False)})
        self.assertEqual(raw["declared_in"], ["pyproject.toml"])

    def test_pyproject_ranges_with_pinned_requirements_are_resolved(self):
        raw = PYTHON.inventory(files({
            "pyproject.toml": '[project]\nname = "x"\ndependencies = ["requests>=2"]\n',
            "requirements.txt": "requests==2.31.0\ncertifi==2024.2.2\n"})).raw
        self.assertTrue(raw["resolved"])
        self.assertEqual(modules(raw)["requests"], ("2.31.0", False, False))

    def test_no_manifest_is_unassessable(self):
        with self.assertRaisesRegex(ValueError, "no Python dependency manifest"):
            PYTHON.inventory(files({}))

    def test_setup_py_only_is_a_gap_not_clean(self):
        raw = PYTHON.inventory(files({"setup.py": "from setuptools import setup\n"})).raw
        self.assertFalse(raw["resolved"])
        self.assertIn("setup.py dependencies are not read", raw["gaps"][0])
        finding = PYTHON.lockfile_gap(raw)[0]
        self.assertEqual(finding.component, "python dependencies")
        self.assertEqual(finding.evidence["declared_in"], ["setup.py"])

    def test_invalid_lockfile_raises(self):
        with self.assertRaisesRegex(ValueError, "invalid uv.lock"):
            PYTHON.inventory(files({"uv.lock": "[[package]\n", "pyproject.toml": ""}))


class PythonAdvisoryTests(unittest.TestCase):
    def test_osv_query_uses_pypi_ecosystem_and_resolved_versions(self):
        raw = PYTHON.inventory(reader("partial")).raw
        payloads = []

        def fetch(url, payload=None):
            payloads.append(payload)
            return {"results": [{"vulns": [{"id": "GHSA-aaaa-bbbb-cccc",
                                            "modified": "2099-01-01T00:00:00Z"}]}]}
        rows = maintenance.findings(raw, None, fetch, ecosystem="python")
        self.assertEqual(payloads[0]["queries"],
                         [{"package": {"ecosystem": "PyPI", "name": "gradio"},
                           "version": "3.50.0"}])
        self.assertEqual([(r["id"], r["component"], r["reachability"]) for r in rows],
                         [("GHSA-aaaa-bbbb-cccc", "gradio", None)])

    def test_issue_says_reachability_unknown_without_naming_govulncheck(self):
        row = {"id": "GHSA-aaaa-bbbb-cccc", "component": "gradio", "version": "3.50.0",
               "source": "https://osv.dev/vulnerability/GHSA-aaaa-bbbb-cccc",
               "kind": "dependency", "modified": "", "reachability": None}
        text = maintenance._reachability_text(row, "python")
        self.assertEqual(text, "No reachability scan for this finding; reachability unknown.\n")
        self.assertIn("govulncheck did not report", maintenance._reachability_text(row, "go"))

    def test_resolved_check_reads_the_candidate_lockfile(self):
        target = {"id": "GHSA-aaaa-bbbb-cccc", "component": "gradio"}
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "requirements.txt").write_text("gradio==4.0.0\n")
            asked = []

            def fetch(url, payload=None):
                asked.append(payload["queries"][0])
                return {"results": [{"vulns": []}]}
            passed, detail = maintenance.verify_dependency_candidate(
                directory, target, fetch, ecosystem="python")
        self.assertTrue(passed, detail)
        self.assertEqual(asked[0]["version"], "4.0.0")
        self.assertEqual(asked[0]["package"]["ecosystem"], "PyPI")

    def test_unpinning_the_component_does_not_hide_the_advisory(self):
        target = {"id": "GHSA-aaaa-bbbb-cccc", "component": "gradio"}
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "requirements.txt").write_text("gradio>=4\n")
            passed, detail = maintenance.verify_dependency_candidate(
                directory, target, lambda *a: self.fail("no OSV query"), ecosystem="python")
        self.assertFalse(passed)
        self.assertIn("not pinned", detail)

    def test_editable_replacement_does_not_hide_the_advisory(self):
        # The conflict-repair path checks the candidate without the growth check.
        target = {"id": "GHSA-aaaa-bbbb-cccc", "component": "gradio"}
        no_osv = lambda *a: self.fail("no OSV query")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "requirements.txt")
            path.write_text("-e git+https://example.test/gradio.git#egg=gradio\n")
            passed, detail = maintenance.verify_dependency_candidate(
                directory, target, no_osv, ecosystem="python")
            self.assertFalse(passed)
            self.assertIn("gradio is not pinned", detail)
            path.write_text("https://example.test/some.whl\nrequests==2.31.0\n")
            passed, detail = maintenance.verify_dependency_candidate(
                directory, target, no_osv, ecosystem="python")
            self.assertFalse(passed)
            self.assertIn("names no project", detail)

    def test_candidate_requirements_file_found_by_listing(self):
        target = {"id": "GHSA-aaaa-bbbb-cccc", "component": "torch"}
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "requirements-gpu.txt").write_text("torch==2.3.0\n")
            asked = []

            def fetch(url, payload=None):
                asked.append(payload["queries"][0]["version"])
                return {"results": [{"vulns": []}]}
            passed, detail = maintenance.verify_dependency_candidate(
                directory, target, fetch, ecosystem="python")
        self.assertTrue(passed, detail)
        self.assertEqual(asked, ["2.3.0"])

    def test_candidate_without_any_manifest_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "no Python dependency manifest"):
                maintenance.verify_dependency_candidate(
                    directory, {"id": "X-1", "component": "gradio"}, ecosystem="python")


class PythonLockfileGapTests(unittest.TestCase):
    def test_partial_pins_file_one_add_a_lockfile_issue(self):
        raw = PYTHON.inventory(reader("partial")).raw
        context = maintenance_upkeep.UpkeepContext(
            "mine/pilot", "a" * 40, {"ecosystem": "python"}, raw, reader("partial"))
        rows = maintenance_upkeep.missing_lockfile(context)
        self.assertEqual(len(rows), 1)
        finding = rows[0]
        self.assertEqual((finding.kind, finding.ecosystem, finding.component, finding.version),
                         ("missing_lockfile", "python", "python dependencies", "unpinned"))
        self.assertEqual(finding.evidence["declared_in"], ["requirements.txt"])
        self.assertEqual(finding.evidence["unpinned"], ["requests", "configparser"])
        self.assertEqual(finding.evidence["pinned"], ["gradio==3.50.0"])
        self.assertEqual(maintenance_upkeep.title(finding), "Add a lockfile")
        api = GiteaFixture()
        self.assertEqual(maintenance_upkeep.publish_upkeep("mine/pilot", rows, "t", api), 1)
        issue = api.issues[0]
        self.assertEqual(issue["title"], "Add a lockfile")
        self.assertEqual(issue["labels"], [1])  # agent
        self.assertIn("no resolved versions", issue["body"])
        self.assertEqual(maintenance.target_from_issue(issue["body"]),
                         {"id": "unpinned", "component": "python dependencies",
                          "kind": "missing_lockfile"})
        # The next period finds the same gap: no second issue.
        self.assertEqual(maintenance_upkeep.publish_upkeep("mine/pilot", rows, "t", api), 0)
        # Adding an unpinned pyproject.toml changes the declaring files, not the identity.
        read = reader("partial")
        later = PYTHON.inventory(lambda path: (
            '[project]\nname = "x"\ndependencies = ["gradio"]\n' if path == "pyproject.toml"
            else read(path))).raw
        self.assertEqual(later["declared_in"], ["pyproject.toml", "requirements.txt"])
        self.assertEqual(maintenance_upkeep.publish_upkeep(
            "mine/pilot", PYTHON.lockfile_gap(later), "t", api), 0)
        self.assertEqual(len(api.issues), 1)

    def test_registered_producer_skips_resolved_and_other_ecosystems(self):
        self.assertIn(maintenance_upkeep.missing_lockfile, maintenance_upkeep.PRODUCERS)
        for policy, raw in (({"ecosystem": "python"}, PYTHON.inventory(reader("uv")).raw),
                            ({"ecosystem": "go"}, {"modules": [], "resolved": False}),
                            ({"ecosystem": "python"}, {})):
            context = maintenance_upkeep.UpkeepContext("mine/pilot", "a" * 40, policy, raw,
                                                       files({}))
            self.assertEqual(maintenance_upkeep.missing_lockfile(context), [])

    def test_pilot_scan_files_advisory_and_lockfile_issues(self):
        class Gitea(GiteaFixture):
            def __call__(self, path, token, method="GET", payload=None):
                if path == f"/repos/mine/watchtower/contents?ref={'a' * 40}":
                    return [{"type": "file", "path": ".fleet.json"},
                            {"type": "file", "path": "requirements.txt"},
                            {"type": "file", "path": "app.py"}]
                if path.startswith("/repos/mine/watchtower/contents/requirements?"):
                    raise RuntimeError("missing") from urllib.error.HTTPError(
                        path, 404, "Not Found", {}, None)
                return super().__call__(path, token, method, payload)
        api = Gitea()
        policy = json.dumps({"maintenance": {"enabled": True, "ecosystems": ["python"]}})
        partial = reader("partial")

        def fetch_file(repo, path, token, ref=None):
            return policy if path == ".fleet.json" else partial(path)

        def public(url, payload=None):
            if url.endswith("/querybatch"):
                return {"results": [{"vulns": [{"id": "GHSA-aaaa-bbbb-cccc",
                                                "modified": "2099-01-01T00:00:00Z"}]}]}
            raise AssertionError(url)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(maintenance, "scan_reachability",
                             side_effect=AssertionError("no scanner for Python")), \
                patch.object(maintenance_upkeep, "PRODUCERS",
                             [maintenance_upkeep.registry_retirement,
                              maintenance_upkeep.missing_lockfile]):
            result = maintenance.scan_repo("mine/watchtower", "secret", api, fetch_file,
                                           directory, datetime(2026, 10, 17, tzinfo=timezone.utc),
                                           fetch_public=public)
        self.assertEqual(result["created"], 1)
        self.assertTrue(result["upkeep_created"])
        titles = [issue["title"] for issue in api.issues]
        # Upkeep files ahead of advisories.
        self.assertEqual(titles, ["Add a lockfile", "Assess GHSA-aaaa-bbbb-cccc in gradio"])
        self.assertIn("No reachability scan for this finding", api.issues[1]["body"])
        self.assertNotIn("govulncheck", api.issues[1]["body"])


class PythonDependencyGrowthTests(unittest.TestCase):
    def test_new_direct_requirement_is_growth(self):
        before = files({"requirements.txt": "gradio==3.50.0\n"})
        after = files({"requirements.txt": "gradio==4.0.0\nhttpx==0.27.0\n"})
        growth = PYTHON.dependency_growth(before, after, ["requirements.txt"])
        self.assertEqual([(g.module, g.test_only, g.direct) for g in growth],
                         [("httpx", False, True)])

    def test_moved_version_and_lockfile_transitives_are_not_growth(self):
        read = reader("uv")
        lock = read("uv.lock").replace('version = "2.31.0"', 'version = "2.32.0"')
        lock += '\n[[package]]\nname = "idna"\nversion = "3.7"\nsource = { registry = "x" }\n'
        after = lambda path: lock if path == "uv.lock" else read(path)
        self.assertEqual(PYTHON.dependency_growth(read, after, ["uv.lock"]), [])

    def test_requirement_only_tests_import_is_test_only(self):
        before = files({"pyproject.toml": '[project]\nname = "x"\ndependencies = []\n'})
        after = files({
            "pyproject.toml": ('[project]\nname = "x"\ndependencies = []\n'
                               '[dependency-groups]\ndev = ["pytest-mock>=3"]\n'),
            "tests/test_app.py": "import pytest_mock\nfrom app import run\n"})
        growth = PYTHON.dependency_growth(before, after, ["pyproject.toml", "tests/test_app.py"])
        self.assertEqual([(g.module, g.test_only) for g in growth], [("pytest-mock", True)])

    def test_new_requirements_file_is_read(self):
        after = files({"requirements-extra.txt": "rich==13.0.0\n"})
        growth = PYTHON.dependency_growth(files({}), after, ["requirements-extra.txt"])
        self.assertEqual([g.module for g in growth], ["rich"])

    def test_dependency_paths_allow_manifests_lockfiles_and_tests_only(self):
        import fnmatch
        allowed = lambda path: any(fnmatch.fnmatchcase(path, pattern)
                                   for pattern in PYTHON.dependency_paths)
        for path in ("uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock", "pyproject.toml",
                     "requirements.txt", "requirements-dev.txt", "dev-requirements.txt",
                     "requirements/web.txt", "tests/test_x.py",
                     "test_app.py", "pkg/test_mod.py", "conftest.py"):
            self.assertTrue(allowed(path), path)
        for path in ("app.py", "pkg/module.py", "Dockerfile", "setup.py"):
            self.assertFalse(allowed(path), path)


class PythonVerifyChangeTests(unittest.TestCase):
    def git(self, root, *args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def test_python_dependency_change_is_verified_with_the_python_adapter(self):
        target = {"id": "GHSA-aaaa-bbbb-cccc", "component": "gradio"}

        def fetch(url, payload=None):
            version = payload["queries"][0]["version"]
            vulns = [{"id": target["id"]}] if version == "3.50.0" else []
            return {"results": [{"vulns": vulns}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.git(root, "init", "-q")
            (root / "requirements.txt").write_text("gradio==3.50.0\n")
            (root / "app.py").write_text("import gradio\n")
            self.git(root, "add", "-A")
            self.git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                     "commit", "-qm", "base")
            base = self.git(root, "rev-parse", "HEAD")
            (root / "requirements.txt").write_text("gradio==4.0.0\n")
            passed, detail = maintenance.verify_dependency_change(
                root, target, base, fetch, ecosystem="python")
            self.assertTrue(passed, detail)
            (root / "app.py").write_text("import gradio\nprint(1)\n")
            passed, detail = maintenance.verify_dependency_change(
                root, target, base, fetch, ecosystem="python")
            self.assertFalse(passed)
            self.assertIn("unrelated files: app.py", detail)

    def test_starting_commit_with_only_a_globbed_requirements_file_is_assessable(self):
        target = {"id": "GHSA-aaaa-bbbb-cccc", "component": "torch"}

        def fetch(url, payload=None):
            version = payload["queries"][0]["version"]
            return {"results": [{"vulns": [{"id": target["id"]}] if version == "2.2.0" else []}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.git(root, "init", "-q")
            (root / "requirements-gpu.txt").write_text("torch==2.2.0\n")
            self.git(root, "add", "-A")
            self.git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                     "commit", "-qm", "base")
            base = self.git(root, "rev-parse", "HEAD")
            (root / "requirements-gpu.txt").write_text("torch==2.3.0\n")
            passed, detail = maintenance.verify_dependency_change(
                root, target, base, fetch, ecosystem="python")
        self.assertTrue(passed, detail)

    def test_starting_commit_without_a_manifest_is_unassessable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.git(root, "init", "-q")
            (root / "app.py").write_text("print(1)\n")
            self.git(root, "add", "-A")
            self.git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                     "commit", "-qm", "base")
            base = self.git(root, "rev-parse", "HEAD")
            passed, detail = maintenance.verify_dependency_change(
                root, {"id": "X-1", "component": "gradio"}, base, ecosystem="python")
        self.assertFalse(passed)
        self.assertEqual(detail, "cannot read starting dependency manifest for dependency assessment")


PYPI_FIXTURES = Path(__file__).parent / "fixtures" / "pypi"


def pypi(*, down=(), calls=None):
    """A fetch answering from recorded PyPI JSON; unknown projects are 404, `down` URLs time out."""
    def fetch(url):
        if calls is not None:
            calls.append(url)
        if url in down:
            raise urllib.error.URLError("timed out")
        parts = url.removeprefix(f"{maintenance_python.PYPI}/").split("/")[:-1]
        file = PYPI_FIXTURES / ("-".join(parts) + ".json")
        if not file.is_file():
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return json.loads(file.read_text())
    return fetch


def module(name, version, indirect=False):
    return {"name": name, "version": version, "indirect": indirect, "test_only": False}


class PythonRetirementTests(unittest.TestCase):
    def retire(self, *rows, **fetch):
        return PYTHON.retirement(files({}), {"modules": list(rows)}, fetch=pypi(**fetch))

    def test_a_yanked_version_in_use_is_end_of_support(self):
        rows = self.retire(module("requests", "2.32.0"), module("certifi", "2024.2.2", indirect=True))
        findings = [r for r in rows if isinstance(r, maintenance_upkeep.UpkeepFinding)]
        self.assertEqual([(r.kind, r.ecosystem, r.component, r.version, r.source) for r in findings],
                         [("end_of_support", "python", "requests", "2.32.0", "PyPI JSON API")])
        self.assertEqual(findings[0].evidence, {
            "yanked": True, "yanked_reason": "Yanked due to conflicts with CVE-2024-35195 mitigation"})

    def test_a_version_that_is_not_yanked_files_nothing(self):
        self.assertEqual(self.retire(module("requests", "2.31.0")), [])

    def test_an_inactive_direct_project_is_an_owner_decision(self):
        rows = self.retire(module("pytest-runner", "6.0.1"))
        self.assertEqual([(r.kind, r.component, r.version) for r in rows],
                         [("owner_decision", "pytest-runner", "6.0.1")])
        self.assertEqual(rows[0].evidence, {
            "classifier": "Development Status :: 7 - Inactive", "latest_version": "6.0.1",
            "project": "https://pypi.org/project/pytest-runner/"})

    def test_an_inactive_indirect_project_is_logged_and_its_project_never_fetched(self):
        calls = []
        with self.assertLogs(maintenance_python.log, "INFO") as logs:
            rows = self.retire(module("pytest-runner", "6.0.1", indirect=True), calls=calls)
        self.assertEqual(rows, [])
        self.assertIn("pytest-runner", logs.output[0])
        self.assertEqual(calls, [f"{maintenance_python.PYPI}/pytest-runner/6.0.1/json"])

    def test_pypi_not_answering_blocks_the_period_and_an_unknown_project_is_a_note(self):
        down = {f"{maintenance_python.PYPI}/requests/2.32.0/json"}
        rows = self.retire(module("requests", "2.32.0"), module("in-house", "1.0"),
                           module("pytest-runner", "6.0.1"), down=down)
        gaps = [(r.blocks_period, r.detail.split(":")[0]) for r in rows
                if isinstance(r, maintenance_upkeep.UpkeepGap)]
        self.assertEqual(gaps, [(True, "PyPI did not answer for requests 2.32.0"),
                                (False, "in-house 1.0 is not on PyPI")])
        # The others still answer.
        self.assertEqual([r.component for r in rows if isinstance(r, maintenance_upkeep.UpkeepFinding)],
                         ["pytest-runner"])

    def test_a_server_error_or_a_malformed_answer_blocks_the_period(self):
        def fetch(url):
            if "/requests/" in url:
                raise urllib.error.HTTPError(url, 503, "Unavailable", {}, None)
            return {"message": "not json api"}
        rows = PYTHON.retirement(files({}), {"modules": [module("requests", "2.32.0"),
                                                         module("idna", "3.7")]}, fetch=fetch)
        self.assertTrue(rows)
        self.assertTrue(all(isinstance(r, maintenance_upkeep.UpkeepGap) and r.blocks_period for r in rows))

    def test_each_url_is_fetched_once(self):
        calls = []
        self.retire(module("requests", "2.32.0"), module("requests", "2.31.0"), calls=calls)
        self.assertEqual(calls, [f"{maintenance_python.PYPI}/requests/2.32.0/json",
                                 f"{maintenance_python.PYPI}/requests/json",
                                 f"{maintenance_python.PYPI}/requests/2.31.0/json"])

    def test_modules_without_a_name_or_version_are_skipped(self):
        calls = []
        rows = PYTHON.retirement(files({}), {"modules": [{"name": "x"}, {"version": "1"}, "junk"]},
                                 fetch=pypi(calls=calls))
        self.assertEqual((rows, calls), ([], []))

    def test_registry_retirement_publishes_python_findings_with_the_contexts_fetch(self):
        api = GiteaFixture()
        inventory = {"modules": [module("requests", "2.32.0"), module("pytest-runner", "6.0.1")]}
        context = maintenance_upkeep.UpkeepContext("mine/watchtower", "a" * 40, {"ecosystem": "python"},
                                                   inventory, files({}), fetch=pypi())
        result = maintenance_upkeep.check(context, api, producers=[maintenance_upkeep.registry_retirement])
        self.assertEqual((result["created"], result["gaps"], result["incomplete"]), (2, [], False))
        made = {issue["title"]: issue for issue in api.issues}
        self.assertEqual(set(made), {"Move requests off retired 2.32.0",
                                     "Decide on abandoned pytest-runner"})

ZERO = "0" * 64


class WheelhouseRequirementsTests(unittest.TestCase):
    def test_each_lockfile_gives_a_complete_pinned_set(self):
        cases = {
            "uv": ["certifi==2024.2.2", "pytest==8.1.1", "requests==2.31.0"],
            "poetry": ["flask==2.3.2", "pytest==8.1.1", "werkzeug==2.3.3"],
            # Every Pipfile.lock pin has a hash, so all of them carry it.
            "pipenv": [f"asgiref==3.7.2 ; python_version >= '3.8' --hash=sha256:{ZERO}",
                       f"django==4.2.1 --hash=sha256:{ZERO}", f"pytest==8.1.1 --hash=sha256:{ZERO}"]}
        for fixture, lines in cases.items():
            with self.subTest(fixture=fixture):
                self.assertEqual(maintenance_python.wheelhouse_requirements(reader(fixture)),
                                 (lines, True))

    def test_uv_lock_markers_come_from_the_edges_that_need_the_package(self):
        lock = """
version = 1
[[package]]
name = "pilot"
version = "0"
source = { virtual = "." }
dependencies = [
    { name = "pywin32", marker = "sys_platform == 'win32'" },
    { name = "colorama", marker = "sys_platform == 'win32'" },
    { name = "numpy", version = "1.26.4", marker = "python_full_version < '3.12'" },
    { name = "numpy", version = "2.1.0", marker = "python_full_version >= '3.12'" },
]
[package.optional-dependencies]
cli = [{ name = "colorama" }]
[[package]]
name = "pywin32"
version = "306"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "colorama"
version = "0.4.6"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "numpy"
version = "1.26.4"
source = { registry = "https://pypi.org/simple" }
resolution-markers = ["python_full_version < '3.12'"]
[[package]]
name = "numpy"
version = "2.1.0"
source = { registry = "https://pypi.org/simple" }
resolution-markers = ["python_full_version >= '3.12'"]
[[package]]
name = "vendored"
version = "1"
source = { directory = "libs/vendored" }
"""
        lines, complete = maintenance_python.wheelhouse_requirements(files({"uv.lock": lock}))
        self.assertTrue(complete)
        self.assertEqual(lines, [
            # Needed unconditionally by the cli extra, so no marker.
            "colorama==0.4.6",
            "numpy==1.26.4 ; (python_full_version < '3.12')",
            "numpy==2.1.0 ; (python_full_version >= '3.12')",
            "pywin32==306 ; (sys_platform == 'win32')"])

    def test_without_a_lockfile_declared_requirements_are_resolved_by_the_prefetch(self):
        lines, complete = maintenance_python.wheelhouse_requirements(files({
            "requirements.txt": "-e .\nrequests>=2\nlocal @ file:///x\n./wheel.whl\nsix==1.16.0\n"}))
        self.assertFalse(complete)
        self.assertEqual(lines, ["requests>=2", "six==1.16.0"])

    def test_hashes_are_kept_only_when_every_pin_has_one(self):
        # uv.lock's fixture hashes only certifi; pip checks all requirements or none.
        lines, _ = maintenance_python.wheelhouse_requirements(reader("uv"))
        self.assertFalse(any("--hash" in line for line in lines))

    def test_a_lockfile_string_cannot_inject_pip_options(self):
        for version in ("1.0\n-e /workspace", "1.0 --index-url http://evil.test", "1.0\n-r x"):
            lock = ('version = 1\n[[package]]\nname = "six"\nversion = %s\n'
                    'source = { registry = "https://pypi.org/simple" }\n' % json.dumps(version))
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "unsafe pin"):
                maintenance_python.wheelhouse_requirements(files({"uv.lock": lock}))
        lock = json.dumps({"default": {"six": {"version": "==1.16.0", "hashes": [],
                                               "markers": "python_version > '3' -r /etc/x"}}})
        with self.assertRaisesRegex(ValueError, "unsafe environment marker"):
            maintenance_python.wheelhouse_requirements(files({"Pipfile.lock": lock}))
        lock = ('version = 1\n[[package]]\nname = "six\\n--extra-index-url x"\nversion = "1"\n')
        with self.assertRaisesRegex(ValueError, "unsafe pin"):
            maintenance_python.wheelhouse_requirements(files({"uv.lock": lock}))

    def test_a_declared_requirement_cannot_inject_pip_options(self):
        pyproject = '[project]\nname = "x"\ndependencies = ["requests\\n-e /workspace"]\n'
        with self.assertRaisesRegex(ValueError, "unsafe requirement"):
            maintenance_python.wheelhouse_requirements(files({"pyproject.toml": pyproject}))

    def test_lowest_python_reads_every_declaration(self):
        cases = [({"pyproject.toml": '[project]\nrequires-python = ">=3.10,<4"\n'}, "3.10"),
                 ({"pyproject.toml": '[project]\nrequires-python = ">3.9"\n'}, "3.10"),
                 ({"pyproject.toml": '[project]\nrequires-python = "~=3.11"\n'}, "3.11"),
                 ({"pyproject.toml": '[tool.poetry.dependencies]\npython = "^3.8"\n'}, "3.8"),
                 ({"Pipfile": '[requires]\npython_version = "3.9"\n'}, "3.9"),
                 ({"pyproject.toml": '[project]\nrequires-python = "<4"\n'}, None),
                 ({"pyproject.toml": '[tool.poetry.dependencies]\npython = "^3.8 || ^3.10"\n'}, "3.8"),
                 ({"pyproject.toml": '[project]\nrequires-python = ">=3.8,>=3.10"\n'}, "3.10"),
                 ({}, None)]
        for mapping, minor in cases:
            with self.subTest(mapping=mapping):
                self.assertEqual(maintenance_python.lowest_python(files(mapping)), minor)


if __name__ == "__main__":
    unittest.main()
