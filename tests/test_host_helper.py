"""Root host helper: allowlist, preconditions, mountinfo, socket, install snapshot, and the app's Approve flow.

Everything runs against fakes: a temporary system prefix, a fake `run` that records argv (umount and friends are never
called), a mountinfo file the fake umount edits, and a helper Server on a temporary socket.
"""
import asyncio
import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest
from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_web import sign_in

from ai_manager import host_helper as app_helper
from ai_manager.config import Settings
from ai_manager.orchestration import MANAGER_TOOL
from ai_manager.web import create_app
from scripts import host_helper as helper

ROOT = Path(__file__).resolve().parents[1]
CHECKOUT = '/home/coding/projects/Linko-Bot-Manager'
KAXA_GIT = (f'379 42 253:2 /var/lib/linko-kaxa/shared/.git {CHECKOUT}/.git rw,relatime shared:1 - ext4 /dev/vda2 rw')
TMPFS_DATA = f'183 42 0:129 / {CHECKOUT}/.data ro,nosuid,nodev,noexec,relatime shared:340 - tmpfs tmpfs ro,size=4k'
REAL_GIT = f'400 42 253:2 {CHECKOUT}/.git {CHECKOUT}/.git rw,relatime shared:1 - ext4 /dev/vda2 rw'


class FakeRun:
    """subprocess.run stand-in: records argv; a umount drops the last mountinfo line on that point."""

    def __init__(self, mountinfo=None, returncode=0, stdout=''):
        self.calls, self.mountinfo, self.returncode, self.stdout = [], mountinfo, returncode, stdout

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[0] == helper.UMOUNT and self.mountinfo:
            lines = self.mountinfo.read_text().splitlines()
            index = max(i for i, line in enumerate(lines) if line.split()[4] == argv[1])
            self.mountinfo.write_text('\n'.join(lines[:index] + lines[index + 1:]) + '\n')
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, '')


