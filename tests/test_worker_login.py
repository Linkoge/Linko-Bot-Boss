"""Worker Claude logins follow the owner's live login: the host stages it per turn, the root-owned launcher installs it
in the worker's home (newest login wins), a stale-login failure re-syncs and retries once, and the manager is told to
stop after the same failure repeats. Fake homes only; token values are built at runtime."""
import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_manager.chat import Chat
from ai_manager.claude_host import STALE_LOGIN, Host, failure, stale_login
from ai_manager.db import Database
from ai_manager.recovery import classify

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_worker_isolation import PREFIX, script  # noqa: E402

launcher = script('worker_launcher')


def login(tag, hours):
    """A credentials file body; values are made up at runtime and look like no real key."""
    return json.dumps({'claudeAiOauth': {'accessToken': f'{tag}-access-' + 'x' * 24,
                                         'refreshToken': f'{tag}-refresh-' + 'y' * 24,
                                         'expiresAt': int((time.time() + hours * 3600) * 1000),
                                         'scopes': ['user:inference']}})


def token(path):
    return json.loads(Path(path).read_text())['claudeAiOauth']['accessToken']


# ---- the launcher (runs as the worker user): newest login wins --------------------------------------------------------
@pytest.mark.smoke
def test_launcher_adopts_the_owners_newer_login_but_never_an_older_one(tmp_path):
    owner, worker = tmp_path / 'owner.json', tmp_path / 'home' / '.claude' / '.credentials.json'
    owner.write_text(login('owner', 8))
    assert launcher.adopt_login(owner, worker) is True  # no worker login yet
    assert token(worker).startswith('owner-') and stat.S_IMODE(worker.stat().st_mode) == 0o600
    worker.write_text(login('refreshed-by-worker', 12))  # the worker refreshed past the owner's copy
    assert launcher.adopt_login(owner, worker) is False
    assert token(worker).startswith('refreshed-by-worker-')
    owner.write_text(login('owner-again', 20))
    assert launcher.adopt_login(owner, worker) is True and token(worker).startswith('owner-again-')
    owner.write_text('{"claudeAiOauth": {"expiresAt": 1}}')  # no access token: never replaces a usable login
    assert launcher.adopt_login(owner, worker) is False and token(worker).startswith('owner-again-')
    assert launcher.adopt_login(tmp_path / 'missing.json', worker) is False
    assert [p.name for p in worker.parent.iterdir()] == ['.credentials.json']  # no temp file left behind


def test_launcher_run_installs_the_staged_login_before_exec_and_prints_no_secret(tmp_path, monkeypatch, capsys):
    home = tmp_path / 'worker-home'
    (home / '.claude').mkdir(parents=True)
    (home / '.claude' / '.credentials.json').write_text(login('stale', -1))
    staged = tmp_path / 'staged.json'
    staged.write_text(login('fresh', 8))
    user = SimpleNamespace(pw_dir=str(home), pw_name='linko-worker')
    monkeypatch.setattr(launcher.pwd, 'getpwuid', lambda uid: user)
    launched = []
    monkeypatch.setattr(launcher.os, 'execve', lambda binary, argv, env: launched.append((argv, env['HOME'])))
    config = {'programs': {'claude': '/opt/claude'}, 'tmpdir': str(tmp_path / 'scratch')}
    launcher.run(config, ['--tag', 't1', '--cwd', str(tmp_path), '--claude-login', str(staged), 'claude', '--', '-p'])
    assert launched == [(['/opt/claude', '-p'], str(home))]
    assert token(home / '.claude' / '.credentials.json').startswith('fresh-')
    # an unreadable staged file: the run still starts with the worker's own login, the message names no secret
    staged.unlink()
    launcher.run(config, ['--tag', 't2', '--claude-login', str(staged), 'claude', '--', '-p'])
    assert len(launched) == 2 and 'access' not in capsys.readouterr().err


# ---- the host (service user): stage the owner's live login for each turn ---------------------------------------------
def staging_host(tmp_path, monkeypatch, launcher_text):
    owner = tmp_path / 'owner-claude'
    owner.mkdir()
    (owner / '.credentials.json').write_text(login('owner', 8))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(owner))
    fake_launcher = tmp_path / 'worker-launcher.py'
    fake_launcher.write_text(launcher_text)
    prefix = [*PREFIX[:-1], str(fake_launcher)]
    host = Host(tmp_path / 'data', '/opt/claude', True, prefix, 'exec-9')
    acl = []
    host.setfacl = lambda *args: acl.append(args)
    return host, owner, acl


