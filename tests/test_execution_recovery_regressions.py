import asyncio
import importlib.util
import os
import socket
import struct
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_core import world  # noqa: F401

from ai_manager import recovery, resume
from ai_manager.codex import AppServer, CodexError
from ai_manager.config import Settings
from ai_manager.model_settings import pinned_assignment
from ai_manager.providers import ProviderServer, provider_of, start_for

spec = importlib.util.spec_from_file_location(
    'worker_socket', Path(__file__).resolve().parents[1] / 'scripts/worker_socket.py')
worker_socket = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker_socket)


def test_installed_sudo_launcher_reports_no_new_privileges(world, monkeypatch):  # noqa: F811
    from ai_manager import isolation

    found = isolation.Isolation('linko-worker', '/usr/local/lib/linko/worker-launcher.py', 'mint1')
    monkeypatch.setattr(isolation, 'detect', lambda: found)
    monkeypatch.setattr(isolation, 'no_new_privileges', lambda: True)
    world.tasks.add(world.project['id'], 'isolated')
    task = world.tasks.claim()
    server = AppServer(world.settings, native=True)
    with pytest.raises(PermissionError, match='NoNewPrivileges'):
        world.core.isolate(task, task['lease_owner'], server)
    assert server.isolation is found


@pytest.mark.asyncio
async def test_recovery_uses_pinned_worker_and_does_not_run_owner_probes(world, monkeypatch):  # noqa: F811
    from ai_manager import claude_host

    def unexpected(*args, **kwargs):
        pytest.fail('Recovery consulted an unrelated owner login or network endpoint')

    monkeypatch.setattr(claude_host, 'owner_token', unexpected)
    monkeypatch.setattr(socket, 'create_connection', unexpected)
    task = world.tasks.add(world.project['id'], 'continue', model_route={'model': 'gpt-6-luna', 'effort': 'high'})
    world.db.set_setting('model_choice', {'manager': {'model': 'claude-sonnet-5-5', 'effort': 'low'},
                                         'worker': {'model': 'claude-sonnet-5-5', 'effort': 'low'}})
    assert provider_of(pinned_assignment(world.db, task)['model']) == 'codex'
    world.core.resume.save(task['id'], {'pending': True})
    await world.core.resume.gate()
    assert world.tasks.claim()['id'] == task['id']


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['codex', 'claude'])
async def test_exact_provider_start_is_independent(name, tmp_path):
    calls = []

    class Backend:
        async def start(self):
            calls.append(self.name)
            assert self.name == name

    backends = {key: Backend() for key in ('codex', 'claude')}
    for key, backend in backends.items():
        backend.name = key
    server = ProviderServer(Settings(data_dir=tmp_path), backends=backends,
                            active=lambda: 'codex' if name == 'claude' else 'claude')
    await start_for(server, name)
    assert calls == [name]


@pytest.mark.asyncio
@pytest.mark.parametrize('diagnostic,code', [
    ('sudo: The "no new privileges" flag is set', 'permissionDenied'),
    ('Error: Not logged in', 'unauthorized'),
    ('No such file or directory', 'launchFailed'),
])
async def test_startup_exit_diagnosis_is_permanent_and_sanitized(tmp_path, diagnostic, code):
    server = AppServer(Settings(data_dir=tmp_path), native=True)
    program = f'import sys; sys.stdin.readline(); print({diagnostic!r} + " sensitive-sentinel", file=sys.stderr); sys.exit(17)'
    server.command = lambda: [sys.executable, '-c', program]
    with pytest.raises(CodexError) as failure:
        await server.start()
    assert failure.value.details == {'codexErrorInfo': code, 'exitStatus': 17}
    assert 'sensitive-sentinel' not in str(failure.value)
    assert 'sensitive-sentinel' not in server.catalog_error
    if code == 'unauthorized':
        assert 'Run codex login' in server.catalog_error
    assert recovery.classify(failure.value) is None
    assert resume.kind_of(failure.value) is None


