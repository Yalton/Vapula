"""pytest glue for the unittest suite (CI runs it under pytest-xdist).

pytest calls setUpModule and tearDownModule but never runs the cleanups a
module registers with unittest.addModuleCleanup, so a module-level patch
(fleet_test_guard.install) would leak into every later module in the same
worker. Run them when each module finishes, as unittest does.
"""

import unittest

import pytest


@pytest.fixture(autouse=True, scope="module")
def _unittest_module_cleanups():
    yield
    unittest.case.doModuleCleanups()