def test_host_stages_the_owners_current_login_readable_only_by_the_worker(tmp_path, monkeypatch):
    host, owner, acl = staging_host(tmp_path, monkeypatch, (ROOT / 'scripts/worker_launcher.py').read_text())
    staged = host.stage_login('exec-9-turn')
    assert staged.read_text() == (owner / '.credentials.json').read_text()
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600 and stat.S_IMODE(host.login_dir.stat().st_mode) == 0o700
    assert acl[0] == ('-m', 'u:linko-worker:--x', str(host.login_dir))
    assert acl[1][:2] == ('-m', 'u:linko-worker:r--')
    argv = host.command(['/opt/claude', '-p'], '/work', staged)
    assert argv[argv.index('--claude-login') + 1] == str(staged) and argv[-3:] == ['claude', '--', '-p']
    # the owner's login refreshed meanwhile: the next turn stages the new one
    (owner / '.credentials.json').write_text(login('owner-refreshed', 9))
    assert token(host.stage_login('exec-9-turn')).startswith('owner-refreshed-')


def test_host_passes_no_login_to_an_old_launcher_or_in_same_user_mode(tmp_path, monkeypatch):
    host, _, acl = staging_host(tmp_path, monkeypatch, '# launcher from before login sync\n')
    assert host.stage_login('x') is None and acl == []
    assert Host(tmp_path / 'b', '/opt/claude', True).stage_login('x') is None


# ---- a stale login fails the turn: re-sync and retry once, then a plain message --------------------------------------
FAKE = '''#!{python}
import json, sys
from pathlib import Path
counter = Path({counter!r})
runs = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(runs))
args = sys.argv[1:]
sys.stdin.read()
session = args[args.index('--resume') + 1] if '--resume' in args else args[args.index('--session-id') + 1]
print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': session}}), flush=True)
if runs <= {failures}:
    print(json.dumps({{'type': 'result', 'is_error': True, 'session_id': session,
                      'result': 'OAuth session expired and could not be refreshed. Please run /login'}}), flush=True)
    sys.exit(1)
print(json.dumps({{'type': 'result', 'is_error': False, 'result': 'ok', 'session_id': session}}), flush=True)
'''


async def stale_turn(tmp_path, failures, native=True):
    counter = tmp_path / 'runs'
    fake = tmp_path / 'claude'
    fake.write_text(FAKE.format(python=sys.executable, counter=str(counter), failures=failures))
    fake.chmod(0o755)
    host = Host(tmp_path / 'data', str(fake), native)
    sent = []

    async def send(message):
        sent.append(message)
    host.send = send
    thread = (await host.rpc_thread_start({'cwd': str(tmp_path)}))['thread']['id']
    await host.rpc_turn_start({'threadId': thread, 'input': [{'type': 'text', 'text': 'hi'}], 'model': 'claude-x'})
    for _ in range(400):
        done = [m for m in sent if m.get('method') == 'turn/completed']
        if done:
            return done[0]['params']['turn'], int(counter.read_text())
        await asyncio.sleep(0.05)
    raise AssertionError('turn never completed')


def test_stale_oauth_errors_are_auth_failures_never_retried_by_recovery():
    error = failure({'result': 'OAuth session expired / could not be refreshed'})
    assert error['codexErrorInfo'] == 'unauthorized' and stale_login(error) and classify(error) is None
    assert stale_login(failure({'result': 'API Error: 401 authentication_error', 'api_error_status': 401}))
    assert not stale_login(failure({'result': "You've hit your usage limit"}))
    assert not stale_login(failure({'result': 'tests failed'}))


@pytest.mark.asyncio
async def test_worker_turn_with_a_stale_login_is_resynced_and_retried_once(tmp_path):
    turn, runs = await stale_turn(tmp_path, failures=1)
    assert turn['status'] == 'completed' and runs == 2


@pytest.mark.asyncio
async def test_worker_turn_still_stale_after_one_retry_fails_with_the_plain_message(tmp_path):
    turn, runs = await stale_turn(tmp_path, failures=5)
    assert runs == 2 and turn['status'] == 'failed'
    assert turn['error']['message'] == STALE_LOGIN and classify(turn['error']) is None


@pytest.mark.asyncio
async def test_manager_turns_are_not_retried(tmp_path):
    turn, runs = await stale_turn(tmp_path, failures=5, native=False)
    assert runs == 1 and turn['status'] == 'failed' and turn['error']['message'] != STALE_LOGIN


