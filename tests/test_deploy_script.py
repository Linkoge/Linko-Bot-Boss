"""scripts/deploy.py against a private disposable runtime: a copy of this code, its own Git repo, database and port.

The real application is started and restarted by a tiny service-control script, so the idle wait, backup, restart,
health check and automatic code+database rollback paths run end to end. Nothing here touches the live service.
"""
import fcntl
import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = "IDENTITY = ['-c', 'user.name=Linko Bot Boss', '-c', 'user.email=bot-boss@linko.invalid']"
spec = importlib.util.spec_from_file_location('deploy_script', ROOT / 'scripts/deploy.py')
deploy_script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy_script)

CTL = '''import fcntl, os, signal, subprocess, sys, time
from pathlib import Path
action, state, repo = sys.argv[1:4]
os.makedirs(os.environ['AI_MANAGER_DATA'] + '/deploy', exist_ok=True)
lock = open(os.environ['AI_MANAGER_DATA'] + '/deploy/checkout.lock', 'a')
try:
    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    seen = 'free'
except OSError:
    seen = 'fenced'
with open(Path(state) / 'probe', 'a') as probe:
    probe.write(action + ':' + seen + '\\n')
lock.close()
pid_file = Path(state) / 'pid'
if action == 'start':
    log = open(Path(state) / 'service.log', 'ab')
    process = subprocess.Popen([sys.executable, '-m', 'ai_manager.cli', 'serve'], cwd=repo, stdout=log, stderr=log,
                               start_new_session=True)
    pid_file.write_text(str(process.pid))
elif pid_file.exists():
    pid = int(pid_file.read_text())
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            os.kill(pid, 0)
            time.sleep(.2)
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    pid_file.unlink()
'''


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, message, **edits):
    for name, (old, new) in edits.items():
        path = repo / name
        text = path.read_text()
        assert old in text, (name, old)
        path.write_text(text.replace(old, new, 1))
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '--allow-empty', '-m', message)
    return git(repo, 'rev-parse', 'HEAD')


class Runtime:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path
        self.repo, self.data, self.state = tmp_path / 'live', tmp_path / 'data', tmp_path / 'service'
        self.repo.mkdir()
        self.state.mkdir()
        # The gate uses a disposable HOME, so an isolated worker cannot inherit the Git
        # settings for an owner-owned source worktree. Trust only this fixture's source
        # for the duration of the file listing.
        listed = subprocess.run(
            ['git', '-C', str(ROOT), '-c', f'safe.directory={ROOT}', 'ls-files', '-co', '--exclude-standard'],
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout.splitlines()
        for name in listed:
            source = ROOT / name
            if source.is_file():
                (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / name).write_bytes(source.read_bytes())
        git(self.repo, 'init', '-q', '-b', 'main')
        self.base = commit(self.repo, 'live code')
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            self.port = probe.getsockname()[1]
        (tmp_path / 'ctl.py').write_text(CTL)
        for key, value in {'AI_MANAGER_DATA': self.data, 'AI_MANAGER_PORT': self.port,
                           'AI_MANAGER_PROJECT_ROOTS': tmp_path / 'projects', 'AI_MANAGER_REPO': self.repo,
                           'AI_MANAGER_SECURE_COOKIE': '0'}.items():
            monkeypatch.setenv(key, str(value))
        (tmp_path / 'projects').mkdir()
        ctl = [sys.executable, str(tmp_path / 'ctl.py')]
        self.config = {'repo': str(self.repo), 'data': str(self.data),
                       'url': f'http://127.0.0.1:{self.port}', 'test_cmd': None, 'health_seconds': 60,
                       'poll_seconds': 0.1, 'idle_seconds': 20,
                       'service_cmds': {'stop': [*ctl, 'stop', str(self.state), str(self.repo)],
                                        'start': [*ctl, 'start', str(self.state), str(self.repo)]}}
        self.deploy = deploy_script.Deploy(self.config)

    def start(self):
        subprocess.run(self.config['service_cmds']['start'], check=True)
        self.deploy.wait_health(self.base)

    def stop(self):
        subprocess.run(self.config['service_cmds']['stop'], check=False)

    def request(self, **extra):
        value = {'id': os.urandom(8).hex(), 'source': 'owner', 'requested_at': time.time(), **extra}
        deploy_script.atomic(self.data / 'deploy' / 'request.json', value)
        return value

    def run(self, *, wait_for_release=None):
        deploy = deploy_script.Deploy(self.config)
        if wait_for_release is not None:
            service = deploy.service

            def service_with_readiness(action):
                response = service(action)
                if action == 'start' and git(self.repo, 'rev-parse', 'HEAD') == wait_for_release:
                    # The fixture's start command only spawns a process. Wait for HTTP before measuring health.
                    deadline = time.monotonic() + 60
                    while deploy.running_commit() != wait_for_release:
                        if time.monotonic() >= deadline:
                            raise RuntimeError(f'Test release {wait_for_release[:10]} never answered /api/auth-status')
                        time.sleep(0.1)
                return response

            deploy.service = service_with_readiness
        return deploy.main()

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.data / 'manager.sqlite3', timeout=10)) as conn, conn:
            return conn.execute(query, args).fetchall()

    def running(self):
        return deploy_script.Deploy(self.config).running_commit()

    def result(self):
        return deploy_script.read(self.data / 'deploy' / 'result.json')


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    value = Runtime(tmp_path, monkeypatch)
    yield value
    value.stop()


