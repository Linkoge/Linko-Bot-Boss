"""Workers as a separate unprivileged Linux user. No real users, sudoers or ACLs are created: sudo, setfacl and the
installer's commands are mocked. The opt-in probe at the end checks a real installation (LINKO_ISOLATION_PROBE=1)."""
import asyncio
import importlib.util
import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_core import git, run_next, world  # noqa: F401  (fixture)

from ai_manager import core as core_module
from ai_manager import doctor, isolation, recovery
from ai_manager.codex import AppServer
from ai_manager.config import Settings
from ai_manager.isolation import Isolation
from ai_manager.providers import ClaudeServer, ProviderServer

ROOT = Path(__file__).resolve().parents[1]
ME = pwd.getpwuid(os.getuid()).pw_name


def script(name):
    sys.path.insert(0, str(ROOT / 'scripts'))
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Recorder(Isolation):
    """Real argv building; recorded instead of executed signals and ACL changes."""

    def __init__(self, toolchain=()):
        super().__init__('linko-worker', '/usr/local/lib/linko/worker-launcher.py', ME, toolchain=toolchain)
        object.__setattr__(self, 'calls', [])

    def signal(self, tag, sig, wait=True):
        self.calls.append(('signal', tag, int(sig)))
        return True

    def setfacl(self, *args):
        self.calls.append(('setfacl', *args))

    def repair_access(self, root, names, seconds):
        self.calls.append(('repair', root, tuple(names)))
        return False  # never starts the installed launcher


PREFIX = ['/usr/bin/sudo', '-n', '-u', 'linko-worker', '/usr/bin/python3', '-I', '/usr/local/lib/linko/worker-launcher.py']


# ---- launching through the fixed-argv helper ----------------------------------------------------------------------
@pytest.mark.smoke
def test_isolated_codex_worker_runs_through_the_fixed_launcher_as_the_worker_user(tmp_path):
    binary = tmp_path / "codex"
    binary.touch(mode=0o700)
    server = AppServer(Settings(data_dir=tmp_path, codex_bin=str(binary)), native=True)
    plain = server.command()
    assert plain[0] == str(binary)
    server.isolate(Recorder(), 'exec-1')
    argv = server.command()
    assert argv[:len(PREFIX)] == PREFIX
    assert argv[len(PREFIX):len(PREFIX) + 6] == ['run', '--tag', 'exec-1', 'codex', '--', 'app-server']
    assert argv[len(PREFIX) + 5:] == plain[1:]  # the configured binary replaces argv[0]; no shell anywhere


def test_isolated_claude_turns_run_as_the_worker_user_while_the_host_keeps_its_files(tmp_path):
    provider = ProviderServer(Settings(data_dir=tmp_path), native=True)
    provider.isolate(Recorder(), 'exec-2')
    assert provider.isolation and all(b.worker_tag == 'exec-2' for b in provider.backends.values())
    claude = provider.backends['claude']
    assert isinstance(claude, ClaudeServer)
    argv = claude.command()
    assert argv[0] == sys.executable and 'sudo' not in argv[0]  # the host process stays the service user's
    assert json.loads(argv[argv.index('--worker-prefix') + 1]) == PREFIX
    assert argv[argv.index('--worker-tag') + 1] == 'exec-2'

    from ai_manager.claude_host import Host
    host = Host(tmp_path, '/opt/claude', True, PREFIX, 'exec-2')
    assert host.command(['/opt/claude', '-p', '--model', 'm'], '/work') == [
        *PREFIX, 'run', '--tag', 'exec-2', '--cwd', '/work', 'claude', '--', '-p', '--model', 'm']
    assert Host(tmp_path / 'b', '/opt/claude', True).command(['/opt/claude', '-p'], '/work') == ['/opt/claude', '-p']


def test_isolated_worker_is_signalled_through_the_launcher_because_its_processes_belong_to_another_user(
        tmp_path, monkeypatch):
    server = AppServer(Settings(data_dir=tmp_path), native=True)
    recorder = Recorder()
    server.isolate(recorder, 'exec-3')
    server.process = SimpleNamespace(pid=4242)

    def denied(pid, sig):
        raise PermissionError
    monkeypatch.setattr(os, 'killpg', denied)
    server._signal(signal.SIGTERM)
    assert recorder.calls == [('signal', 'exec-3', int(signal.SIGTERM))]


def test_kill_helper_argv_is_fixed(monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kw: seen.append(argv) or SimpleNamespace(returncode=0))
    assert Isolation('linko-worker', '/usr/local/lib/linko/worker-launcher.py', ME).signal('exec-4', signal.SIGKILL)
    assert seen == [[*PREFIX, 'kill', '--tag', 'exec-4', '--signal', str(int(signal.SIGKILL))]]


def test_orphan_recovery_signals_an_isolated_worker_by_its_execution_tag(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(recovery.isolation, 'detect', lambda: recorder)
    monkeypatch.setattr(recovery, 'owned_alive', lambda row: True)
    pid = os.getpid()
    row = {'id': 'exec-5', 'pid': pid, 'process_start': 'x', 'recovery_reason': None, 'retry_count': 0}
    cmdline = b'\0'.join([b'/usr/bin/sudo', b'run', b'--tag', b'exec-5', b'codex', b'--', b'app-server'])
    real = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda self: cmdline if self == Path(f'/proc/{pid}/cmdline') else real(self))
    monkeypatch.setattr(os, 'getpgid', lambda p: p + 1)  # not a group we own: never killpg it
    assert recovery.reap_orphan(row, force=True) is True
    assert recorder.calls == [('signal', 'exec-5', int(signal.SIGKILL))]