@pytest.fixture
def host(tmp_path):
    checkout = tmp_path / 'checkout'
    (checkout / '.git').mkdir(parents=True)
    (checkout / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    (checkout / '.data').mkdir()
    system = tmp_path / 'system'
    (system / 'etc/systemd/system').mkdir(parents=True)
    (system / 'etc/systemd/system/linko-bot-manager@kaxa.service').write_text('[Unit]\n')
    (system / 'proc/sys/fs').mkdir(parents=True)
    (system / 'proc/sys/fs/protected_hardlinks').write_text('1\n')
    install = tmp_path / 'install'
    (install / 'snapshot/scripts').mkdir(parents=True)
    (install / 'snapshot/scripts/instance_adapter.py').write_text('# root-owned snapshot\n')
    mountinfo = tmp_path / 'mountinfo'
    mountinfo.write_text('1 0 253:2 / / rw - ext4 /dev/vda2 rw\n')
    run = FakeRun(mountinfo)
    config = {'user': 'codex', 'uid': os.getuid(), 'gid': os.getgid(), 'home': str(tmp_path), 'checkout': str(checkout),
              'data': str(tmp_path), 'db': str(tmp_path / 'db')}
    return helper.Host(config, root=system, run=run, mountinfo=mountinfo, install_dir=install), run


def mount(host_obj, line):
    """Append a mountinfo line, with the real checkout path swapped for the test's."""
    text = line.replace(CHECKOUT, str(host_obj.checkout))
    host_obj.mountinfo.write_text(host_obj.mountinfo.read_text() + text + '\n')


# -- allowlist ---------------------------------------------------------------------------------------------------------

@pytest.mark.smoke
@pytest.mark.parametrize('request_', [
    None, [], 'mounts', {'action': 'mounts'}, {'args': {}},
    {'action': 'mounts', 'args': {}, 'extra': 1},                       # extra top-level field
    {'action': 'rm', 'args': {}}, {'action': 'shell', 'args': {'cmd': 'id'}}, {'action': 'Mounts', 'args': {}},
    {'action': 'mounts', 'args': {'path': '/'}},                         # extra argument
    {'action': 'mounts', 'args': []},
    {'action': 'remove_leaked_overlay', 'args': {}},                     # missing argument
    {'action': 'remove_leaked_overlay', 'args': {'target': '/etc'}},
    {'action': 'remove_leaked_overlay', 'args': {'target': '.git/../..'}},
    {'action': 'remove_leaked_overlay', 'args': {'target': '../.git'}},
    {'action': 'remove_leaked_overlay', 'args': {'target': '.git', 'source': 'tmpfs'}},
    {'action': 'restore_git_owner', 'args': {'path': '/etc'}},
    {'action': 'restart_service', 'args': {'unit': 'sshd.service'}},     # non-Linko units
    {'action': 'restart_service', 'args': {'unit': 'tailscaled.service'}},
    {'action': 'restart_service', 'args': {'unit': 'linko-host-helper.service'}},
    {'action': 'restart_service', 'args': {'unit': 'linko-bot-manager@kaxa.service; reboot'}},
    {'action': 'restart_service', 'args': {'unit': 'linko-bot-manager@../../x.service'}},
    {'action': 'restart_service', 'args': {'unit': 'linko-bot-manager@$(id).service'}},
    {'action': 'restart_service', 'args': {'unit': ['linko-bot-manager@kaxa.service']}},
    {'action': 'apply_instance_adapter', 'args': {'name': '../kaxa'}},
    {'action': 'apply_instance_adapter', 'args': {'name': 'kaxa;rm -rf /'}},
    {'action': 'apply_instance_adapter', 'args': {'name': 'kaxa\n'}},
    {'action': 'apply_instance_adapter', 'args': {'name': '`id`'}},
    {'action': 'apply_instance_adapter', 'args': {'name': 'Kaxa'}},
    {'action': 'apply_instance_adapter', 'args': {'name': 'k' * 40}},
    {'action': 'apply_instance_adapter', 'args': {'name': 7}},
    {'action': 'project_git', 'args': {'project_id': '/home/coding/projects/x'}},
    {'action': 'project_git', 'args': {'project_id': 'a' * 31 + '|'}},
])
def test_allowlist_rejects_unknown_actions_and_bad_args(request_):
    with pytest.raises(helper.Refused):
        helper.validate(request_)


def test_allowlist_accepts_exactly_the_catalog():
    assert helper.CHECKS == ('mounts', 'checkout_perms', 'project_git', 'units', 'disk', 'version')
    assert helper.ACTIONS == ('remove_leaked_overlay', 'restore_git_owner', 'restart_service', 'apply_instance_adapter')
    assert helper.validate({'action': 'restart_service', 'args': {'unit': 'linko-bot-manager@kaxa.service'}}) == (
        'restart_service', {'unit': 'linko-bot-manager@kaxa.service'})
    assert helper.describe('remove_leaked_overlay', {'target': '.git'}) == (
        "Unmount a leftover instance overlay that hides Bot Boss's real .git folder")


def test_the_helper_runs_no_shell_and_only_absolute_binaries():
    source = (ROOT / 'scripts/host_helper.py').read_text()
    assert 'shell=True' not in source and 'os.system' not in source and 'os.popen' not in source
    for binary in (helper.UMOUNT, helper.GIT, helper.SYSTEMCTL, helper.CHOWN, helper.PYTHON):
        assert binary.startswith('/usr/bin/')


# -- mountinfo and the overlay precondition ----------------------------------------------------------------------------

@pytest.mark.smoke
def test_mountinfo_parsing_of_real_leaked_overlay_lines():
    git, data = helper.parse_mountinfo(KAXA_GIT + '\n' + TMPFS_DATA + '\ngarbage line\n')
    assert git == {'id': 379, 'parent': 42, 'device': '253:2', 'root': '/var/lib/linko-kaxa/shared/.git',
                   'point': f'{CHECKOUT}/.git', 'options': 'rw,relatime', 'fstype': 'ext4', 'source': '/dev/vda2'}
    assert data['point'] == f'{CHECKOUT}/.data' and data['fstype'] == 'tmpfs' and data['root'] == '/'
    assert helper.leak_refusal(git, CHECKOUT, '.git') is None
    assert helper.leak_refusal(data, CHECKOUT, '.data') is None
    assert helper.parse_mountinfo('5 1 0:1 /a\\040b /mnt/x\\040y rw - ext4 /dev/sda1 rw')[0]['point'] == '/mnt/x y'


@pytest.mark.parametrize('line', [
    REAL_GIT,                                                                         # the real .git as its own source
    f'401 42 253:2 /home/other/.git {CHECKOUT}/.git rw - ext4 /dev/vda2 rw',
    f'402 42 253:2 /var/lib/linko-kaxa/../../etc/.git {CHECKOUT}/.git rw - ext4 /dev/vda2 rw',
    f'403 42 253:2 /var/lib/linko-kaxa/shared/secrets {CHECKOUT}/.git rw - ext4 /dev/vda2 rw',
    f'404 42 0:50 / {CHECKOUT}/.git rw - overlay overlay rw',
])
def test_overlay_precondition_refuses_anything_but_an_instance_stub_or_tmpfs(line):
    assert helper.leak_refusal(helper.parse_mountinfo(line)[0], CHECKOUT, '.git')


def test_remove_leaked_overlay_unmounts_stacked_stubs_and_refuses_the_real_git(host):
    host_obj, run = host
    mount(host_obj, KAXA_GIT)
    mount(host_obj, TMPFS_DATA.replace('.data', '.git'))
    reply = host_obj.dispatch({'action': 'remove_leaked_overlay', 'args': {'target': '.git'}})
    point = str(host_obj.checkout / '.git')
    assert reply['ok'] and [c[0] for c in run.calls] == [[helper.UMOUNT, point], [helper.UMOUNT, point]]
    assert reply['result']['removed'] == [{'root': '/', 'fstype': 'tmpfs'},
                                          {'root': '/var/lib/linko-kaxa/shared/.git', 'fstype': 'ext4'}]
    run.calls.clear()
    mount(host_obj, REAL_GIT)
    reply = host_obj.dispatch({'action': 'remove_leaked_overlay', 'args': {'target': '.git'}})
    assert reply['refused'] and 'real .git' in reply['error'] and run.calls == []
    host_obj.mountinfo.write_text('1 0 253:2 / / rw - ext4 /dev/vda2 rw\n')
    reply = host_obj.dispatch({'action': 'remove_leaked_overlay', 'args': {'target': '.data'}})
    assert reply['refused'] and 'nothing is mounted' in reply['error'] and run.calls == []


def test_mounts_check_marks_leaks(host):
    host_obj, run = host
    mount(host_obj, KAXA_GIT)
    reply = host_obj.dispatch({'action': 'mounts', 'args': {}})
    assert reply['ok'] and [m['leaked_overlay'] for m in reply['result']['mounts']] == [True]
    assert run.calls == []


# -- other action preconditions ----------------------------------------------------------------------------------------

def test_restore_git_owner_refuses_mountpoints_links_and_hard_links(host, tmp_path):
    host_obj, run = host
    host_obj.gid = os.getgid() + 1  # every file then counts as not the owner's: the chown path runs
    mount(host_obj, KAXA_GIT)
    reply = host_obj.dispatch({'action': 'restore_git_owner', 'args': {}})
    assert reply['refused'] and 'mount point' in reply['error']
    host_obj.mountinfo.write_text('')
    outside = tmp_path / 'outside'
    outside.write_text('x')
    os.link(outside, host_obj.checkout / '.git' / 'linked')
    reply = host_obj.dispatch({'action': 'restore_git_owner', 'args': {}})
    assert reply['refused'] and 'hard link' in reply['error'] and run.calls == []
    (host_obj.checkout / '.git' / 'linked').unlink()
    reply = host_obj.dispatch({'action': 'restore_git_owner', 'args': {}})
    git = str(host_obj.checkout / '.git')
    assert reply['ok'] and run.calls[0][0] == [helper.CHOWN, '-R', '-P', '--preserve-root', '--',
                                               f'{os.getuid()}:{host_obj.gid}', git]
    run.calls.clear()
    shutil.rmtree(git)
    os.symlink('/etc', git)
    reply = host_obj.dispatch({'action': 'restore_git_owner', 'args': {}})
    assert reply['refused'] and run.calls == []


def test_restart_and_adapter_only_for_existing_instances_and_the_snapshot(host):
    host_obj, run = host
    reply = host_obj.dispatch({'action': 'restart_service', 'args': {'unit': 'linko-bot-manager@ghost.service'}})
    assert reply['refused'] and run.calls == []
    reply = host_obj.dispatch({'action': 'apply_instance_adapter', 'args': {'name': 'ghost'}})
    assert reply['refused'] and run.calls == []
    reply = host_obj.dispatch({'action': 'restart_service', 'args': {'unit': 'linko-bot-manager@kaxa.service'}})
    assert reply['ok'] and run.calls[-1][0] == [helper.SYSTEMCTL, 'restart', '--no-block', '--',
                                                'linko-bot-manager@kaxa.service']
    reply = host_obj.dispatch({'action': 'apply_instance_adapter', 'args': {'name': 'kaxa'}})
    argv, kwargs = run.calls[-1]
    assert reply['ok'] and argv == [helper.PYTHON, '-I', str(host_obj.install_dir / 'snapshot/scripts/instance_adapter.py'),
                                    'apply', 'kaxa', '--checkout', str(host_obj.checkout)]
    assert str(ROOT) not in ' '.join(argv) and kwargs['env']['PATH'] == helper.SYSTEM_PATH


def test_project_git_runs_as_the_app_user_never_root(host):
    host_obj, run = host
    run.stdout = json.dumps({'project': 'one', 'status': '', 'last_commit': 'abc'})
    reply = host_obj.dispatch({'action': 'project_git', 'args': {'project_id': 'a' * 32}})
    argv, kwargs = run.calls[-1]
    assert reply['result']['last_commit'] == 'abc' and argv[-2:] == ['project-git', 'a' * 32]
    assert kwargs['user'] == os.getuid() and kwargs['extra_groups'] == []


def test_project_git_report_reads_only_registered_projects(tmp_path):
    import sqlite3
    db = tmp_path / 'db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE projects(id TEXT, name TEXT, path TEXT, status TEXT)')
        conn.execute('INSERT INTO projects VALUES(?,?,?,?)', ('b' * 32, 'one', str(tmp_path), 'active'))
    run = FakeRun(stdout='ok\n')
    report = helper.project_git_report(db, 'b' * 32, run)
    assert report['project'] == 'one' and report['last_commit'] == 'ok'
    assert all(c[0][:6] == [helper.GIT, '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-C'] for c in run.calls)
    with pytest.raises(helper.Refused):
        helper.project_git_report(db, 'c' * 32, run)


