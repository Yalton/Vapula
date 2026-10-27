"""fleet.install_config: parse, validate, render, and check against the host."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fleet import install_config as ic

SRC = Path(__file__).resolve().parents[1]


class ParseTests(unittest.TestCase):
    def test_comments_and_blank_lines_are_skipped(self):
        self.assertEqual(ic.parse("# a comment\n\nGITEA_URL=https://g.example\n"),
                         {"GITEA_URL": "https://g.example"})

    def test_every_problem_is_reported_at_once(self):
        with self.assertRaises(ic.InstallConfigError) as caught:
            ic.parse("NOPE=1\nGITEA_URL\nGITEA_URL=https://a\nGITEA_URL=https://b\nFLEET_HOST='me@box'\n")
        message = str(caught.exception)
        self.assertIn("line 1: unknown key NOPE", message)
        self.assertIn("line 2: expected KEY=VALUE", message)
        self.assertIn("line 4: GITEA_URL is set twice", message)
        self.assertIn("line 5: FLEET_HOST must not be quoted", message)

    def test_values_that_systemd_and_the_shell_would_read_differently_are_refused(self):
        for value in ("a b", "$HOME", "a\\b", "`x`", '"x"', "a;b", "a&b", "a|b", "$(x)", "<x"):
            with self.subTest(value), self.assertRaises(ic.InstallConfigError):
                ic.parse(f"FLEET_OPENCODE_MODEL={value}\n")


class ResolveTests(unittest.TestCase):
    def test_no_file_gives_devbox_values(self):
        merged = ic.load(Path("/nonexistent/install.env"), environ={})
        self.assertEqual(merged["FLEET_HOST"], "yalt@192.168.1.154")
        self.assertEqual(merged["FLEET_DOCKER_HOST_IP"], "172.17.0.1")

    def test_a_required_file_that_is_missing_names_the_example(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "install.env.example"):
            ic.load(Path("/nonexistent/install.env"), required=True, environ={})

    def test_only_the_three_deploy_variables_come_from_the_environment(self):
        merged = ic.load(Path("/nonexistent/install.env"),
                         environ={"GITEA_URL": "https://elsewhere.example", "FLEET_SKILLS_REPO": ""})
        self.assertEqual(merged["GITEA_URL"], "https://gitea.example")
        self.assertEqual(merged["FLEET_SKILLS_REPO"], "")
        with self.assertRaisesRegex(ic.InstallConfigError, "FLEET_SKILLS_REPO in the environment"):
            ic.load(Path("/nonexistent/install.env"), environ={"FLEET_SKILLS_REPO": "/srv/x;touch /tmp/p"})

    def test_a_complete_configuration_names_every_missing_key(self):
        with self.assertRaises(ic.InstallConfigError) as caught:
            ic.resolve({"GITEA_URL": "https://g.example"}, complete=True)
        self.assertIn("BEADS_SERVER_HOST is not set", str(caught.exception))
        self.assertIn("FLEET_SEARXNG_URL is not set", str(caught.exception))
        self.assertIn("leave it empty to turn it off", str(caught.exception))

    def test_credentials_in_git_urls_are_refused(self):
        for url in ("https://bot:secret@gitea.example/a/b.git", "https://bot@gitea.example/a/b.git",
                    "ssh://git:pw@gitea.example/a/b.git"):
            with self.subTest(url), self.assertRaisesRegex(ic.InstallConfigError, "no credentials"):
                ic.resolve({"FLEET_SKILLS_REPO": url})

    def test_the_environment_overrides_the_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write("FLEET_HOST=ops@a.example\nGITEA_URL=https://a.example\n")
            f.flush()
            merged = ic.load(Path(f.name), environ={"FLEET_HOST": "ops@b.example", "UNRELATED": "x"})
        self.assertEqual(merged["FLEET_HOST"], "ops@b.example")
        self.assertEqual(merged["GITEA_URL"], "https://a.example")

    def test_bad_values_say_what_to_use(self):
        cases = {
            "FLEET_HOST": ("box", "user@host"),
            "GITEA_URL": ("gitea.example", "http(s) URL"),
            "FLEET_CATALOG_OWNERS": ("a b", None),
            "FLEET_OPS_REPO": ("just-a-name", "owner/name"),
            "FLEET_SKILLS_REPO": ("not a url", None),
            "FLEET_DOCKER_HOST_IP": ("8.8.8.8", "docker0"),
            "BEADS_SERVER_HOST": ("bad_host!", "IPv4 address or hostname"),
        }
        for key, (value, hint) in cases.items():
            with self.subTest(key):
                with self.assertRaises(ic.InstallConfigError) as caught:
                    ic.resolve({key: value})
                if hint:
                    self.assertIn(hint, str(caught.exception))

    def test_required_keys_cannot_be_emptied_but_optional_features_can(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "GITEA_URL is required"):
            ic.resolve({"GITEA_URL": ""})
        merged = ic.resolve({"FLEET_SEARXNG_URL": "", "FLEET_SKILLS_REPO": "", "FLEET_BEELZE_TUNNEL_HOST": ""})
        self.assertEqual(merged["FLEET_SEARXNG_URL"], "")

    def test_inconsistent_topology_is_refused(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "workers could reach the beads server"):
            ic.resolve({"BEADS_SERVER_HOST": "172.17.0.1"})
        with self.assertRaisesRegex(ic.InstallConfigError, "a port the fleet itself binds"):
            ic.resolve({"FLEET_OPENCODE_BASE_URL": "http://172.17.0.1:8790/v1"})

    def test_browser_exposure_profiles(self):
        for values in ({"VAPULA_EXPOSURE": "proxy", "VAPULA_PUBLIC_ORIGIN": ""},
                       {"VAPULA_EXPOSURE": "proxy", "VAPULA_PUBLIC_ORIGIN": "http://ui.example"},
                       {"VAPULA_EXPOSURE": "local", "VAPULA_PUBLIC_ORIGIN": "https://ui.example"}):
            with self.subTest(values=values), self.assertRaises(ic.InstallConfigError):
                ic.resolve(values)
        proxy = ic.host_env(ic.resolve({"VAPULA_EXPOSURE": "proxy",
                                        "VAPULA_PUBLIC_ORIGIN": "https://ui.example"}))
        self.assertEqual(proxy["VAPULA_HOST"], "127.0.0.1")
        self.assertEqual(ic.host_env(ic.resolve({"VAPULA_EXPOSURE": "local"}))["VAPULA_HOST"], "127.0.0.1")
        legacy = {key: value for key, (value, _) in ic.KEYS.items()}
        self.assertEqual(ic.resolve(legacy, complete=True)["VAPULA_EXPOSURE"], "legacy-lan")
        with self.assertRaisesRegex(ic.InstallConfigError, "legacy-lan"):
            ic.resolve(legacy, complete=True, first_install=True)

    def test_git_urls_in_scp_and_url_form_are_accepted(self):
        for url in ("git@gitea.example:acme/skills.git", "https://gitea.example/acme/skills.git",
                    "ssh://git@gitea.example:2222/acme/skills.git"):
            with self.subTest(url):
                ic.resolve({"FLEET_SKILLS_REPO": url})


class RenderTests(unittest.TestCase):
    def test_host_env_derives_addresses_from_the_docker_bridge_and_drops_deploy_only_keys(self):
        env = ic.host_env(ic.resolve({"FLEET_DOCKER_HOST_IP": "172.31.0.1"}))
        self.assertNotIn("FLEET_HOST", env)
        self.assertEqual(env["FLEET_BROKER_LISTEN"], "172.31.0.1:8790")
        self.assertEqual(env["FLEET_BROKER_URL"], "http://172.31.0.1:8790")
        self.assertEqual(env["FLEET_BROKER_UPSTREAM"], "http://172.31.0.1:8787")
        self.assertEqual(env["FLEET_CATALOG_LISTEN"], "172.31.0.1:8792")
        self.assertEqual(env["FLEET_TEAM_MCP_HOST"], "172.31.0.1")
        self.assertEqual(env["FLEET_TEAM_MCP_URL"], "http://172.31.0.1:8801/team-mcp")

    def test_the_default_render_matches_what_the_units_already_set(self):
        # Shipping the defaults to devhost must change nothing its units run with.
        env = ic.host_env(ic.resolve({}))
        units = SRC / "systemd"
        for unit in ("vapula.service", "fleet-broker.service", "fleet-catalog.service",
                     "agent-fleet-scan.service", "agent-fleet-watchdog.service", "beads-dolt.service",
                     "agent-fleet-beelze-tunnel.service"):
            for line in (units / unit).read_text().splitlines():
                if line.startswith("Environment="):
                    key, _, value = line[len("Environment="):].partition("=")
                    if key in env:
                        with self.subTest(unit=unit, key=key):
                            self.assertEqual(env[key], value)

    def test_the_cli_renders_and_reports_errors(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write("FLEET_DOCKER_HOST_IP=172.31.0.1\n")
            f.flush()
            ok = subprocess.run([sys.executable, "-m", "fleet.install_config", "render", f.name],
                                cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("FLEET_BROKER_LISTEN=172.31.0.1:8790\n", ok.stdout)
            shell = subprocess.run([sys.executable, "-m", "fleet.install_config", "shell", f.name],
                                   cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
            self.assertIn("FLEET_HOST=yalt@192.168.1.154\n", shell.stdout)
        bad = subprocess.run([sys.executable, "-m", "fleet.install_config", "render", "/nonexistent", "--required"],
                             cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(bad.returncode, 1)
        self.assertIn("install config: /nonexistent does not exist", bad.stderr)

    def test_explicit_legacy_config_upgrade_passes_but_first_install_refuses_it(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write("".join(f"{key}={value}\n" for key, (value, _) in ic.KEYS.items()))
            f.flush()
            command = [sys.executable, "-m", "fleet.install_config", "render", f.name, "--required"]
            upgrade = subprocess.run(command, cwd=SRC, capture_output=True, text=True)
            self.assertEqual(upgrade.returncode, 0, upgrade.stderr)
            self.assertIn("VAPULA_HOST=0.0.0.0", upgrade.stdout)
            first = subprocess.run([*command, "--first-install"], cwd=SRC, capture_output=True, text=True)
            self.assertEqual(first.returncode, 1)
            self.assertIn("legacy-lan is for existing installs only", first.stderr)


class CheckHostTests(unittest.TestCase):
    def env(self, **values):
        return ic.host_env(ic.resolve(values))

    def test_a_matching_host_passes(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "beads-server").mkdir()
            problems = ic.check_host(self.env(BEADS_SERVER_HOST="10.0.0.5"), home=home,
                                     addresses={"docker0": {"172.17.0.1"}, "eth0": {"10.0.0.5"}})
        self.assertEqual(problems, [])

    def test_a_docker_bridge_on_another_address_is_named(self):
        with tempfile.TemporaryDirectory() as home:
            problems = ic.check_host(self.env(), home=home, addresses={"docker0": {"172.18.0.1"}})
        self.assertEqual(len(problems), 1)
        self.assertIn("docker0 has 172.18.0.1", problems[0])

    def test_a_beads_address_this_host_lacks_is_named_only_when_it_runs_the_server(self):
        addresses = {"docker0": {"172.17.0.1"}, "eth0": {"10.0.0.9"}}
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(ic.check_host(self.env(BEADS_SERVER_HOST="10.0.0.5"), home=home,
                                           addresses=addresses), [])
            (Path(home) / "beads-server").mkdir()
            problems = ic.check_host(self.env(BEADS_SERVER_HOST="10.0.0.5"), home=home, addresses=addresses)
        self.assertEqual(len(problems), 1)
        self.assertIn("BEADS_SERVER_HOST=10.0.0.5 is not an address of this host", problems[0])


class ExampleTests(unittest.TestCase):
    def test_the_example_names_every_key_and_is_valid(self):
        values = ic.parse((SRC / "install.env.example").read_text())
        self.assertEqual(set(values), set(ic.KEYS))
        ic.resolve(values)


if __name__ == "__main__":
    unittest.main()