# ---- core: isolated when installed, warns and still runs when not --------------------------------------------------
@pytest.mark.smoke
@pytest.mark.parametrize("no_new_privileges", [False, True])
def test_core_runs_the_worker_as_the_worker_user_and_opens_only_its_workspace(world, monkeypatch, no_new_privileges):  # noqa: F811
    recorder = Recorder()
    monkeypatch.setattr(core_module.isolation, 'detect', lambda: recorder)
    monkeypatch.setattr(core_module.isolation, 'no_new_privileges', lambda: no_new_privileges)
    task = world.tasks.add(world.project['id'], 'isolated work')
    import asyncio
    done = asyncio.run(run_next(world))
    if no_new_privileges:
        assert done['state'] == 'failed'
        assert 'NoNewPrivileges enabled' in done['blocker']
        assert recorder.calls == []
        return
    assert done['state'] == 'done'
    execution = world.db.one("SELECT id FROM executions WHERE task_id=?", (task['id'],))['id']
    event = world.db.one("SELECT payload FROM events WHERE task_id=? AND kind='worker.isolation'", (task['id'],))
    assert json.loads(event['payload']) == {'user': 'linko-worker'}
    workspace = Path(done['workspace'])
    gates = [c for c in recorder.calls if c[0] == 'setfacl' and c[1] == '-m' and c[2].count(':') == 2]
    opened = [(c[2], c[3]) for c in gates if not c[2].endswith('--x')]
    # Opened read/write for the run, then closed again; the project checkout is readable and its .git writable.
    assert (f'u:linko-worker:rwx', str(workspace)) in opened
    assert (f'u:linko-worker:r-x', str(world.app)) in opened
    assert opened[-2:] == [('u:linko-worker:---', str(workspace)), ('u:linko-worker:---', str(world.app))]
    assert not world.core.gates and execution


def test_core_falls_back_to_same_user_mode_with_a_visible_warning(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(core_module.isolation, 'detect', lambda: None)
    task = world.tasks.add(world.project['id'], 'plain work')
    import asyncio
    assert asyncio.run(run_next(world))['state'] == 'done'  # never stalls the queue
    event = world.db.one("SELECT payload FROM events WHERE task_id=? AND kind='worker.isolation'", (task['id'],))
    assert json.loads(event['payload']) == {'warning': isolation.WARNING}
    assert "your user's rights" in isolation.WARNING


def test_settings_api_shows_the_same_user_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, 'detect', lambda path=isolation.CONFIG: None)
    assert isolation.status() == {'active': False, 'user': None, 'warning': isolation.WARNING}
    html = (ROOT / 'ai_manager/static/index.html').read_text()
    assert 'id="worker-isolation-warning"' in html
    assert 'worker_isolation' in (ROOT / 'ai_manager/static/app.js').read_text()


def test_detect_requires_a_root_owned_unwritable_launcher_and_this_service_user(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_MANAGER_WORKER_ISOLATION", raising=False)
    launcher = tmp_path / 'worker-launcher.py'
    launcher.write_text('#')
    launcher.chmod(0o755)
    config = tmp_path / 'worker.json'
    worker = next(p.pw_name for p in pwd.getpwall() if p.pw_uid != os.getuid())
    config.write_text(json.dumps({'worker_user': worker, 'service_user': ME, 'launcher': str(launcher),
                                  'toolchain': ['/opt/tools']}))
    found = isolation.detect(config, root_uid=os.getuid())
    assert found and found.user == worker and found.toolchain == ('/opt/tools',)
    assert isolation.detect(config) is None  # owned by this user, not root: no boundary
    assert isolation.detect(tmp_path / 'missing.json', root_uid=os.getuid()) is None
    launcher.chmod(0o775)
    assert isolation.detect(config, root_uid=os.getuid()) is None
    launcher.chmod(0o755)
    monkeypatch.setenv('AI_MANAGER_WORKER_ISOLATION', 'off')
    assert isolation.detect(config, root_uid=os.getuid()) is None


def test_closing_keeps_toolchain_directories_readable():
    recorder = Recorder(toolchain=('/srv/manager',))
    recorder.close('/srv/manager', '/srv/other')
    assert recorder.calls == [('setfacl', '-m', 'u:linko-worker:r-x', '/srv/manager'),
                              ('setfacl', '-m', 'u:linko-worker:---', '/srv/other')]


def test_blanket_nopasswd_detection():
    assert isolation.blanket_nopasswd('User mint1 may run:\n    (ALL : ALL) NOPASSWD: ALL\n')
    assert isolation.blanket_nopasswd('    (ALL) NOPASSWD: ALL')
    assert not isolation.blanket_nopasswd(
        '    (linko-worker) NOPASSWD: /usr/bin/python3 -I /usr/local/lib/linko/worker-launcher.py run *\n'
        '    (root) NOPASSWD: /usr/bin/python3 -I /usr/local/lib/linko/repair-launcher.py --data /d tick\n'
        '    (ALL : ALL) ALL\n')


# ---- the launcher (runs as the worker user) -----------------------------------------------------------------------
def test_launcher_execs_only_configured_programs_with_a_clean_environment(tmp_path, monkeypatch):
    launcher = script('worker_launcher')
    config = tmp_path / 'worker.json'
    config.write_text(json.dumps({'programs': {'codex': '/opt/codex'}, 'path': '/opt/bin:/usr/bin'}))
    monkeypatch.setenv('XAI_API_KEY', 'never-passed')
    seen = []
    monkeypatch.setattr(os, 'execve', lambda binary, argv, env: seen.append((binary, argv, env)))
    monkeypatch.setattr(os, 'chdir', lambda path: seen.append(path))
    assert launcher.main(['run', '--tag', 'exec-6', '--cwd', '/work', 'codex', '--', 'app-server', '-c', 'a=1'],
                         config) == 0
    path, (binary, argv, env) = seen
    assert path == '/work' and binary == '/opt/codex' and argv == ['/opt/codex', 'app-server', '-c', 'a=1']
    assert env['LINKO_WORKER_TAG'] == 'exec-6' and env['PATH'] == '/opt/bin:/usr/bin' and 'XAI_API_KEY' not in env
    assert launcher.main(['run', '--tag', 'exec-6', 'bash', '--', '-c', 'id'], config) == 2  # not configured
    assert launcher.main(['run', '--tag', 'bad tag', 'codex', '--'], config) == 2
    assert launcher.main(['shell'], config) == 2
    monkeypatch.setattr(os, 'getuid', lambda: 0)
    assert launcher.main(['probe'], config) == 2  # never as root


def test_launcher_kill_finds_only_tagged_processes_of_its_user(tmp_path, monkeypatch):
    launcher = script('worker_launcher')
    proc = tmp_path / 'proc'
    for pid, environ in ((101, b'A=1\0LINKO_WORKER_TAG=exec-7\0'), (102, b'LINKO_WORKER_TAG=exec-70\0'),
                         (103, b'LINKO_WORKER_TAG=exec-7\0')):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / 'environ').write_bytes(environ)
    (proc / 'self').mkdir()
    assert sorted(launcher.tagged('exec-7', proc)) == [101, 103]
    assert list(launcher.tagged('exec-7', proc, uid=os.getuid() + 1)) == []


