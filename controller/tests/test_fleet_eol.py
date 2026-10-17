"""End-of-life data and host components, against recorded endoflife.date responses."""

from datetime import date, datetime, timezone
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import eol, maintenance, maintenance_host, maintenance_upkeep

FIXTURES = Path(__file__).parent / "fixtures" / "endoflife"
TODAY = date(2026, 10, 14)


class RecordedEndoflife:
    """endoflife.date served from trimmed real responses; unknown products fail."""

    def __init__(self, broken=()):
        self.urls = []
        self.broken = set(broken)

    def __call__(self, url, payload=None):
        self.urls.append(url)
        prefix = "https://endoflife.date/api/"
        assert url.startswith(prefix) and url.endswith(".json"), url
        product = url[len(prefix):-len(".json")]
        if product in self.broken:
            raise OSError(f"{product} feed unavailable")
        path = FIXTURES / f"{product}.json"
        if not path.exists():
            raise OSError(f"HTTP 404 for {product}")
        return json.loads(path.read_text())


def clear_clients(case):
    """No cached endoflife.date answer leaks between tests."""
    eol._CLIENTS.clear()
    case.addCleanup(eol._CLIENTS.clear)


class EolClientTests(unittest.TestCase):
    def setUp(self):
        clear_clients(self)
        self.fetch = RecordedEndoflife()
        self.client = eol.EolClient(self.fetch)

    def test_cycles_are_cached_and_ordered_oldest_first(self):
        cycles = self.client.cycles("go")
        self.assertEqual(cycles[0]["cycle"], "1.18")
        self.assertEqual(cycles[-1]["cycle"], "1.27")
        self.client.cycles("go")
        self.assertEqual(self.fetch.urls, ["https://endoflife.date/api/go.json"])

    def test_supported_cycles_follow_eol_false_true_and_dates(self):
        go = [row["cycle"] for row in self.client.supported_cycles("go", TODAY)]
        self.assertEqual(go, ["1.26", "1.27"])
        python = [row["cycle"] for row in self.client.supported_cycles("python", TODAY)]
        # 3.10 reached end of life on 2026-10-01; the boundary day is already retired.
        self.assertEqual(python, ["3.11", "3.12", "3.13", "3.14", "3.15"])
        self.assertEqual([row["cycle"] for row in self.client.supported_cycles(
            "python", date(2026, 9, 30))][0], "3.10")
        self.assertNotIn("3.10", [row["cycle"] for row in self.client.supported_cycles(
            "python", date(2026, 10, 1))])
        # Docker Engine support is per line, not monotonic: 25.0 outlives 26.x.
        docker = [row["cycle"] for row in self.client.supported_cycles("docker-engine", TODAY)]
        self.assertEqual(docker, ["25.0", "29"])

    def test_unreleased_cycles_are_not_supported_targets(self):
        before = date(2026, 10, 8)  # python 3.15 is released on 2026-10-09
        self.assertEqual(self.client.supported_cycles("python", before)[-1]["cycle"], "3.14")
        self.assertEqual(self.client.supported_cycles(
            "python", before, released_only=False)[-1]["cycle"], "3.15")

    def test_retired_reads_booleans_and_dates(self):
        self.assertFalse(eol.retired({"cycle": "1", "eol": False}, TODAY))
        self.assertTrue(eol.retired({"cycle": "1", "eol": True}, TODAY))
        self.assertTrue(eol.retired({"cycle": "1", "eol": "2026-10-14"}, TODAY))
        self.assertFalse(eol.retired({"cycle": "1", "eol": "2026-10-15"}, TODAY))
        with self.assertRaisesRegex(ValueError, "end-of-life"):
            eol.retired({"cycle": "1"}, TODAY)
        with self.assertRaisesRegex(ValueError, "end-of-life"):
            eol.retired({"cycle": "1", "eol": "soon"}, TODAY)

    def test_newest_stable_is_the_newest_released_supported_cycle(self):
        self.assertEqual(self.client.newest_stable("docker-engine", TODAY)["latest"], "29.9.1")
        self.assertEqual(self.client.newest_stable("python", TODAY)["cycle"], "3.15")
        # Before 3.15's release date it is not yet stable.
        self.assertEqual(self.client.newest_stable("python", date(2026, 10, 8))["cycle"], "3.14")

    def test_cycle_matches_a_version_on_component_boundaries(self):
        self.assertEqual(self.client.cycle("alpine-linux", "3.19.0")["cycle"], "3.19")
        self.assertEqual(self.client.cycle("go", "1.22")["cycle"], "1.22")
        self.assertEqual(self.client.cycle("docker-engine", "26.1.4")["cycle"], "26.1")
        self.assertEqual(self.client.cycle("docker-engine", "29.0.1")["cycle"], "29")
        self.assertIsNone(self.client.cycle("go", "1.2"))
        self.assertIsNone(self.client.cycle("go", "1.220"))

    def test_bad_responses_and_products_are_refused(self):
        client = eol.EolClient(lambda url, payload=None: {"message": "not found"})
        with self.assertRaisesRegex(ValueError, "endoflife.date"):
            client.cycles("go")
        client = eol.EolClient(lambda url, payload=None: [{"eol": False}])
        with self.assertRaisesRegex(ValueError, "endoflife.date"):
            client.cycles("go")
        with self.assertRaisesRegex(ValueError, "product"):
            self.client.cycles("../go")
        with self.assertRaises(OSError):
            self.client.cycles("nodejs")

    def test_process_client_is_shared_per_fetch(self):
        self.assertIs(eol.client(self.fetch), eol.client(self.fetch))
        self.assertIs(eol.client(), eol.client(maintenance.public_json))


