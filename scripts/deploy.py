#!/usr/bin/env python3
"""The one deploy script. Contract: README.md. Standard library only.

Triggered by systemd when the manager writes DATA/deploy/request.json (or run by hand: `python3 scripts/deploy.py`).
Every saved project setup uses the same wait for idle -> backup -> deploy main -> health check -> automatic rollback
sequence. Command/service setups supply backup, health and rollback hooks; the installed runtime adapter preserves
its full backend suite, SQLite snapshots and scheduler/authentication checks. Results are durable and project-scoped.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_manager import code_view, deploy_health, fence, flaky, session_env  # noqa: E402
from ai_manager.deploy_setup import validate_setup  # noqa: E402
from ai_manager.machines import IDENTITY as BOT_IDENTITY  # noqa: E402
from scripts import root_update  # noqa: E402

IDLE = {
    'unfinished_executions': 'SELECT count(*) FROM executions WHERE finished_at IS NULL',
    'leases': 'SELECT count(*) FROM tasks WHERE lease_owner IS NOT NULL',
    'running_tasks': "SELECT count(*) FROM tasks WHERE state='running'",
    'streaming_messages': "SELECT count(*) FROM messages WHERE status IN ('queued','streaming')",
    'deliveries': "SELECT count(*) FROM executions WHERE delivery='running'",
}
KEEP_BACKUPS = 10
IDLE_SECONDS = 1800  # the wait for idle is bounded; the app withdraws a request this old (pipeline.DEPLOY_WAIT)
ROLLBACK_HEALTH_SECONDS = 60  # the restored release gets at least this long to come back, however short the new release's window was
HEALTH_RETRY_SECONDS = 0.25  # poll a restarting service briefly; the health window bounds the total wait
SUITE = 'scripts/full_suite.py'  # the full backend suite's one definition, including its parallel mode
MACHINE_LIST = 'ai_manager/machines.json'


def suite_command(python):
    """The installed runtime's test command: the target commit's own suite runner, from the checkout."""
    return [str(python), SUITE]


def test_command(saved):
    """Installs from before scripts/full_suite.py saved a serial `python -m pytest ...`; run the one definition."""
    if saved and list(saved[1:3]) == ['-m', 'pytest']:
        return suite_command(saved[0])
    return saved


ROLE_ENV = 'AI_MANAGER_MACHINE_ROLE'
SMOKE = ['-m', 'pytest', '-q', '-m', 'smoke']
IMPORT_CHECK = 'import ai_manager.web'


def machine_role(config=None, environ=None):
    """The machine role (AI_MANAGER_MACHINE_ROLE) from the environment or the service env file; '' when unset."""
    environ = os.environ if environ is None else environ
    if environ.get(ROLE_ENV, '').strip():
        return environ[ROLE_ENV].strip().lower()
    path = Path((config or {}).get('env_file') or Path.home() / '.config/linko-bot-manager.env')
    try:
        for line in path.read_text().splitlines():
            key, _, value = line.strip().partition('=')
            if key == ROLE_ENV:
                return value.strip().strip('\'"').lower()
    except OSError:
        pass
    return ''


def gate_kind(role, target, origin_main):
    """'light' (import check + backup + restart + health check + rollback, no tests) for a non-Main machine (role set, not main) deploying exactly the
    commit origin/main already holds, i.e. verified on Main; 'full' (the whole suite) for Main, an unset role or any
    commit not known to be origin/main."""
    return 'light' if role and role != 'main' and target and target == origin_main else 'full'


def smoke_reason(output, limit=600):
    """Short reason for a failed smoke run: the pytest summary's failing node ids with their error line; never a warning
    line."""
    lines = [line.strip() for line in output.splitlines()]
    failed = [line for line in lines if re.match(r'(FAILED|ERROR) \S+', line)]
    if failed:
        return '; '.join(failed)[:limit]
    tail = [line for line in lines if line and not re.search(r'warning|^\s*(from|import|return)\b|^-- Docs:', line, re.I)
            and not line.startswith(('/', 'tests/', '  '))]
    return (tail[-1] if tail else 'no pytest summary in the output')[:limit]


def suite_report(output, limit=1400):
    """The receipt text of a finished suite run: the failed tests and the last line, or the flaky tests it recorded."""
    lines = output.strip().splitlines()
    last = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith(('Full suite failed', 'Full suite passed'))), None)
    if last is None:
        return output.strip()[-300:]
    start = last
    while start > 0 and lines[start - 1].startswith(('  ', 'Failed tests', 'Flaky tests')):  # the test lists above it
        start -= 1
    return '\n'.join(lines[start:])[-limit:]


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(value, indent=2))
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def run(argv, cwd=None, timeout=300, check=True, env=None, withdrawn=None):
    """`withdrawn`: asked every second; once true the whole command is ended and the deploy stops (nothing has changed yet)."""
    if withdrawn is None:
        result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    else:
        result = run_until(argv, cwd, timeout, env, withdrawn)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(map(str, argv[:3]))} failed: {(result.stderr or result.stdout).strip()[-300:]}")
    return result


def run_until(argv, cwd, timeout, env, withdrawn):
    process = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                               start_new_session=True)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                out, err = process.communicate(timeout=min(1, max(0.01, deadline - time.monotonic())))
                return subprocess.CompletedProcess(argv, process.returncode, out, err)
            except subprocess.TimeoutExpired:
                if withdrawn():
                    raise Stop('cancelled', 'request withdrawn before the restart') from None
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout) from None
    finally:
        for number, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, number)
                    process.wait(wait)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
        try:
            os.killpg(process.pid, signal.SIGKILL)  # test children whose parent is already gone
        except (ProcessLookupError, PermissionError):
            pass


class Stop(Exception):
    """Ends the deploy with a status before anything was changed."""

    def __init__(self, status, reason, repairable=False):
        super().__init__(reason)
        self.status = status
        self.repairable = repairable  # a code change can fix it (failing tests or health), unlike busy/lock/setup problems


class HealthFailed(RuntimeError):
    """The health check still failed at its deadline."""


def access_disabled(db):
    """The instance's access switch (ai_manager/access.py KEY), read-only; an unreadable database counts as enabled."""
    try:
        with closing(sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='access_disabled'").fetchone()
        return bool(row) and json.loads(row[0]) is True
    except (sqlite3.Error, ValueError):
        return False


SESSIONS_NOTE = 'sessions table rebuilt; everyone must log in again'
# integrity_check lines that name an object: they are about `sessions` only when it is one of its own indexes/columns/trees.
SESSION_LINES = (r'row \d+ missing from index (\S+)', r'non-unique entry in index (\S+)',
                 r'wrong # of entries in index (\S+)', r'NULL value in (\w+)\.\w+', r'CHECK constraint failed in (\w+)',
                 r'Tree (\d+) page \d+.*')
# lines that carry no object name (a damaged page); acceptable only next to a line that blames `sessions`.
PAGE_LINES = (r'\*\*\* in database \w+ \*\*\*', r'Page \d+: never used', r'Page \d+: btreeInitPage\(\) returns error code \d+',
              r'Page \d+: free space corruption', r'Freelist: .*')


def integrity_problems(conn):
    """The lines of PRAGMA integrity_check other than 'ok' (empty when the database is intact)."""
    rows = [str(row[0]) for row in conn.execute('PRAGMA integrity_check')]  # one row may hold several lines
    lines = [line for row in rows for line in row.splitlines() if line.strip()]
    return [] if lines == ['ok'] else lines


def sessions_only(conn, problems):
    """True when every integrity_check line is about the `sessions` table or one of its indexes (and at least one is).
    Anything that cannot be attributed to them, or names another table/index, is other damage and stops the deploy."""
    names, roots = set(), set()
    for name, root in conn.execute("SELECT name, rootpage FROM sqlite_master WHERE tbl_name='sessions'"):
        names.add(name)
        roots.add(str(root))
    if not problems or not names:
        return False
    blamed = False
    for line in problems:
        line = line.strip()
        for pattern in SESSION_LINES:
            found = re.fullmatch(pattern, line)
            if found:
                ours = found.group(1) in (roots if line.startswith('Tree') else names) if found.groups() else True
                if not ours:
                    return False
                blamed = blamed or bool(found.groups())
                break
        else:
            if not any(re.fullmatch(pattern, line) for pattern in PAGE_LINES):
                return False
    return blamed


def rebuild_sessions(path):
    """Recreate `sessions` and its indexes empty with the schema they had, in the database file `path` (service stopped).
    The damaged table is unhooked from the schema without reading its pages, VACUUM rebuilds the file without it, and
    the original CREATE statements make the new empty table. Raises unless the result passes integrity_check."""
    with closing(sqlite3.connect(path, timeout=30, isolation_level=None)) as conn:
        statements = [sql for _, sql in conn.execute(
            "SELECT type, sql FROM sqlite_master WHERE tbl_name='sessions' AND sql IS NOT NULL ORDER BY type='table' DESC")]
        if not statements or not statements[0].upper().startswith('CREATE TABLE'):
            raise RuntimeError('sessions schema not found')
        conn.execute('PRAGMA writable_schema=ON')
        conn.execute("DELETE FROM sqlite_master WHERE tbl_name='sessions'")
        conn.execute('PRAGMA writable_schema=OFF')
    with closing(sqlite3.connect(path, timeout=30, isolation_level=None)) as conn:
        conn.execute('VACUUM')
        for sql in statements:
            conn.execute(sql)
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        if problems := integrity_problems(conn):
            raise RuntimeError('rebuilt database still fails the integrity check: ' + '; '.join(problems[:3]))
        if conn.execute('PRAGMA foreign_key_check').fetchone() or conn.execute('SELECT count(*) FROM sessions').fetchone()[0]:
            raise RuntimeError('rebuilt database failed its checks')


class Deploy:
    def __init__(self, config, sleep=time.sleep):
        self.config, self.sleep = config, sleep
        self.repo, self.data = Path(config['repo']), Path(config['data'])
        self.root = self.data / 'deploy'
        self.db = self.data / 'manager.sqlite3'
        self.url = config.get('url', 'http://127.0.0.1:8787')
        systemctl = config.get('systemctl', ['systemctl', '--user'])
        service = config.get('service', 'linko-bot-manager.service')
        self.commands = {'stop': [*systemctl, 'stop', service], 'start': [*systemctl, 'start', service],
                         **config.get('service_cmds', {})}
        # Other instances of this one code copy (README "Multiple instances"): restarted and health-checked with it,
        # each with its own data directory, database snapshot, checkout fence and port.
        self.instances = [{'name': i['name'], 'data': Path(i['data']), 'url': i['url'], 'adapter': i.get('adapter'),
                           'cmds': i.get('service_cmds') or {
            action: [*systemctl, action, i['service']] for action in ('stop', 'start')}}
            for i in config.get('instances', [])]
        self.id = None
        self.damaged = {}  # live database path -> integrity lines, when only `sessions` is damaged (heal_sessions)
        self.flaky_note = ''
        self.root_files = None  # what the installed cloud approval service becomes with this deploy; None: it stays as it is
        self.setup = None  # installed runtime adapter until a project request selects its saved setup

    def select_setup(self, request):
        setup = request.get('setup')
        if setup is None:
            # Pre-upgrade/host CLI requests resolve the same saved setup, including explicit removal.
            if not request.get('project_id') and not self.db.is_file():
                return
            project = self.query('SELECT id,path FROM projects WHERE id=?', (request['project_id'],)) if (
                request.get('project_id')) else self.query('SELECT id,path FROM projects WHERE path=?', (str(self.repo),))
            if project:
                request.update(project_id=project[0], repo=project[1])
                saved = self.query('SELECT value FROM settings WHERE key=?', ('deploy_setup:' + project[0],))
                setup = json.loads(saved[0]) if saved else (
                    {'runtime': self.config} if Path(project[1]).resolve() == self.repo.resolve() else None)
                if setup is None:
                    raise ValueError('no deploy setup')
                request['setup'] = setup
            elif request.get('project_id'):
                raise ValueError('no deploy setup')
            else:
                return  # Initial operator bootstrap before this runtime has a registered project.
        if 'runtime' in setup:
            # The runtime setup is always the live installed.json, never a copy frozen in the DB or the request.
            # (This process was itself started from that file or an explicit --config; re-read it for changes since.)
            runtime = read(self.root / 'installed.json') or self.config
            if not isinstance(runtime, dict) or not runtime.get('repo'):
                raise ValueError('Runtime deploy setup: ' + str(self.root / 'installed.json') + ' is missing or unreadable')
            if Path(runtime['repo']).resolve() != Path(request['repo']).resolve():
                raise ValueError('Deploy setup repository mismatch')
            # Keep host timing overrides; all runtime operations use the saved installation.
            self.__init__({**runtime, **{k: v for k, v in self.config.items()
                                      if k in {'health_seconds', 'poll_seconds', 'idle_seconds', 'test_seconds', 'instances'}}}, self.sleep)
            self.id = request['id']
            return
        self.setup = validate_setup(setup)
        self.instances = []  # an external project's deploy never restarts this application's instances
        if request.get('emergency'):
            raise ValueError('Normal project deploys cannot use host emergency mode')
        self.repo = Path(request['repo'])
        self.receipt = self.root / 'projects' / (hashlib.sha256(str(self.repo.resolve()).encode()).hexdigest() + '.json')
        service = self.setup.get('service')
        self.commands = {'stop': ['systemctl', '--user', 'stop', service] if service else ['true'],
                         'start': self.setup.get('deploy_command') or ['systemctl', '--user', 'start', service]}

    @property
    def last_good(self):
        return self.receipt if self.setup else self.root / 'last_good.json'

    def hook(self, name, backup=None, commit=None):
        env = {**os.environ, 'DEPLOY_BACKUP_DIR': str(backup or self.backup_dir),
               'DEPLOY_REPO': str(self.repo), 'DEPLOY_COMMIT': commit or self.target or '',
               'DEPLOY_PREVIOUS': self.previous or ''}
        return run(self.setup[name], cwd=self.repo, timeout=120, env=env)

    def service(self, action):
        if self.setup and action == 'start' and self.setup.get('deploy_command'):
            return self.hook('deploy_command')
        result, failures = None, []
        commands = [('Main', self.commands[action]), *((i['name'], i['cmds'][action]) for i in self.instances)]
        for name, argv in commands:
            try:
                response = run(argv, cwd=self.repo, timeout=120)
                if result is None and not failures:
                    result = response
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                if action != 'start' or self.setup:
                    raise
                detail = 'start command timed out' if isinstance(error, subprocess.TimeoutExpired) else str(error)
                failures.append(f'{name}: {detail}')
        if failures:
            raise RuntimeError('service start failed for ' + '; '.join(failures))
        return result

    def databases(self):
        """(label, path) of every database this deploy must keep idle, back up and restore: main first."""
        return [('', self.db)] + [(i['name'] + ':', i['data'] / 'manager.sqlite3') for i in self.instances
                                  if (i['data'] / 'manager.sqlite3').is_file()]

    def fences(self, wait):
        """The checkout fence of this application and of every instance, so no work starts in any of them."""
        stack = ExitStack()
        try:
            for data in [self.data, *(i['data'] for i in self.instances)]:
                stack.enter_context(fence.hold(data, True, wait=wait))
        except BaseException:
            stack.close()
            raise
        return stack

    @property
    def branch(self):
        return fence.main_branch(self.repo, None if self.setup else self.config.get('branch'))

    # ---- bookkeeping --------------------------------------------------------------------------------------------
    def log(self, text):
        line = time.strftime('%Y-%m-%d %H:%M:%S ') + text
        print(line, flush=True)
        with (self.root / 'deploy.log').open('a') as stream:
            stream.write(line + '\n')

    def state(self, phase, **extra):
        atomic(self.root / 'state.json', {'id': self.id, 'phase': phase, 'at': time.time(), 'pid': os.getpid(), **extra})
        self.log('phase ' + phase)

    def git(self, *args, check=True):
        return run(['git', '-C', str(self.repo), *args], check=check).stdout.strip()

    def request(self):
        value = read(self.root / 'request.json')
        return value if value and value.get('id') == self.id else None

    def finish(self, request, status, reason, **extra):
        result = {'id': self.id, 'status': status, 'reason': reason[:1500], 'finished_at': time.time(),
                  'requested_at': request.get('requested_at'), 'project_id': request.get('project_id'),
                  'task_id': request.get('task_id'), 'source': request.get('source'), 'conversation_id': request.get('conversation_id'), **extra}
        atomic(self.root / 'results' / (self.id + '.json'), result)
        atomic(self.root / 'result.json', result)
        if request.get('project_id'):
            key = hashlib.sha256(request['project_id'].encode()).hexdigest()
            atomic(self.root / 'project-results' / (key + '.json'), result)
        stamp = time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(result['finished_at']))
        (self.root / 'last-deploy.txt').write_text(f"{stamp} - {status.replace('_', ' ')}: {result['reason']}\n")
        self.log(f"result {status}: {result['reason']}")
        (self.root / 'state.json').unlink(missing_ok=True)
        if self.request():
            (self.root / 'request.json').unlink(missing_ok=True)
        if (read(self.root / 'emergency.json') or {}).get('id') == self.id:
            (self.root / 'emergency.json').unlink(missing_ok=True)
        return result

    # ---- idle, holds, health -------------------------------------------------------------------------------------
    def query(self, sql, args=()):
        with closing(sqlite3.connect(f'file:{self.db}?mode=ro', uri=True, timeout=10)) as conn:
            return conn.execute(sql, args).fetchone()

    def busy(self):
        # One SQLite snapshot; queued/held/retry-waiting tasks are durable, not active writers.
        busy = {}
        for label, db in self.databases():
            with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=10)) as conn:
                conn.execute('BEGIN')
                busy.update({label + name: n for name, sql in IDLE.items() if (n := conn.execute(sql).fetchone()[0])})
        if self.root_files and root_update.status().get('applying'):
            busy['cloud_change'] = 1  # a Tailscale or Cloudflare change is being applied
        return busy

    def blockers(self):
        """Bounded identities only: never log task input, output or credentials."""
        checks = {
            'executions': "SELECT id,task_id,agent_id,status,pid,started_at,retry_at,delivery FROM executions "
                          "WHERE finished_at IS NULL OR delivery='running' LIMIT 20",
            'tasks': "SELECT id,state,lease_owner,updated_at FROM tasks "
                     "WHERE lease_owner IS NOT NULL OR state='running' LIMIT 20",
            'messages': "SELECT id,execution_id,status FROM messages WHERE status IN ('queued','streaming') LIMIT 20",
        }
        found = {}
        for label, db in self.databases():
            with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=10)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute('BEGIN')
                found.update({label + name: [dict(row) for row in conn.execute(sql)] for name, sql in checks.items()})
        return found

    def check_request(self, request):
        """A withdrawn request or a paused project stops the deploy before anything changes."""
        if not self.request():
            raise Stop('cancelled', 'request withdrawn before the restart')
        emergency = request.get('emergency') or (read(self.root / 'emergency.json') or {}).get('id') == self.id
        if not emergency and (read(self.root / 'state.json') or {}).get('phase') in {'testing', 'waiting_idle'} and (
                time.time() - request.get('requested_at', time.time()) >= IDLE_SECONDS):
            raise Stop('cancelled', 'deploy request expired after 30 minutes; merged work stays on main')
        if request.get('source') == 'auto' and request.get('project_id') and not emergency:
            status = self.query('SELECT status FROM projects WHERE id=?', (request['project_id'],))
            if not status or status[0] != 'active':
                raise Stop('cancelled', 'project is paused or removed')

    def http(self, path, cookie=None, url=None, method=None, headers=None):
        req = urllib.request.Request((url or self.url) + path, method=method, data=b'' if method == 'POST' else None)
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        if cookie:
            req.add_header('Cookie', 'ai_manager_session=' + cookie)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def running_commit(self):
        if self.setup:
            return (read(self.last_good) or {}).get('commit')
        try:
            status, body = self.http('/api/auth-status')
            return json.loads(body).get('release_commit') if status == 200 else None
        except (OSError, ValueError):
            return None

    def code_views(self):
        """Before anything stops: every instance behind a host adapter must be able to start this commit
        (ai_manager/code_view.py inspect). A whole-checkout adapter must mount this checkout and its user must read
        every tracked file through the shared group (a file this user owns that lost the group's read, e.g. rewritten
        with mode 600, is granted g:GROUP:rX again); a legacy per-path adapter must list every runtime path."""
        for instance in self.instances:
            report = code_view.inspect(self.repo, instance['name'], instance.get('adapter'), repair=True)
            if report.problems:
                raise Stop('failed', f"instance {instance['name']} " + '; '.join(report.problems))
            for note in report.notes:
                self.log(f"instance {instance['name']}: {note}")

    def instances_current(self, commit):
        for instance in self.instances:
            try:
                status, body = self.http('/api/auth-status', url=instance['url'])
                if status != 200 or json.loads(body).get('release_commit') != commit:
                    return False
            except (OSError, ValueError):
                return False
        return True

    def health(self, commit):
        """App responds with the expected code, scheduler runs, auth boundary holds and a session works."""
        if self.setup:
            if self.setup.get('health_command'):
                self.hook('health_command', commit=commit)
            else:
                with urllib.request.urlopen(self.setup['health_url'], timeout=5) as response:
                    if not 200 <= response.status < 300:
                        raise RuntimeError('unhealthy HTTP status: ' + str(response.status))
            return
        self.check(self.url, self.db, commit)
        for instance in self.instances:  # each instance has its own health check; any failure rolls the deploy back
            try:
                db = instance['data'] / 'manager.sqlite3'
                if access_disabled(db):
                    self.check_disabled(instance['url'])
                else:
                    self.check(instance['url'], db, commit)
            except Exception as error:
                raise RuntimeError(f"instance {instance['name']}: {error}") from error

    def check_disabled(self, url):
        """An instance whose access Main disabled answers everything with only "Error 69" (ai_manager/access.py):
        that answer proves it is up and enforcing; its release and sessions cannot be checked from outside."""
        status, body = self.http('/api/auth-status', url=url)
        if status != 503 or body.strip() != b'Error 69':
            raise RuntimeError('access disabled, but it does not answer Error 69')

    def check(self, url, db, commit):
        status, body = self.http('/api/auth-status', url=url)
        info = json.loads(body)
        if status != 200 or not info.get('scheduler_running'):
            raise RuntimeError('auth-status unhealthy or scheduler not running')
        if commit and info.get('release_commit') != commit:
            raise RuntimeError(f"service runs {str(info.get('release_commit'))[:10]}, expected {commit[:10]}")
        if self.http('/api/portfolio', url=url)[0] != 401:
            raise RuntimeError('authentication boundary failed')
        # The logged-in request needs a session. The app creates and removes it (ai_manager/deploy_health.py): the
        # deploy only reads the secret the app stored and never writes to a live database.
        secret = deploy_health.read_secret(db)
        if self.http(deploy_health.PATH, url=url, method='POST')[0] == 200:
            raise RuntimeError('health session route answers without the secret')
        status = body = None
        if secret:
            status, body = self.http(deploy_health.PATH, url=url, method='POST',
                                     headers={deploy_health.SECRET_HEADER: secret})
        if status != 200:
            previous, target = getattr(self, 'previous', None), getattr(self, 'target', None)
            if commit and previous and commit == previous != target and status in (None, 404):
                # Rolling back to a release older than the route: it cannot be asked for a session. The boundary above
                # held and the service answers; say so instead of failing a rollback for a missing feature.
                self.log('release predates the health-session route; authenticated request not checked')
                return
            raise RuntimeError(f'health session unavailable (HTTP {status}, secret {"found" if secret else "missing"})')
        token = json.loads(body)['token']
        try:
            if self.http('/api/portfolio', token, url=url)[0] != 200:
                raise RuntimeError('authenticated request failed')
        finally:
            try:
                self.http(deploy_health.PATH + '/close', url=url, method='POST',
                          headers={deploy_health.SECRET_HEADER: secret, deploy_health.TOKEN_HEADER: token})
            except OSError:
                pass  # the session expires by itself after 60 seconds

    def restore_window(self):
        return max(self.config.get('health_seconds', 60), ROLLBACK_HEALTH_SECONDS)

    def wait_health(self, commit, seconds=None):
        """Poll until `commit` is healthy, for `seconds` (default: the `health_seconds` window, how long a NEW release may
        take). The release a rollback puts back gets restore_window(): a short window plus a loaded host would report a
        rollback that worked as `rollback_failed` (the restart simply had not finished yet)."""
        deadline = time.monotonic() + (self.config.get('health_seconds', 60) if seconds is None else seconds)
        while True:
            try:
                return self.health(commit)
            except Exception as error:
                if time.monotonic() >= deadline:
                    raise HealthFailed('health check failed: ' + str(error)) from error
                self.sleep(HEALTH_RETRY_SECONDS)

    # ---- database ------------------------------------------------------------------------------------------------
    def backup(self, destination):
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.setup:
            if destination.name == 'before.sqlite3':
                self.git('bundle', 'create', str(destination.parent / 'code.bundle'), '--all')
                atomic(destination.parent / 'release.json', {'previous': self.previous, 'commit': self.target,
                                                            'repo': str(self.repo), 'setup': self.setup})
                self.hook('backup_command', backup=destination.parent)
            return
        for (_, db), target in zip(self.databases(), self.copies(destination)):
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=30)) as src, \
                    closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                if problems := integrity_problems(dst):
                    if destination.name != 'before.sqlite3' or not sessions_only(dst, problems):
                        raise RuntimeError('backup failed the integrity check')
                    # Only `sessions` is damaged: the snapshot is kept as taken; heal_sessions() rebuilds that table
                    # once the service is stopped, before anything else is changed.
                    self.damaged[db] = problems
                    self.log(f'{db}: integrity damage only in sessions: ' + '; '.join(problems[:5]))
            os.chmod(target, 0o600)

    def heal_sessions(self, backups):
        """Service stopped: for each database whose backup found damage only in `sessions`, keep a copy of the damaged
        file in the backup folder, recreate the table and its indexes empty (same schema) and re-run the integrity check.
        The file is changed in place, so its owner and ACLs (an instance's database) stay as they are. Any other
        damage, or a rebuild that does not verify, raises (the damaged copy is put back first)."""
        for (label, db), keep in zip(self.databases(), self.copies(backups / 'damaged.sqlite3')):
            if db not in self.damaged:
                continue
            with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=30)) as conn:
                problems = integrity_problems(conn)
                if problems and not sessions_only(conn, problems):
                    raise RuntimeError(f'{label or "main"} database failed the integrity check: ' + '; '.join(problems[:3]))
            keep.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            for suffix in ('', '-wal', '-shm'):
                if Path(str(db) + suffix).exists():
                    shutil.copy2(str(db) + suffix, str(keep) + suffix)
                    os.chmod(str(keep) + suffix, 0o600)
            self.log(f'{label or "main"} database: damaged copy kept in {keep.parent}')
            try:
                rebuild_sessions(db)
            except Exception:
                with closing(sqlite3.connect(keep)) as saved, closing(sqlite3.connect(db, timeout=30)) as live:
                    saved.backup(live)  # in place: the damaged file as it was, same inode
                raise
            self.log(SESSIONS_NOTE + (f' ({label[:-1]})' if label else ''))
        self.damaged.clear()

    def copies(self, path):
        """Where each database's snapshot lives: main at `path`, instances in a folder named after them beside it."""
        return [path if not label else path.parent / label[:-1] / path.name for label, _ in self.databases()]

    def restore(self, source):
        if self.setup:
            self.hook('rollback_command', backup=source.parent, commit=self.previous)
            return
        for (_, db), snapshot in zip(self.databases(), self.copies(source)):
            temp = db.with_name(db.name + '.restore')
            temp.unlink(missing_ok=True)
            with closing(sqlite3.connect(snapshot)) as src, closing(sqlite3.connect(temp)) as dst:
                src.backup(dst)
                if integrity_problems(dst):
                    raise RuntimeError('backup to restore is corrupt')
            for suffix in ('-wal', '-shm'):
                Path(str(db) + suffix).unlink(missing_ok=True)
            os.replace(temp, db)

    def prune(self):
        directory = self.root / 'backups'
        for old in sorted(directory.glob('*'), key=lambda p: p.stat().st_mtime)[:-KEEP_BACKUPS]:
            shutil.rmtree(old, ignore_errors=True)

    # ---- code ----------------------------------------------------------------------------------------------------
    def sync(self):
        if self.setup:
            return
        if self.config.get('uv'):
            run([self.config['uv'], 'sync', '--locked'], cwd=self.repo, timeout=900)

    def root_service(self, tested):
        """Decides whether this deploy updates the installed cloud approval service (scripts/root_update.py). Returns a line for
        the receipt when it should but cannot."""
        before = None if self.setup else root_update.installed()
        files = root_update.wanted(self.repo) if before else None
        if not files or files == before:
            return ''
        if not tested:
            return '; the cloud approval service stays at its version, because this deploy ran no full tests: the next one that does updates it'
        if not root_update.available():
            return ('; the cloud approval service was not updated: the host agent has to run this once, later deploys then do it: '
                    f'sudo python3 {self.repo}/scripts/cloud_approver.py install')
        self.root_before, self.root_files = before, files
        return ''

    def import_check(self, python):
        """Light gate: the checked-out code must at least import with the deploy venv (no tests run)."""
        result = run([python, '-c', IMPORT_CHECK], cwd=self.repo, timeout=120, check=False)
        if result.returncode:
            lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
            raise Stop('failed', 'import check failed: ' + (lines[-1] if lines else f'exit {result.returncode}')[:300],
                       repairable=True)

    def deps_changed(self, old, new):
        return bool(old and self.git('diff', '--name-only', old, new, '--', 'pyproject.toml', 'uv.lock', check=False))

    def legacy_machine_rewrite(self, target, head):
        """The old app may remove or reassign the Main marker while still serving."""
        if self.git('log', '-1', '--format=%P%n%ae%n%s', head).splitlines() != [
                target, 'bot-boss@linko.invalid', 'Update the shared machine list']:
            return False
        if self.git('diff', '--name-only', target, head) != MACHINE_LIST or self.git('diff', '--summary', target, head):
            return False
        try:
            document = json.loads(self.git('show', f'{target}:{MACHINE_LIST}'))
            wanted = document['machines']
            written_source = self.git('show', f'{head}:{MACHINE_LIST}')
            written_document = json.loads(written_source)
            written = written_document['machines']
            if (document != {'machines': wanted} or written_document != {'machines': written}
                    or written_source != json.dumps(written_document, indent=2)):
                return False
            wanted_mark = [row for row in wanted if row.get('main') is True]
            written_mark = [row for row in written if 'main' in row]
            if len(wanted_mark) != 1 or len(written_mark) > 1 or written_mark == wanted_mark:
                return False
            if written_mark and written_mark[0]['main'] is not True:
                return False
            legacy = [{k: v for k, v in row.items() if k != 'main'} for row in wanted]
            rewritten = [{k: v for k, v in row.items() if k != 'main'} for row in written]
        except (KeyError, ValueError, TypeError, AttributeError, RuntimeError):
            return False
        return any(rewritten == [row, *legacy[:i], *legacy[i + 1:]] for i, row in enumerate(legacy))

    def checked_head(self, target):
        head = self.git('rev-parse', 'HEAD')
        if self.git('status', '--porcelain', '--untracked-files=no') or (
                head != target and (self.setup or not self.legacy_machine_rewrite(target, head))):
            raise RuntimeError('live checkout changed after the deploy target was selected')
        return head

    def restore_tested_tree(self, target):
        head = self.checked_head(target)
        if head == target:
            return target
        tree = self.git('rev-parse', target + '^{tree}')
        restored = self.git(*BOT_IDENTITY, 'commit-tree', tree, '-p', head,
                            '-m', 'Restore tested machine list after legacy service stopped')
        self.git('merge', '--ff-only', '--no-overwrite-ignore', restored)
        self.log(f'restored tested tree after legacy machine-list commit {head[:10]}')
        return restored

    def full_suite(self, tests, target):
        # The old service keeps running during tests and can still write its checkout. Use the selected Git tree.
        with tempfile.TemporaryDirectory(prefix='linko-deploy-suite-') as tmp:
            source, data = Path(tmp) / 'code', Path(tmp) / 'data'
            data.mkdir()
            self.git('worktree', 'add', '--detach', '--quiet', str(source), target)
            try:
                env = {**{k: v for k, v in os.environ.items() if k not in session_env.SESSION_VARS},
                       flaky.JOURNAL_ENV: str(self.data / flaky.JOURNAL_NAME), flaky.COMMIT_ENV: target,
                       'AI_MANAGER_DATA': str(data), 'PYTHONPATH': str(source)}
                return run(tests, cwd=source, timeout=self.config.get('test_seconds', 3600), check=False, env=env,
                           withdrawn=lambda: not self.request())
            finally:
                self.git('worktree', 'remove', '--force', str(source))

    def rollback(self, previous, target, synced):
        if self.setup and not previous:
            return  # First release: rollback_command restores the live release from the mandatory backup.
        if not previous:
            raise RuntimeError('previous version unknown; code could not be restored')
        self.git('tag', '-f', 'linko-failed-' + self.id, target)  # keeps the failed commits reachable
        self.git('checkout', '--quiet', '--no-overwrite-ignore', self.branch)
        ancestor = run(['git', '-C', str(self.repo), 'merge-base', '--is-ancestor', previous, target], check=False)
        base = self.git('merge-base', previous, target, check=False)
        # Self-update drops local machine-list commits; restoring one stays on the branch, so later updates still run.
        if (self.git('rev-parse', 'HEAD') == target and not self.git('status', '--porcelain', '--untracked-files=no')
                and (ancestor.returncode == 0 or (base and self.git('diff', '--name-only', base, previous) == MACHINE_LIST))):
            wiki_roots = ('Wiki', 'WikiLinko')  # Protect both copies during and after migration.
            local = self.git('ls-files', '--others', '-z', '--', *wiki_roots).split('\0')
            target_paths = self.git('ls-tree', '-rz', '--name-only', previous, '--', *wiki_roots).split('\0')
            if any(a and b and (a == b or a.startswith(b + '/') or b.startswith(a + '/'))
                   for a in local for b in target_paths):
                raise RuntimeError('previous release would overwrite local Wiki files')
            self.git('reset', '--hard', '--quiet', previous)
        else:
            self.git('checkout', '--detach', '--quiet', '--no-overwrite-ignore', previous)
        if synced:
            self.sync()

    # ---- the deploy ----------------------------------------------------------------------------------------------
    def execute(self, request):
        stopped = changed = synced = tested = root_changed = False
        previous = target = None
        backups = self.root / 'backups' / self.id
        self.backup_dir, self.previous, self.target = backups, None, None
        fenced = ExitStack()  # holds the checkout fence from the final idle check to the end
        def emergency_stop():
            nonlocal stopped
            # Explicit host-only escape hatch: stop the app under the existing checkout fence,
            # then ignore stale queue records. Never race a still-live native worker.
            fenced.enter_context(self.fences(5))
            self.check_request(request)  # withdrawn (stopped) up to here: nothing has changed; from here it finishes
            self.state('emergency_backing_up')
            self.backup(backups / 'before.sqlite3')
            stopped = True
            self.service('stop')
            pids = []
            for _, db in self.databases():
                with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=10)) as conn:
                    pids += conn.execute('SELECT pid,process_start FROM executions WHERE pid IS NOT NULL').fetchall()
            def process_start(pid):
                try:
                    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
                    return fields[19] if fields[0] != 'Z' else None
                except (OSError, IndexError):
                    return None
            if any((current := process_start(pid)) and (not start or current == start) for pid, start in pids):
                raise RuntimeError('Emergency deploy refused: a recorded worker is still alive')

        try:
            self.state('testing')
            try:
                with fence.hold(self.data, True, wait=60):  # no merge may change the checkout under us
                    if self.git('status', '--porcelain', '--untracked-files=no'):
                        raise Stop('failed', 'live checkout has uncommitted changes')
                    previous = self.running_commit() or (read(self.last_good) or {}).get('commit')
                    if self.git('symbolic-ref', '-q', '--short', 'HEAD', check=False) != self.branch:
                        self.git('checkout', '--quiet', '--no-overwrite-ignore', self.branch)
                    target = self.git('rev-parse', 'HEAD')
                    if not self.setup and target != previous:
                        parent = self.git('rev-parse', '--verify', '-q', target + '^', check=False)
                        if parent and self.legacy_machine_rewrite(parent, target):
                            target = parent
                    self.previous, self.target = previous, target
            except fence.Busy as error:
                raise Stop('failed', 'live checkout is busy: ' + str(error)) from error
            if not self.setup and not previous:
                raise Stop('failed', 'previous release unknown; cannot guarantee code and database rollback')
            if (previous == target and not request.get('emergency') and self.checked_head(target) == target
                    and self.instances_current(target)):
                self.wait_health(target)
                raise Stop('success', f'{target[:10]} is already live; nothing to deploy')
            if self.setup:
                for hook in ('deploy_command', 'backup_command', 'rollback_command'):
                    skip = session_env.installer_skip(self.setup.get(hook) or [])
                    if skip:  # nothing has changed yet; the owner must ask for a desktop install explicitly
                        raise Stop('failed', f'{hook} {skip}')
            self.code_views()
            tests = None if self.setup else test_command(self.config.get('test_cmd'))
            if tests and not request.get('skip_tests') and gate_kind(
                    machine_role(self.config), target, self.git('rev-parse', '-q', '--verify', 'refs/remotes/origin/main',
                                                                check=False)) == 'light':
                self.log('light gate: commit equals origin/main (verified on Main); import check only, no tests')
                if previous and self.deps_changed(previous, target):
                    self.sync()
                    synced = True
                self.import_check(tests[0])
            elif tests and not request.get('skip_tests'):
                result = self.full_suite(tests, target)
                report = suite_report(result.stdout + result.stderr)
                if result.returncode:
                    raise Stop('failed', 'full backend suite failed: ' + report, repairable=True)
                tested = True
                if 'Full suite passed with' in report:
                    self.flaky_note = report  # deployed anyway; the receipt records the flaky tests that passed on rerun
            root_note = self.root_service(tested)
            if request.get('emergency'):
                emergency_stop()
            self.state('waiting_idle', commit=target)
            remaining = max(0, request.get('requested_at', time.time()) + IDLE_SECONDS - time.time())
            deadline = time.monotonic() + min(self.config.get('idle_seconds', IDLE_SECONDS), remaining)
            last_busy, reported_at = None, 0.0
            while True:
                self.check_request(request)
                if not request.get('emergency') and (read(self.root / 'emergency.json') or {}).get('id') == self.id:
                    if self.setup:
                        raise Stop('failed', 'Normal project deploys cannot use host emergency mode')
                    request['emergency'] = True
                    emergency_stop()
                busy = {} if request.get('emergency') else self.busy()
                if not busy:
                    # Fence: from here until the end no merge and no new task/chat can start, so the idle
                    # check below cannot be invalidated before the stop. Work that slipped in releases the fence.
                    if request.get('emergency'):
                        break
                    try:
                        fenced.enter_context(self.fences(5))
                        if not (busy := self.busy()):
                            break
                        fenced.close()
                    except fence.Busy:
                        busy = {'checkout': 1}
                if busy != last_busy or time.monotonic() - reported_at >= 30:
                    self.state('waiting_idle', commit=target, busy=busy, blockers=self.blockers())
                    self.log('waiting for idle: ' + json.dumps(busy, sort_keys=True)
                             + '; blockers: ' + json.dumps(self.blockers(), sort_keys=True))
                    last_busy, reported_at = busy, time.monotonic()
                if time.monotonic() >= deadline:
                    raise Stop('failed', 'not idle after waiting: ' + json.dumps(busy))
                self.sleep(self.config.get('poll_seconds', 5))
            self.check_request(request)
            self.checked_head(target)
            self.state('backing_up')
            if not request.get('emergency'):
                self.backup(backups / 'before.sqlite3')
            self.check_request(request)
            if not request.get('emergency') and self.busy():
                raise Stop('failed', 'work appeared during backup; will not interrupt it')
            self.state('restarting')
            stopped = True
            if not request.get('emergency'):
                self.service('stop')
            self.heal_sessions(backups)  # only when the first backup found damage confined to `sessions`
            self.backup(backups / 'stopped.sqlite3')  # consistent snapshot; nothing writes while stopped
            self.state('updating')
            changed = True
            self.git('checkout', '--quiet', '--no-overwrite-ignore', self.branch)
            target = self.target = self.restore_tested_tree(target)
            if previous and self.deps_changed(previous, target):
                self.sync()
                synced = True
            if self.root_files:
                root_changed = True
                try:
                    root_update.update(self.root_files)
                except RuntimeError as error:
                    raise HealthFailed(str(error)) from error
            self.service('start')
            self.state('verifying')
            self.wait_health(target)
            if self.root_files and (root_update.status().get('version') or {}).get('files') != self.root_files:
                raise HealthFailed('the updated cloud approval service does not answer as the deployed version')
            atomic(self.last_good, {'commit': target, 'at': time.time()})
            self.prune()
            note = ('; ' + self.flaky_note.replace('\n', ' | ')) if self.flaky_note else ''
            return self.finish(request, 'success', f'deployed {target[:10]}; health check passed{note}{root_note}',
                               commit=target, previous=previous, backup=str(backups))
        except Stop as stop:
            if stopped:
                try:
                    self.service('start')
                    self.wait_health(previous, self.restore_window())
                except Exception as restart_error:
                    return self.finish(request, 'rollback_failed', str(stop) + '; restart failed: ' + str(restart_error))
            return self.finish(request, stop.status, str(stop), commit=target, previous=previous,
                               repairable=stop.repairable)
        except Exception as error:
            if not stopped:
                return self.finish(request, 'failed', str(error), commit=target, previous=previous)
            self.state('rolling_back')
            problems = []
            for step, action in (('stop', lambda: self.service('stop')),
                                 ('code', lambda: (changed or self.setup) and self.rollback(previous, target, synced)),
                                 ('data', lambda: (changed or self.setup) and self.restore(backups / 'stopped.sqlite3')),
                                 ('cloud approval service', lambda: root_changed and root_update.restore(self.root_before))):
                try:
                    action()
                except Exception as rollback_error:  # keep going: the service must still be started
                    problems.append(f'{step} rollback failed: {str(rollback_error)[:200]}')
            try:
                if not self.setup:  # The saved rollback command restores/restarts the external release itself.
                    self.service('start')
                if not problems:
                    self.wait_health(previous, self.restore_window())
            except Exception as start_error:
                problems.append(f'restart/health failed: {str(start_error)[:200]}')
            if problems:
                return self.finish(request, 'rollback_failed', f'{str(error)[:200]}; ' + '; '.join(problems),
                                   commit=target, previous=previous, backup=str(backups))
            if not changed:
                return self.finish(request, 'failed', str(error)[:300] + '; service restarted',
                                   commit=target, previous=previous, repairable=isinstance(error, HealthFailed))
            return self.finish(request, 'rolled_back', f'{str(error)[:300]}; code and data restored to '
                               f'{(previous or "backed-up release")[:20]}', commit=target, previous=previous, backup=str(backups),
                               repairable=isinstance(error, HealthFailed))
        finally:
            fenced.close()

    def main(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.root / 'deploy.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                # A PathExists unit immediately retriggers while request.json remains.
                # Exiting here hot-loops it into start-limit-hit, losing the durable
                # consumer if the manual owner subsequently dies. Wait, then re-read
                # the request: either the owner finished or we safely take over.
                print('another deploy is running; waiting for its lock', flush=True)
                fcntl.flock(lock, fcntl.LOCK_EX)
            request = read(self.root / 'request.json')
            if not request:
                print('no deploy requested')
                return None
            if getattr(self, 'emergency', False) or (read(self.root / 'emergency.json') or {}).get('id') == request['id']:
                request['emergency'] = True
                atomic(self.root / 'request.json', request)
            self.id = request['id']
            try:
                self.select_setup(request)
            except Exception as error:
                return self.finish(request, 'failed', 'Invalid deploy setup: ' + str(error))
            result = self.execute(request)
            return result


def load_config(path, data):
    config = read(path or Path(data) / 'deploy' / 'installed.json')
    if not config:
        raise SystemExit('Deploy mechanism is not installed: run scripts/install_deploy.py once (see README)')
    return config


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--config', type=Path)
    parser.add_argument('--data', default=os.getenv('AI_MANAGER_DATA', '~/.local/share/linko-bot-manager'))
    parser.add_argument('--now', action='store_true', help='create a deploy request first (manual deploy)')
    parser.add_argument('--emergency', action='store_true', help='Host repair only: stop app and bypass stale queue records')
    args = parser.parse_args(argv)
    os.umask(0o077)
    data = Path(args.data).expanduser()
    config = load_config(args.config, data)
    deploy = Deploy(config)
    if args.now and not (deploy.root / 'request.json').exists():
        atomic(deploy.root / 'request.json', {'id': secrets.token_hex(8), 'source': 'owner', 'reason': 'manual run',
                                              'requested_at': time.time(), 'emergency': args.emergency})
    if args.emergency and (pending := read(deploy.root / 'request.json')):
        atomic(deploy.root / 'emergency.json', {'id': pending['id']})
    deploy.emergency = args.emergency
    result = deploy.main()
    return 0 if not result or result['status'] in {'success', 'cancelled'} else 1


if __name__ == '__main__':
    sys.exit(main())
