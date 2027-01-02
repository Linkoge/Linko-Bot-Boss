"""Smoke suite: python -m pytest -q -m smoke. Contract: README.md."""
import gc
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

# Smoke (344 tests, 4-core host, cold bytecode cache) takes about 47-51s of CPU: ~60s of wall time at load 3, but
# 95-140s at load 10-17, because it runs in one process and shares the CPUs with whatever else the host does.
# Going over only prints a warning (the application records it with the result): a slow host is not a code problem. A stuck
# run is stopped by the application's timeout (SMOKE_SECONDS in ai_manager/core.py).
SMOKE_BUDGET_SECONDS = 60
# Test databases are disposable: no fsync per commit (ai_manager/db.py synchronous()). With the temporary directory on a
# real disk instead of tmpfs, fsync alone took smoke from ~38s to ~80s. Set here so server subprocesses inherit it.
os.environ.setdefault('AI_MANAGER_SQLITE_SYNCHRONOUS', 'OFF')
# The same for files written in this process: no test loses power, and one fsync takes ~10 ms or more on a loaded disk (smoke
# makes ~250). A wrong descriptor still fails. Tests of a failing fsync patch it themselves (tests/test_wiki_saves.py).
os.fsync = lambda fd: os.fstat(fd) and None
# Fewer passes of the garbage collector over the thousands of objects pytest keeps: ~8% of the suite's CPU time.
gc.set_threshold(200_000, 20, 100)
# Test passwords protect nothing: minimal argon2 parameters (ai_manager/auth.py password_hasher()) instead of ~85 ms of
# CPU and 64 MiB per hash, the suite's largest fixed cost after fsync and the part that slows most on a loaded host.
os.environ.setdefault('AI_MANAGER_TEST_WEAK_PASSWORD_HASH', '1')
os.environ.setdefault('AI_MANAGER_DEPLOY_SELF_HEAL', '0')  # tests never install real user units
# Never the machine's real root host helper (ai_manager/host_helper.py): once the owner installed it, its socket would
# extend every test's manager tool and reach root. tests/test_host_helper.py points these at its own fake server.
os.environ['AI_MANAGER_HOST_HELPER_SOCKET'] = '/nonexistent/linko-host-helper/helper.sock'
os.environ['AI_MANAGER_HOST_HELPER_DIR'] = '/nonexistent/linko-host-helper'
# Nor its real root cloud approver (ai_manager/cloud_access.py): tests/test_cloud_access.py starts its own.
os.environ['AI_MANAGER_CLOUD_APPROVER_SOCKET'] = '/nonexistent/linko-cloud-approver/approver.sock'
os.environ['AI_MANAGER_CLOUD_APPROVER_DIR'] = '/nonexistent/linko-cloud-approver'
os.environ['AI_MANAGER_CLOUD_UPDATER_SOCKET'] = '/nonexistent/linko-cloud-update/update.sock'
# Nor any real Claude session log (ai_manager/usage_recovery.py): the usage tests write their own.
os.environ['AI_MANAGER_USAGE_LOGS'] = '/nonexistent/linko-claude'
# Never open a window on the machine's real VNC desktop; sign-in tests start their own Xvfb.
os.environ['AI_MANAGER_BROWSER_DISPLAY'] = 'none'
# Playwright looks for browsers under $HOME/.cache/ms-playwright; a test that changes HOME must not hide them from
# later tests on the same xdist worker. Pin the real cache once, before any test runs.
# The gate runs with a throwaway HOME (ai_manager/session_env.py), so also try the account's real home from pwd.
def _browser_cache():
    import pwd
    homes = [os.path.expanduser('~')]
    try:
        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass
    return next((c for c in (os.path.join(h, '.cache', 'ms-playwright') for h in homes) if os.path.isdir(c)), None)


_REAL_CACHE = _browser_cache()
if 'PLAYWRIGHT_BROWSERS_PATH' not in os.environ and _REAL_CACHE:
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = _REAL_CACHE
REAL_HOME = os.environ.get('HOME')
def pytest_configure(config):
    # Registered here because dependency/config files need separate deployment review.
    config.addinivalue_line('markers', 'smoke: fast core-path suite run by every assignment')
    # scripts/full_suite.py runs these alone after the parallel phase. Mark a test serial only when sharing the host
    # changes its meaning; today: the full deploy flow, whose real gate runs a nested smoke suite under its timeout.
    config.addinivalue_line('markers', 'serial: run alone after the parallel phase of scripts/full_suite.py')
    # Tests that drive a real browser (ai_manager/browser_tests.py decides by file: `*_browser.py` or a Playwright import).
    # The deploy gate (scripts/full_suite.py) leaves them out unless run with --all; a worker's checks run only the
    # related ones when the branch changed front-end files (ai_manager/core.py).
    config.addinivalue_line('markers', 'browser: drives a real browser; not part of the deploy gate unless --all')
    config.smoke_started = time.monotonic()


