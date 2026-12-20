"""Deploy installs itself: the shared install function, the startup self-heal and the install script's idempotency."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ai_manager import deploy_install

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fake_install(monkeypatch):
    calls = []

    def install(data, root=None, home=None):
        calls.append(Path(data))
        (Path(data) / 'deploy').mkdir(parents=True, exist_ok=True)
        (Path(data) / 'deploy' / 'installed.json').write_text('{}')
    monkeypatch.setattr(deploy_install, 'install', install)
    monkeypatch.setenv(deploy_install.SELF_HEAL_ENV, '1')
    return calls


def test_self_heal_installs_when_missing_then_is_idempotent(tmp_path, fake_install):
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    assert deploy_install.self_heal(tmp_path, checkout) == 'installed'
    assert deploy_install.self_heal(tmp_path, checkout) == 'present'
    assert fake_install == [tmp_path]


def test_self_heal_skips_instances_and_non_owner(tmp_path, fake_install, monkeypatch):
    assert deploy_install.self_heal(tmp_path, ROOT, restricted=True) == 'skipped'
    monkeypatch.setattr(deploy_install, 'owns_checkout', lambda root=None: False)
    assert deploy_install.self_heal(tmp_path, ROOT) == 'skipped'
    assert fake_install == []


def test_self_heal_is_off_in_tests_unless_enabled(tmp_path, fake_install, monkeypatch):
    monkeypatch.setenv(deploy_install.SELF_HEAL_ENV, '0')
    assert deploy_install.self_heal(tmp_path, ROOT) == 'disabled'
    monkeypatch.delenv(deploy_install.SELF_HEAL_ENV)
    assert deploy_install.self_heal(tmp_path, ROOT) == 'disabled'  # pytest is loaded
    assert fake_install == []


def test_self_heal_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv(deploy_install.SELF_HEAL_ENV, '1')
    checkout = tmp_path / 'checkout'
    checkout.mkdir()

    def boom(*args, **kwargs):
        raise RuntimeError('boom')
    monkeypatch.setattr(deploy_install, 'install', boom)
    assert deploy_install.self_heal(tmp_path, checkout) == 'failed'
    monkeypatch.setattr(deploy_install, 'installed', boom)
    assert deploy_install.self_heal(tmp_path, checkout) == 'failed'



def test_install_script_is_idempotent_through_install_path(tmp_path, monkeypatch):
    """Runs the real install_deploy.install twice against a disposable repo copy, data dir and a fake systemctl."""
    repo, home, data, bin_dir = tmp_path / 'repo', tmp_path / 'home', tmp_path / 'data', tmp_path / 'bin'
    for sub in ('scripts', 'deploy', '.venv/bin'):
        (repo / sub).mkdir(parents=True)
    for name in ('install_deploy.py', 'deploy.py'):
        (repo / 'scripts' / name).write_text((ROOT / 'scripts' / name).read_text())
    for path in (ROOT / 'deploy').glob('linko-bot-manager-deploy.*.in'):
        (repo / 'deploy' / path.name).write_text(path.read_text())
    (repo / '.venv/bin/python').symlink_to(sys.executable)
    bin_dir.mkdir()
    log = tmp_path / 'systemctl.log'
    fake = bin_dir / 'systemctl'
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    home.mkdir()
    deploy_install.install(data, repo, home)
    first = json.loads((data / 'deploy/installed.json').read_text())
    request = (data / 'deploy/request.json').read_text()
    deploy_install.install(data, repo, home)
    second = json.loads((data / 'deploy/installed.json').read_text())
    assert {k: v for k, v in first.items() if k != 'installed_at'} == {k: v for k, v in second.items() if k != 'installed_at'}
    assert (data / 'deploy/request.json').read_text() == request
    assert deploy_install.installed(data)
    assert (home / '.config/systemd/user/linko-bot-manager-deploy.path').is_file()
    assert 'enable --now linko-bot-manager-deploy.path' in log.read_text()


def test_install_service_runs_deploy_step_and_never_fails(tmp_path, capsys):
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        import install_service
    finally:
        sys.path.remove(str(ROOT / 'scripts'))
    install_service.install_deploy_step(tmp_path / 'norepo', tmp_path)  # missing scripts: prints a next step, no raise
    assert 'python3 scripts/install_deploy.py' in capsys.readouterr().out
    assert subprocess.run([sys.executable, '-m', 'py_compile', str(ROOT / 'scripts/install_service.py')]).returncode == 0