# -- socket ------------------------------------------------------------------------------------------------------------

@pytest.fixture
def server(host, monkeypatch):
    directory = tempfile.mkdtemp(prefix='lhh-', dir='/tmp')  # AF_UNIX paths are short
    path = Path(directory) / 'helper.sock'
    host_obj, run = host
    peer = {'uid': os.getuid()}
    log = []
    srv = helper.Server(host_obj, path, os.getuid(), peer=lambda conn: peer['uid'], log=log.append).bind()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv(app_helper.SOCKET_ENV, str(path))
    yield srv, host_obj, run, peer, log
    srv.close()
    thread.join(5)
    assert not thread.is_alive()  # a clean stop, no exception left in the server thread
    shutil.rmtree(directory, ignore_errors=True)


def raw(path, data, pause=0.0):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(path))
        time.sleep(pause)  # a slow client: the server must not have replied and closed yet
        conn.sendall(data)
        return json.loads(conn.makefile().readline())


@pytest.mark.smoke
def test_socket_is_private_to_the_app_user_and_checks_peers(server):
    srv, host_obj, run, peer, log = server
    mode = os.stat(srv.path).st_mode
    assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600 and os.stat(srv.path).st_uid == os.getuid()
    assert app_helper.call('mounts', {})['ok']
    assert raw(srv.path, b'not json\n')['error'] == 'not JSON'
    assert raw(srv.path, b'{"action": "mounts", "args": {}, "pad": "' + b'x' * 5000 + b'"}\n')['error'] == 'request too large'
    assert raw(srv.path, b'{"action": "bash", "args": {"c": "id"}}\n')['refused']
    peer['uid'] = os.getuid() + 1
    reply = app_helper.call('remove_leaked_overlay', {'target': '.git'})
    assert reply == {'ok': False, 'refused': True, 'error': 'not the app user'} and run.calls == []
    assert any('refused connection' in line for line in log)
    # Refused or not, the server reads the request before answering: a client still sending gets the refusal.
    assert raw(srv.path, b'{"action": "mounts", "args": {}}\n', pause=0.3)['error'] == 'not the app user'


