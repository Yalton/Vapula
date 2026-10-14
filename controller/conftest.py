"""pytest glue for the unittest suite (CI runs it under pytest-xdist).

pytest calls setUpModule and tearDownModule but never runs the cleanups a
module registers with unittest.addModuleCleanup, so a module-level patch
(fleet_test_guard.install) would leak into every later module in the same
worker. Run them when each module finishes, as unittest does.

Test stores also skip SQLite's fsync on commit: on ci-box's slow disk the
suite otherwise spends most of its time waiting for the journal. Only the
throwaway test databases are affected; plain unittest runs keep the default.
"""

import functools
import unittest

import pytest

import git_quiet  # noqa: F401  (importing turns off git auto-maintenance, see git_quiet.py)
from messenger.store import Store


@pytest.fixture(autouse=True, scope="module")
def _unittest_module_cleanups():
    yield
    unittest.case.doModuleCleanups()


@pytest.fixture(autouse=True, scope="session")
def _test_stores_skip_fsync():
    connect = Store._connect

    @functools.wraps(connect)  # test_messenger_store unwraps it to check the production setting
    def without_fsync(self):
        db = connect(self)
        db.execute("PRAGMA synchronous=OFF")
        return db

    Store._connect = without_fsync
    yield
    Store._connect = connect