class DockerfileTests(unittest.TestCase):
    def parse(self, text, path="Dockerfile"):
        return maintenance_host.dockerfile_components(path, text)

    def rows(self, components):
        return [(row.component, row.product, row.version) for row in components]

    def test_reference_cases(self):
        found, gaps = self.parse("FROM alpine:3.19.0\n")
        self.assertEqual(self.rows(found), [("docker-image:alpine", "alpine-linux", "3.19.0")])
        self.assertEqual(gaps, [])
        found, gaps = self.parse("FROM python:3.9-slim\nRUN pip install x\n")
        self.assertEqual(self.rows(found), [("docker-image:python", "python", "3.9")])
        self.assertEqual(len(gaps), 1)
        self.assertIn("debian", gaps[0])
        self.assertIn("python:3.9-slim", gaps[0])

    def test_language_images_carry_their_distro(self):
        found, gaps = self.parse(
            "FROM --platform=$BUILDPLATFORM golang:1.22-alpine3.19 AS build\n"
            "FROM python:3.11-slim-bookworm\n"
            "FROM docker.io/library/node:18.19-bullseye\n"
            "FROM debian:bookworm-slim\n"
            "FROM ubuntu:22.04\n"
            "FROM docker:27.3-dind\n")
        self.assertEqual(self.rows(found), [
            ("docker-image:golang", "go", "1.22"),
            ("docker-image:alpine", "alpine-linux", "3.19"),
            ("docker-image:python", "python", "3.11"),
            ("docker-image:debian", "debian", "12"),
            ("docker-image:node", "nodejs", "18.19"),
            ("docker-image:debian", "debian", "11"),
            ("docker-image:debian", "debian", "12"),
            ("docker-image:ubuntu", "ubuntu", "22.04"),
            ("docker-image:docker", "docker-engine", "27.3")])
        self.assertEqual(gaps, [])

    def test_unversioned_alpine_suffix_is_a_distro_gap(self):
        found, gaps = self.parse("FROM golang:1.22-alpine\n")
        self.assertEqual(self.rows(found), [("docker-image:golang", "go", "1.22")])
        self.assertEqual(len(gaps), 1)
        self.assertIn("alpine", gaps[0])

    def test_stages_floating_tags_and_continuations(self):
        found, gaps = self.parse(
            "# syntax=docker/dockerfile:1\n"
            "FROM golang:1.22 AS Build\n"
            "FROM build AS test\n"
            "FROM \\\n  alpine:latest\n"
            "from alpine\n"
            "COPY --from=build /x /x\n")
        self.assertEqual(self.rows(found), [("docker-image:golang", "go", "1.22")])
        self.assertEqual(gaps, [])
        self.assertEqual(found[0].source, "Dockerfile")

    def test_unreadable_images_are_gaps_not_guesses(self):
        found, gaps = self.parse(
            "ARG BASE=alpine:3.19\n"
            "FROM ${BASE}\n"
            "FROM scratch\n"
            "FROM alpine@sha256:" + "a" * 64 + "\n"
            "FROM gcr.io/distroless/static:nonroot\n"
            "FROM golang:alpine\n", path="docker/Dockerfile.build")
        self.assertEqual(found, [])
        # scratch is an empty image: no component and no gap.
        self.assertEqual(len(gaps), 4)
        for gap in gaps:
            self.assertIn("docker/Dockerfile.build", gap)
        self.assertIn("${BASE}", gaps[0])
        self.assertIn("digest", gaps[1])
        self.assertIn("gcr.io/distroless/static", gaps[2])
        self.assertIn("golang:alpine", gaps[3])

    def test_tag_with_digest_uses_the_tag(self):
        found, gaps = self.parse("FROM alpine:3.18@sha256:" + "b" * 64 + "\n")
        self.assertEqual(self.rows(found), [("docker-image:alpine", "alpine-linux", "3.18")])
        self.assertEqual(gaps, [])


