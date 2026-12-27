import importlib.util
import os
import pwd
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_manager import acl_repair, fsmode, isolation, permissions
from ai_manager.pipeline import git


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    for args in (['init', '-q', '-b', 'main'], ['config', 'user.email', 'a@b.c'], ['config', 'user.name', 'n']):
        subprocess.run(['git', '-C', str(root), *args], check=True)
    (root / 'a.txt').write_text('a')
    subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)
    subprocess.run(['git', '-C', str(root), 'commit', '-qm', 'one'], check=True)
    return root, git(root, 'rev-parse', 'HEAD')


def test_restrictive_modes_become_readable(repo):
    root, base = repo
    (root / 'new.py').write_text('x')
    (root / 'new.py').chmod(0o600)
    (root / 'sub').mkdir()
    (root / 'sub' / 'tool.sh').write_text('#!/bin/sh')
    (root / 'sub' / 'tool.sh').chmod(0o700)
    assert permissions.normalize(root, base) >= 2
    assert (root / 'new.py').stat().st_mode & 0o044 == 0o044
    mode = (root / 'sub' / 'tool.sh').stat().st_mode
    assert mode & 0o755 == 0o755
    assert permissions.preflight(root, base) is None


def test_git_objects_become_group_readable_and_writable(repo):
    root, base = repo
    obj = next(p for p in (root / '.git' / 'objects').rglob('*') if p.is_file() and len(p.parent.name) == 2)
    obj.chmod(0o400)
    permissions.normalize(root, base)
    assert obj.stat().st_mode & 0o660 == 0o660


@pytest.mark.skipif(os.geteuid() == 0, reason='root reads everything')
def test_unreadable_file_not_ours_is_named_and_costs_no_round(repo):
    root, base = repo
    (root / 'secret.txt').write_text('x')
    (root / 'secret.txt').chmod(0)  # not fixable by normalize? it is ours, so simulate foreign: patch ownership check
    original = permissions._fix
    permissions._fix = lambda *a, **k: False
    try:
        permissions.normalize(root, base)
        result = permissions.preflight(root, base)
    finally:
        permissions._fix = original
    assert result['free'] and result['check'] == 'permissions'
    assert 'secret.txt' in result['failures'][0]


def test_git_lock_serializes_writers(repo):
    root, _ = repo
    order = []

    def writer(name):
        with permissions.git_lock(root):
            order.append(name + ':in')
            time.sleep(0.2)
            order.append(name + ':out')

    threads = [threading.Thread(target=writer, args=(n,)) for n in 'ab']
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert order[0][0] == order[1][0] and order[2][0] == order[3][0]


def test_git_lock_times_out_with_a_clear_error(repo):
    root, _ = repo
    with permissions.git_lock(root):
        with pytest.raises(TimeoutError, match='repository lock'):
            with permissions.git_lock(root, wait=0.2):
                pass


def test_pipeline_git_writes_shared_group_mode(repo):
    root, _ = repo
    old = set((root / '.git' / 'objects').rglob('*'))
    (root / 'b.txt').write_text('b')
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', 'two')
    new = [p for p in (root / '.git' / 'objects').rglob('*') if p not in old]
    assert new
    assert all(p.stat().st_mode & 0o040 for p in new if p.is_file())  # objects: group-readable (git keeps them read-only)
    assert all(p.stat().st_mode & 0o070 == 0o070 for p in new if p.is_dir())