# -- install -----------------------------------------------------------------------------------------------------------

def test_install_writes_a_snapshot_manifest_and_unit_under_a_prefix(tmp_path):
    out = []
    args = helper.argparse.Namespace(root=str(tmp_path), checkout=str(ROOT), user=None, data=None)
    manifest = helper.install(args, run=FakeRun(), output=out.append)
    install = tmp_path / str(helper.INSTALL_DIR).lstrip('/')
    assert (install / 'host_helper.py').read_bytes() == (ROOT / 'scripts/host_helper.py').read_bytes()
    for rel in helper.SNAPSHOT:
        assert (install / 'snapshot' / rel).read_bytes() == (ROOT / rel).read_bytes()
        assert stat.S_IMODE(os.stat(install / 'snapshot' / rel).st_mode) == 0o644
    assert stat.S_IMODE(os.stat(install).st_mode) == 0o755
    digest = hashlib.sha256((ROOT / 'scripts/host_helper.py').read_bytes()).hexdigest()
    assert manifest['files']['scripts/host_helper.py'] == digest and digest in out[0]
    unit = (tmp_path / str(helper.UNIT).lstrip('/')).read_text()
    assert f'ExecStart=/usr/bin/python3 -I {helper.INSTALL_DIR}/host_helper.py serve' in unit
    config = json.loads((tmp_path / str(helper.CONFIG).lstrip('/')).read_text())
    assert config['checkout'] == str(ROOT) and config['uid'] == os.lstat(ROOT).st_uid


