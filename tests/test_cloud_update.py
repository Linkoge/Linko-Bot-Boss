"""A normal deploy updates the installed cloud approval service, and takes it back with the app.

Everything is real but root and systemd: the service is installed under a temporary folder and runs as its own process from there, the
updater (scripts/cloud_approver.py, Updater) answers on its own socket, and scripts/deploy.py deploys a disposable checkout.
"""
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from test_deploy_script import Runtime, commit, git

from ai_manager import cloud_access
from scripts import cloud_approver as approver
from scripts import root_update

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'https://main.example.ts.net:8787'
VERSION = f"VERSION = '{approver.VERSION}'"
SERVE = "    approver = Approver(paths)\n"
FILES = [*approver.SOURCES.values(), *(source for source, _ in approver.TOOL.values())]


class Units:
    """What systemd does for the installed copy."""

    def __init__(self, paths):
        self.paths, self.process, self.stops = paths, None, 0

    def start(self):
        if not self.active():
            root = str(self.paths.lib.parents[3])
            self.process = subprocess.Popen(['/usr/bin/python3', '-I', str(self.paths.lib / 'cloud_approver.py'), '--root', root, 'serve'],
                                            stderr=subprocess.DEVNULL, cwd='/')

    def stop(self):
        self.stops += 1
        if self.process:
            self.process.terminate()
            self.process.wait(30)

    def active(self):
        return bool(self.process) and self.process.poll() is None


class Installed:
    """The service installed from `checkout`, running, with an address, a target, a saved plan, an undo state and keys."""

    def __init__(self, checkout, monkeypatch):
        self.checkout, self.folder = Path(checkout), Path(tempfile.mkdtemp(prefix='cu-', dir='/tmp'))  # short: socket paths
        self.paths, self.server, self.seconds = approver.Paths(self.folder), None, 6
        done = subprocess.run([sys.executable, str(self.checkout / 'scripts/cloud_approver.py'), '--root', str(self.folder), 'install', '--origin', ORIGIN],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        self.plan = self.paths.plans / ('a' * 32 + '.json')
        self.paths.plans.mkdir(mode=0o700)
        self.kept = {self.paths.targets: '{"vm": {"domain": "vm-one", "uuid": "u"}}', self.paths.store / 'cloudflare.json': '{"token": "made-up"}',
                     self.plan: json.dumps({'id': 'a' * 32, 'kind': 'set', 'operation': 'x', 'created_at': 1, 'expires_at': 2}),
                     self.paths.plans / ('a' * 32 + '.undo'): '{"status": "available"}'}
        for path, text in self.kept.items():
            path.write_text(text)
        self.paths.log.write_text('{"event": "earlier"}\n')
        self.units = Units(self.paths)
        self.units.start()
        monkeypatch.setenv(root_update.DIR[0], str(self.paths.lib))
        monkeypatch.setenv(root_update.STATUS[0], str(self.paths.socket))
        monkeypatch.setenv(root_update.SOCKET[0], str(self.paths.update_socket))
        end = time.monotonic() + 20
        while not root_update.status() and time.monotonic() < end:
            time.sleep(0.05)
        self.version = self.files()

    def files(self):
        """Everything the installer owns: {path: content}."""
        folders = [self.paths.lib, self.paths.tool, self.paths.unit.parent, self.paths.command.parent, self.paths.config_dir]
        return {p: p.read_text() for folder in folders for p in folder.rglob('*') if p.is_file() and p != self.paths.targets}

    def updater(self, **options):
        return approver.Updater(self.paths, self.units, **{'seconds': self.seconds, **options})

    def listen(self):
        """The updater's socket unit: one updater for each connection."""
        self.paths.update_socket.parent.mkdir(parents=True)
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(self.paths.update_socket))
        self.server.listen(4)

        def accept():
            while True:
                try:
                    link, _ = self.server.accept()
                except OSError:
                    return
                approver.update(self.paths, link, self.units, seconds=self.seconds)
        threading.Thread(target=accept, daemon=True).start()
        return self

    def unchanged(self):
        """The very version from before, running, with everything that belongs to the owner."""
        assert self.files() == self.version
        self.intact()
        assert root_update.status()['version']['files'] == json.loads(self.version[self.paths.manifest])['files']
        return True

    def intact(self):
        assert {p: p.read_text() for p in self.kept} == self.kept
        assert json.loads(self.paths.config.read_text())['origin'] == ORIGIN
        assert self.paths.log.read_text().startswith('{"event": "earlier"}\n')

    def close(self):
        if self.server:
            with contextlib.suppress(OSError):
                self.server.shutdown(socket.SHUT_RDWR)
            self.server.close()
        self.units.stop()
        shutil.rmtree(self.folder)


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / 'checkout'
    for name in FILES:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, repo / name)
    git(tmp_path, 'init', '-q', '-b', 'main', str(repo))
    commit(repo, 'installed')
    return repo