LAUNCHER = """#!{python}
# test stand-in for the installed launcher: the real one (it knows --claude-login) with a fake worker home
import importlib.util, sys
from types import SimpleNamespace
spec = importlib.util.spec_from_file_location('worker_launcher', {real!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={home!r}, pw_name='linko-worker')
sys.exit(module.main(sys.argv[1:], config_path={config!r}))
"""
CHECKING = """#!{python}
import json, os, sys
args = sys.argv[1:]
sys.stdin.read()
session = args[args.index('--session-id') + 1]
path = os.path.join(os.environ['HOME'], '.claude', '.credentials.json')
fresh = json.load(open(path))['claudeAiOauth']['accessToken'].startswith('owner-')
print(json.dumps({{'type': 'result', 'is_error': not fresh, 'session_id': session,
                  'result': 'ok' if fresh else 'OAuth session expired'}}), flush=True)
"""


@pytest.mark.asyncio
async def test_isolated_turn_runs_with_the_owners_live_login_and_removes_the_staged_copy(tmp_path, monkeypatch):
    owner, home = tmp_path / 'owner', tmp_path / 'worker-home'
    owner.mkdir()
    (owner / '.credentials.json').write_text(login('owner', 8))
    (home / '.claude').mkdir(parents=True)
    (home / '.claude' / '.credentials.json').write_text(login('copied-once', -2))  # the stale restored copy
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(owner))
    fake = tmp_path / 'claude'
    fake.write_text(CHECKING.format(python=sys.executable))
    config = tmp_path / 'worker.json'
    config.write_text(json.dumps({'programs': {'claude': str(fake)}, 'tmpdir': str(tmp_path / 'scratch')}))
    stand_in = tmp_path / 'launcher.py'
    stand_in.write_text(LAUNCHER.format(python=sys.executable, real=str(ROOT / 'scripts/worker_launcher.py'),
                                        home=str(home), config=str(config)))
    for path in (fake, stand_in):
        path.chmod(0o755)
    # same argv shape as Isolation.prefix(): `env -u NAME` stands in for `sudo -n -u USER`
    host = Host(tmp_path / 'data', str(fake), True, ['/usr/bin/env', '-u', 'linko-worker', str(stand_in)], 'exec-7')
    host.setfacl = lambda *args: None
    sent = []

    async def send(message):
        sent.append(message)
    host.send = send
    thread = (await host.rpc_thread_start({'cwd': str(tmp_path)}))['thread']['id']
    await host.rpc_turn_start({'threadId': thread, 'input': [{'type': 'text', 'text': 'hi'}], 'model': 'claude-x'})
    for _ in range(400):
        if done := [m for m in sent if m.get('method') == 'turn/completed']:
            break
        await asyncio.sleep(0.05)
    assert done[0]['params']['turn']['status'] == 'completed'
    assert token(home / '.claude' / '.credentials.json').startswith('owner-')
    assert list(host.login_dir.iterdir()) == []  # the per-turn copy is gone once the turn ends
    assert token(owner / '.credentials.json').startswith('owner-')  # the owner's file is only ever read


# ---- the manager learns that the same failure repeats --------------------------------------------------------------
def test_result_notice_tells_the_manager_to_stop_after_the_same_failure_twice(tmp_path):
    db = Database(tmp_path / 'db.sqlite3')
    with db.transaction() as conn:
        conn.execute("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES('p','p','/p','a',1,1)")
        for task in ('t1', 't2', 'other'):
            description = 'Fix the login' if task != 'other' else 'Something else'
            conn.execute("INSERT INTO tasks(id,project_id,description,created_at,updated_at) VALUES(?,?,?,1,1)",
                         (task, 'p', description))
    def finish(eid, task, error):
        db.run("INSERT INTO executions(id,task_id,project_id,agent_id,status,error,started_at,finished_at) "
               "VALUES(?,?,'p','execution','failed',?,1,2)", (eid, task, error))
    chat = SimpleNamespace(db=db)
    finish('e1', 't1', STALE_LOGIN)
    finish('e0', 'other', STALE_LOGIN)  # another task's failure does not count
    result = {'id': 'e1', 'task_id': 't1', 'project_id': 'p', 'status': 'failed', 'error': STALE_LOGIN,
              'description': 'Fix the login', 'task_status': 'failed', 'blocker': STALE_LOGIN, 'rounds': 0,
              'merge': None, 'output': ''}
    assert Chat.repeated_failures(chat, result) == 1
    assert 'repeated_failure' not in Chat.result_notice(result, 1)
    finish('e2', 't2', STALE_LOGIN)  # the manager queued the same work again
    finish('e3', 't1', 'a different reason')
    assert Chat.repeated_failures(chat, result) == 2
    notice = Chat.result_notice(result, Chat.repeated_failures(chat, result))
    assert '2 times' in notice['repeated_failure'] and 'Do not queue' in notice['repeated_failure']
    assert Chat.repeated_failures(chat, {**result, 'status': 'completed'}) == 0