def pytest_ignore_collect(collection_path, config):
    """`-m smoke` imports only files that mark a smoke test: importing the others, only to deselect all their tests, takes
    ~8 s in a fresh worktree. A file named on the command line is always collected."""
    if config.getoption('markexpr') != 'smoke' or not collection_path.name.startswith('test_') or collection_path.suffix != '.py':
        return None
    return True if b'mark.smoke' not in collection_path.read_bytes() else None


def _browser_detector():
    """ai_manager/browser_tests.py, loaded by path: some tests copy this conftest into a bare directory without the package."""
    import importlib.util
    path = Path(__file__).resolve().parents[1] / 'ai_manager' / 'browser_tests.py'
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location('browser_tests_by_path', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.is_browser_test


def pytest_collection_modifyitems(items):
    is_browser_test = _browser_detector()
    if is_browser_test is None:
        return
    verdict = {}
    for item in items:
        path = str(item.path)
        if path not in verdict:
            verdict[path] = is_browser_test(item.path)
        if verdict[path]:
            item.add_marker(pytest.mark.browser)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown():
    """Close the read connections that databases keep open, whoever still refers to them: each holds up to 3 descriptors,
    and waiting for the (rare, see above) garbage collector ran long-lived xdist workers out of them (limit 1024)."""
    yield
    if module := sys.modules.get('ai_manager.db'):
        module.close_idle_connections()


def pytest_sessionfinish(session):
    config = session.config
    if config.getoption('markexpr') != 'smoke':
        return
    elapsed = time.monotonic() - config.smoke_started
    if elapsed > SMOKE_BUDGET_SECONDS:  # ai_manager/core.py SMOKE_WARNING reads this line
        print(f'\nWARNING: smoke over time budget ({elapsed:.1f}s > {SMOKE_BUDGET_SECONDS:g}s)')


@pytest.fixture(scope='session')
def _isolated_dirs(tmp_path_factory):
    return tmp_path_factory.mktemp('isolated')


@pytest.fixture(autouse=True)
def isolated_claude_login(_isolated_dirs, monkeypatch):
    """Tests never find a real Claude login, so the host's usage request cannot reach the network."""
    # One directory per test in their own parent, not three tmp_path_factory.mktemp(): that lists every directory the
    # session has made so far to number the next one, here and again for each tmp_path.
    own = Path(tempfile.mkdtemp(dir=_isolated_dirs))
    for name in ('claude-config', 'scratch', 'machines'):
        (own / name).mkdir()
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(own / 'claude-config'))
    monkeypatch.setenv('AI_MANAGER_TMPDIR', str(own / 'scratch'))  # never the real scratch space
    # A suite run on an Autopilot machine must not inherit its config lock or hooks (ai_manager/autopilot.py).
    for name in ('AI_MANAGER_AUTOPILOT', 'AI_MANAGER_SNAPSHOT_CMD', 'AI_MANAGER_SCREENSHOT_CMD'):
        monkeypatch.delenv(name, raising=False)
    # Never the real shared machine list: a GET /api/machines on Main (role unset counts as Main) runs sync_main, which
    # rewrites ai_manager/machines.json. Tests of the list set their own file (`shared` in tests/test_machines_shared.py).
    monkeypatch.setenv('AI_MANAGER_MACHINES_FILE', str(own / 'machines' / 'machines.json'))
    # Nor Main's role or the Admin harness's API credentials (ai_manager/admin_api.py): tests that need them set them.
    for name in ('AI_MANAGER_MACHINE_ROLE', 'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_ID',
                 'AI_MANAGER_TAILSCALE_OAUTH_CLIENT_SECRET', 'AI_MANAGER_GITHUB_ADMIN_TOKEN',
                 'AI_MANAGER_CLOUDFLARE_API_TOKEN'):
        monkeypatch.delenv(name, raising=False)
    if admin := sys.modules.get('ai_manager.admin_api'):  # what an application of an earlier test took out of its environment
        monkeypatch.setattr(admin, '_HELD', {})


_REAL_MACHINES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ai_manager', 'machines.json')


def _machines_bytes():
    try:
        with open(_REAL_MACHINES, 'rb') as f:
            return f.read()
    except FileNotFoundError:
        return None


@pytest.fixture(autouse=True, scope='session')
def real_machines_file_untouched(tmp_path_factory):
    """No test may rewrite the real shared machine list: point AI_MANAGER_MACHINES_FILE at a temp file (tests/test_machines_shared.py `shared`)."""
    before = _machines_bytes()
    # Session-wide as well: module-scoped server fixtures start before the per-test override above, and a server that
    # inherits Main's role writes itself into the list on GET /api/machines.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('AI_MANAGER_MACHINES_FILE', str(tmp_path_factory.mktemp('session-machines') / 'machines.json'))
        yield
    assert _machines_bytes() == before, 'a test changed ai_manager/machines.json; use a temp AI_MANAGER_MACHINES_FILE'
