"""controller/scripts/catalog-env.sh, the catalog settings deploy.sh writes (vap-y6sk)."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "controller" / "scripts" / "catalog-env.sh"


BRIDGE = "172.17.0.1"


def run(owners: str, listen: str, bridge: str = BRIDGE) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), owners, listen, bridge], env={"PATH": os.environ["PATH"]},
                          capture_output=True, text=True, check=True)


def test_a_bridge_address_and_the_owners_are_written():
    out = run(" alice, acme  bob,", "172.17.0.1:8794")
    assert out.stdout == "VAPULA_CATALOG_LISTEN=172.17.0.1:8794\nVAPULA_CATALOG_OWNERS=alice,acme,bob\n"


@pytest.mark.parametrize("listen", ["127.0.0.1:8794", "[::1]:8794", "172.17.0.1:1"])
def test_loopback_and_the_docker_range_are_accepted(listen):
    assert run("alice", listen).stdout.startswith(f"VAPULA_CATALOG_LISTEN={listen}\n")


def test_a_trailing_comment_and_quotes_are_dropped():
    out = run('"alice,bob"  # the owner and the org', "'172.17.0.1:8794' # docker0")
    assert out.stdout == "VAPULA_CATALOG_LISTEN=172.17.0.1:8794\nVAPULA_CATALOG_OWNERS=alice,bob\n"


@pytest.mark.parametrize("listen", ["192.0.2.10:8794", "10.0.0.1:8794", "0.0.0.0:8794", "[::]:8794", ":8794",
                                    "0:8794", "localhost:8794", "172.18.0.1:8794", "docker0:8794",
                                    "172.17.0.1", "172.17.0.1:99999", "172.17.0.1.5:8794", "172.17.0.1:8794;x"])
def test_any_other_address_turns_the_catalog_off_without_failing(listen):
    out = run("alice", listen)  # check=True: never a failing exit
    assert out.stdout == ""
    assert "catalog off" in out.stderr


@pytest.mark.parametrize("owners", ["alice;rm", "al$(x)ice", ""])
def test_bad_or_missing_owners_turn_the_catalog_off_without_failing(owners):
    out = run(owners, "172.17.0.1:8794")
    assert out.stdout == ""
    assert "catalog off" in out.stderr


def test_off_is_off():
    out = run("alice", "off")
    assert out.stdout == "" and "VAPULA_CATALOG_LISTEN=off" in out.stderr


def test_without_a_bridge_only_loopback_is_accepted():
    assert run("alice", "172.17.0.1:8794", bridge="").stdout == ""
    assert run("alice", "127.0.0.1:8794", bridge="").stdout.startswith("VAPULA_CATALOG_LISTEN=127.0.0.1:8794\n")
