"""Keep unit tests away from the host's real docker daemon and credential broker.

Scanner and Vapula flows stop workers through ``isolation.stop_worker``
(``docker rm --force``) and revoke grants over the broker's admin socket. A
test that forgets to patch either would act on the developer's real host, so
test modules that drive those flows call ``install``:

* ``isolation.stop_worker`` and ``opencode_docker._remove_container`` become
  no-ops that report the container gone, which is what a stop of a
  never-started fixture container amounts to;
* ``worker_transcript.save`` reports the container gone too, so a stop saves
  no transcript into the developer's real state directory;
* ``isolation.DOCKER`` points at a path that cannot exist, so any other docker
  call fails loudly instead of reaching the daemon;
* ``agent_slots.running`` counts no jobs, so no test reads the developer's real
  view registry or Vapula store;
* ``broker_client.SOCKET`` points at a missing socket, so a default broker call
  is ``BrokerUnavailable`` on every host, exactly as on a host without one.

Tests that patch these themselves still win: their patch nests inside this one.
Tests that deliberately use real docker (test_recovery, test_fleet_isolation,
the env-gated OpenCode image tests) do not call ``install``.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from collections import Counter

from fleet import agent_slots, broker_client, isolation, opencode_docker, worker_transcript

FORBIDDEN_DOCKER = "/nonexistent/fleet-unit-tests-must-not-run-docker"
FORBIDDEN_BROKER_SOCKET = Path("/nonexistent/fleet-unit-tests-must-not-reach-the-broker.sock")


def _stopped(container):
    """Stand-in for the real stops: the fixture container is gone."""
    return None


def _no_transcript(root, container, **_kwargs):
    """Stand-in for a transcript save: the fixture container has no log."""
    return None


def install(add_cleanup) -> None:
    """Apply the guard; *add_cleanup* is unittest.addModuleCleanup or self.addCleanup."""
    for patcher in (patch.object(isolation, "stop_worker", _stopped),
                    patch.object(opencode_docker, "_remove_container", _stopped),
                    patch.object(worker_transcript, "save", _no_transcript),
                    patch.object(isolation, "DOCKER", FORBIDDEN_DOCKER),
                    patch.object(broker_client, "SOCKET", FORBIDDEN_BROKER_SOCKET),
                    patch.object(agent_slots, "running", lambda db=None: Counter())):
        patcher.start()
        add_cleanup(patcher.stop)


def active() -> bool:
    """Whether the guard currently shields the host."""
    return (isolation.DOCKER == FORBIDDEN_DOCKER and not os.path.exists(isolation.DOCKER)
            and broker_client.SOCKET == FORBIDDEN_BROKER_SOCKET
            and isolation.stop_worker is _stopped
            and opencode_docker._remove_container is _stopped
            and worker_transcript.save is _no_transcript)