# ---- files the worker replaced: the worker user restores the gate's named ACL entry -------------------------------
# One real user stands in for the worker; the gate is `nobody`, whose access is read from the ACL. The stand-in launcher
# answers as the Codex App Server does and really runs the command it is given.
GATE = pwd.getpwnam('nobody')
APP_SERVER = '''
import json, subprocess, sys, time
assert sys.argv[1:3] == ['run', '--tag'] and sys.argv[4:] == ['codex', '--', 'app-server', '--listen', 'stdio://'], sys.argv
mode = %r
if mode == 'silent':
    time.sleep(60)
for line in sys.stdin:
    message = json.loads(line)
    if message['method'] == 'initialize':
        print(json.dumps({'method': 'some/notification', 'params': {}}), flush=True)
        reply = {'result': {}}
    elif mode == 'refuses':
        reply = {'error': {'message': 'no'}}
    else:
        done = subprocess.run(message['params']['command'], cwd=message['params']['cwd'], capture_output=True, text=True)
        reply = {'result': {'exitCode': done.returncode, 'stdout': done.stdout, 'stderr': done.stderr}}
    print(json.dumps({'id': message['id'], **reply}), flush=True)
'''


class StandIn(isolation.Isolation):
    def __init__(self, folder, mode='works'):
        super().__init__(pwd.getpwuid(os.getuid()).pw_name, str(folder / 'launcher.py'), GATE.pw_name)
        Path(self.launcher).write_text(APP_SERVER % mode)
        object.__setattr__(self, 'started', [])

    def prefix(self):
        return [sys.executable, '-I', self.launcher]

    def wrap(self, *args, **kwargs):
        self.started.append(args)
        return super().wrap(*args, **kwargs)

    def signal(self, tag, sig, wait=True):
        return subprocess.run(['pkill', f'-{int(sig)}', '-f', tag]).returncode == 0


def entry(path, attribute=fsmode.ACCESS):
    """The gate's effective rights through its named entry."""
    entries = fsmode.acl_entries(path, attribute, follow_symlinks=False) or []
    mask = next((perm for tag, perm, _ in entries if tag == fsmode.MASK), 7)
    return next((perm & mask for tag, perm, who in entries if tag == fsmode.USER and who == GATE.pw_uid), 0)


@pytest.fixture
def workspace(repo, monkeypatch):
    """A worker-owned worktree whose files the gate reads only through its named entry."""
    root, base = repo
    if not shutil.which('setfacl') or subprocess.run(
            ['setfacl', '-R', '-m', f'u:{GATE.pw_uid}:rwX', str(root)], capture_output=True).returncode:
        pytest.skip('needs setfacl and a file system with ACLs')
    monkeypatch.setattr(permissions, 'readable', lambda path: entry(path) & 4 and (not os.path.isdir(path) or entry(path) & 1))
    monkeypatch.setattr(permissions, '_fix', lambda *a, **k: False)  # nothing here belongs to the gate
    return root, base


def replace(path, text, mode):
    """What `sed -i` does: a new file takes the name and the gate's entry is gone."""
    fresh = path.with_name('fresh')
    fresh.write_text(text)
    subprocess.run(['setfacl', '-b', str(fresh)], check=True)
    fresh.chmod(mode)
    fresh.replace(path)


def test_a_replaced_file_is_restored_with_content_and_executable_bit_intact(workspace, tmp_path):
    root, base = workspace
    replace(root / 'a.txt', 'uncommitted work', 0o750)
    replace(root / 'plain "odd"\nname', 'x', 0o600)
    before = (root / 'a.txt').stat()
    assert permissions.unreadable(root, base) == ['a.txt', 'plain "odd"\nname']
    worker = StandIn(tmp_path)
    permissions.restore(root, base, worker)
    assert permissions.preflight(root, base) is None
    after = (root / 'a.txt').stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_uid) == (before.st_ino, before.st_mtime_ns, before.st_uid)
    assert (root / 'a.txt').read_text() == 'uncommitted work'
    assert after.st_mode & 0o7707 == 0o700  # executable kept, nothing for others
    assert entry(root / 'a.txt') == 7 and entry(root / 'plain "odd"\nname') == 6
    assert not (root / 'plain "odd"\nname').stat().st_mode & 0o111
    assert len(worker.started) == 1
    permissions.restore(root, base, worker)
    assert len(worker.started) == 1  # nothing to repair: no process


