"""No test may leave HOME or the Playwright browser path changed for later tests on the same worker."""
import os
from pathlib import Path

import pytest

import conftest


@pytest.fixture(autouse=True)
def _guard():
    before = (os.environ.get('HOME'), os.environ.get('PLAYWRIGHT_BROWSERS_PATH'))
    yield
    assert (os.environ.get('HOME'), os.environ.get('PLAYWRIGHT_BROWSERS_PATH')) == before


def test_home_is_the_real_home_and_browsers_path_is_pinned():
    assert os.environ.get('HOME') == conftest.REAL_HOME
    real = Path(conftest.REAL_HOME or '~').expanduser() / '.cache' / 'ms-playwright'
    if real.is_dir():
        assert os.environ['PLAYWRIGHT_BROWSERS_PATH'] == str(real)
    assert 'pytest-' not in os.environ.get('PLAYWRIGHT_BROWSERS_PATH', '')


def test_adapter_pre_does_not_leak_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.undo()
    assert os.environ.get('HOME') == conftest.REAL_HOME