def test_status_reports_outdated_when_the_repo_copy_differs(tmp_path, monkeypatch):
    monkeypatch.setenv(app_helper.DIR_ENV, str(tmp_path))
    monkeypatch.setenv(app_helper.SOCKET_ENV, str(tmp_path / 'none.sock'))
    assert app_helper.status()['installed'] is False and 'host_helper.py install' in app_helper.status()['install_command']
    files = {rel: hashlib.sha256((ROOT / rel).read_bytes()).hexdigest() for rel in ('scripts/host_helper.py', *helper.SNAPSHOT)}
    (tmp_path / 'manifest.json').write_text(json.dumps({'files': files}))
    assert app_helper.status()['outdated'] is False
    (tmp_path / 'manifest.json').write_text(json.dumps({'files': {**files, 'scripts/host_helper.py': '0' * 64}}))
    state = app_helper.status()
    assert state['outdated'] is True and state['outdated_files'] == ['scripts/host_helper.py']


# -- the app: checks run, actions wait for Approve ---------------------------------------------------------------------

@pytest.fixture
def app_client(tmp_path, server):
    root = tmp_path / 'projects'
    (root / 'one').mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url='http://localhost') as browser:
        sign_in(browser, app, settings)
        app.state.db.run("INSERT INTO conversations(id,context,created_at) VALUES('c1','all',1)")
        yield browser, app, server