def test_a_masked_entry_is_restored_without_waking_the_others_it_hid(workspace, tmp_path):
    root, base = workspace
    path = root / 'a.txt'
    path.write_text('changed')
    subprocess.run(['setfacl', '-m', 'g::rwx,u:1:rwx', str(path)], check=True)
    path.chmod(0o600)  # masks every named entry
    permissions.restore(root, base, StandIn(tmp_path))
    entries = {(tag, who): perm for tag, perm, who in fsmode.acl_entries(path)}
    assert entry(path) == 6
    assert entries[fsmode.USER, 1] == entries[fsmode.GROUP_OBJ, acl_repair.NO_ID] == entries[fsmode.OTHER, acl_repair.NO_ID] == 0


def test_a_closed_directory_and_the_files_it_hid_are_restored(workspace, tmp_path):
    root, base = workspace
    (root / 'made' / 'deep').mkdir(parents=True)
    (root / 'made' / 'deep' / 'file.py').write_text('x')
    subprocess.run(['setfacl', '-R', '-b', '-k', str(root / 'made')], check=True)
    assert 'made' in permissions.unreadable(root, base)
    permissions.restore(root, base, StandIn(tmp_path))
    assert permissions.preflight(root, base) is None
    assert entry(root / 'made' / 'deep' / 'file.py') == 6
    for path in (root / 'made', root / 'made' / 'deep'):  # the next run's grant_tree requires both default entries
        assert entry(path) == entry(path, 'system.posix_acl_default') == 7
        assert isolation.Isolation.named_access(path, os.getuid(), 7, 'system.posix_acl_default')


def test_a_git_ignored_closed_directory_is_left_alone(workspace, tmp_path):
    root, base = workspace
    (root / '.git' / 'info' / 'exclude').write_text('cache/\n')
    (root / 'cache').mkdir()
    subprocess.run(['setfacl', '-b', '-k', str(root / 'cache')], check=True)
    worker = StandIn(tmp_path)
    permissions.restore(root, base, worker)
    assert permissions.preflight(root, base) is None and not worker.started and not entry(root / 'cache')


def test_symlinks_hard_links_and_outside_paths_are_left_alone(workspace, tmp_path):
    root, _ = workspace
    outside = tmp_path / 'outside'
    outside.mkdir()
    for name in ('secret', 'linked'):
        (outside / name).write_text('s')
        (outside / name).chmod(0o600)
    (root / 'link').symlink_to(outside / 'secret')
    (root / 'folder').symlink_to(outside)  # as if a directory was swapped for a link after the names were listed
    os.link(outside / 'linked', root / 'hard')
    replace(root / 'a.txt', 'x', 0o600)
    names = ['link', 'folder/secret', '../outside/secret', str(outside / 'secret'), 'hard', '.git/config', 'gone', 'a.txt']
    subprocess.run(['setfacl', '-b', str(root / '.git' / 'config')], check=True)
    assert StandIn(tmp_path).repair_access(root, names, 20)
    assert entry(root / 'a.txt') == 6  # the rest of the list is still served
    for path in (outside, outside / 'secret', outside / 'linked', root / '.git' / 'config'):
        assert fsmode.acl_entries(path) is None
    assert (outside / 'secret').stat().st_mode & 0o777 == 0o600


def test_a_path_swapped_after_opening_cannot_redirect_the_repair(workspace, tmp_path, monkeypatch):
    root, _ = workspace
    secret = tmp_path / 'secret'
    secret.write_text('s')
    secret.chmod(0o600)
    replace(root / 'a.txt', 'x', 0o600)
    real = acl_repair.repair

    def swap(fd, service):
        (root / 'a.txt').rename(root / 'moved')
        (root / 'a.txt').symlink_to(secret)
        real(fd, service)

    monkeypatch.setattr(acl_repair, 'repair', swap)
    fd = os.open(root, os.O_PATH)
    try:
        acl_repair.visit(fd, 'a.txt', GATE.pw_uid)
    finally:
        os.close(fd)
    assert entry(root / 'moved') == 6 and fsmode.acl_entries(secret) is None


