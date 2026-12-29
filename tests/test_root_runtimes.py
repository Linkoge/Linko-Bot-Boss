"""The trusted root runtimes of the host agent: per-provider validation, fixed command lines, private logins.

A disposable tree stands in for /usr/local, /etc and /var/lib; only file ownership is simulated. No provider runs."""
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import emergency_repair as launcher

SESSION = '75c88047-1c0d-478b-815f-6347dbcc146e'


class Host:
    def __init__(self, root):
        self.root, self.owners = root, {}
        self.home, self.config = root / 'home', root / 'etc/host-repair.json'
        self.binaries = {p: root / 'lib' / f'host-{p}' / p for p in launcher.PROVIDERS}
        for folder in (self.home, self.home / 'work', self.home / 'tmp', self.config.parent, root / 'lib'):
            folder.mkdir()
            folder.chmod(0o700)

    def install(self, *providers, sign_in=True, enabled=True):
        digests = {}
        for provider in providers:
            binary = self.binaries[provider]
            binary.parent.mkdir()
            binary.parent.chmod(0o755)
            binary.write_bytes(b'\x7fELF offline placeholder for ' + provider.encode())
            binary.chmod(0o755)
            digests[f'{provider}_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
            login, name = launcher.host_login(provider)
            login.mkdir(mode=0o700)
            if sign_in:
                (login / name).write_text('{}')
        self.write({'enabled': enabled, **digests})
        return self

    def write(self, config):
        self.config.write_text(json.dumps(config))
        self.config.chmod(0o600)


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path / 'host'
    root.mkdir()
    root.chmod(0o700)  # whatever the umask
    machine = Host(root)
    monkeypatch.setattr(launcher, 'HOST_HOME', machine.home)
    monkeypatch.setattr(launcher, 'HOST_RUNTIME', machine.config)
    monkeypatch.setattr(launcher, 'HOST_CODEX', machine.binaries['codex'])
    monkeypatch.setattr(launcher, 'HOST_CLAUDE', machine.binaries['claude'])
    real = Path.lstat

    def owned(path):
        info = real(path)
        inside = path == root or root in path.parents
        return SimpleNamespace(st_uid=machine.owners.get(path, 0), st_mode=info.st_mode if inside else stat.S_IFDIR | 0o755)

    monkeypatch.setattr(Path, 'lstat', owned)
    return machine


@pytest.mark.parametrize('mode,owner', [(0o777, 0), (0o755, 1000), (0o755, 997)])
def test_privileged_runtime_rejects_untrusted_ancestor(monkeypatch, mode, owner):
    def metadata(path):
        if path == Path('/runtime'):
            return SimpleNamespace(st_uid=owner, st_mode=stat.S_IFDIR | mode)
        return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)

    monkeypatch.setattr(Path, 'lstat', metadata)
    with pytest.raises(ValueError, match='untrusted path: /runtime'):
        launcher.trusted_path(Path('/runtime/codex'))


@pytest.mark.parametrize('provider,other', [('codex', 'claude'), ('claude', 'codex')])
def test_either_runtime_works_alone_with_an_explicit_environment(host, monkeypatch, provider, other):
    host.install(provider)  # Codex alone is exactly the configuration file older launchers wrote
    assert set(json.loads(host.config.read_text())) == {'enabled', f'{provider}_sha256'}
    for name, value in (('CODEX_HOME', '/owner/.codex'), ('CLAUDE_CONFIG_DIR', '/owner/.claude'), ('PATH', '/owner/bin'),
                        ('GIT_CONFIG_GLOBAL', '/owner/.gitconfig'), ('ANTHROPIC_API_KEY', 'x'), ('IS_SANDBOX', '1')):
        monkeypatch.setenv(name, value)
    cwd, options = launcher.privileged_runtime(provider)
    assert cwd == host.home / 'work'
    assert options['user'] == options['group'] == 0 and options['extra_groups'] == []
    env = options['env']
    login = {'codex': 'CODEX_HOME', 'claude': 'CLAUDE_CONFIG_DIR'}
    assert env[login[provider]] == str(host.home / f'.{provider}') and login[other] not in env
    assert env['HOME'] == str(host.home) and env['PATH'] == launcher.HOST_PATH
    assert not {'GIT_CONFIG_GLOBAL', 'ANTHROPIC_API_KEY', 'IS_SANDBOX'} & set(env)
    assert '/owner' not in json.dumps(env)
    if provider == 'claude':
        assert env['DISABLE_UPDATES'] == env['CLAUDE_CODE_DISABLE_CLAUDE_MDS'] == '1'
    assert launcher.runtime_report(provider) == {'installed': True, 'verified': True, 'signed_in': True, 'enabled': True,
                                                 'reason': ''}
    missing = launcher.runtime_report(other)
    assert not missing['installed'] and f'not installed: {other}_sha256 is absent' in missing['reason']
    with pytest.raises(launcher.ProviderFailure, match=f'{other.title()} runtime is missing or invalid: not installed'):
        launcher.privileged_runtime(other)