@pytest.fixture
def service(checkout, monkeypatch):
    value = Installed(checkout, monkeypatch)
    yield value
    value.close()


UPDATE, RESTORE = b'{"action": "update"}\n', b'{"action": "restore"}\n'


def newer(repo, **edits):
    """The next release: another version with a raised protocol number, a new file and one file less."""
    (repo / 'scripts/cloud_extra.py').write_text('# new\n')
    return commit(repo, 'next', **{'scripts/cloud_approver.py': (f'\nPROTOCOL = {approver.PROTOCOL}\n', f'\nPROTOCOL = {approver.PROTOCOL + 1}\n')}, **edits)


def drop_dns_rules(repo):
    """dns_rules.py is no longer a file of its own."""
    path = repo / 'scripts/cloud_approver.py'
    text = path.read_text()
    text = text.replace("'dns_rules.py': 'ai_manager/dns_rules.py'", "'cloud_extra.py': 'scripts/cloud_extra.py'")
    text = text.replace("'risk', 'dns_rules'))", "'risk', 'risk'))")
    assert text.count('cloud_extra') == 2 and "'dns_rules'" not in text
    path.write_text(text)


# ---- the updater -----------------------------------------------------------------------------------------------------------
def test_an_update_installs_exactly_the_commit_and_can_be_taken_back_once(service):
    drop_dns_rules(service.checkout)
    target = newer(service.checkout)
    (service.checkout / 'ai_manager/risk.py').write_text('raise SystemExit("a loose file, not in the commit")\n')
    updater = service.updater()
    assert updater.answer(UPDATE) == {'ok': True, 'result': {'commit': target}}
    now = root_update.status()
    assert now['protocol'] == approver.PROTOCOL + 1 and set(now['version']['files']) == {*FILES, 'scripts/cloud_extra.py'} - {'ai_manager/dns_rules.py'}
    assert not (service.paths.lib / 'dns_rules.py').exists() and (service.paths.lib / 'cloud_extra.py').read_text() == '# new\n'
    assert (service.paths.lib / 'risk.py').read_text() == (ROOT / 'ai_manager/risk.py').read_text()
    assert json.loads(service.paths.config.read_text())['checkout'] == str(service.checkout)
    service.intact()
    assert updater.answer(RESTORE)['ok'] and service.unchanged()
    assert not (service.paths.lib / 'cloud_extra.py').exists()
    assert updater.answer(RESTORE)['code'] == 'nothing' and service.unchanged()


def test_taking_back_is_possible_only_soon_after_the_update(service):
    commit(service.checkout, 'next', **{'ai_manager/risk.py': ('"""', '"""Newer. ')})
    assert service.updater().answer(UPDATE)['ok']
    installed = service.files()
    assert service.updater(now=lambda: time.time() + approver.RESTORE_SECONDS + 1).answer(RESTORE)['code'] == 'nothing'
    assert service.files() == installed


@pytest.mark.parametrize('data', [b'', b'x', b'[]', b'{}', b'{"action": "install"}', b'{"action": "update", "commit": "HEAD"}', b'{"action": "git"}',
                                  b'{"action": "restore", "path": "/"}', b'{"action": ["update"]}', b'"update"'])
def test_nothing_can_be_told_to_the_updater_but_the_two_words(service, data):
    newer(service.checkout)
    assert service.updater().answer(data)['ok'] is False
    assert service.unchanged() and service.units.stops == 0


@pytest.mark.parametrize('case, said', [
    ('crash', 'is not running'), ('syntax', 'installation failed'), ('silent', 'does not answer'), ('other', 'not the deployed one'),
    ('protocol', 'protocol does not match'), ('targets', 'targets, saved plans or keys changed'), ('hang', 'TimeoutExpired')])
