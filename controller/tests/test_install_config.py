"""fleet.install_config: parse, validate, render, and check against the host."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from fleet import install_config as ic

SRC = Path(__file__).resolve().parents[1]
# A value for every key an install must choose (and the optional shared beads
# server); nothing in the code supplies one.
REQUIRED = {"FLEET_HOST": "ops@fleet.example", "GITEA_URL": "https://gitea.example",
            "FLEET_CATALOG_OWNERS": "acme", "FLEET_OPS_REPO": "acme-bot/fleet-ops",
            "BEADS_BACKUP_GIT_URL": "git@gitea.example:acme/beads-backup.git",
            "FLEET_OPENCODE_BASE_URL": "http://models.example:8080/v1", "FLEET_OPENCODE_MODEL": "example-model",
            "BEADS_SERVER_HOST": "10.0.0.5"}
REQUIRED_TEXT = "".join(f"{key}={value}\n" for key, value in REQUIRED.items())


def resolve(values=None, **kwargs):
    return ic.resolve({**REQUIRED, **(values or {})}, **kwargs)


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
    def test_no_file_is_refused_naming_the_file_and_every_required_key(self):
        with self.assertRaises(ic.InstallConfigError) as caught:
            ic.load(Path("/nonexistent/install.env"), environ={})
        message = str(caught.exception)
        self.assertIn("/nonexistent/install.env does not exist", message)
        for key in ic.REQUIRED:
            self.assertIn(f"{key} is not set in /nonexistent/install.env", message)

    def test_a_missing_required_key_is_refused_with_its_name_and_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write("".join(f"{k}={v}\n" for k, v in REQUIRED.items() if k != "GITEA_URL"))
            f.flush()
            with self.assertRaises(ic.InstallConfigError) as caught:
                ic.load(Path(f.name), environ={})
        self.assertEqual(str(caught.exception),
                         f"GITEA_URL is not set in {f.name} (Gitea base URL); every install must set it")

    def test_neutral_defaults_fill_the_rest(self):
        merged = resolve()
        self.assertEqual(merged["FLEET_DOCKER_HOST_IP"], "172.17.0.1")
        self.assertEqual(merged["VAPULA_EXPOSURE"], "local")
        for key in ("FLEET_SKILLS_REPO", "FLEET_SEARXNG_URL", "FLEET_BEELZE_TUNNEL_HOST", "FLEET_BROKER_UPSTREAM",
                    "VAPULA_PUBLIC_ORIGIN"):
            self.assertEqual(merged[key], "", key)

    def test_no_default_names_an_owner_address(self):
        for key, (default, _) in ic.KEYS.items():
            with self.subTest(key):
                self.assertNotRegex(default or "", r"192\.168\.|example|\byalt\b|vapula-bot")

    def test_a_required_file_that_is_missing_names_the_example(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "install.env.example"):
            ic.load(Path("/nonexistent/install.env"), required=True, environ={})

    def test_only_the_three_deploy_variables_come_from_the_environment(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write(REQUIRED_TEXT + "FLEET_SKILLS_REPO=git@gitea.example:acme/skills.git\n")
            f.flush()
            merged = ic.load(Path(f.name),
                             environ={"GITEA_URL": "https://elsewhere.example", "FLEET_SKILLS_REPO": ""})
            self.assertEqual(merged["GITEA_URL"], "https://gitea.example")
            self.assertEqual(merged["FLEET_SKILLS_REPO"], "")
            with self.assertRaisesRegex(ic.InstallConfigError, "FLEET_SKILLS_REPO in the environment"):
                ic.load(Path(f.name), environ={"FLEET_SKILLS_REPO": "/srv/x;touch /tmp/p"})

    def test_a_complete_configuration_names_every_missing_key(self):
        with self.assertRaises(ic.InstallConfigError) as caught:
            ic.resolve({"GITEA_URL": "https://g.example"}, complete=True)
        self.assertIn("BEADS_SERVER_HOST is not set", str(caught.exception))
        self.assertIn("FLEET_DOCKER_HOST_IP is not set", str(caught.exception))
        self.assertIn("FLEET_SEARXNG_URL is not set", str(caught.exception))
        self.assertIn("leave it empty to turn it off", str(caught.exception))

    def test_credentials_in_git_urls_are_refused(self):
        for url in ("https://bot:secret@gitea.example/a/b.git", "https://bot@gitea.example/a/b.git",
                    "ssh://git:pw@gitea.example/a/b.git"):
            with self.subTest(url), self.assertRaisesRegex(ic.InstallConfigError, "no credentials"):
                resolve({"FLEET_SKILLS_REPO": url})

    def test_the_environment_overrides_the_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write(REQUIRED_TEXT.replace("ops@fleet.example", "ops@a.example")
                    .replace("https://gitea.example", "https://a.example"))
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
            "FLEET_DOCKER_PRUNE_BUILD_CACHE": ("no", "must be yes, or empty"),
            "FLEET_ANTIGRAVITY_QUOTA_MODELS": ("Flash; rm", "lowercase model names"),
        }
        for key, (value, hint) in cases.items():
            with self.subTest(key):
                with self.assertRaises(ic.InstallConfigError) as caught:
                    resolve({key: value})
                if hint:
                    self.assertIn(hint, str(caught.exception))

    def test_the_antigravity_quota_models_take_a_comma_list(self):
        self.assertEqual(resolve({"FLEET_ANTIGRAVITY_QUOTA_MODELS": "flash,gemini-3.8"})
                         ["FLEET_ANTIGRAVITY_QUOTA_MODELS"], "flash,gemini-3.8")
        self.assertEqual(resolve({"FLEET_ANTIGRAVITY_QUOTA_MODELS": ""})["FLEET_ANTIGRAVITY_QUOTA_MODELS"], "")

    def test_required_keys_cannot_be_emptied_but_optional_features_can(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "GITEA_URL is empty; every install must set it"):
            resolve({"GITEA_URL": ""})
        merged = resolve({"FLEET_SEARXNG_URL": "", "FLEET_SKILLS_REPO": "", "FLEET_BEELZE_TUNNEL_HOST": ""})
        self.assertEqual(merged["FLEET_SEARXNG_URL"], "")

    def test_no_shared_beads_server_leaves_both_beads_keys_empty(self):
        values = {key: value for key, value in REQUIRED.items()
                  if key not in ("BEADS_SERVER_HOST", "BEADS_BACKUP_GIT_URL")}
        for given in ({}, {"BEADS_SERVER_HOST": "", "BEADS_BACKUP_GIT_URL": ""}):
            with self.subTest(given=given):
                merged = ic.resolve({**values, **given})
                self.assertEqual((merged["BEADS_SERVER_HOST"], merged["BEADS_BACKUP_GIT_URL"]), ("", ""))
        self.assertEqual(ic.resolve({**values, "BEADS_SERVER_HOST": "10.0.0.5", "BEADS_BACKUP_GIT_URL": ""})
                         ["BEADS_SERVER_HOST"], "10.0.0.5")

    def test_a_backup_url_without_a_beads_server_is_refused(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "BEADS_BACKUP_GIT_URL is set but BEADS_SERVER_HOST "
                                                           "is empty: there is no shared beads server"):
            resolve({"BEADS_SERVER_HOST": ""})

    def test_set_beads_values_are_still_validated(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "BEADS_BACKUP_GIT_URL=not a url: must be a git URL"):
            ic.resolve({**REQUIRED, "BEADS_BACKUP_GIT_URL": "not a url"})
        self.assertEqual(resolve({"BEADS_BACKUP_GIT_URL": "/srv/beads-backup.git"})["BEADS_BACKUP_GIT_URL"],
                         "/srv/beads-backup.git")

    def test_inconsistent_topology_is_refused(self):
        with self.assertRaisesRegex(ic.InstallConfigError, "workers could reach the beads server"):
            resolve({"BEADS_SERVER_HOST": "172.17.0.1"})
        with self.assertRaisesRegex(ic.InstallConfigError, "a port the fleet itself binds"):
            resolve({"FLEET_OPENCODE_BASE_URL": "http://172.17.0.1:8790/v1"})

    def test_browser_exposure_profiles(self):
        for values in ({"VAPULA_EXPOSURE": "proxy", "VAPULA_PUBLIC_ORIGIN": ""},
                       {"VAPULA_EXPOSURE": "proxy", "VAPULA_PUBLIC_ORIGIN": "http://ui.example"},
                       {"VAPULA_EXPOSURE": "local", "VAPULA_PUBLIC_ORIGIN": "https://ui.example"}):
            with self.subTest(values=values), self.assertRaises(ic.InstallConfigError):
                resolve(values)
        proxy = ic.host_env(resolve({"VAPULA_EXPOSURE": "proxy",
                                     "VAPULA_PUBLIC_ORIGIN": "https://ui.example"}))
        self.assertEqual(proxy["VAPULA_HOST"], "127.0.0.1")
        self.assertEqual(ic.host_env(resolve({"VAPULA_EXPOSURE": "local"}))["VAPULA_HOST"], "127.0.0.1")
        legacy = {**{key: value or "" for key, (value, _) in ic.KEYS.items()}, **REQUIRED,
                  "VAPULA_EXPOSURE": "legacy-lan"}
        self.assertEqual(ic.resolve(legacy, complete=True)["VAPULA_EXPOSURE"], "legacy-lan")
        with self.assertRaisesRegex(ic.InstallConfigError, "legacy-lan"):
            ic.resolve(legacy, complete=True, first_install=True)

    def test_git_urls_in_scp_and_url_form_are_accepted(self):
        for url in ("git@gitea.example:acme/skills.git", "https://gitea.example/acme/skills.git",
                    "ssh://git@gitea.example:2222/acme/skills.git"):
            with self.subTest(url):
                resolve({"FLEET_SKILLS_REPO": url})


class RenderTests(unittest.TestCase):
    def test_host_env_derives_addresses_from_the_docker_bridge_and_drops_deploy_only_keys(self):
        env = ic.host_env(resolve({"FLEET_DOCKER_HOST_IP": "172.31.0.1"}))
        self.assertNotIn("FLEET_HOST", env)
        self.assertEqual(env["FLEET_BROKER_LISTEN"], "172.31.0.1:8790")
        self.assertEqual(env["FLEET_BROKER_URL"], "http://172.31.0.1:8790")
        self.assertEqual(env["FLEET_BROKER_UPSTREAM"], "http://172.31.0.1:8787")
        self.assertEqual(env["FLEET_CATALOG_LISTEN"], "172.31.0.1:8792")
        self.assertEqual(env["FLEET_TEAM_MCP_HOST"], "172.31.0.1")
        self.assertEqual(env["FLEET_TEAM_MCP_URL"], "http://172.31.0.1:8801/team-mcp")

    def test_the_build_cache_prune_is_off_by_default_and_reaches_deploy_sh_only(self):
        self.assertEqual(resolve()["FLEET_DOCKER_PRUNE_BUILD_CACHE"], "")
        env = ic.host_env(resolve({"FLEET_DOCKER_PRUNE_BUILD_CACHE": "yes"}))
        self.assertNotIn("FLEET_DOCKER_PRUNE_BUILD_CACHE", env)
        for value in ("yes", ""):
            with self.subTest(value=value), tempfile.NamedTemporaryFile("w", suffix=".env") as f:
                f.write(REQUIRED_TEXT + (f"FLEET_DOCKER_PRUNE_BUILD_CACHE={value}\n" if value else ""))
                f.flush()
                shell = subprocess.run([sys.executable, "-m", "fleet.install_config", "shell", f.name],
                                       cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
                self.assertEqual(shell.returncode, 0, shell.stderr)
                # Always printed, so deploy.sh (set -u) can read it unset.
                self.assertIn(f"FLEET_DOCKER_PRUNE_BUILD_CACHE={value or chr(39) * 2}\n", shell.stdout)
                render = subprocess.run([sys.executable, "-m", "fleet.install_config", "render", f.name],
                                        cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
                self.assertNotIn("FLEET_DOCKER_PRUNE_BUILD_CACHE", render.stdout)

    def test_the_neutral_defaults_match_what_the_units_already_set(self):
        # A unit's own Environment= fallback is the same neutral value install.env would give.
        env = ic.host_env(resolve())
        required = set(REQUIRED)
        units = SRC / "systemd"
        for unit in ("vapula.service", "fleet-broker.service", "fleet-catalog.service",
                     "agent-fleet-scan.service", "agent-fleet-watchdog.service", "beads-dolt.service",
                     "agent-fleet-beelze-tunnel.service"):
            for line in (units / unit).read_text().splitlines():
                if line.startswith("Environment="):
                    key, _, value = line[len("Environment="):].partition("=")
                    with self.subTest(unit=unit, key=key):
                        if key in required:  # only a fail-safe loopback fallback
                            self.assertEqual(value, "127.0.0.1")
                        elif key in env:
                            self.assertEqual(env[key], value)

    def test_the_cli_renders_and_reports_errors(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write(REQUIRED_TEXT + "FLEET_DOCKER_HOST_IP=172.31.0.1\n")
            f.flush()
            ok = subprocess.run([sys.executable, "-m", "fleet.install_config", "render", f.name],
                                cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("FLEET_BROKER_LISTEN=172.31.0.1:8790\n", ok.stdout)
            shell = subprocess.run([sys.executable, "-m", "fleet.install_config", "shell", f.name],
                                   cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
            self.assertIn("FLEET_HOST=ops@fleet.example\n", shell.stdout)
        bad = subprocess.run([sys.executable, "-m", "fleet.install_config", "render", "/nonexistent", "--required"],
                             cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(bad.returncode, 1)
        self.assertIn("install config: /nonexistent does not exist", bad.stderr)

    def test_explicit_legacy_config_upgrade_passes_but_first_install_refuses_it(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            values = {**{key: value or "" for key, (value, _) in ic.KEYS.items()}, **REQUIRED,
                      "VAPULA_EXPOSURE": "legacy-lan"}
            f.write("".join(f"{key}={value}\n" for key, value in values.items()))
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
        return ic.host_env(resolve(values))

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

    def test_no_beads_server_host_passes_even_with_a_server_directory(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "beads-server").mkdir()
            problems = ic.check_host(self.env(BEADS_SERVER_HOST="", BEADS_BACKUP_GIT_URL=""), home=home,
                                     addresses={"docker0": {"172.17.0.1"}})
        self.assertEqual(problems, [])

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
    def example(self):
        return ic.parse((SRC / "install.env.example").read_text())

    def test_the_example_names_every_key_and_leaves_only_the_required_ones_to_fill(self):
        values = self.example()
        self.assertEqual(set(values), set(ic.KEYS))
        self.assertEqual({key for key, value in values.items() if not value} - ic.OPTIONAL, set(ic.REQUIRED))
        self.assertEqual(values["VAPULA_EXPOSURE"], "local")
        for key in ic.OPTIONAL:
            self.assertEqual(values[key], "", key)

    def test_the_unfilled_example_is_refused_naming_each_required_key(self):
        with self.assertRaises(ic.InstallConfigError) as caught:
            ic.resolve(self.example(), complete=True, first_install=True)
        for key in ic.REQUIRED:
            self.assertIn(f"{key} is empty", str(caught.exception))

    def test_the_filled_example_passes_a_first_install(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write("".join(f"{key}={REQUIRED.get(key, value)}\n" for key, value in self.example().items()))
            f.flush()
            result = subprocess.run([sys.executable, "-m", "fleet.install_config", "render", f.name,
                                     "--required", "--first-install"],
                                    cwd=SRC, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("VAPULA_HOST=127.0.0.1\n", result.stdout)


class LocationTests(unittest.TestCase):
    def test_the_named_file_wins(self):
        self.assertEqual(ic.default_path({"FLEET_INSTALL_CONFIG": "/x/named.env"}, home="/h"), Path("/x/named.env"))

    def test_a_clean_tree_finds_the_operator_file(self):
        with tempfile.TemporaryDirectory() as home, \
                unittest.mock.patch.object(ic, "checkout_path", return_value=Path(home) / "absent/install.env"):
            operator = Path(home) / ".config/agent-fleet/deploy.env"
            operator.parent.mkdir(parents=True)
            operator.write_text(REQUIRED_TEXT)
            self.assertEqual(ic.default_path({}, home=home), operator)
            env = {"PATH": "/usr/bin:/bin", "HOME": home}
            found = subprocess.run([sys.executable, "-m", "fleet.install_config", "path"],
                                   cwd=SRC, capture_output=True, text=True, env=env)
            if not (SRC / "install.env").exists():  # a developer's own copy would win, as it should
                self.assertEqual(found.stdout.strip(), str(operator))
                shell = subprocess.run([sys.executable, "-m", "fleet.install_config", "shell"],
                                       cwd=SRC, capture_output=True, text=True, env=env)
                self.assertEqual(shell.returncode, 0, shell.stderr)
                self.assertIn("FLEET_HOST=ops@fleet.example\n", shell.stdout)

    def test_a_checkout_file_comes_before_the_operator_file(self):
        with tempfile.TemporaryDirectory() as home:
            checkout = Path(home) / "install.env"
            checkout.write_text("")
            with unittest.mock.patch.object(ic, "checkout_path", return_value=checkout):
                self.assertEqual(ic.default_path({}, home=home), checkout)


if __name__ == "__main__":
    unittest.main()
