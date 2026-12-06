"""pytest glue for the unittest suite (CI runs it under pytest-xdist).

pytest calls setUpModule and tearDownModule but never runs the cleanups a
module registers with unittest.addModuleCleanup, so a module-level patch
(fleet_test_guard.install) would leak into every later module in the same
worker. Run them when each module finishes, as unittest does.

Test stores also skip SQLite's fsync on commit: on ci-box's slow disk the
suite otherwise spends most of its time waiting for the journal. Only the
throwaway test databases are affected; plain unittest runs keep the default.

Temporary files go under one run directory in /var/tmp unless TMPDIR, TEMP
or TMP is already set. /tmp on the workstation is a tmpfs with a per-user
quota that other agents' clones keep near full, and a run that hit it failed
with truncated tar files (vap-8lfs). /var/tmp is disk-backed there and on
ci-box and ctrlhost, and short enough for the AF_UNIX socket paths tests make.
TMPDIR is exported, so deploy.sh, git and xdist workers use the same root,
and the root goes when the run ends, with anything a test leaked into it.

Under `--dist loadgroup` each module is one group, so it runs on one worker as
`--dist loadfile` would, except the modules in SPLIT_MODULES: their tests go
to whichever worker is free. test_deploy.py alone takes most of a loadfile
run's wall time on one worker while the others sit idle (vap-p69s). A module
belongs here only if its tests share no module- or class-level state: no
setUpModule, setUpClass or module-level patch.

The client tools in bin/ read ~/.config/vapula/client.env, which on the
owner's machine holds real hosts. VAPULA_CLIENT_CONFIG points every run at a
file that does not exist; a test that wants one writes its own and sets it.
"""

import functools
import os
import shutil
import tempfile
import unittest

# The host's units always load the install configuration, which sets the
# Gitea URL, local model endpoint, and local model (there are no built-in ones);
# tests start from the same place. A test about their absence removes them.
os.environ.setdefault("FLEET_OPENCODE_BASE_URL", "http://models.test:8080/v1")
os.environ.setdefault("FLEET_OPENCODE_MODEL", "test-local-model")
os.environ.setdefault("GITEA_URL", "https://gitea.test")

import pytest  # noqa: E402

import git_quiet  # noqa: F401,E402  (importing turns off git auto-maintenance, see git_quiet.py)
from vapula.store import Store  # noqa: E402

_RUN_TMP = None

# Module file names whose tests --dist loadgroup may spread across workers.
SPLIT_MODULES = frozenset({"test_deploy.py"})


@pytest.hookimpl(tryfirst=True)  # before xdist reads the marks to name the groups
def pytest_collection_modifyitems(config, items):
    # On an xdist worker --dist reads "no"; xdist keeps the choice here.
    if not getattr(config.option, "loadgroup", False):
        return
    for item in items:
        if item.path.name not in SPLIT_MODULES and not any(item.iter_markers("xdist_group")):
            item.add_marker(pytest.mark.xdist_group(item.nodeid.split("::", 1)[0]))


CLIENT_CONFIG = "/nonexistent/vapula-tests/client.env"


def pytest_configure(config):
    global _RUN_TMP
    os.environ["VAPULA_CLIENT_CONFIG"] = CLIENT_CONFIG  # Inherited by every script a test runs.
    if any(os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")) or not os.access("/var/tmp", os.W_OK):
        return
    _RUN_TMP = tempfile.mkdtemp(prefix="vapula-tests-", dir="/var/tmp")
    os.environ["TMPDIR"] = _RUN_TMP
    tempfile.tempdir = None  # gettempdir() caches its first answer


def pytest_unconfigure(config):
    if _RUN_TMP is not None:
        shutil.rmtree(_RUN_TMP, ignore_errors=True)


@pytest.fixture(autouse=True, scope="module")
def _unittest_module_cleanups():
    yield
    unittest.case.doModuleCleanups()


@pytest.fixture(autouse=True, scope="session")
def _no_real_vapula_token():
    """The scanner reports to Vapula with ~/agent-fleet/vapula-token; no test may reach the real one.
    A test that wants a token patches TOKEN_FILE itself, inside this patch."""
    from pathlib import Path
    from unittest.mock import patch
    from fleet import vapula_client
    with patch.object(vapula_client, "TOKEN_FILE", Path("/nonexistent/vapula-tests/vapula-token")):
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_verify_environment(tmp_path_factory):
    """No test prepares a repository's verify environment (fleet/verify_env.py) under the real
    home: every checkout counts as one without an origin. tests/test_verify_env.py patches
    repo_key back for itself."""
    from unittest.mock import patch
    from fleet import verify_env
    with patch.object(verify_env, "repo_key", lambda workspace: None), \
            patch.object(verify_env, "prepare_allowance", lambda repo: 0), \
            patch.object(verify_env, "ENV_ROOT", tmp_path_factory.mktemp("verify-env")):
        yield


@pytest.fixture(autouse=True, scope="session")
def _test_stores_skip_fsync():
    connect = Store._connect

    @functools.wraps(connect)  # test_vapula_store unwraps it to check the production setting
    def without_fsync(self):
        db = connect(self)
        db.execute("PRAGMA synchronous=OFF")
        return db

    Store._connect = without_fsync
    yield
    Store._connect = connect