@pytest.mark.parametrize('mode', ['refuses', 'silent', 'missing'])
def test_a_failed_repair_falls_through_to_the_preflight_with_working_advice(workspace, tmp_path, mode):
    root, base = workspace
    replace(root / 'a.txt', 'work', 0o640)
    worker = StandIn(tmp_path, mode)
    if mode == 'missing':
        Path(worker.launcher).unlink()
    started = time.monotonic()
    permissions.restore(root, base, worker, seconds=1 if mode == 'silent' else 20)
    assert time.monotonic() - started < 10
    result = permissions.preflight(root, base)
    me = pwd.getpwuid(os.geteuid()).pw_name
    assert result['free'] and 'chmod' not in result['output']
    assert result['failures'] == [
        f'permissions: a.txt is not readable by the checks; as its owner run setfacl -m u:{me}:rwX -- a.txt']
    assert (root / 'a.txt').read_text() == 'work'


def test_the_advice_names_the_directory_that_is_closed(workspace):
    root, _ = workspace
    (root / 'my dir').mkdir()
    (root / 'my dir' / 'f').write_text('x')
    subprocess.run(['setfacl', '-b', str(root / 'my dir')], check=True)
    assert permissions.advice(root, 'my dir/f').endswith("-- 'my dir'")


def test_a_long_list_is_repaired_in_parts(workspace, tmp_path, monkeypatch):
    root, base = workspace
    monkeypatch.setattr(isolation, 'REQUEST_BYTES', 10)
    for name in ('one', 'two', 'three'):
        replace(root / name, name, 0o600)
    worker = StandIn(tmp_path)
    permissions.restore(root, base, worker)
    assert permissions.preflight(root, base) is None and len(worker.started) > 1


def test_the_repair_command_is_accepted_by_the_worker_socket(tmp_path):
    spec = importlib.util.spec_from_file_location('worker_socket', Path(__file__).parents[1] / 'scripts' / 'worker_socket.py')
    socket = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(socket)
    worker = isolation.Isolation('w', '/launcher', GATE.pw_name, socket_client=('client',))
    argv = worker.wrap('codex', ['app-server', '--listen', 'stdio://'], 'acl-1')
    socket.validate(argv[1:], {'data': str(tmp_path)}, tmp_path)


# ---- opening a task workspace again: the same repair, then the strict check ----------------------------------------
@pytest.fixture
def retained(workspace, monkeypatch):
    """The workspace as the gate sees it when a task starts again: every entry belongs to the worker user."""
    root, _ = workspace
    me = os.getuid()
    subprocess.run(['setfacl', '-R', '-m', f'd:u:{GATE.pw_uid}:rwX,d:u:{me}:rwX', str(root)], check=True)
    (root / 'folder').mkdir()
    (root / 'folder' / 'kept.py').write_text('kept')

    def walk(top, onerror, followlinks):
        if entry(top) & 5 != 5:
            return onerror(PermissionError(13, 'Permission denied', str(top)))
        items = sorted(os.scandir(top), key=lambda item: item.name)
        folders = [i.name for i in items if i.is_dir(follow_symlinks=False)]
        yield str(top), folders, [i.name for i in items if i.name not in folders]
        for name in folders:
            yield from walk(os.path.join(top, name), onerror, followlinks)

    gate = SimpleNamespace(**{**vars(os), 'geteuid': lambda: GATE.pw_uid, 'getuid': lambda: GATE.pw_uid, 'walk': walk})
    monkeypatch.setattr(isolation, 'os', gate)
    return root


def missing(path):
    return pytest.raises(PermissionError, match=f'^Required worker and service ACL access is missing on {path}$')