def test_an_unhealthy_version_is_put_back_at_once(service, monkeypatch, case, said):
    edits = {'crash': (SERVE, '    raise SystemExit(1)\n'), 'syntax': (VERSION, 'VERSION = ('),
             'silent': (SERVE, '    time.sleep(100)\n' + SERVE), 'other': ("{'protocol': PROTOCOL, 'version': self.version", "{'protocol': PROTOCOL, 'version': {}"),
             'protocol': ("{'protocol': PROTOCOL,", "{'protocol': 0,"), 'targets': (SERVE, SERVE + "    paths.targets.write_text('{}')\n"),
             'hang': ('def install(paths,', 'def install(*_, **__):\n    time.sleep(100)\n\n\ndef unused(paths,')}
    service.seconds = 2
    if case == 'syntax':  # the list of files can still be read: only running the file shows the mistake
        edits['syntax'] = (VERSION, 'VERSION = nothing')
    commit(service.checkout, 'broken', **{'scripts/cloud_approver.py': edits[case]})
    if case == 'hang':
        real = subprocess.run
        monkeypatch.setattr(approver.subprocess, 'run', lambda argv, **more: real(argv, **{**more, 'timeout': 1} if 'install' in argv else more))
    if case == 'targets':  # the owner's own list is not the installer's to put back: only the change of it is noticed
        reply = service.updater().answer(UPDATE)
        assert said in reply['error'] and service.files() == service.version
        return
    reply = service.updater().answer(UPDATE)
    assert not reply['ok'] and said in reply['error'] and 'put back' in reply['error'], reply
    assert service.unchanged()


def test_only_plain_files_of_the_fixed_folders_are_installed(service):
    for edit, said in ((("'risk.py': 'ai_manager/risk.py'", "'risk.py': '../risk.py'"), 'plain list'),
                       (("'risk.py': 'ai_manager/risk.py'", "'risk.py': str(1)"), 'ValueError')):
        commit(service.checkout, 'odd list', **{'scripts/cloud_approver.py': edit})
        assert said in service.updater().answer(UPDATE)['error']
        git(service.checkout, 'reset', '-q', '--hard', 'HEAD~1')
    (service.checkout / 'ai_manager/risk.py').unlink()
    (service.checkout / 'ai_manager/risk.py').symlink_to('/etc/hostname')
    commit(service.checkout, 'a link')
    assert 'not a plain file' in service.updater().answer(UPDATE)['error']
    assert service.unchanged() and service.units.stops == 0


def test_two_updates_at_once_and_strangers_are_refused(service, monkeypatch):
    newer(service.checkout)
    service.paths.backup.mkdir(parents=True, exist_ok=True)
    with open(service.paths.backup / 'update.lock', 'w') as lock:
        approver.fcntl.flock(lock, approver.fcntl.LOCK_EX)
        assert not service.updater().answer(UPDATE)['ok']
    ours, theirs = socket.socketpair()
    monkeypatch.setattr(approver, 'peer_uid', lambda _: os.getuid() + 1)
    with ours, pytest.raises(SystemExit, match='not the app user'):
        approver.update(service.paths, theirs, service.units)
    assert service.unchanged() and service.units.stops == 0


def test_git_runs_as_the_app_user_and_takes_no_configuration_from_the_host(service, monkeypatch):
    seen = []

    def run(argv, **options):
        seen.append((argv, options))
        return subprocess.CompletedProcess(argv, 1, b'', b'')
    monkeypatch.setattr(approver.subprocess, 'run', run)
    monkeypatch.setattr(approver.os, 'geteuid', lambda: 0)
    assert not service.updater().answer(UPDATE)['ok']
    argv, options = seen[0]
    assert (options['user'], options['extra_groups'], options['timeout']) == (os.getuid(), [], 60) and options['group'] >= 0
    assert argv[:3] == ['/usr/bin/git', '-C', str(service.checkout)] and options['env']['GIT_CONFIG_NOSYSTEM'] == '1' and len(seen) == 1


def test_the_units_are_bounded_and_let_a_running_change_finish():
    assert f'TimeoutStopSec={approver.FINISH_SECONDS + 20}' in approver.UNIT_TEXT and approver.FINISH_SECONDS >= cloud_access.CHANGE_SECONDS
    assert f'RuntimeMaxSec={approver.UPDATE_SECONDS}' in approver.UPDATE_UNIT and 'StandardInput=socket' in approver.UPDATE_UNIT
    assert 'SocketMode=0600' in approver.UPDATE_SOCKET and 'SocketUser=@USER@' in approver.UPDATE_SOCKET and 'MaxConnections=1' in approver.UPDATE_SOCKET
    assert approver.UPDATE_SECONDS < root_update.SECONDS < 2 * approver.UPDATE_SECONDS


# ---- in a deploy ---------------------------------------------------------------------------------------------------------------
@pytest.fixture
def runtime(tmp_path, monkeypatch):
    value = Runtime(tmp_path, monkeypatch)
    value.config['test_cmd'] = [sys.executable, '-c', 'pass']
    value.service = Installed(value.repo, monkeypatch)
    value.start()
    yield value
    value.stop()
    value.service.close()