@pytest.mark.parametrize('args', [
    ['run', '--tag', 'id', '/bin/sh', '--', '-c', 'true'],
    ['run', '--tag', 'id', 'codex', '--', 'exec'],
    ['run', '--tag', 'id', 'codex', '--', 'app-server', '--listen', 'ws://0.0.0.0:80'],
    ['run', '--tag', 'id', 'codex', '--', 'app-server', '--listen', 'stdio://', '-c', 'forced_login_method="api"'],
    ['run', '--tag', 'id', '--claude-login', '/owner/login', 'claude', '--', '-p', '--strict-mcp-config'],
    ['kill', '--tag', 'id', '--signal', '1'],
])
def test_socket_rejects_other_commands_and_credentials(args, tmp_path):
    with pytest.raises(ValueError):
        worker_socket.validate(args, {'data': str(tmp_path)}, tmp_path)


def test_socket_checks_kernel_peer_identity_before_reading(monkeypatch, tmp_path):
    accounts = {'service': SimpleNamespace(pw_uid=os.getuid() + 1, pw_dir=str(tmp_path)),
                'worker': SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())}
    monkeypatch.setattr(worker_socket.pwd, 'getpwnam', accounts.__getitem__)
    first, second = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with first, second, pytest.raises(PermissionError):
        worker_socket.serve(first, {'service_user': 'service', 'worker_user': 'worker'})


@pytest.mark.asyncio
@pytest.mark.skipif(os.getuid() == 0, reason="the socket worker must have a non-root identity")
async def test_socket_passes_worker_pipes_and_exit_status(monkeypatch, tmp_path):
    worker = os.getuid()
    service = worker + 1
    accounts = {'service': SimpleNamespace(pw_uid=service, pw_dir=str(tmp_path)),
                'worker': SimpleNamespace(pw_uid=worker, pw_gid=os.getgid())}
    monkeypatch.setattr(worker_socket.pwd, 'getpwnam', accounts.__getitem__)
    launcher = tmp_path / 'launcher.py'
    launcher.write_text('import sys\nprint(sys.stdin.readline().strip())\nsys.exit(7)\n')
    with (tempfile.TemporaryDirectory(prefix='bb-socket-', dir='/tmp') as directory,
          socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener):
        address = str(Path(directory) / 'launch.sock')
        listener.bind(address)
        listener.listen()

        def accept():
            connection, _ = listener.accept()
            with connection:
                # The actual UID rejection has its own test. Simulate an authorized different UID here.
                endpoint = SimpleNamespace(
                    getsockopt=lambda *args: struct.pack('3i', os.getpid(), service, os.getgid()),
                    settimeout=connection.settimeout, recvmsg=connection.recvmsg,
                    fileno=connection.fileno, sendall=connection.sendall,
                )
                worker_socket.serve(endpoint, {'service_user': 'service', 'worker_user': 'worker'}, str(launcher))

        serving = asyncio.create_task(asyncio.to_thread(accept))
        process = await asyncio.create_subprocess_exec(
            sys.executable, spec.origin, 'client', address, 'run', '--tag', 'id', 'codex', '--',
            'app-server', '--listen', 'stdio://', stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        stdout, _ = await asyncio.wait_for(process.communicate(b'PONG\n'), 5)
        await asyncio.wait_for(serving, 5)
    assert stdout == b'PONG\n'
    assert process.returncode == 7


def test_worker_connection_retry_window_survives_a_restart(world):  # noqa: F811
    import time

    task = world.tasks.add(world.project['id'], 'offline')
    error = CodexError('Network unavailable', {'codexErrorInfo': 'httpConnectionFailed'})
    first = world.tasks.claim()
    world.core.runner.failed(first, first['lease_owner'], error)
    record = resume.load(world.db, task['id'])
    assert record['connection_since']
    world.core.resume.save(task['id'], {**record, 'connection_since': time.time() - resume.WAIT_LIMIT - 1})
    world.db.run('UPDATE tasks SET retry_at=NULL WHERE id=?', (task['id'],))
    second = world.tasks.claim()
    runner = type(world.core.runner)(world.core)
    runner.failed(second, second['lease_owner'], error)
    assert world.tasks.get(task['id'])['state'] == 'failed'
    assert '24 hours' in world.tasks.get(task['id'])['blocker']