def test_launcher_probe_reports_reachable_paths(tmp_path, capsys):
    launcher = script('worker_launcher')
    secret = tmp_path / 'secret'
    secret.write_text('x')
    assert launcher.main(['probe', '--read', str(secret), '--read', str(tmp_path / 'missing'),
                          '--write', str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['read'] == {str(secret): True, str(tmp_path / 'missing'): False}
    assert result['write'] == {str(tmp_path): True}


# ---- the installer ------------------------------------------------------------------------------------------------
@pytest.fixture
def host(tmp_path):
    installer = script('install_worker_user')
    home = tmp_path / 'home'
    data = home / '.local/share/linko-bot-manager'
    for path in (data / 'assignment-workspaces/task-a', data / 'repair', home / '.ssh', home / '.config',
                 home / 'projects/app', home / 'projects/other', home / 'tools/bin'):
        path.mkdir(parents=True)
    (data / 'manager.sqlite3').write_text('')
    codex = home / 'tools/bin/codex'
    codex.write_text('#!/bin/sh\n')
    layout = installer.Layout(lib=tmp_path / 'lib', etc=tmp_path / 'etc', sudoers_dir=tmp_path / 'sudoers.d')
    options = installer.Options(service=ME, home=home, data=data, worker='linko-test-no-such-user',
                                worker_home=tmp_path / 'worker-home', projects=[home / 'projects'],
                                programs={'codex': str(codex), 'claude': str(home / 'tools/bin/claude')},
                                toolchain=[home / 'tools'], git_name='Owner', git_email='owner@example.invalid')
    return SimpleNamespace(installer=installer, home=home, data=data, layout=layout, options=options)


def fake_run(seen):
    def run(argv, **kwargs):
        seen.append(argv)
        if 'visudo' in argv[0]:
            return subprocess.run(argv, capture_output=True, text=True, timeout=30)
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    return run


@pytest.mark.smoke
def test_installer_plan_sudoers_launchers_and_closed_spool(host):
    installer, options, layout = host.installer, host.options, host.layout
    steps = installer.install_plan(options, layout)
    by_path = {str(s.detail.get('path')): s for s in steps if s.kind in ('write', 'sudoers')}
    repair = by_path[str(layout.repair_launcher)]
    assert repair.detail['owner'] == 'root:root' and repair.detail['mode'] == 0o755
    assert repair.detail['content'] == (ROOT / 'scripts/emergency_repair.py').read_text()
    worker = by_path[str(layout.worker_launcher)]
    assert worker.detail['owner'] == 'root:root' and worker.detail['mode'] == 0o755
    sudoers = by_path[str(layout.sudoers)]
    assert sudoers.detail['mode'] == 0o440 and sudoers.detail['owner'] == 'root:root'
    text = sudoers.detail['content']
    launcher = f'/usr/bin/python3 -I {layout.worker_launcher}'
    assert f'Cmnd_Alias LINKO_WORKER = {launcher} run *, {launcher} kill *, {launcher} probe *' in text
    assert (f'Cmnd_Alias LINKO_REPAIR = /usr/bin/python3 -I {layout.repair_launcher} --data {host.data} tick'
            in text)
    assert f'{ME} ALL=(linko-test-no-such-user) NOPASSWD: LINKO_WORKER' in text
    assert f'{ME} ALL=(root) NOPASSWD: LINKO_REPAIR' in text
    rules = [line for line in text.splitlines() if 'NOPASSWD' in line]
    assert len(rules) == 2 and not any(line.rstrip().endswith('NOPASSWD: ALL') for line in rules)
    useradd = next(s.detail['argv'] for s in steps if s.detail.get('argv', [''])[0] == 'useradd')
    assert '--shell' in useradd and '/usr/sbin/nologin' in useradd and '-G' not in useradd and '--groups' not in useradd
    acl = [s.detail['argv'] for s in steps if s.detail.get('argv', [''])[0] == 'setfacl']
    worker_user = 'u:linko-test-no-such-user:'
    # The spool, secrets, database and other projects are closed; the worker never gets write access in the data dir.
    for closed in (host.data / 'repair', host.home / '.ssh', host.home / '.config', host.data / 'manager.sqlite3',
                   host.home / 'projects/other', host.data / 'assignment-workspaces/task-a'):
        assert ['setfacl', '-P', '-m', worker_user + '---', str(closed)] in acl, closed
    assert not any(str(host.data) in a[-1] and ('w' in a[-2].split(':')[-1]) for a in acl)
    assert ['setfacl', '-P', '-m', worker_user + '--x', str(host.data)] in acl
    assert ['setfacl', '-P', '-R', '-m', f'{worker_user}rX,d:{worker_user}rX', str(host.home / 'tools')] in acl
    config = json.loads(by_path[str(layout.config)].detail['content'])
    assert config['worker_user'] == 'linko-test-no-such-user' and config['launcher'] == str(layout.worker_launcher)
    assert 'safe' in by_path[str(options.worker_home / '.gitconfig')].detail['content']


def test_installer_sudoers_passes_visudo_and_install_is_idempotent(host):
    installer, layout = host.installer, host.layout
    if not (shutil.which('visudo') or os.path.exists('/usr/sbin/visudo')):
        pytest.skip('visudo is not available')
    seen = []
    installer.apply(installer.install_plan(host.options, layout), fake_run(seen), output=lambda line: None)
    assert any('visudo' in argv[0] and argv[1] == '-cf' for argv in seen)
    files = {p: p.read_text() for p in (layout.sudoers, layout.config, layout.worker_launcher, layout.repair_launcher)}
    assert installer.check_sudoers(layout.sudoers)[0] is True
    assert oct(layout.sudoers.stat().st_mode & 0o777) == '0o440'
    again = installer.install_plan(host.options, layout)
    assert [s.describe() for s in again] == [s.describe() for s in installer.install_plan(host.options, layout)]
    installer.apply(again, fake_run([]), output=lambda line: None)
    assert {p: p.read_text() for p in files} == files
    assert not list(layout.sudoers_dir.glob('.linko-*'))  # no leftover candidates


def test_installer_refuses_a_sudoers_file_visudo_rejects(host, monkeypatch):
    installer, layout = host.installer, host.layout
    monkeypatch.setattr(installer, 'check_sudoers', lambda path, run=None: (False, 'syntax error'))
    with pytest.raises(RuntimeError, match='sudoers check failed'):
        installer.apply(installer.install_plan(host.options, layout), fake_run([]), output=lambda line: None)
    assert not layout.sudoers.exists()


def test_installer_dry_run_changes_nothing(host, monkeypatch, capsys):
    installer = host.installer
    monkeypatch.setattr(installer, 'defaults', lambda *a, **k: host.options)
    monkeypatch.setattr(installer, 'Layout', lambda: host.layout)
    monkeypatch.setattr(installer, 'apply', lambda *a, **k: pytest.fail('dry run applied steps'))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('dry run ran a command'))
    install_plan = installer.install_plan
    monkeypatch.setattr(installer, 'install_plan', lambda options: install_plan(options, host.layout))
    assert installer.main(['install', '--dry-run']) == 0
    out = capsys.readouterr().out
    assert 'run: useradd' in out and 'sudoers: ' in out and 'run: setfacl' in out
    assert not host.layout.lib.exists() and not host.layout.sudoers_dir.exists()


def test_installer_rejects_privileged_worker_and_unsafe_paths(host, monkeypatch):
    installer, options = host.installer, host.options
    monkeypatch.setattr(installer, 'user', lambda name: SimpleNamespace(pw_dir=str(options.worker_home)))
    monkeypatch.setattr(installer, 'groups_of', lambda name: ['linko-worker', 'sudo'])
    with pytest.raises(ValueError, match='privileged groups'):
        installer.install_plan(options, host.layout)
    monkeypatch.setattr(installer, 'groups_of', lambda name: ['linko-worker'])
    options.data = Path('/tmp/has space')
    with pytest.raises(ValueError, match='plain absolute path'):
        installer.install_plan(options, host.layout)


def test_uninstall_restores_same_user_mode(host, monkeypatch):
    installer, layout = host.installer, host.layout
    monkeypatch.setattr(installer, 'user', lambda name: SimpleNamespace(pw_dir='/var/lib/x'))
    steps = installer.uninstall_plan(host.options, layout, remove_user=True)
    removed = [s.detail['path'] for s in steps if s.kind == 'remove']
    assert removed[0] == layout.sudoers and set(removed) == {layout.sudoers, layout.config, layout.worker_launcher,
                                                             layout.repair_launcher}
    argvs = [s.detail['argv'] for s in steps if s.kind == 'run']
    assert any(a[0] == 'find' and '-user' in a and f'{ME}:' in a for a in argvs)  # worker files back to the service user
    assert argvs[-1] == ['userdel', '--remove', 'linko-test-no-such-user']


def test_toolchain_root_never_opens_a_directory_containing_secrets_or_data(host):
    installer, options = host.installer, host.options
    uv = host.home / '.local/bin/uv'
    uv.parent.mkdir(parents=True)
    uv.write_text('')
    assert installer.toolchain_root(uv, options) == uv  # ~/.local would contain the data directory
    assert installer.toolchain_root(host.home / 'tools/bin/codex', options) == host.home / 'tools'
    assert installer.toolchain_root('/usr/bin/env', options) is None
    release = host.home / 'tools/releases/1.2.3/bin/codex'
    release.parent.mkdir(parents=True)
    release.write_text('')
    assert installer.toolchain_root(release, options) == host.home / 'tools/releases'  # survives self-updates


def test_repair_timer_uses_the_root_launcher_only_when_installed_for_this_data_dir(host, tmp_path):
    installer, layout = host.installer, host.layout
    assert installer.repair_command(host.data, layout) is None
    layout.etc.mkdir()
    layout.config.write_text(json.dumps({'data': str(host.data)}))
    layout.lib.mkdir()
    layout.repair_launcher.write_text('#')
    assert installer.repair_command(host.data, layout) is None  # not root-owned
    installer.root_owned = lambda path: True
    assert installer.repair_command(host.data, layout) == [
        '/usr/bin/sudo', '-n', '/usr/bin/python3', '-I', str(layout.repair_launcher), '--data', str(host.data), 'tick']
    assert installer.repair_command(tmp_path / 'other', layout) is None

    install_repair = script('install_repair')
    home = tmp_path / 'service-home'
    data = tmp_path / 'data'
    command = installer.repair_command(host.data, layout)
    install_repair.install(ROOT, data, home, 'origin', activate=False, privileged=command)
    unit = (home / '.config/systemd/user/linko-bot-manager-repair.service').read_text()
    assert f'ExecStart={" ".join(command)}\n' in unit  # exactly the argv the sudoers rule allows
    assert json.loads((data / 'repair/installed.json').read_text())['path']
    assert install_repair.status(data, home)['as_root'] is True
    install_repair.install(ROOT, data, home, 'origin', activate=False)
    assert 'sudo' not in (home / '.config/systemd/user/linko-bot-manager-repair.service').read_text()


# ---- the host agent: root only for its CLI turn --------------------------------------------------------------------
@pytest.mark.parametrize('provider', ['codex', 'claude'])
def test_root_repair_launcher_keeps_files_as_the_service_user_and_runs_the_agent_as_root(tmp_path, monkeypatch, provider):
    repair_module = script('emergency_repair')
    monkeypatch.delenv('SUDO_UID', raising=False)
    assert repair_module.drop_privileges() is None  # not started through sudo: unchanged same-user behaviour
    from types import SimpleNamespace

    root_cwd = tmp_path / 'neutral'
    root_cwd.mkdir()
    trusted = {'user': 0, 'group': 0, 'extra_groups': [],
               'env': {'HOME': '/private/repair-home', 'PATH': repair_module.HOST_PATH}}
    for setter in ('seteuid', 'setegid'):
        monkeypatch.setattr(repair_module.os, setter, lambda _identity: None)
    monkeypatch.setattr(repair_module, 'privileged_runtime', lambda name: (root_cwd, {**trusted, 'provider': name}))
    calls = []

    def launch(argv, **options):
        calls.append((argv, options))
        assert options.pop('provider', provider) == provider
        return SimpleNamespace(pid=123, returncode=0, wait=lambda timeout: 0)

    monkeypatch.setattr(repair_module.subprocess, 'Popen', launch)
    monkeypatch.setattr(repair_module.os, 'killpg', lambda *args: None)
    monkeypatch.setattr(repair_module.Repair, 'outcome', lambda *args, **kwargs: 'PONG')
    monkeypatch.setenv('AI_MANAGER_TMPDIR', str(tmp_path / 'scratch'))
    config = {'repo': str(tmp_path), 'path': '/opt/node/bin:/usr/bin', provider + '_bin': sys.executable}
    privileged = repair_module.Repair(tmp_path / 'privileged', config, invoker=(1000, 1000))
    plain = repair_module.Repair(tmp_path / 'plain', config)
    row = {'id': 'test-run', 'instructions': 'PONG', 'provider': provider, 'attempts': 1}
    for repair in (privileged, plain):
        with repair_module.locked(repair.root / 'run.lock') as lock:
            assert repair.provider(dict(row), lock) == 'PONG'
        log = repair.root / 'runs' / row['id'] / '1.jsonl'
        assert log.stat().st_uid == os.getuid()

    privileged_argv, options = calls[0]
    assert privileged_argv[0] == str(repair_module.host_binary(provider)) and options['cwd'] == root_cwd
    # Two additions: the tag that proves which processes belong to this attempt, and the hand-off folder.
    added = {'LINKO_REPAIR_RUN': 'test-run.1', 'LINKO_REPAIR_FILES': str(privileged.root / 'files')}
    assert {key: options[key] for key in trusted} == {**trusted, 'env': {**trusted['env'], **added}}
    plain_argv, options = calls[1]
    assert plain_argv[0] == sys.executable and options['cwd'] == config['repo']
    assert 'user' not in options and options['env']['TMPDIR'] == str(tmp_path / 'scratch' / 'repair')
    ids = []
    monkeypatch.setattr(os, 'seteuid', lambda uid: ids.append(('u', uid)))
    monkeypatch.setattr(os, 'setegid', lambda gid: ids.append(('g', gid)))
    with repair_module.elevated((1000, 1001)):
        assert ids == [('u', 0), ('g', 0)]
    assert ids[2:] == [('g', 1001), ('u', 1000)]


# ---- doctor -------------------------------------------------------------------------------------------------------
def test_doctor_reports_missing_isolation_and_blanket_nopasswd(tmp_path, monkeypatch):
    listing = '(ALL : ALL) NOPASSWD: ALL'
    monkeypatch.setattr(doctor, 'command', lambda argv, **kw: (0, listing) if argv[:2] == ['sudo', '-n'] else (1, ''))
    lines = []
    check = doctor.Doctor(home=tmp_path, repo=ROOT, output=lines.append, isolation_config=tmp_path / 'missing.json')
    check.worker_isolation(tmp_path)
    assert lines[0].startswith('WARN worker user installed') and "your user's rights" in lines[0]
    assert lines[1].startswith('WARN no blanket NOPASSWD')
    assert not check.failed


def test_doctor_accepts_blanket_nopasswd_as_the_autopilot_os_lock(tmp_path, monkeypatch):
    listing = '(ALL : ALL) NOPASSWD: ALL'
    monkeypatch.setattr(doctor, 'command', lambda argv, **kw: (0, listing) if argv[:2] == ['sudo', '-n'] else (1, ''))
    (tmp_path / '.config').mkdir()
    (tmp_path / '.config/linko-bot-manager.env').write_text('AI_MANAGER_AUTOPILOT=full\n')
    lines = []
    check = doctor.Doctor(home=tmp_path, repo=ROOT, output=lines.append, isolation_config=tmp_path / 'missing.json')
    check.worker_isolation(tmp_path)
    assert lines[1].startswith("PASS blanket NOPASSWD sudo is this Autopilot machine's OS lock")


def test_doctor_isolation_working_when_the_probe_reaches_nothing(tmp_path, monkeypatch):
    found = Isolation('linko-worker', str(tmp_path / 'worker-launcher.py'), ME)
    shutil.copy(ROOT / 'scripts/worker_launcher.py', found.launcher)
    shutil.copy(ROOT / 'scripts/emergency_repair.py', tmp_path / 'repair-launcher.py')
    config = tmp_path / 'worker.json'
    config.write_text(json.dumps({'repair_launcher': str(tmp_path / 'repair-launcher.py')}))
    monkeypatch.setattr(doctor.isolation, 'detect', lambda path: found)
    unit = tmp_path / '.config/systemd/user/linko-bot-manager-repair.service'
    unit.parent.mkdir(parents=True)
    unit.write_text(f'ExecStart=/usr/bin/sudo -n /usr/bin/python3 -I {tmp_path / "repair-launcher.py"} --data d tick\n')
    reached = {'read': {'env': False, 'ssh': False, 'db': False}, 'write': {'spool': False}}

    def command(argv, **kw):
        if 'probe' in argv:
            assert argv[:len(found.prefix())] == found.prefix()
            return 0, json.dumps(reached)
        return 1, ''
    monkeypatch.setattr(doctor, 'command', command)
    lines = []
    check = doctor.Doctor(home=tmp_path, repo=ROOT, output=lines.append, isolation_config=config)
    check.worker_isolation(tmp_path)
    assert all(line.startswith('PASS') for line in lines), lines
    reached['write']['spool'] = True
    lines.clear()
    check.worker_isolation(tmp_path)
    assert any(line.startswith('FAIL worker isolation working') for line in lines) and check.failed


# ---- opt-in integration probe on a host where the installer ran ----------------------------------------------------
@pytest.mark.skipif(os.getenv('LINKO_ISOLATION_PROBE') != '1', reason='opt-in: set LINKO_ISOLATION_PROBE=1 on an '
                    'installed host')
def test_installed_worker_user_cannot_reach_secrets_database_or_spool():
    found = isolation.detect()
    assert found, 'worker isolation is not installed for this service user'
    data = Settings().data_dir
    home = Path.home()
    targets = {'--read': [home / '.config/linko-bot-manager.env', home / '.ssh', data / 'manager.sqlite3'],
               '--write': [data / 'repair']}
    argv = [*found.prefix(), 'probe', *[a for flag, paths in targets.items() for p in paths for a in (flag, str(p))]]
    result = json.loads(subprocess.run(argv, capture_output=True, text=True, timeout=60, check=True).stdout)
    assert result['user'] == found.user
    assert not any(result['read'].values()) and not any(result['write'].values()), result


def test_installer_creates_missing_data_folders_owner_only_and_is_idempotent(host):
    installer = host.installer
    shutil.rmtree(host.data / 'assignment-workspaces')
    shutil.rmtree(host.data / 'repair')
    plan = installer.install_plan(host.options, host.layout)
    dirs = [s for s in plan if s.kind == 'dir']
    assert {s.detail['path'] for s in dirs} == {host.data / 'assignment-workspaces', host.data / 'repair'}
    assert all(s.detail['mode'] == 0o700 and s.detail['owner'].startswith(ME) for s in dirs)
    seen = []
    installer.apply(plan, fake_run(seen), output=lambda line: None)
    for name in ('assignment-workspaces', 'repair'):
        assert ((host.data / name).stat().st_mode & 0o777) == 0o700
    assert any(a[:4] == ['setfacl', '-P', '-m', 'u:linko-test-no-such-user:---'] and a[-1] == str(host.data / 'repair')
               for a in seen)
    installer.apply(installer.install_plan(host.options, host.layout), fake_run([]), output=lambda line: None)
    assert ((host.data / 'repair').stat().st_mode & 0o777) == 0o700


@pytest.mark.parametrize('moment', ['before-lstat', 'before-setfacl', 'directory'])
def test_a_git_lock_file_that_disappears_does_not_stop_a_worker_from_starting(tmp_path, monkeypatch, moment):
    """A parallel task's Git command removes its lock while the shared .git is opened for this worker."""
    shared, workspace = tmp_path / 'project', tmp_path / 'assignment'
    other = shared / '.git' / 'worktrees' / 'other'
    other.mkdir(parents=True)
    workspace.mkdir()
    lock, kept = other / 'HEAD.lock', other / 'HEAD'
    lock.write_text('x')
    kept.write_text('x')
    real_lstat = Path.lstat

    def lstat(path):
        if path == lock and moment == 'before-lstat':
            lock.unlink(missing_ok=True)
        info = real_lstat(path)
        if path == other and moment == 'directory':
            shutil.rmtree(other)
        return info

    monkeypatch.setattr(Path, 'lstat', lstat)

    class Real(Recorder):
        refused = None

        def setfacl(self, *args):
            if str(lock) in args and moment == 'before-setfacl':
                lock.unlink(missing_ok=True)
            names = args[args.index('--') + 1:] if '--' in args else args[-1:]
            if self.refused in names or not all(os.path.lexists(name) for name in names):
                raise subprocess.CalledProcessError(1, args)
            super().setfacl(*args)

    acl = Real()
    acl.open(workspace, shared)
    assert not lock.exists()
    assert any(str(kept) in call for call in acl.calls) == (moment != 'directory')  # the others still get their entry
    assert ('setfacl', '-m', 'u:linko-worker:rwx', str(shared / '.git')) in acl.calls
    acl.refused = str(shared / '.git')
    with pytest.raises(subprocess.CalledProcessError):  # an entry that is still there is a real refusal
        acl.open(workspace, shared)


def test_the_first_parallel_task_to_end_leaves_the_checkout_open_for_the_others(world, monkeypatch):  # noqa: F811
    import asyncio
    world.deployable(False)
    recorder = Recorder()
    monkeypatch.setattr(core_module.isolation, 'detect', lambda: recorder)
    monkeypatch.setattr(core_module.isolation, 'no_new_privileges', lambda: False)
    shut = ('setfacl', '-m', 'u:linko-worker:---', str(world.app))
    tasks = [world.tasks.add(world.project['id'], name, parallel=name == 'beside') for name in ('first', 'beside')]

    async def scenario():
        release, ordinary = asyncio.Event(), world.lab.default

        async def work(root, prompt):
            if prompt['objective'] == 'beside':
                await release.wait()
            return await ordinary(root, prompt)

        world.lab.default = work
        await world.core.runner.tick()
        jobs = [world.core.jobs[world.tasks.get(t['id'])['lease_owner']] for t in tasks]
        await asyncio.wait_for(jobs[0], 60)
        done = world.tasks.get(tasks[0]['id'])
        assert done['state'] == 'done', done['blocker']
        assert ('setfacl', '-m', 'u:linko-worker:---', done['workspace']) in recorder.calls  # its own folder is shut
        assert shut not in recorder.calls  # the other worker's Git still needs the project's .git
        release.set()
        await asyncio.wait_for(jobs[1], 60)

    asyncio.run(scenario())
    done = world.tasks.get(tasks[1]['id'])
    assert done['state'] == 'done', done['blocker']
    assert recorder.calls[-1] == shut and not world.core.gates


@pytest.mark.parametrize('mask', [0, 4])
def test_workspace_acl_does_not_setfacl_worker_owned_git_objects_and_checks_service_access(tmp_path, monkeypatch, mask):
    shared = tmp_path / 'project'
    workspace = tmp_path / 'assignment'
    objects = shared / '.git' / 'objects'
    objects.mkdir(parents=True)
    workspace.mkdir()
    entry = objects / 'object'
    entry.write_text('simulated Git object')
    entry.chmod(0o444)
    (objects / 'link').symlink_to(tmp_path / 'outside-tree')
    real_lstat = Path.lstat
    my_uid, worker_uid = os.geteuid(), os.geteuid() + 1000

    def lstat(path):
        info = real_lstat(path)
        return SimpleNamespace(st_uid=worker_uid, st_mode=info.st_mode) if path == entry else info

    monkeypatch.setattr(Path, 'lstat', lstat)
    monkeypatch.setattr(pwd, 'getpwnam', lambda name: SimpleNamespace(pw_uid=worker_uid))
    monkeypatch.setattr(isolation.fsmode, 'acl_entries', lambda path, attr, **kwargs: [
        (isolation.fsmode.USER, 4, my_uid), (isolation.fsmode.MASK, mask, 0),
    ] if path == entry else None)

    class StrictRecorder(Recorder):
        def setfacl(self, *args):
            if '-R' in args or str(entry) in args:
                raise subprocess.CalledProcessError(1, args, stderr=b'Operation not permitted')
            assert str(objects / 'link') not in args
            super().setfacl(*args)

    acl = StrictRecorder()
    if not mask:
        with pytest.raises(PermissionError, match='Required worker and service ACL access'):
            acl.open(workspace, shared)
        assert ('setfacl', '-m', 'u:linko-worker:rwx', str(workspace)) not in acl.calls
    else:
        acl.open(workspace, shared)
        assert any('d:u:linko-worker:rwX' in c[3] and str(objects) in c for c in acl.calls if c[1] == '-P')
        assert ('setfacl', '-m', 'u:linko-worker:rwx', str(workspace)) in acl.calls


@pytest.mark.parametrize('cache_state', ['ignored', 'tracked', 'unignored'])
def test_retry_reuses_workspace_with_worker_created_pytest_cache(world, monkeypatch, cache_state):
    recorder = Recorder()
    monkeypatch.setattr(isolation, 'detect', lambda: recorder)
    monkeypatch.setattr(isolation, 'no_new_privileges', lambda: False)
    (world.app / '.gitignore').write_text('.pytest_cache/\n' if cache_state != 'unignored' else '')
    (world.app / 'test_example.py').write_text('def test_example():\n    assert True\n')
    git(world.app, 'add', '.gitignore', 'test_example.py')
    git(world.app, 'commit', '-qm', 'Add test')

    cache = None
    service_uid = os.geteuid()
    worker_uid = os.geteuid() + 1000
    real_lstat = Path.lstat
    real_acl_entries = isolation.fsmode.acl_entries

    # Model the two owners and the masked service grant without changing any account or host ACL.
    def lstat(path):
        info = real_lstat(path)
        if cache is not None and (path == cache or cache in path.parents):
            return SimpleNamespace(st_uid=worker_uid, st_mode=info.st_mode)
        return info

    def acl_entries(path, attribute, **kwargs):
        if path == cache and attribute == isolation.fsmode.ACCESS:
            return [(isolation.fsmode.USER, 7, service_uid), (isolation.fsmode.MASK, 0, 0)]
        return real_acl_entries(path, attribute, **kwargs)

    monkeypatch.setattr(Path, 'lstat', lstat)
    monkeypatch.setattr(pwd, 'getpwnam', lambda name: SimpleNamespace(pw_uid=worker_uid))
    monkeypatch.setattr(isolation.fsmode, 'acl_entries', acl_entries)

    async def interrupted(root, prompt):
        nonlocal cache
        env = {**os.environ, 'PYTEST_ADDOPTS': '', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}
        subprocess.run([sys.executable, '-m', 'pytest', '-q', 'test_example.py'], cwd=root, env=env,
                       capture_output=True, check=True, timeout=30, umask=0o077)
        cache = root / '.pytest_cache'
        assert real_lstat(cache).st_mode & 0o777 == 0o700
        if cache_state == 'tracked':
            git(root, 'add', '-f', '.pytest_cache/CACHEDIR.TAG')
        if cache_state == 'unignored':
            (cache / '.gitignore').unlink()
        (root / 'unfinished.txt').write_text('retained work')
        return 'RESULT: FAILED - interrupted worker'

    world.lab.actions.append(interrupted)
    task = world.tasks.add(world.project['id'], 'Run the tests')
    failed = asyncio.run(run_next(world))
    assert 'interrupted worker' in failed['blocker']
    root = Path(failed['workspace'])
    nodeids = cache / 'v' / 'cache' / 'nodeids'
    original_cache = nodeids.read_bytes()
    original_status = git(root, 'status', '--porcelain')
    original_head = git(root, 'rev-parse', 'HEAD')
    assert ('setfacl', '-m', 'u:linko-worker:---', str(root)) in recorder.calls

    async def resumed(cwd, prompt):
        assert cwd == root
        return 'RESULT: FAILED - reached retained worker'

    world.lab.actions.append(resumed)
    recorder.calls.clear()
    world.tasks.control(task['id'], 'continue')
    retried = asyncio.run(run_next(world))
    assert retried['workspace'] == failed['workspace']
    assert retried['workspace_branch'] == failed['workspace_branch']
    assert retried['native_thread'] == failed['native_thread']
    if cache_state == 'ignored':
        assert 'reached retained worker' in retried['blocker']
        assert ('setfacl', '-m', 'u:linko-worker:rwx', str(root)) in recorder.calls
        assert ('setfacl', '-m', 'u:linko-worker:---', str(root)) in recorder.calls
    else:
        assert f'Required worker and service ACL access is missing on {cache}' in retried['blocker']
        assert len(world.lab.turns) == 1
        [attempt] = [c for c in recorder.calls if c[0] == 'repair']  # a failed repair is not repeated
        assert attempt[1] == root and all(name.split('/')[0] == '.pytest_cache' for name in attempt[2])
    assert not any(str(cache) in arg for call in recorder.calls for arg in call if isinstance(arg, str))
    assert nodeids.read_bytes() == original_cache
    assert (root / 'unfinished.txt').read_text() == 'retained work'
    assert git(root, 'status', '--porcelain') == original_status
    assert git(root, 'rev-parse', 'HEAD') == original_head


@pytest.mark.parametrize('case', ['repaired', 'unrepairable', 'foreign'])
def test_interrupted_task_resumes_after_a_worker_file_lost_its_acl(world, monkeypatch, case):  # noqa: F811
    """The service is this user; lstat reports the files the worker replaced as another user's. The ACLs are real."""
    worker_uid, other_uid = os.geteuid() + 1000, os.geteuid() + 2000
    owners, real_lstat = {}, Path.lstat

    def lstat(path):
        info = real_lstat(path)
        return SimpleNamespace(st_uid=owners[path], st_mode=info.st_mode) if path in owners else info

    class Repairer(Recorder):
        def repair_access(self, root, names, seconds):
            super().repair_access(root, names, seconds)
            assert 0 < seconds <= 30
            if case == 'unrepairable':
                return False
            for name in names:
                subprocess.run(['setfacl', '-m', f'u:{os.geteuid()}:rw', str(root / name)], check=True)
            return True

    recorder = Repairer()
    monkeypatch.setattr(isolation, 'detect', lambda: recorder)
    monkeypatch.setattr(isolation, 'no_new_privileges', lambda: False)
    monkeypatch.setattr(Path, 'lstat', lstat)
    monkeypatch.setattr(pwd, 'getpwnam', lambda name: SimpleNamespace(pw_uid=worker_uid))

    async def interrupted(root, prompt):
        path = root / 'unfinished.txt'
        path.write_text('uncommitted work')
        subprocess.run(['setfacl', '-b', str(path)], check=True)
        owners[path] = other_uid if case == 'foreign' else worker_uid
        return 'RESULT: FAILED - interrupted worker'

    world.lab.actions.append(interrupted)
    task = world.tasks.add(world.project['id'], 'Edit a file')
    root = Path(asyncio.run(run_next(world))['workspace'])
    assert recorder.calls[-2] == ('setfacl', '-m', 'u:linko-worker:---', str(root))  # shut when the turn ended
    status = git(root, 'status', '--porcelain')

    async def resumed(cwd, prompt):
        assert (cwd / 'unfinished.txt').read_text() == 'uncommitted work'
        return 'RESULT: FAILED - reached the retained work'

    world.lab.actions.append(resumed)
    recorder.calls.clear()
    world.tasks.control(task['id'], 'continue')
    retried = asyncio.run(run_next(world))
    repairs = [i for i, call in enumerate(recorder.calls) if call[0] == 'repair']
    if case == 'repaired':
        assert 'reached the retained work' in retried['blocker']
    else:
        assert f"Required worker and service ACL access is missing on {root / 'unfinished.txt'}" in retried['blocker']
        assert len(world.lab.turns) == 1
    if case == 'foreign':
        assert not repairs
    else:
        assert [recorder.calls[i] for i in repairs] == [('repair', root, ('unfinished.txt',))]
        # The worker user can reach the workspace by then: its root is open again and the way to it is searchable.
        before = recorder.calls[:repairs[0]]
        assert any(c[1] == '-P' and c[3].startswith('u:linko-worker:rwX') and str(root) in c for c in before)
        assert ('setfacl', '-m', 'u:linko-worker:--x', str(root.parent)) in before
    assert recorder.calls[-2] == ('setfacl', '-m', 'u:linko-worker:---', str(root))
    assert (root / 'unfinished.txt').read_text() == 'uncommitted work'
    assert git(root, 'status', '--porcelain') == status and not retried['rounds']