class ToolchainTests(unittest.TestCase):
    def test_go_directive_and_toolchain(self):
        found, gaps = maintenance_host.go_components(
            {"go.mod": "module x\n\ngo 1.22.0\n\ntoolchain go1.23.4\n"}.get)
        # The go line is the oldest Go the module claims; toolchain is never older.
        self.assertEqual([(r.component, r.product, r.version, r.source) for r in found],
                         [("go", "go", "1.22.0", "go.mod")])
        found, _ = maintenance_host.go_components({"go.mod": "module x\ntoolchain go1.21.5\n"}.get)
        self.assertEqual([r.version for r in found], ["1.21.5"])
        self.assertEqual(maintenance_host.go_components({}.get), ([], []))
        found, gaps = maintenance_host.go_components({"go.mod": "module x\n"}.get)
        self.assertEqual(found, [])
        self.assertEqual(len(gaps), 1)

    def test_python_requires_python_lower_bound(self):
        def read(text):
            return {"pyproject.toml": text}.get
        for spec, version in ((">=3.9", "3.9"), (">= 3.10, <4", "3.10"), ("~=3.11", "3.11"),
                              ("==3.8.*", "3.8"), ("<4,>=3.12.1", "3.12.1")):
            found, gaps = maintenance_host.python_components(
                read(f'[project]\nname = "x"\nrequires-python = "{spec}"\n'))
            self.assertEqual([(r.component, r.product, r.version) for r in found],
                             [("python", "python", version)], spec)
            self.assertEqual(gaps, [])
        self.assertEqual(maintenance_host.python_components(read('[project]\nname = "x"\n')),
                         ([], []))
        self.assertEqual(maintenance_host.python_components({}.get), ([], []))
        found, gaps = maintenance_host.python_components(read('[project]\nrequires-python = "<4"\n'))
        self.assertEqual(found, [])
        self.assertIn("lower bound", gaps[0])
        found, gaps = maintenance_host.python_components(read("[project\n"))
        self.assertIn("pyproject.toml", gaps[0])


