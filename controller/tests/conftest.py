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
ci-box and devhost, and short enough for the AF_UNIX socket paths tests make.
TMPDIR is exported, so deploy.sh, git and xdist workers use the same root,
and the root goes when the run ends, with anything a test leaked into it.
"""

import functools
import os
import shutil
import tempfile
import unittest

import pytest

import git_quiet  # noqa: F401  (importing turns off git auto-maintenance, see git_quiet.py)
from vapula.store import Store

_RUN_TMP = None


def pytest_configure(config):
    global _RUN_TMP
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