# ---- a long-lived `claude setup-token` token replaces the copied login ----------------------------------------------
def fake_token():
    return 'sk-ant-oat01-' + 'Q' * 40


def test_launcher_passes_only_the_staged_token_and_skips_the_login_copy(tmp_path, monkeypatch, capsys):
    home = tmp_path / 'worker-home'
    home.mkdir()
    secret = fake_token()
    staged, owner = tmp_path / 'staged.token', tmp_path / 'staged.json'
    staged.write_text(secret + '\n')
    owner.write_text(login('owner', 8))
    user = SimpleNamespace(pw_dir=str(home), pw_name='linko-worker')
    monkeypatch.setattr(launcher.pwd, 'getpwuid', lambda uid: user)
    monkeypatch.setenv('CLAUDE_CODE_OAUTH_TOKEN', 'inherited-must-not-leak')
    launched = []
    monkeypatch.setattr(launcher.os, 'execve', lambda binary, argv, env: launched.append((argv, env)))
    config = {'programs': {'claude': '/opt/claude'}, 'tmpdir': str(tmp_path / 'scratch')}
    launcher.run(config, ['--tag', 't1', '--claude-token', str(staged), '--claude-login', str(owner), 'claude', '--', '-p'])
    argv, env = launched[0]
    assert env['CLAUDE_CODE_OAUTH_TOKEN'] == secret and secret not in ' '.join(argv)
    assert not (home / '.claude').exists()  # the copied login is skipped
    assert secret not in capsys.readouterr().err
    # no token: nothing is passed, even though the app's own environment has one
    launcher.run(config, ['--tag', 't2', 'claude', '--', '-p'])
    assert 'CLAUDE_CODE_OAUTH_TOKEN' not in launched[1][1]


def test_host_stages_token_in_a_private_file_never_argv(tmp_path, monkeypatch):
    from ai_manager.claude_host import owner_token
    secret = fake_token()
    host, _, acl = staging_host(tmp_path, monkeypatch, (ROOT / 'scripts/worker_launcher.py').read_text())
    monkeypatch.delenv('CLAUDE_CODE_OAUTH_TOKEN', raising=False)
    env_file = tmp_path / 'app.env'
    monkeypatch.setenv('AI_MANAGER_ENV_FILE', str(env_file))
    assert host.stage_token('exec-9-turn') is None  # unset: nothing staged
    env_file.write_text(f'OTHER=1\nCLAUDE_CODE_OAUTH_TOKEN={secret}\n')
    assert owner_token() == secret  # read from the env file the app already uses
    monkeypatch.setenv('CLAUDE_CODE_OAUTH_TOKEN', secret)
    staged = host.stage_token('exec-9-turn')
    assert staged.read_text() == secret and stat.S_IMODE(staged.stat().st_mode) == 0o600
    assert acl[1][:2] == ('-m', 'u:linko-worker:r--')
    argv = host.command(['/opt/claude', '-p'], '/work', None, staged)
    assert argv[argv.index('--claude-token') + 1] == str(staged) and '--claude-login' not in argv
    assert secret not in ' '.join(argv)
    host.worker_prefix = [*PREFIX[:-1], str(tmp_path / 'old-launcher.py')]
    (tmp_path / 'old-launcher.py').write_text('# launcher from before the token\n')
    assert host.stage_token('y') is None


@pytest.mark.asyncio
async def test_stale_token_message_names_the_token_and_does_not_retry(tmp_path, monkeypatch):
    monkeypatch.setenv('CLAUDE_CODE_OAUTH_TOKEN', fake_token())
    turn, runs = await stale_turn(tmp_path, failures=5, native=True)
    assert runs == 1 and 'CLAUDE_CODE_OAUTH_TOKEN' in turn['error']['message']
    assert fake_token() not in json.dumps(turn)
