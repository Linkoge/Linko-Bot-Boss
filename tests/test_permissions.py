import os
import subprocess
import threading
import time

import pytest

from ai_manager import permissions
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


