"""Let sandboxed test runs place their writable state outside the checkout."""

import os
import shutil
import tempfile
import uuid
from pathlib import Path

import pytest


_TEST_DIR = pytest.StashKey[Path]()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config):
    configured = os.environ.get("TRIO_TEST_TMPDIR")
    if not configured:
        yield
        return

    root = Path(configured).resolve() / f"pytest-trio-{uuid.uuid4().hex[:8]}"
    # On Windows inherit the selected directory's ACL for restricted test processes.
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700, parents=True)
    early_config.stash[_TEST_DIR] = root
    for plugin in ("cacheprovider", "stepwise"):
        early_config.pluginmanager.set_blocked(plugin)

    env = pytest.MonkeyPatch()
    for name in ("TMP", "TEMP", "TMPDIR"):
        env.setenv(name, str(root))
    env.setattr(tempfile, "tempdir", str(root))
    early_config.add_cleanup(lambda: shutil.rmtree(root, ignore_errors=True))
    early_config.add_cleanup(env.undo)
    yield


@pytest.fixture
def tmp_path(request):
    if _TEST_DIR not in request.config.stash:
        return request.getfixturevalue("tmp_path")
    path = request.config.stash[_TEST_DIR] / uuid.uuid4().hex[:8]
    path.mkdir()
    return path