def test_opening_repairs_replaced_files_and_keeps_their_content(retained, tmp_path):
    root, worker = retained, StandIn(tmp_path)
    worker.open(root)
    assert not worker.started  # nothing missing: no process
    replace(root / 'a.txt', 'uncommitted work', 0o750)
    replace(root / 'folder' / 'kept.py', 'more work', 0o644)  # readable by all, but without the named entry
    before = (root / 'a.txt').stat()
    with missing(root / 'a.txt'):
        worker.grant_tree(root, True)
    worker.open(root)
    after = (root / 'a.txt').stat()
    assert len(worker.started) == 1
    assert (after.st_ino, after.st_mtime_ns, after.st_uid) == (before.st_ino, before.st_mtime_ns, before.st_uid)
    assert (root / 'a.txt').read_text() == 'uncommitted work' and entry(root / 'a.txt') == 7
    assert (root / 'folder' / 'kept.py').read_text() == 'more work' and entry(root / 'folder' / 'kept.py') == 6


def test_opening_repairs_directories_without_defaults_or_closed_to_the_gate(retained, tmp_path):
    root, worker = retained, StandIn(tmp_path)
    subprocess.run(['setfacl', '-k', str(root / 'folder')], check=True)
    (root / 'made' / 'deep').mkdir(parents=True)
    (root / 'made' / 'deep' / 'file.py').write_text('x')
    subprocess.run(['setfacl', '-R', '-b', '-k', str(root / 'made')], check=True)
    worker.open(root)
    for path in (root / 'folder', root / 'made', root / 'made' / 'deep'):
        assert entry(path) == entry(path, 'system.posix_acl_default') == 7
        assert worker.named_access(path, os.getuid(), 7, 'system.posix_acl_default')
    assert entry(root / 'made' / 'deep' / 'file.py') == 6
    assert len(worker.started) == 3  # each opened directory reveals the next; nothing is repeated


@pytest.mark.parametrize('mode', ['refuses', 'silent', 'missing'])
def test_opening_names_the_path_after_one_failed_repair(retained, tmp_path, monkeypatch, mode):
    monkeypatch.setattr(permissions, 'RESTORE_SECONDS', 1 if mode == 'silent' else 20)
    root, worker = retained, StandIn(tmp_path, mode)
    if mode == 'missing':
        Path(worker.launcher).unlink()
    replace(root / 'a.txt', 'work', 0o640)
    started = time.monotonic()
    with missing(root / 'a.txt'):
        worker.open(root)
    assert time.monotonic() - started < 10 and len(worker.started) == 1
    assert (root / 'a.txt').read_text() == 'work' and fsmode.acl_entries(root / 'a.txt') is None


def test_opening_stops_when_a_repair_does_not_help(retained, tmp_path):
    root, worker = retained, StandIn(tmp_path)
    outside = tmp_path / 'outside'
    outside.write_text('s')
    subprocess.run(['setfacl', '-b', str(outside)], check=True)
    os.link(outside, root / 'hard')  # may be a file outside the workspace: never repaired
    (root / 'link').symlink_to(outside)
    with missing(root / 'hard'):
        worker.open(root)
    assert len(worker.started) == 1 and fsmode.acl_entries(outside) is None and (root / 'link').is_symlink()


def test_opening_never_repairs_other_owners_git_or_the_shared_checkout(retained, tmp_path, monkeypatch):
    root, worker = retained, StandIn(tmp_path)
    config = root / '.git' / 'config'
    subprocess.run(['setfacl', '-b', str(config)], check=True)
    with missing(config):
        worker.open(root)
    subprocess.run(['setfacl', '-m', f'u:{GATE.pw_uid}:rw', str(config)], check=True)

    replace(root / 'a.txt', 'work', 0o600)
    with missing(root / 'a.txt'):
        worker.grant_workspace(root / 'a.txt')  # the workspace's own root is not repaired either
    task = tmp_path / 'task'
    task.mkdir()
    with missing(root):
        worker.open(task, root)  # as the shared checkout, read-only for workers
    real = Path.lstat
    monkeypatch.setattr(Path, 'lstat', lambda path: SimpleNamespace(st_uid=1, st_mode=real(path).st_mode)
                        if path.name == 'a.txt' else real(path))
    with missing(root / 'a.txt'):
        worker.open(root)
    assert not worker.started and fsmode.acl_entries(root / 'a.txt') is None