README = {'README.md': ('# Linko Bot Boss', '# Linko Bot Boss (next)')}
BAD_APP = {'ai_manager/web.py': ('"scheduler_running": bool(scheduler.job and not scheduler.job.done()),', '"scheduler_running": False,')}


def deploy(runtime, **request):
    runtime.request(**request)
    return runtime.run()


def test_a_deploy_updates_the_service_with_the_app_and_an_unrelated_one_does_not_touch_it(runtime):
    service = runtime.service.listen()
    drop_dns_rules(runtime.repo)
    target = newer(runtime.repo)
    result = deploy(runtime)
    assert result['status'] == 'success' and result['reason'].endswith('health check passed'), result
    now = root_update.status()
    assert runtime.running() == target and now['protocol'] == approver.PROTOCOL + 1 and now['version']['files'] == root_update.wanted(runtime.repo)
    assert not (service.paths.lib / 'dns_rules.py').exists()
    service.intact()
    files, stops = service.files(), service.units.stops
    commit(runtime.repo, 'docs', **README)
    result = deploy(runtime)
    assert result['status'] == 'success' and 'approval service' not in result['reason']
    assert service.files() == files and service.units.stops == stops


def test_an_unhealthy_app_takes_the_service_back_too(runtime):
    runtime.service.listen()
    drop_dns_rules(runtime.repo)
    newer(runtime.repo, **BAD_APP)
    runtime.config['health_seconds'] = 4
    result = deploy(runtime)
    assert result['status'] == 'rolled_back' and 'scheduler' in result['reason'], result
    assert runtime.running() == runtime.base and runtime.service.unchanged()


def test_an_unhealthy_service_takes_the_app_back_too(runtime):
    runtime.service.listen().seconds = 2
    commit(runtime.repo, 'broken service', **{'scripts/cloud_approver.py': (SERVE, '    raise SystemExit(1)\n')})
    result = deploy(runtime)
    assert result['status'] == 'rolled_back' and 'cloud approval service is not healthy' in result['reason'] and result['repairable'], result
    assert runtime.running() == runtime.base and runtime.service.unchanged()


def test_without_the_one_install_a_deploy_succeeds_and_says_so_in_one_line(runtime):
    newer(runtime.repo)
    result = deploy(runtime)
    assert result['status'] == 'success' and '\n' not in result['reason']
    assert result['reason'].endswith(f'the host agent has to run this once, later deploys then do it: sudo python3 {runtime.repo}/scripts/cloud_approver.py install')
    assert runtime.service.unchanged()


def test_a_machine_without_the_service_notices_nothing(runtime, monkeypatch):
    monkeypatch.setenv(root_update.DIR[0], '/nonexistent')
    newer(runtime.repo)
    result = deploy(runtime)
    assert result['status'] == 'success' and result['reason'].endswith('health check passed') and runtime.service.units.stops == 0


def test_code_that_ran_no_full_tests_never_reaches_root(runtime):
    runtime.service.listen()
    newer(runtime.repo)
    result = deploy(runtime, skip_tests=True)
    assert result['status'] == 'success' and 'ran no full tests' in result['reason'] and runtime.service.unchanged()
    runtime.config['test_cmd'] = [sys.executable, '-c', 'raise SystemExit(1)']
    commit(runtime.repo, 'red', **README)
    assert deploy(runtime)['status'] == 'failed' and runtime.service.unchanged() and runtime.service.units.stops == 0


def test_an_updater_that_never_answers_cannot_stall_the_queue(runtime, monkeypatch):
    service = runtime.service
    service.paths.update_socket.parent.mkdir(parents=True)
    service.server = socket.socket(socket.AF_UNIX)
    service.server.bind(str(service.paths.update_socket))
    service.server.listen(4)  # accepts, and says nothing
    monkeypatch.setattr(root_update, 'SECONDS', 1)
    newer(runtime.repo)
    started = time.monotonic()
    result = deploy(runtime)
    assert result['status'] == 'rolled_back' and 'gave no answer' in result['reason'] and time.monotonic() - started < 60, result
    assert runtime.running() == runtime.base and service.unchanged() and not (runtime.data / 'deploy/request.json').exists()


def test_a_change_being_applied_holds_the_restart(runtime, monkeypatch):
    runtime.service.listen()
    newer(runtime.repo)
    real, asked = root_update.status, []

    def status():
        asked.append(runtime.service.units.stops)
        return {**real(), 'applying': len(asked) < 4}
    monkeypatch.setattr(root_update, 'status', status)
    assert deploy(runtime)['status'] == 'success' and asked[:4] == [0] * 4
    assert '"cloud_change": 1' in (runtime.data / 'deploy/deploy.log').read_text()