@pytest.mark.parametrize('provider', launcher.PROVIDERS)
def test_tampered_untrusted_or_missing_runtime_is_refused_with_its_reason(host, provider):
    host.install(*launcher.PROVIDERS)
    binary, login = host.binaries[provider], host.home / f'.{provider}'
    original, config = binary.read_bytes(), json.loads(host.config.read_text())
    cases = [
        (lambda: binary.write_bytes(original + b'!'), lambda: binary.write_bytes(original), 'digest mismatch'),
        (lambda: binary.write_bytes(b'#!/bin/sh'), lambda: binary.write_bytes(original), 'executable Linux binary'),
        (lambda: binary.chmod(0o644), lambda: binary.chmod(0o755), 'executable Linux binary'),
        (lambda: binary.chmod(0o775), lambda: binary.chmod(0o755), 'untrusted path: ' + str(binary)),
        (lambda: host.owners.update({binary: 1000}), host.owners.clear, 'untrusted path: ' + str(binary)),
        (lambda: host.owners.update({binary.parent: 1000}), host.owners.clear, 'untrusted path: ' + str(binary.parent)),
        (lambda: login.chmod(0o750), lambda: login.chmod(0o700), 'must be private: ' + str(login)),
        (lambda: host.config.chmod(0o644), lambda: host.config.chmod(0o600), 'must be private: ' + str(host.config)),
        (lambda: host.write({**config, 'extra': 1}), lambda: host.write(config), 'invalid privileged runtime configuration'),
        (lambda: host.write({**config, 'enabled': 'yes'}), lambda: host.write(config), 'enable flag'),
        (lambda: host.write({**config, f'{provider}_sha256': 'abc'}), lambda: host.write(config), 'invalid privileged executable digest'),
        (lambda: host.write({'enabled': True}), lambda: host.write(config), 'no provider digest'),
        (binary.unlink, lambda: (binary.write_bytes(original), binary.chmod(0o755)), f'{binary} is missing'),
        (host.config.unlink, lambda: host.write(config), f'{host.config} is missing'),
    ]
    for damage, repair, reason in cases:
        damage()
        with pytest.raises(launcher.ProviderFailure, match=re.escape(reason)) as refused:
            launcher.privileged_runtime(provider)
        assert not refused.value.retryable and provider.title() in str(refused.value)
        assert reason in launcher.runtime_report(provider)['reason']
        repair()
    link = binary.with_name('real')
    binary.rename(link)
    binary.symlink_to(link)
    with pytest.raises(launcher.ProviderFailure, match='untrusted path'):
        launcher.privileged_runtime(provider)


@pytest.mark.parametrize('provider', launcher.PROVIDERS)
def test_disabled_and_signed_out_runtimes_say_what_to_do(host, provider):
    host.install(provider, sign_in=False, enabled=False)
    with pytest.raises(launcher.ProviderFailure, match='disabled'):
        launcher.privileged_runtime(provider)
    assert launcher.privileged_runtime(provider, require_enabled=False)[0] == host.home / 'work'
    report = launcher.runtime_report(provider)
    assert report['verified'] and not report['signed_in']
    assert f'{provider.title()} is not signed in for the root host agent' in report['reason']
    command = launcher.sign_in_command(provider)
    assert command in report['reason'] and str(host.binaries[provider]) in command and str(host.home / f'.{provider}') in command
    login, name = launcher.host_login(provider)
    (login / name).write_text('{}')
    assert 'disabled' in launcher.runtime_report(provider)['reason']


def test_runtime_check_reports_each_provider(host, monkeypatch, capsys):
    def check(*args):
        try:
            launcher.main(['runtime-check', *args])
            code = 0
        except SystemExit as stopped:
            code = stopped.code
        return code, capsys.readouterr().out

    assert check()[0] != 0  # needs root
    monkeypatch.setattr(launcher.os, 'geteuid', lambda: 0)
    assert check()[0] == 1
    host.install('codex')
    code, out = check()
    assert code == 0 and 'Codex: verified (signed in yes, enabled yes)' in out and 'Claude: not installed' in out
    assert check('--provider', 'codex')[0] == 0 and check('--provider', 'claude')[0] == 1
    code, out = (host.binaries['codex'].write_bytes(b'\x7fELF changed'), check())[1]
    assert code == 1 and 'Codex: INVALID' in out and 'digest mismatch' in out