class HostComponentsTests(unittest.TestCase):
    FILES = {
        "Dockerfile": "FROM alpine:3.19.0\n",
        "Dockerfile.dev": "FROM golang:1.22-alpine3.21\n",
        "docker/Dockerfile": "FROM python:3.9-slim\n",
        "docker/compose.yml": "FROM alpine:3.10\n",
        "go.mod": "module x\ngo 1.26\n",
        "pyproject.toml": '[project]\nrequires-python = ">=3.12"\n',
    }
    LISTING = {"": ["Dockerfile", "Dockerfile.dev", "README.md", "go.mod", "pyproject.toml"],
               "docker": ["docker/Dockerfile", "docker/compose.yml"], "dockerfiles": None}

    def test_discovers_root_and_docker_directories(self):
        listed = []
        def list_files(directory):
            listed.append(directory)
            return self.LISTING[directory]
        found = maintenance_host.host_components(self.FILES.get, list_files)
        self.assertEqual(sorted(listed), ["", "docker", "dockerfiles"])
        self.assertEqual([(r.source, r.component, r.version) for r in found.components], [
            ("Dockerfile", "docker-image:alpine", "3.19.0"),
            ("Dockerfile.dev", "docker-image:golang", "1.22"),
            ("Dockerfile.dev", "docker-image:alpine", "3.21"),
            ("docker/Dockerfile", "docker-image:python", "3.9"),
            ("go.mod", "go", "1.26"),
            ("pyproject.toml", "python", "3.12")])
        self.assertEqual(len(found.gaps), 1)

    def test_without_a_lister_only_conventional_names_are_read(self):
        found = maintenance_host.host_components(self.FILES.get)
        self.assertEqual(sorted({r.source for r in found.components}),
                         ["Dockerfile", "docker/Dockerfile", "go.mod", "pyproject.toml"])