@pytest.mark.smoke
def test_checks_run_at_once_but_actions_wait_for_the_owners_approve(app_client):
    browser, app, (srv, host_obj, run, peer, log) = app_client
    mount(host_obj, KAXA_GIT)
    check = browser.post('/api/host-helper/checks/mounts', json={'args': {}}).json()
    assert check['ok'] and check['result']['mounts'][0]['leaked_overlay'] is True
    assert browser.post('/api/host-helper/checks/remove_leaked_overlay', json={'args': {'target': '.git'}}).status_code == 409
    assert run.calls == []

    card = browser.post('/api/host-helper/actions', json={'action': 'remove_leaked_overlay', 'args': {'target': '.git'},
                                                          'conversation_id': 'c1'}).json()
    assert card['status'] == 'pending' and run.calls == []  # a request alone never runs anything
    assert card['description'] == "Unmount a leftover instance overlay that hides Bot Boss's real .git folder"
    portfolio = browser.get('/api/portfolio').json()
    assert [c['id'] for c in portfolio['host_actions']] == [card['id']] and portfolio['host_helper']['installed'] is False

    done = browser.post(f'/api/host-helper/actions/{card["id"]}/decision', json={'approve': True}).json()
    assert done['status'] == 'done' and [c[0] for c in run.calls] == [[helper.UMOUNT, str(host_obj.checkout / '.git')]]
    again = browser.post(f'/api/host-helper/actions/{card["id"]}/decision', json={'approve': True})
    assert again.status_code == 409 and len(run.calls) == 1

    declined = browser.post('/api/host-helper/actions', json={'action': 'restart_service', 'conversation_id': 'c1',
                                                              'args': {'unit': 'linko-bot-manager@kaxa.service'}}).json()
    assert browser.post(f'/api/host-helper/actions/{declined["id"]}/decision', json={'approve': False}).json()['status'] == 'declined'
    assert len(run.calls) == 1
    for bad in ({'action': 'mounts', 'args': {}}, {'action': 'restart_service', 'args': {'unit': 'sshd.service'}},
                {'action': 'rm', 'args': {}}):
        assert browser.post('/api/host-helper/actions', json={**bad, 'conversation_id': 'c1'}).status_code == 409
    kinds = [r['kind'] for r in app.state.db.all("SELECT kind FROM events WHERE kind LIKE 'host.%' ORDER BY rowid")]
    assert kinds == ['host.check', 'host.requested', 'host.approved', 'host.result', 'host.requested', 'host.declined']


def test_refused_action_is_reported_on_the_card(app_client):
    browser, app, (srv, host_obj, run, peer, log) = app_client
    mount(host_obj, REAL_GIT)
    card = browser.post('/api/host-helper/actions', json={'action': 'remove_leaked_overlay', 'args': {'target': '.git'},
                                                          'conversation_id': 'c1'}).json()
    result = browser.post(f'/api/host-helper/actions/{card["id"]}/decision', json={'approve': True}).json()
    assert result['status'] == 'refused' and 'real .git' in result['error'] and run.calls == []


def test_manager_checks_now_and_proposes_only_from_the_owners_message(app_client):
    browser, app, (srv, host_obj, run, peer, log) = app_client
    scheduler = app.state.scheduler

    def act(host, internal=False):
        return asyncio.run(scheduler.manager_action(None, {
            'tool': 'manager_action', 'arguments': {'action': 'host_helper', 'host': host},
            'conversation_id': 'c1', 'internal': internal}))

    assert act({'op': 'check', 'name': 'disk', 'args': {}})['ok']
    card = act({'op': 'propose', 'name': 'apply_instance_adapter', 'args': {'name': 'kaxa'}})
    assert card['status'] == 'pending' and run.calls == []
    assert act({'op': 'propose', 'name': 'apply_instance_adapter', 'args': {'name': 'kaxa'}})['id'] == card['id']
    with pytest.raises(ValueError, match="owner's own message"):
        act({'op': 'propose', 'name': 'restore_git_owner', 'args': {}}, internal=True)
    assert [c['id'] for c in act({'op': 'list'})['cards']] == [card['id']]
    tool = app_helper.extend_tool(MANAGER_TOOL)
    assert tool['inputSchema']['properties']['action']['enum'][-1] == 'host_helper'
    assert 'host_helper' not in MANAGER_TOOL['inputSchema']['properties']['action']['enum']
    assert set(app_helper.context()['actions']) == set(helper.ACTIONS)


def test_manager_action_is_refused_where_the_helper_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv(app_helper.SOCKET_ENV, str(tmp_path / 'missing.sock'))
    root = tmp_path / 'projects'
    root.mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(root,), secure_cookie=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app, base_url='http://localhost'):
        with pytest.raises(ValueError, match='not installed'):
            asyncio.run(app.state.scheduler.manager_action(None, {
                'tool': 'manager_action', 'arguments': {'action': 'host_helper', 'host': {'op': 'check', 'name': 'disk'}},
                'conversation_id': 'c1'}))