def test_success_backs_up_restarts_on_new_main_and_persists_result(runtime):
    runtime.start()
    runtime.sql("INSERT INTO settings VALUES('survivor','1')")
    new = commit(runtime.repo, 'docs change', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss (deployed)')})
    runtime.request()
    result = runtime.run()
    assert result['status'] == 'success' and result['commit'] == new and result['previous'] == runtime.base
    assert runtime.running() == new
    assert runtime.sql("SELECT value FROM settings WHERE key='survivor'") == [('1',)]
    assert sqlite3.connect(Path(result['backup']) / 'before.sqlite3').execute(
        "SELECT value FROM settings WHERE key='survivor'").fetchone()
    assert not (runtime.data / 'deploy/request.json').exists() and not (runtime.data / 'deploy/state.json').exists()
    assert deploy_script.read(runtime.data / 'deploy/results' / (result['id'] + '.json')) == result
    assert 'success: deployed' in (runtime.data / 'deploy/last-deploy.txt').read_text()
    assert runtime.sql("SELECT count(*) FROM sessions") == [(0,)]  # the health check's temporary session is gone
    # Re-requesting the live version is a no-op, not a restart.
    pid = (runtime.state / 'pid').read_text()
    runtime.request()
    assert 'already live' in runtime.run()['reason'] and (runtime.state / 'pid').read_text() == pid


@pytest.mark.parametrize(('before_target_selection', 'moves_marker'), [(True, False), (False, False), (False, True)])
def test_deploy_keeps_tested_tree_when_legacy_service_rewrites_machine_list(
        runtime, monkeypatch, before_target_selection, moves_marker):
    runtime.start()
    path = deploy_script.MACHINE_LIST
    original = (runtime.repo / path).read_text()
    rows = json.loads(original)['machines']
    legacy = [{k: v for k, v in row.items() if k != 'main'} for row in rows]
    if moves_marker:
        legacy[1]['main'] = True
    else:
        legacy.insert(0, legacy.pop(1))
    target = commit(runtime.repo, 'new code', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss (deployed)')})

    def legacy_write():
        (runtime.repo / path).write_text(json.dumps({'machines': legacy}, indent=2) + '\n')
        git(runtime.repo, *deploy_script.BOT_IDENTITY, 'commit', '-qm', 'Update the shared machine list', '--', path)
        return git(runtime.repo, 'rev-parse', 'HEAD')

    runtime.config['test_cmd'] = [
        sys.executable, '-c',
        f'from pathlib import Path; assert Path({path!r}).read_text() == {original!r}',
    ]
    tested = deploy_script.Deploy.full_suite
    late = []
    if before_target_selection:
        late.append(legacy_write())
    else:
        def during_tests(deploy, commands, selected):
            assert selected == target
            late.append(legacy_write())
            return tested(deploy, commands, selected)

        monkeypatch.setattr(deploy_script.Deploy, 'full_suite', during_tests)

    runtime.request()
    result = runtime.run()
    assert result['status'] == 'success', result
    assert git(runtime.repo, 'rev-parse', 'HEAD^') == late[0]
    assert git(runtime.repo, 'rev-parse', 'HEAD^^') == target
    assert git(runtime.repo, 'diff', '--name-only', target, 'HEAD') == ''
    assert runtime.running() == result['commit'] == git(runtime.repo, 'rev-parse', 'HEAD')


def test_deploy_preserves_new_machine_entries(runtime):
    path = deploy_script.MACHINE_LIST
    rows = json.loads((runtime.repo / path).read_text())['machines']
    rows.append({'name': 'Another machine', 'url': 'http://100.64.0.8:8787'})
    (runtime.repo / path).write_text(json.dumps({'machines': rows}) + '\n')
    git(runtime.repo, *deploy_script.BOT_IDENTITY, 'commit', '-qm', 'Update the shared machine list', '--', path)
    head = git(runtime.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RuntimeError, match='live checkout changed'):
        runtime.deploy.restore_tested_tree(runtime.base)
    assert git(runtime.repo, 'rev-parse', 'HEAD') == head
    assert json.loads((runtime.repo / path).read_text())['machines'] == rows


def test_unhealthy_release_rolls_back_code_and_database(runtime):
    runtime.start()
    good = commit(runtime.repo, 'good', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss v2')})
    runtime.request()
    assert runtime.run()['status'] == 'success'
    wiki = runtime.repo / 'Wiki'
    wiki.mkdir()
    (wiki / '.gitignore').write_text('*\n')
    (wiki / 'notes.md').write_text('Local Wiki note')
    runtime.sql("INSERT INTO settings VALUES('before-bad-deploy','kept')")
    bad = commit(runtime.repo, 'bad release', **{'ai_manager/web.py': (
        '"scheduler_running": bool(scheduler.job and not scheduler.job.done()),', '"scheduler_running": False,'),
        'ai_manager/pipeline.py': (IDENTITY, IDENTITY + "\nimport sqlite3 as _s;"
                                   "_c=_s.connect(os.environ['AI_MANAGER_DATA']+'/manager.sqlite3');"
                                   "_c.execute(\"INSERT OR REPLACE INTO settings VALUES('bad-marker','1')\");_c.commit();open(os.environ['AI_MANAGER_DATA']+'/bad-ran','w').close()")})
    runtime.config['health_seconds'] = 6
    runtime.request()
    result = runtime.run(wait_for_release=bad)
    assert result['status'] == 'rolled_back' and result['commit'] == bad and result['previous'] == good
    assert 'scheduler' in result['reason'] and 'restored' in result['reason'] and result['repairable'] is True
    assert git(runtime.repo, 'rev-parse', 'HEAD') == good == git(runtime.repo, 'rev-parse', 'main')
    assert git(runtime.repo, 'rev-parse', 'linko-failed-' + result['id']) == bad
    assert runtime.running() == good
    assert (wiki / 'notes.md').read_text() == 'Local Wiki note'
    assert (runtime.data / 'bad-ran').exists()  # the bad release really ran and wrote to the database
    assert runtime.sql("SELECT value FROM settings WHERE key='bad-marker'") == []
    assert runtime.sql("SELECT value FROM settings WHERE key='before-bad-deploy'") == [('kept',)]
    assert 'rolled back' in (runtime.data / 'deploy/last-deploy.txt').read_text()


def test_rollback_refuses_to_overwrite_a_local_wiki_note(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    wiki = repo / 'Wiki'
    wiki.mkdir()
    note = wiki / 'notes.md'
    note.write_text('Old tracked file')
    previous = commit(repo, 'tracked note')
    note.unlink()
    target = commit(repo, 'remove tracked file')
    (wiki / '.gitignore').write_text('*\n')
    note.write_text('Current local note')
    deploy = deploy_script.Deploy({'repo': repo, 'data': tmp_path / 'data'})
    deploy.id = 'wiki-test'
    with pytest.raises(RuntimeError, match='overwrite local Wiki'):
        deploy.rollback(previous, target, False)
    assert note.read_text() == 'Current local note'
    assert git(repo, 'rev-parse', 'HEAD') == target


def test_service_that_never_starts_is_rolled_back(runtime):
    runtime.start()
    with (runtime.repo / 'ai_manager/__init__.py').open('a') as stream:
        stream.write('raise SystemExit(3)\n')
    git(runtime.repo, 'commit', '-qam', 'does not start')
    runtime.config['health_seconds'] = 4
    runtime.request()
    result = runtime.run()
    assert result['status'] == 'rolled_back' and runtime.running() == runtime.base
    assert git(runtime.repo, 'rev-parse', 'main') == runtime.base


def test_the_release_a_rollback_restores_gets_a_longer_health_window_than_a_new_one(tmp_path, monkeypatch):
    """A short health window judges a bad release quickly; the restart after the rollback must not be cut off by it, or a
    rollback that worked on a loaded host is reported as rollback_failed."""
    deploy = deploy_script.Deploy({'repo': str(tmp_path), 'data': str(tmp_path), 'health_seconds': 1})
    started = time.monotonic()

    def health(commit):
        if time.monotonic() - started < 2.5:
            raise RuntimeError('still starting')
    monkeypatch.setattr(deploy, 'health', health)
    with pytest.raises(deploy_script.HealthFailed):
        deploy.wait_health('new')
    deploy.wait_health('old', deploy.restore_window())  # slow restart: healthy after 2.5 s, inside the rollback minimum
    assert deploy_script.ROLLBACK_HEALTH_SECONDS >= 60


def test_idle_query_counts_every_kind_of_running_work(tmp_path):
    from ai_manager.db import Database
    db = Database(tmp_path / 'manager.sqlite3')
    deploy = deploy_script.Deploy({'repo': str(tmp_path), 'data': str(tmp_path)})
    assert deploy.busy() == {}
    with db.transaction() as conn:
        conn.execute("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES('p','p','/p','a',1,1)")
        conn.execute("INSERT INTO executions(id,agent_id,status,started_at,delivery) VALUES('e1','manager','running',1,NULL)")
        conn.execute("INSERT INTO executions(id,agent_id,status,started_at,finished_at,delivery) "
                     "VALUES('e2','manager','completed',1,2,'running')")
        conn.execute("INSERT INTO conversations(id,context,created_at) VALUES('c','c',1)")
        conn.execute("INSERT INTO messages VALUES('m','c','assistant','x','streaming',NULL,1)")
        conn.execute("INSERT INTO tasks(id,project_id,description,lease_owner,created_at,updated_at) "
                     "VALUES('t','p','x','e1',1,1)")
    assert set(deploy.busy()) == {'unfinished_executions', 'leases', 'streaming_messages', 'deliveries'}
    with db.transaction() as conn:
        conn.execute("UPDATE executions SET finished_at=3,delivery='delivered'")
        conn.execute("UPDATE messages SET status='completed'")
        conn.execute("UPDATE tasks SET lease_owner=NULL")
    assert deploy.busy() == {}


def test_waits_for_idle_and_never_restarts_while_work_runs(runtime):
    runtime.start()
    new = commit(runtime.repo, 'docs', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss idle')})
    pid = (runtime.state / 'pid').read_text()
    runtime.sql("INSERT INTO executions(id,agent_id,status,started_at) VALUES('active','execution','running',?)",
                (time.time(),))
    deploy = deploy_script.Deploy(runtime.config)
    runtime.request()
    holder = {}
    thread = threading.Thread(target=lambda: holder.update(result=deploy.main()))
    thread.start()
    state_file = runtime.data / 'deploy/state.json'
    log = runtime.data / 'deploy/deploy.log'
    deadline = time.monotonic() + 10  # the busy report is written to state.json, then logged
    while time.monotonic() < deadline and 'waiting for idle: {' not in (log.read_text() if log.exists() else ''):
        time.sleep(.05)
    waiting = deploy_script.read(state_file)
    assert waiting['phase'] == 'waiting_idle'
    assert waiting['busy'] == {'unfinished_executions': 1} and waiting['pid'] == os.getpid()
    assert set(waiting['blockers']) == {'executions', 'tasks', 'messages'}
    assert 'waiting for idle: {"unfinished_executions": 1}' in (runtime.data / 'deploy/deploy.log').read_text()
    assert (runtime.state / 'pid').read_text() == pid and runtime.running() == runtime.base
    runtime.sql("UPDATE executions SET status='completed',finished_at=? WHERE id='active'", (time.time(),))
    thread.join(60)
    assert holder['result']['status'] == 'success' and runtime.running() == new


def test_the_idle_wait_is_bounded_to_the_time_the_app_lets_a_request_hold_the_queue():
    from ai_manager.pipeline import DEPLOY_WAIT

    assert deploy_script.IDLE_SECONDS <= DEPLOY_WAIT <= 3600  # never hours


def test_not_idle_within_the_limit_fails_without_restart(runtime):
    runtime.start()
    commit(runtime.repo, 'docs', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss never idle')})
    runtime.config['idle_seconds'] = 1
    deploy = deploy_script.Deploy(runtime.config)
    deploy.busy = lambda: {'unfinished_executions': 1}
    runtime.request()
    result = deploy.main()
    assert result['status'] == 'failed' and 'not idle' in result['reason'] and not result.get('repairable') and runtime.running() == runtime.base


def test_hold_and_withdrawal_stop_the_deploy_before_any_restart(runtime):
    runtime.start()
    commit(runtime.repo, 'docs', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss held')})
    project_id = 'p' * 32
    runtime.sql("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES(?,?,?,?,1,1)",
                (project_id, 'x', str(runtime.repo), 'project-x'))
    pid = (runtime.state / 'pid').read_text()
    runtime.sql("UPDATE projects SET status='paused' WHERE id=?", (project_id,))
    runtime.request(source='auto', project_id=project_id)
    result = runtime.run()
    assert result['status'] == 'cancelled' and 'paused' in result['reason']
    runtime.sql("UPDATE projects SET status='active' WHERE id=?", (project_id,))
    request = runtime.request(source='auto', project_id=project_id)
    deploy = deploy_script.Deploy(runtime.config)
    deploy.busy = lambda: {'leases': 1}
    holder = {}
    thread = threading.Thread(target=lambda: holder.update(result=deploy.main()))
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and 'busy' not in (deploy_script.read(runtime.data / 'deploy/state.json') or {}):
        time.sleep(.05)
    (runtime.data / 'deploy/request.json').unlink()  # owner cancels while waiting for idle
    thread.join(30)
    assert holder['result']['status'] == 'cancelled' and holder['result']['id'] == request['id']
    assert (runtime.state / 'pid').read_text() == pid and runtime.running() == runtime.base


def test_failing_tests_dirty_checkout_and_missing_install_change_nothing(runtime, tmp_path):
    runtime.start()
    new = commit(runtime.repo, 'docs', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss tested')})
    pid = (runtime.state / 'pid').read_text()
    runtime.config['test_cmd'] = [sys.executable, '-c', 'print("1 failed"); raise SystemExit(1)']
    runtime.request()
    result = runtime.run()
    assert result['status'] == 'failed' and 'full backend suite failed' in result['reason'] and '1 failed' in result['reason']
    assert result['repairable'] is True
    runtime.config['test_cmd'] = [sys.executable, '-c', 'raise SystemExit(0)']
    (runtime.repo / 'README.md').write_text('local edit\n')
    runtime.request()
    dirty = runtime.run()
    assert 'uncommitted' in dirty['reason'] and not dirty.get('repairable')
    git(runtime.repo, 'checkout', '--', 'README.md')
    assert (runtime.state / 'pid').read_text() == pid and runtime.running() == runtime.base
    runtime.request()
    assert runtime.run()['status'] == 'success' and runtime.running() == new  # passing tests run once, then deploy
    with pytest.raises(SystemExit, match='not installed'):
        deploy_script.load_config(None, tmp_path / 'nowhere')


def test_installer_writes_config_units_and_first_request(tmp_path, monkeypatch):
    installer = importlib.util.spec_from_file_location('install_deploy', ROOT / 'scripts/install_deploy.py')
    module = importlib.util.module_from_spec(installer)
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    installer.loader.exec_module(module)
    repo, data, home, bin_dir = tmp_path / 'repo', tmp_path / 'data', tmp_path / 'home', tmp_path / 'bin'
    (repo / '.venv/bin').mkdir(parents=True)
    (repo / '.venv/bin/python').symlink_to(sys.executable)
    (repo / 'deploy').mkdir()
    for name in module.UNITS:
        (repo / 'deploy' / (name + '.in')).write_text((ROOT / 'deploy' / (name + '.in')).read_text())
    bin_dir.mkdir()
    log = tmp_path / 'systemctl.log'
    (bin_dir / 'systemctl').write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    (bin_dir / 'systemctl').chmod(0o755)
    monkeypatch.setenv('PATH', f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    module.install(repo, data, home)
    config = json.loads((data / 'deploy/installed.json').read_text())
    assert config['repo'] == str(repo) and 'branch' not in config
    path_unit = (home / '.config/systemd/user/linko-bot-manager-deploy.path').read_text()
    assert f'PathExists={data}/deploy/request.json' in path_unit and '@' not in path_unit
    service = (home / '.config/systemd/user/linko-bot-manager-deploy.service').read_text()
    assert f'{repo}/scripts/deploy.py' in service and '@' not in service
    assert json.loads((data / 'deploy/request.json').read_text())['reason'] == 'first deploy after install'
    calls = log.read_text()
    assert 'daemon-reload' in calls and 'enable --now linko-bot-manager-deploy.path' in calls
    module.install(repo, data, home)  # Safe to re-run; the queued first request is kept.
    assert (data / 'deploy/request.json').exists()


def probes(runtime):
    return (runtime.state / 'probe').read_text().split()


def test_checkout_is_fenced_from_idle_check_through_stop_start_and_rollback(runtime):
    runtime.start()
    assert probes(runtime) == ['start:free']
    commit(runtime.repo, 'docs', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss fenced')})
    runtime.request()
    assert runtime.run()['status'] == 'success'
    assert probes(runtime) == ['start:free', 'stop:fenced', 'start:fenced']
    commit(runtime.repo, 'bad', **{'ai_manager/web.py': (
        '"scheduler_running": bool(scheduler.job and not scheduler.job.done()),', '"scheduler_running": False,')})
    runtime.config['health_seconds'] = 5
    runtime.request()
    assert runtime.run()['status'] == 'rolled_back'
    assert probes(runtime)[3:] == ['stop:fenced', 'start:fenced', 'stop:fenced', 'start:fenced']
    from ai_manager import fence
    with fence.hold(runtime.data, True):  # released again after the deploy
        pass


def test_work_that_slips_in_before_the_fence_is_not_interrupted(runtime):
    runtime.start()
    commit(runtime.repo, 'docs', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss slip')})
    deploy = deploy_script.Deploy(runtime.config)
    calls = {'n': 0}

    def busy():  # idle at the first look, work appears once the fence is held, then finishes
        calls['n'] += 1
        return {'leases': 1} if calls['n'] == 2 else {}
    deploy.busy = busy
    runtime.request()
    result = deploy.main()
    assert result['status'] == 'success' and calls['n'] >= 3
    assert probes(runtime)[1:] == ['stop:fenced', 'start:fenced']


def test_rollback_still_restarts_the_service_when_the_code_rollback_fails(runtime, monkeypatch):
    runtime.start()
    commit(runtime.repo, 'bad', **{'ai_manager/web.py': (
        '"scheduler_running": bool(scheduler.job and not scheduler.job.done()),', '"scheduler_running": False,')})
    runtime.config['health_seconds'] = 4
    deploy = deploy_script.Deploy(runtime.config)

    def broken(*args):
        raise RuntimeError('git exploded')
    monkeypatch.setattr(deploy, 'rollback', broken)
    runtime.request()
    result = deploy.main()
    assert result['status'] == 'rollback_failed' and 'code rollback failed: git exploded' in result['reason']
    assert probes(runtime).count('start:fenced') == 2  # deploy start plus the rollback attempt to start again
    assert (runtime.state / 'pid').exists()


def test_deploy_and_merge_agree_on_a_master_branch(runtime):
    from ai_manager import fence
    from ai_manager.pipeline import merge_into_main
    git(runtime.repo, 'branch', '-m', 'master')
    runtime.start()
    assert fence.main_branch(runtime.repo, runtime.config.get('branch')) == 'master'
    git(runtime.repo, 'checkout', '-q', '-b', 'work')
    work = commit(runtime.repo, 'work', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss master')})
    git(runtime.repo, 'checkout', '-q', 'master')
    head, changed, copies = merge_into_main(runtime.repo, work)
    assert changed and head == work and git(runtime.repo, 'symbolic-ref', '--short', 'HEAD') == 'master'
    git(runtime.repo, 'checkout', '-q', '--detach')  # a deploy must return to master, not to a hardcoded main
    runtime.request()
    result = runtime.run()
    assert result['status'] == 'success' and git(runtime.repo, 'symbolic-ref', '--short', 'HEAD') == 'master'


@pytest.mark.parametrize('owner_finishes', [False, True])
def test_competing_deploy_waits_then_resumes_or_observes_completion(tmp_path, owner_finishes):
    root = tmp_path / 'deploy'
    root.mkdir()
    request = root / 'request.json'
    deploy_script.atomic(request, {'id': 'pending', 'requested_at': 1})
    # Model the manual owner; an actual process exit also releases this flock.
    with (root / 'deploy.lock').open('a') as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + '/scripts')
from deploy import Deploy
class Consumer(Deploy):
    def execute(self, request):
        (self.root / 'consumed').write_text(request['id'])
        (self.root / 'request.json').unlink()
Consumer({'repo': sys.argv[1], 'data': sys.argv[2]}).main()
"""
        child = subprocess.Popen([sys.executable, '-c', code, str(ROOT), str(tmp_path)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert child.stdout.readline().strip() == 'another deploy is running; waiting for its lock'
            assert child.poll() is None and not (root / 'consumed').exists()
            if owner_finishes:
                request.unlink()
            fcntl.flock(owner, fcntl.LOCK_UN)
            stdout, stderr = child.communicate(timeout=10)
            assert child.returncode == 0, stderr
            assert (root / 'consumed').exists() is not owner_finishes
            if owner_finishes:
                assert 'no deploy requested' in stdout
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_blocker_report_identifies_rows_without_task_content(tmp_path):
    from ai_manager.db import Database
    db = Database(tmp_path / 'manager.sqlite3')
    with db.transaction() as conn:
        conn.execute("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES('p','p','/p','a',1,1)")
        conn.execute("INSERT INTO tasks(id,project_id,description,state,created_at,updated_at) "
                     "VALUES('t','p','private input','running',1,1)")
        conn.execute("INSERT INTO executions(id,task_id,agent_id,status,started_at) VALUES('e','t','execution','running',1)")
    deploy = deploy_script.Deploy({'repo': str(tmp_path), 'data': str(tmp_path)})
    assert deploy.busy() == {'unfinished_executions': 1, 'running_tasks': 1}
    report = deploy.blockers()
    assert report['tasks'][0]['id'] == 't' and report['executions'][0]['id'] == 'e'
    assert 'private input' not in json.dumps(report)


@pytest.mark.parametrize('live_worker,broken_health,late_intent',
                         [(False, False, False), (True, False, False), (False, True, False), (False, False, True)])
def test_emergency_deploy_bypasses_stale_queue_preserving_backup_and_rollback(tmp_path, monkeypatch,
                                                                            live_worker, broken_health, late_intent):
    from ai_manager.db import Database
    from scripts.emergency_repair import identity

    db = Database(tmp_path / 'manager.sqlite3')
    db.run("INSERT INTO executions(id,agent_id,status,pid,process_start,started_at) VALUES('stale','w','running',?,?,1)",
           (os.getpid() if live_worker else 99999999, identity(os.getpid()) if live_worker else 'gone'))
    deploy = deploy_script.Deploy({'repo': str(tmp_path), 'data': str(tmp_path), 'branch': 'main'})
    request = {'id': 'repair', 'source': 'owner', 'emergency': not late_intent}
    deploy.root.mkdir()
    deploy.id = request['id']
    deploy_script.atomic(deploy.root / 'request.json', request)
    calls = []

    def fake_git(*args, **kwargs):
        if args[0] == 'status':
            return ''
        if args[0] == 'symbolic-ref':
            return 'main'
        return 'new-commit'

    def health(commit, seconds=None):
        calls.append(('health', commit))
        if broken_health and commit == 'new-commit':
            raise RuntimeError('bad release')

    monkeypatch.setattr(deploy_script.fence, 'main_branch', lambda *a: 'main')
    monkeypatch.setattr(deploy, 'git', fake_git)
    monkeypatch.setattr(deploy, 'running_commit', lambda: 'old-commit')
    monkeypatch.setattr(deploy, 'busy', lambda: {'unfinished_executions': 1} if late_intent
                        else pytest.fail('Emergency must never wait for stale queue'))
    monkeypatch.setattr(deploy, 'sleep', lambda seconds: deploy_script.atomic(
        deploy.root / 'emergency.json', {'id': 'repair'}))
    monkeypatch.setattr(deploy, 'wait_health', health)
    monkeypatch.setattr(deploy, 'deps_changed', lambda *a: False)
    monkeypatch.setattr(deploy, 'rollback', lambda *a: calls.append(('rollback',)))
    monkeypatch.setattr(deploy_script, 'run', lambda argv, **kwargs: calls.append(tuple(argv)))
    result = deploy.execute(request)
    assert result['status'] == ('failed' if live_worker else 'rolled_back' if broken_health else 'success')
    assert (deploy.root / 'backups/repair/before.sqlite3').exists()
    assert db.one("SELECT status FROM executions WHERE id='stale'")['status'] == 'running'
    assert any('start' in command for command in calls)
    if live_worker:
        assert 'worker is still alive' in result['reason']
        assert not (deploy.root / 'backups/repair/stopped.sqlite3').exists()
    else:
        assert (deploy.root / 'backups/repair/stopped.sqlite3').exists()
        assert ('health', 'new-commit') in calls
    if broken_health:
        assert ('rollback',) in calls and ('health', 'old-commit') in calls


def test_explicit_emergency_intent_bypasses_scheduling_gates_but_preserves_cancellation(tmp_path):
    deploy = deploy_script.Deploy({'repo': str(tmp_path), 'data': str(tmp_path)})
    deploy.id = 'repair'
    request = {'id': 'repair', 'source': 'auto', 'project_id': 'paused', 'requested_at': time.time() - 7200}
    deploy_script.atomic(deploy.root / 'request.json', request)
    deploy_script.atomic(deploy.root / 'emergency.json', {'id': 'repair'})
    deploy_script.atomic(deploy.root / 'state.json', {'id': 'repair', 'phase': 'waiting_idle'})
    # No database is needed: explicit host intent overrides the paused-project gate.
    deploy.check_request(request)
    (deploy.root / 'request.json').unlink()
    with pytest.raises(deploy_script.Stop, match='withdrawn'):
        deploy.check_request(request)


def process_state(stat):
    try:
        return stat.read_text().rsplit(')', 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):  # reaped, also between opening and reading
        return 'gone'


def test_a_withdrawn_request_ends_the_running_suite_with_its_children(tmp_path):
    code = ("import os, pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\ntime.sleep(60)")
    started, pids = time.monotonic(), tmp_path / 'child'
    with pytest.raises(deploy_script.Stop, match='withdrawn') as stopped:
        deploy_script.run([sys.executable, '-c', code, str(pids)], timeout=50, withdrawn=lambda: pids.exists() and pids.read_text())
    assert stopped.value.status == 'cancelled' and time.monotonic() - started < 20
    # SIGKILL is sent before run() returns, but the kernel ends the child when it next gets a CPU: wait for that.
    child, deadline = Path(f'/proc/{pids.read_text()}/stat'), time.monotonic() + 20
    while (state := process_state(child)) not in ('gone', 'Z') and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state in ('gone', 'Z')  # the child itself would sleep for 60 s
    done = deploy_script.run([sys.executable, '-c', 'print(1)'], timeout=50, withdrawn=lambda: False)
    assert done.returncode == 0 and done.stdout == '1\n'


def test_an_emergency_deploy_withdrawn_before_its_backup_changes_nothing(tmp_path, monkeypatch):
    deploy = deploy_script.Deploy({'repo': str(tmp_path), 'data': str(tmp_path), 'branch': 'main'})
    request = {'id': 'repair', 'source': 'owner', 'emergency': True}
    deploy.root.mkdir()
    deploy.id = request['id']
    deploy_script.atomic(deploy.root / 'request.json', request)
    fences = deploy.fences

    def withdrawn_meanwhile(wait):
        (deploy.root / 'request.json').unlink()
        return fences(wait)

    monkeypatch.setattr(deploy_script.fence, 'main_branch', lambda *a: 'main')
    monkeypatch.setattr(deploy, 'git', lambda *a, **k: {'status': '', 'symbolic-ref': 'main'}.get(a[0], 'new-commit'))
    monkeypatch.setattr(deploy, 'running_commit', lambda: 'old-commit')
    monkeypatch.setattr(deploy, 'fences', withdrawn_meanwhile)
    monkeypatch.setattr(deploy, 'backup', lambda *a: pytest.fail('nothing may be touched'))
    monkeypatch.setattr(deploy_script, 'run', lambda argv, **kwargs: pytest.fail('nothing may run'))
    assert deploy.execute(request)['status'] == 'cancelled'
    with deploy_script.fence.hold(tmp_path, exclusive=True):  # the checkout is free again
        pass


@pytest.mark.parametrize('role,target,origin,kind', [
    ('vm', 'abc', 'abc', 'light'),    # non-Main, commit already verified on Main
    ('main', 'abc', 'abc', 'full'),   # Main keeps the full suite
    ('', 'abc', 'abc', 'full'),       # unset role is treated as Main
    ('vm', 'abc', 'def', 'full'),     # unverified commit
    ('vm', 'abc', '', 'full'),        # no origin/main ref
])
def test_gate_kind_selects_light_only_for_non_main_with_verified_commit(role, target, origin, kind):
    assert deploy_script.gate_kind(role, target, origin) == kind


def test_machine_role_reads_environment_then_service_env_file(tmp_path):
    env_file = tmp_path / 'service.env'
    env_file.write_text("OTHER=1\nAI_MANAGER_MACHINE_ROLE='VM'\n")
    assert deploy_script.machine_role({'env_file': str(env_file)}, {}) == 'vm'
    assert deploy_script.machine_role({'env_file': str(env_file)}, {'AI_MANAGER_MACHINE_ROLE': 'main'}) == 'main'
    assert deploy_script.machine_role({'env_file': str(tmp_path / 'none')}, {}) == ''


WARNINGS = (
    '/home/mint/projects/Linko-Bot-Boss/.venv/lib/python3.12/site-packages/fastapi/testclient.py:1: '
    'StarletteDeprecationWarning: Using `httpx` for TestClient is deprecated\n  from starlette.testclient import TestClient\n'
    '-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html\n')


def test_smoke_reason_is_the_failing_tests_not_a_warning():
    out = ('.....F\n' + WARNINGS + '=== short test summary info ===\n'
           'FAILED tests/test_web.py::test_a - assert 1 == 2\nFAILED tests/test_b.py::test_c - KeyError: x\n'
           '2 failed, 40 passed, 3 warnings in 12.00s\n')
    reason = deploy_script.smoke_reason(out)
    assert reason == 'FAILED tests/test_web.py::test_a - assert 1 == 2; FAILED tests/test_b.py::test_c - KeyError: x'
    assert 'Deprecation' not in reason


def test_smoke_reason_without_summary_skips_warnings():
    assert 'Deprecation' not in deploy_script.smoke_reason(WARNINGS + 'collection error: boom\n')


def _over_budget_smoke(tmp_path, body):
    """A real `-m smoke` run of one test under a copy of conftest whose time budget any run exceeds."""
    (tmp_path / 'test_slow.py').write_text(f'import pytest\n@pytest.mark.smoke\ndef test_slow():\n    {body}\n')
    source = Path(__file__).with_name('conftest.py').read_text()
    assert 'SMOKE_BUDGET_SECONDS = 60\n' in source
    (tmp_path / 'conftest.py').write_text(source.replace('SMOKE_BUDGET_SECONDS = 60\n', 'SMOKE_BUDGET_SECONDS = 0\n'))
    (tmp_path / 'pytest.ini').write_text('[pytest]\n')
    return subprocess.run([sys.executable, '-m', 'pytest', '-q', '-m', 'smoke', '-p', 'no:cacheprovider'], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize('body,code', [('pass', 0), ('assert False', 1)], ids=['passing', 'failing'])
def test_over_budget_smoke_warns_and_only_a_failing_test_fails_it(tmp_path, body, code):
    result = _over_budget_smoke(tmp_path, body)
    assert result.returncode == code, result.stdout
    assert result.stdout.count('WARNING: smoke over time budget') == 1 and 's > 0s)' in result.stdout


def _light(runtime, monkeypatch):
    """Make the runtime a non-Main machine whose next commit is already on origin/main; a test command that would fail
    proves the light gate runs no tests."""
    monkeypatch.setenv('AI_MANAGER_MACHINE_ROLE', 'vm')
    runtime.config['test_cmd'] = [sys.executable, '-c', 'raise SystemExit(1)']
    runtime.start()

    def verified(commit_id):
        git(runtime.repo, 'update-ref', 'refs/remotes/origin/main', commit_id)
    return verified


def test_light_gate_runs_no_tests_only_import_check_then_deploys(runtime, monkeypatch):
    verified = _light(runtime, monkeypatch)
    new = commit(runtime.repo, 'docs', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss light')})
    verified(new)
    runtime.request()
    result = runtime.run()
    assert result['status'] == 'success' and runtime.running() == new


def test_light_gate_import_failure_stops_before_restart_with_reason(runtime, monkeypatch):
    verified = _light(runtime, monkeypatch)
    bad = commit(runtime.repo, 'broken', **{'ai_manager/web.py': ('"scheduler_running"', 'raise RuntimeError("boom-import")\n"scheduler_running"')})
    verified(bad)
    pid = (runtime.state / 'pid').read_text()
    runtime.request()
    result = runtime.run()
    assert result['status'] == 'failed' and 'import check failed' in result['reason'] and 'SyntaxError' in result['reason']
    assert (runtime.state / 'pid').read_text() == pid and runtime.running() == runtime.base