class HostEndOfSupportTests(unittest.TestCase):
    NOW = datetime(2026, 10, 14, tzinfo=timezone.utc)

    def setUp(self):
        clear_clients(self)

    def context(self, files, fetch=None, listing=None):
        return maintenance_upkeep.UpkeepContext(
            "mine/watchtower", "a" * 40, {"ecosystem": "go"}, {}, files.get,
            fetch=fetch or RecordedEndoflife(), now=self.NOW,
            list_files=(lambda directory: (listing or {}).get(directory)) if listing else None)

    def test_registered_for_every_repository(self):
        self.assertIn(maintenance_host.host_end_of_support, maintenance_upkeep.PRODUCERS)

    def test_watchtower_alpine_base_is_retired(self):
        rows = maintenance_host.host_end_of_support(self.context({"Dockerfile": "FROM alpine:3.19.0\n"}))
        self.assertEqual(len(rows), 1)
        finding = rows[0]
        self.assertIsInstance(finding, maintenance_upkeep.UpkeepFinding)
        self.assertEqual((finding.kind, finding.ecosystem, finding.component, finding.version,
                          finding.source),
                         ("end_of_support", "alpine-linux", "docker-image:alpine", "3.19",
                          "endoflife.date"))
        self.assertEqual(finding.evidence, {
            "product": "alpine-linux", "cycle": "3.19", "eol": "2025-11-01",
            "in_use": [{"source": "Dockerfile", "version": "3.19.0",
                        "declaration": "FROM alpine:3.19.0"}],
            "oldest_supported_after": "3.21", "newest_supported": "3.24"})

    def test_mass_transcribe_python_slim_is_retired_and_debian_is_a_gap(self):
        rows = maintenance_host.host_end_of_support(
            self.context({"Dockerfile": "FROM python:3.9-slim\n"}))
        findings = [r for r in rows if isinstance(r, maintenance_upkeep.UpkeepFinding)]
        gaps = [r for r in rows if isinstance(r, maintenance_upkeep.UpkeepGap)]
        self.assertEqual([(f.component, f.version) for f in findings],
                         [("docker-image:python", "3.9")])
        # 3.10 retired on 2026-10-01, so the target skips it.
        self.assertEqual(findings[0].evidence["oldest_supported_after"], "3.11")
        self.assertEqual(len(gaps), 1)
        self.assertIn("debian", gaps[0].detail)
        # What the repository declares cannot change at this commit.
        self.assertFalse(gaps[0].blocks_period)

    def test_supported_components_file_nothing_and_cycles_merge_sources(self):
        files = {"Dockerfile": "FROM golang:1.22-alpine3.21\nFROM golang:1.22.5 AS b\n",
                 "go.mod": "module x\ngo 1.26\ntoolchain go1.27.1\n"}
        rows = maintenance_host.host_end_of_support(self.context(files))
        self.assertEqual([(r.component, r.version) for r in rows], [("docker-image:golang", "1.22")])
        self.assertEqual([use["version"] for use in rows[0].evidence["in_use"]], ["1.22", "1.22.5"])
        self.assertEqual(rows[0].evidence["eol"], "2025-02-11")

    def test_unknown_cycle_and_failed_feed_are_gaps_that_keep_other_findings(self):
        fetch = RecordedEndoflife(broken={"python"})
        files = {"Dockerfile": "FROM alpine:3.19.0\nFROM python:3.9\nFROM debian:3.0\n",
                 "go.mod": "module x\ngo 1.2\n"}
        rows = maintenance_host.host_end_of_support(self.context(files, fetch))
        findings = [r for r in rows if isinstance(r, maintenance_upkeep.UpkeepFinding)]
        gaps = {r.detail: r.blocks_period for r in rows
                if isinstance(r, maintenance_upkeep.UpkeepGap)}
        self.assertEqual([f.component for f in findings], ["docker-image:alpine"])
        self.assertEqual(len(gaps), 3)
        # Only the feed failure blocks the period; missing cycles are notes.
        self.assertEqual([gap for gap, blocks in gaps.items() if blocks],
                         ["endoflife.date python did not answer for Dockerfile: "
                          "python feed unavailable"])
        self.assertTrue(any("debian" in gap and "3.0" in gap for gap in gaps))
        self.assertTrue(any("go 1.2" in gap for gap in gaps))
        # One failed product is fetched once, not once per use.
        self.assertEqual(fetch.urls.count("https://endoflife.date/api/python.json"), 1)

    def test_check_files_findings_and_reports_partial_gaps(self):
        from test_fleet_maintenance import GiteaFixture
        api = GiteaFixture()
        result = maintenance_upkeep.check(
            self.context({"Dockerfile": "FROM python:3.9-slim\n"}), api,
            producers=[maintenance_host.host_end_of_support])
        self.assertEqual(result["created"], 1)
        self.assertEqual(api.issues[0]["title"], "Move docker-image:python off retired 3.9")
        self.assertEqual(len(result["gaps"]), 1)
        self.assertTrue(result["gaps"][0].startswith("host_end_of_support note: "))
        self.assertIn("debian", result["gaps"][0])
        self.assertFalse(result["incomplete"])

    def test_floating_major_tag_is_a_note(self):
        rows = maintenance_host.host_end_of_support(self.context({"Dockerfile": "FROM python:3\n"}))
        self.assertEqual([(r.blocks_period, "python 3" in r.detail) for r in rows],
                         [(False, True)])

    def test_targets_never_name_a_pre_release(self):
        context = maintenance_upkeep.UpkeepContext(
            "mine/watchtower", "a" * 40, {}, {}, {"Dockerfile": "FROM python:3.9\n"}.get,
            fetch=RecordedEndoflife(), now=datetime(2026, 10, 8, tzinfo=timezone.utc))
        rows = maintenance_host.host_end_of_support(context)
        self.assertEqual(rows[0].evidence["newest_supported"], "3.14")

    def test_repository_without_host_files_is_clean(self):
        fetch = RecordedEndoflife()
        self.assertEqual(maintenance_host.host_end_of_support(self.context({}, fetch)), [])
        self.assertEqual(fetch.urls, [])


if __name__ == "__main__":
    unittest.main()