def test_heartbeat_publishes_each_root_runtime(host, tmp_path, monkeypatch):
    for setter in ('seteuid', 'setegid'):
        monkeypatch.setattr(launcher.os, setter, lambda _identity: None)
    host.install('claude', sign_in=False)
    repair = launcher.Repair(tmp_path / 'data', {'repo': str(tmp_path)}, invoker=(1000, 1000))
    repair.run()
    beat = json.loads((repair.root / 'heartbeat.json').read_text())
    assert beat['as_root'] is True and beat['selection_protocol'] == launcher.SELECTION_PROTOCOL
    assert 'not signed in' in beat['providers']['claude']['reason'] and 'not installed' in beat['providers']['codex']['reason']
    (host.home / '.claude/.credentials.json').write_text('{}')
    repair.run()
    beat = json.loads((repair.root / 'heartbeat.json').read_text())
    assert beat['providers']['claude'] == {'ready': True, 'reason': ''}


def root_repair(tmp_path):
    return launcher.Repair(tmp_path / 'data', {'repo': str(tmp_path), 'claude_bin': '/owner/bin/claude',
                                               'codex_bin': '/owner/bin/codex'}, invoker=(1000, 1000))


def test_root_claude_command_has_an_explicit_tool_list_and_no_permission_bypass(tmp_path):
    row = {'provider': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high', 'session': SESSION}
    command = root_repair(tmp_path).command(row, tmp_path / 'unused.txt')
    text = ' '.join(command)
    assert command[:2] == [str(launcher.HOST_CLAUDE), '-p']
    assert 'bypassPermissions' not in text and 'dangerously' not in text
    assert command[command.index('--permission-mode') + 1] == 'dontAsk'
    for flag in ('--tools', '--allowedTools'):
        assert command[command.index(flag) + 1].split(',') == ['Bash', 'Read', 'Edit', 'Write', 'Glob', 'Grep']
    # No user, project, plugin, hook, skill or repository MCP configuration reaches the root agent.
    assert {'--safe-mode', '--setting-sources=', '--strict-mcp-config', '--disable-slash-commands'} <= set(command)
    assert not {'--mcp-config', '--settings', '--plugin-dir', '--add-dir', '--fallback-model'} & set(command)
    assert command[-6:] == ['--model', row['model'], '--effort', 'high', '--resume', SESSION]
    assert not any('SANDBOX' in key for key in launcher.host_environment('claude'))


def test_root_codex_command_stays_on_the_trusted_binary(tmp_path):
    row = {'provider': 'codex', 'model': 'gpt-6-luna', 'effort': 'high', 'session': SESSION}
    command = root_repair(tmp_path).command(row, tmp_path / 'unused.txt')
    assert command[0] == str(launcher.HOST_CODEX) and command[1:4] == ['exec', 'resume', SESSION]
    assert 'features.hooks=false' in command and 'features.plugins=false' in command
    assert '--output-last-message' not in command


@pytest.mark.parametrize('provider', launcher.PROVIDERS)
@pytest.mark.parametrize('field,values', [
    ('session', ['--settings=/tmp/x', '../../x', 'short', 'g' * 36]),
    ('model', ['--mcp-config', '-c', 'a b', 'x' * 200, ['claude']]),
    ('effort', ['--add-dir', 'high --x', 'HIGH', 5])])
def test_receipt_values_cannot_become_root_options(tmp_path, provider, field, values):
    for value in values:
        with pytest.raises(launcher.ProviderFailure, match=f'Invalid privileged {provider.title()} {field}'):
            root_repair(tmp_path).command({'provider': provider, field: value}, tmp_path / 'unused')


def test_unknown_provider_and_root_login_errors_are_explicit(tmp_path):
    repair = root_repair(tmp_path)
    with pytest.raises(launcher.ProviderFailure, match='not supported by this launcher'):
        repair.command({'provider': 'gemini'}, tmp_path / 'unused')
    log = tmp_path / 'log.jsonl'
    log.write_text(json.dumps({'type': 'result', 'is_error': True, 'result': 'Not logged in · Please run /login'}))
    row = {'id': 'r', 'provider': 'claude', 'attempts': 1, 'status': 'running'}
    with pytest.raises(launcher.ProviderFailure) as failed:
        repair.outcome(row, log, tmp_path / 'unused', 1)
    assert launcher.sign_in_command('claude') in str(failed.value) and not failed.value.retryable and row['auth_expired']


@pytest.mark.parametrize('provider', launcher.PROVIDERS)
def test_missing_root_runtime_fails_the_request_without_starting_anything(host, tmp_path, monkeypatch, provider):
    other = 'claude' if provider == 'codex' else 'codex'
    host.install(other)
    for setter in ('seteuid', 'setegid'):
        monkeypatch.setattr(os, setter, lambda _identity: None)
    monkeypatch.setattr(launcher.subprocess, 'Popen', lambda *a, **k: pytest.fail('Nothing may start'))
    monkeypatch.setattr(launcher.pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_name='owner'))
    repair = root_repair(tmp_path)
    monkeypatch.setattr(repair, 'healthy', lambda: False)
    repair.save_worker_provider(provider)
    repair.submit('k', 'Fix the host', 'origin')
    repair.run()
    row = repair.records()[0]
    assert row['status'] == 'failed' and row['provider'] == provider
    assert f'{provider.title()} runtime is missing or invalid: not installed' in row['result']


def as_root_tick(host, tmp_path, monkeypatch):
    for setter in ('seteuid', 'setegid'):
        monkeypatch.setattr(launcher.os, setter, lambda _identity: None)
    repair = root_repair(tmp_path)
    repair.run()
    return json.loads((repair.root / 'heartbeat.json').read_text())


def kept_aside(host):
    return sorted(host.home.glob('work.untrusted-*'))


def test_a_healthy_working_directory_stays_in_place(host, tmp_path, monkeypatch):
    host.install(*launcher.PROVIDERS)
    (host.home / 'work/clone').mkdir()
    inode = (host.home / 'work').stat().st_ino
    for _restart in range(2):
        beat = as_root_tick(host, tmp_path, monkeypatch)
        assert all(state['ready'] for state in beat['providers'].values())
    assert (host.home / 'work').stat().st_ino == inode and (host.home / 'work/clone').is_dir() and not kept_aside(host)


@pytest.mark.parametrize('damage', ['given away', 'writable', 'symlink', 'file'])
def test_an_untrusted_working_directory_is_refused_then_replaced_unread(host, tmp_path, monkeypatch, damage):
    host.install(*launcher.PROVIDERS)
    work, elsewhere = host.home / 'work', tmp_path / 'elsewhere'
    (work / 'AGENTS.md').write_text('planted')
    if damage == 'given away':  # what a root job's `chown -R <user> .` in its working directory did on Main
        host.owners[work] = 1000
    elif damage == 'writable':
        work.chmod(0o770)
    else:
        work.rename(elsewhere)
        work.symlink_to(elsewhere) if damage == 'symlink' else work.write_text('not a directory')
    for provider in launcher.PROVIDERS:
        with pytest.raises(launcher.ProviderFailure, match=re.escape(f'untrusted path: {work}')):
            launcher.privileged_runtime(provider)
        assert f'untrusted path: {work}' in launcher.runtime_report(provider)['reason']
    real_rename = Path.rename

    def rename(path, target):  # the simulated owner belongs to the entry, so it moves with it
        if path in host.owners:
            host.owners[target] = host.owners.pop(path)
        return real_rename(path, target)

    monkeypatch.setattr(Path, 'rename', rename)
    beat = as_root_tick(host, tmp_path, monkeypatch)
    assert all(state['ready'] for state in beat['providers'].values())
    assert work.is_dir() and not work.is_symlink() and stat.S_IMODE(work.stat().st_mode) == 0o700 and not list(work.iterdir())
    [aside] = kept_aside(host)
    if damage in ('given away', 'writable'):
        assert (aside / 'AGENTS.md').read_text() == 'planted'
    else:
        assert aside.is_symlink() == (damage == 'symlink') and (elsewhere / 'AGENTS.md').read_text() == 'planted'


def test_nothing_is_replaced_below_an_untrusted_parent(host, tmp_path, monkeypatch):
    host.install(*launcher.PROVIDERS)
    host.owners[host.home] = host.owners[host.home / 'work'] = 1000
    beat = as_root_tick(host, tmp_path, monkeypatch)
    assert not any(state['ready'] for state in beat['providers'].values()) and not kept_aside(host)


@pytest.mark.parametrize('provider', launcher.PROVIDERS)
def test_a_job_that_gives_its_working_directory_away_does_not_block_the_next(host, tmp_path, monkeypatch, provider):
    host.install(provider)
    for setter in ('seteuid', 'setegid'):
        monkeypatch.setattr(os, setter, lambda _identity: None)
    monkeypatch.setattr(launcher.pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_name='owner'))
    real_rename = Path.rename

    def rename(path, target):
        if path in host.owners:
            host.owners[target] = host.owners.pop(path)
        return real_rename(path, target)

    monkeypatch.setattr(Path, 'rename', rename)
    started = []

    def popen(command, **options):
        started.append(options['env']['LINKO_REPAIR_FILES'])
        host.owners[options['cwd']] = 1000
        raise OSError('stop here: the launch passed the trust check')

    monkeypatch.setattr(launcher.subprocess, 'Popen', popen)
    repair = root_repair(tmp_path)
    repair.config['max_attempts'] = 1
    monkeypatch.setattr(repair, 'healthy', lambda: False)
    repair.save_worker_provider(provider)
    for key in ('first', 'second'):
        repair.submit(key, 'Fix the host', 'origin')
        repair.run()
    assert started == [str(repair.root / 'files')] * 2 and (repair.root / 'files').is_dir()
