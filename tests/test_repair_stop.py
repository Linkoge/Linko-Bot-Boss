"""Stopping an admin job: harmless dummy processes, a scripted CLI and disposable data directories only."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ai_manager import emergency_repair as launcher
from ai_manager.emergency_repair import Job, Repair, Stopped, atomic, classify, identity, locked

ROOT = Path(__file__).resolve().parents[1]
CLI = '''import json, os, signal, subprocess, sys, time
from pathlib import Path
home = Path(HOME)
sys.stdin.read()
def say(**event):
    print(json.dumps(event), flush=True)
def begin(key, command):
    say(type='item.started', item={'id': key, 'type': 'command_execution', 'command': command, 'status': 'in_progress'})
def end(key, command, code=0):
    say(type='item.completed', item={'id': key, 'type': 'command_execution', 'command': command, 'status': 'completed',
                                     'exit_code': code})
def child(code='import time; time.sleep(60)', **options):
    process = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, **options)
    with (home / 'pids').open('a') as out:
        out.write(f'{process.pid}\\n')
    return process
def result(text='All done'):
    say(type='item.completed', item={'id': 'last', 'type': 'agent_message', 'text': text})
    say(type='turn.completed', usage={})
def ready(name='ready'):
    (home / name).write_text('x')
def wait_for(name):
    while not (home / name).exists():
        time.sleep(0.02)
'''


def until(check, seconds=15, message='condition'):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    pytest.fail(f'{message} not reached')


class World:
    def __init__(self, tmp_path):
        self.tmp, self.data, self.threads = tmp_path, tmp_path / 'data', []
        self.data.mkdir()
        (self.data / 'repair').mkdir(mode=0o700)
        self.config = {'repo': str(tmp_path), 'conversation_id': 'origin', 'max_attempts': 3}
        self.repair = self.new()
        self.repair.save_worker_provider('codex')
        (self.data / 'repair/launcher.py').write_text((ROOT / 'scripts/emergency_repair.py').read_text())
        self.beat()

    def beat(self, **values):
        atomic(self.data / 'repair/heartbeat.json', {'at': time.time(), 'as_root': False, 'stop_protocol': launcher.STOP_PROTOCOL,
                                                     'selection_protocol': launcher.SELECTION_PROTOCOL, **values})

    def new(self):
        repair = Repair(self.data, self.config)
        repair.healthy = lambda: False
        return repair

    def cli(self, body, name='codex'):
        path = self.tmp / f'{name}-cli'
        path.write_text(f'#!{sys.executable}\nHOME = {str(self.tmp)!r}\n{CLI}\n{body}')
        path.chmod(0o700)
        self.config[name + '_bin'] = str(path)

    def request(self, key='job-1'):
        return self.repair.submit(key, f'Please do {key}', 'origin')['id']

    def start(self, provider=None):
        thread = threading.Thread(target=self.new().run, args=(provider,), daemon=True)
        thread.start()
        self.threads.append(thread)
        return thread

    def finish(self):
        for thread in self.threads:
            thread.join(30)
            assert not thread.is_alive()

    def row(self, request_id):
        return self.repair.receipt(request_id)

    def state(self, request_id):
        return self.repair.stop_state(self.row(request_id))['state']

    def ready(self, name='ready'):
        until((self.tmp / name).exists, message=name)

    def pids(self):
        return [int(line) for line in (self.tmp / 'pids').read_text().split()]


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    if (tmp_path / 'pids').exists():
        for pid in world.pids():
            words = b''
            try:
                words = Path(f'/proc/{pid}/cmdline').read_bytes()
            except OSError:
                pass
            if b'time.sleep' in words:
                os.kill(pid, signal.SIGKILL)


# ---- recognizing steps ----------------------------------------------------------------------------------------------------
STEPS = {
    'packages': ['apt-get install -y x', 'sudo -u root apt update', 'sudo DEBIAN_FRONTEND=noninteractive apt-get -y upgrade',
                 'env A=1 timeout 60 apt install x', 'bash -lc "cd /x && apt-get install -y y | tee log"',
                 "/bin/bash -lc 'dpkg -i x.deb'", 'snap install foo', 'flatpak update -y', 'dpkg --configure -a',
                 'runuser -u someone -- sudo apt-get remove z', 'echo hi; (nice -n 5 apt purge q)',
                 'if true; then apt-get autoremove; fi', 'x=$(apt-get install foo)', 'ssh host "sudo apt install y"',
                 'find . -name x -exec apt install {} \\;', 'su -c "dnf install q" root', 'timeout -k 5 60 snap refresh',
                 'bash <<EOF\napt-get install x\nEOF\n', 'systemd-run --scope -p A=b apt install x',
                 'flock /tmp/l -c "apt install x"', 'docker exec -u root web apt-get install vim', 'eval "apt install x"',
                 'echo x | xargs -n 1 apt-get install', "bash -c \"bash -c 'apt-get install x'\""],
    'disk': ['mkfs.ext4 /dev/sdb1', 'dd if=x of=/dev/sda bs=1M', 'parted -s /dev/sda mklabel gpt', 'cat img > /dev/sdb',
             'qemu-img resize a.qcow2 +10G', 'lvextend -L+5G /dev/vg/lv', 'resize2fs /dev/sda1', 'zfs destroy a/b',
             'virsh blockcommit vm vda', 'sudo wipefs -a /dev/sdb', 'echo ,,L | sfdisk /dev/sda', 'zcat x.gz | sudo dd of=/dev/sdb'],
    'database': ['psql -c "UPDATE t SET a=1"', 'sqlite3 m.db "DELETE FROM x"', 'sqlite3 m.db < dump.sql', 'pg_restore -d x f',
                 'psql <<EOF\nDROP TABLE x;\nEOF', 'echo "drop table x" | mysql db', 'cp backup.sqlite3 manager.sqlite3',
                 'python3 - <<EOF\nimport sqlite3\nx.execute("update t set a=1")\nEOF', 'redis-cli FLUSHALL',
                 'python manage.py migrate', 'uv run alembic upgrade head', 'sudo -u postgres psql -f x.sql'],
    'network': ['ufw allow 22', 'iptables -A INPUT -j DROP', 'nft -f x', 'nmcli con up x', 'ip link set eth0 down', 'netplan apply',
                'systemctl restart NetworkManager', 'tailscale up', 'firewall-cmd --add-port=1/tcp', 'iptables-restore < f',
                'sysctl -w net.ipv4.ip_forward=1', 'ip -4 route add default via 10.0.0.1'],
    'deploy': ['python3 scripts/deploy.py --now', 'runuser -u someone -- python3 /x/scripts/deploy.py --now --emergency'],
    '': ['apt list --installed', 'dpkg -l', 'apt-cache policy x', 'snap list', 'flatpak list', 'ufw status', 'iptables -L -n',
         'ip addr show', 'ip a', 'nmcli device status', 'lsblk', 'parted -l', 'fdisk -l', 'parted /dev/sda print',
         'sqlite3 m.db "select updated_at from x"', 'psql -lqt', 'psql -c "select 1"', 'pip install x', 'npm install',
         'echo "apt install x"', 'grep "apt install" README', 'git commit -m "update apt install"', 'dd if=/dev/zero of=/tmp/x',
         'qemu-img info a.qcow2', 'tailscale status', 'systemctl restart nginx', 'cat /etc/passwd > /dev/null 2>&1',
         'sudo apt-get -s install x', 'btrfs subvolume list /', 'zpool status', 'cat <<EOF > notes\napt install x\nEOF',
         'redis-cli get x', 'pg_dump db > x.sql', 'nft list ruleset', 'apt-get --help', 'sleep 5 # apt install x',
         "echo 'unfinished", '$(', '', None],
}


@pytest.mark.parametrize('kind', STEPS)
def test_steps_are_recognized_from_the_real_command_and_reading_is_not_protected(kind):
    assert {command: classify(command)[0] for command in STEPS[kind]} == dict.fromkeys(STEPS[kind], kind)


def test_a_marker_is_recognized_with_the_command_it_runs():
    text = 'cd /x && python3 /usr/local/lib/linko/repair-launcher.py protect "Moving mail" -- mv a b'
    assert classify(text)[:2] == ('', 'Moving mail')
    assert classify(['python3', '/x/launcher.py', 'protect', 'Label', '--', 'apt', 'install', 'x'])[:2] == ('packages', 'Label')
    assert classify('python3 other.py protect Label -- mv a b')[1] is None


def test_step_log_follows_parallel_calls_and_half_written_lines(tmp_path):
    path = tmp_path / 'log.jsonl'

    def use(key, command, parent=None):
        return {'type': 'assistant', 'parent_tool_use_id': parent, 'message': {'content': [
            {'type': 'tool_use', 'id': key, 'name': 'Bash', 'input': {'command': command}}]}}

    def done(key):
        return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': key}]}}

    with path.open('w') as stream:
        stream.write(json.dumps(use('a', 'ls')) + '\n' + json.dumps(use('b', 'apt install x')) + '\n')
    log = launcher.StepLog(path, 'claude').poll()
    assert log.protected() is None and log.label() == 'Running a command'  # Claude starts b only after a's result
    line = json.dumps(done('a')) + '\n' + json.dumps(done('b')) + '\n'
    with path.open('a') as stream:
        stream.write(line[:40])
    assert log.poll().writing() and log.protected() is None
    with path.open('a') as stream:
        stream.write(line[40:len(line) // 2 + 5])
    assert log.poll().protected() == ('packages', 'Installing packages')
    with path.open('a') as stream:
        stream.write(line[len(line) // 2 + 5:])
    assert log.poll().protected() is None and not log.writing()
    path.write_text('\n'.join(json.dumps({'type': 'item.started', 'item': {
        'id': n, 'type': 'command_execution', 'command': c}}) for n, c in enumerate(['ls', 'ufw enable'])) + '\nnot json\n[]\n')
    assert launcher.StepLog(path, 'codex').poll().protected() == ('network', 'Changing the firewall or network')  # all run at once


# ---- waiting jobs -------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_waiting_and_retrying_jobs_are_removed_at_once_and_never_start(world):
    first, second, third = (world.request(f'job-{n}') for n in range(3))
    row = world.row(second)
    row.update(status='waiting', attempts=1, retry_at=time.time() + 900, activated_at=time.time(),
               execution_attempts=[{'attempt': 1, 'status': 'failed'}])
    world.repair.save(row)
    for job in (first, second):
        assert world.repair.stop(job, 'page')['stop']['state'] == 'stopped'
        assert world.state(job) == 'stopped'
    started = []
    world.new().run(lambda row, lock: started.append(row['id']) or 'Done')
    assert started == [third] and world.row(third)['status'] == 'succeeded'
    receipt = world.row(first)
    assert receipt['status'] == 'failed' and receipt['stop']['route'] == 'page' and receipt['stop']['by'] == 'owner'
    assert receipt['notices'][-1].startswith('Stopped: Please do job-0') and 'had not started' in receipt['notices'][-1]
    assert not list((world.data / 'repair/stops').glob('*.json'))
    again = world.repair.stop(first, 'page')
    assert again['stop'] == receipt['stop'] and again['notices'] == receipt['notices']  # twice is harmless


def test_a_request_behind_the_head_is_removed_while_the_head_runs(world):
    world.cli('begin("1", "sleep 60"); child(); ready(); time.sleep(60)')
    head, behind = world.request('head'), world.request('behind')
    world.start()
    world.ready()
    asked = time.monotonic()
    assert world.repair.stop_state(world.repair.stop(behind, 'chat'))['state'] in {'stopping', 'stopped'}
    until(lambda: world.state(behind) == 'stopped', 5)
    assert time.monotonic() - asked < 4 and world.state(head) == 'running'
    world.repair.stop(head, 'page')
    world.finish()
    assert world.state(head) == 'stopped' and world.row(behind)['attempts'] == 0


# ---- a running job ---------------------------------------------------------------------------------------------------------
@pytest.mark.smoke
def test_running_job_ends_with_every_child_and_the_next_one_starts(world):
    world.cli('''
if (home / 'pids').exists():
    result('Second ran'); sys.exit()
say(type='item.completed', item={'id': 'm', 'type': 'agent_message', 'text': 'Working with --password hunter2'})
begin('0', 'git fetch'); end('0', 'git fetch')
begin('1', 'rsync a b')
child(); child(start_new_session=True)
child('import os,time\\nif os.fork(): os._exit(0)\\nos.setsid()\\nopen(%r,"a").write(str(os.getpid())+"\\\\n")\\ntime.sleep(60)' % str(home / 'pids')).wait()
ready(); time.sleep(60)''')
    first, second = world.request('one'), world.request('two')
    world.start()
    world.ready()
    until(lambda: len(world.pids()) == 4)
    innocent = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    try:
        world.repair.stop(first, 'page')
        world.finish()
        assert world.state(first) == 'stopped' and all(identity(pid) is None for pid in world.pids())
        assert innocent.poll() is None  # nothing outside the job was touched
    finally:
        innocent.kill()
        innocent.wait()
    receipt = world.row(first)
    report = receipt['notices'][-1]
    assert 'Done: Running a command (git).' in report and 'May be half-finished: Running a command (rsync).' in report
    assert 'hunter2' not in json.dumps(report) and 'Nothing was undone' in report and 'git fetch' not in report
    assert receipt['attempts'] == 1 and receipt['execution_attempts'][-1]['status'] == 'stopped'
    assert world.row(second)['status'] == 'succeeded' and world.row(second)['result'] == 'Second ran'
    world.new().run(lambda *a: pytest.fail('A stopped job never runs again'))
    assert world.row(first)['attempts'] == 1


def test_a_process_that_ignores_the_polite_request_is_forced(world, monkeypatch):
    monkeypatch.setattr(launcher, 'GRACE_SECONDS', 1.0)
    world.cli('''signal.signal(signal.SIGTERM, signal.SIG_IGN)
begin('1', 'sleep 60')
child('import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print("up", flush=True); time.sleep(60)',
      start_new_session=True, stdout=subprocess.PIPE).stdout.readline()
ready(); time.sleep(60)''')
    job = world.request()
    world.start()
    world.ready()
    world.repair.stop(job, 'page')
    world.finish()
    assert world.state(job) == 'stopped' and all(identity(pid) is None for pid in world.pids())


def test_a_job_that_cannot_be_ended_is_not_shown_as_stopped_and_the_line_continues(world, monkeypatch):
    monkeypatch.setattr(launcher, 'GRACE_SECONDS', 0.2)
    monkeypatch.setattr(launcher, 'FORCE_SECONDS', 0.2)
    world.cli('begin("1", "sleep 60"); child(start_new_session=True, close_fds=False); ready(); time.sleep(60)')
    real, survivor = launcher.send_signal, []

    def refuse(pid, start, number):
        if pid not in survivor:
            real(pid, start, number)

    monkeypatch.setattr(launcher, 'send_signal', refuse)
    monkeypatch.setattr(launcher, 'kernel_write', lambda *a: (_ for _ in ()).throw(OSError()))
    job = world.request()
    world.start()
    world.ready()
    survivor.extend(world.pids())
    world.repair.stop(job, 'page')
    world.finish()
    receipt = world.row(job)
    assert world.state(job) == 'could_not_stop' and identity(survivor[0])
    assert f'PID {survivor[0]}' in receipt['notices'][-1] and receipt['notices'][-1].startswith('Could not be ended')
    assert str(survivor[0]) in world.repair.stop_state(receipt)['remains'][0]
    second = world.request('second')
    world.new().run(lambda *a: 'Second ran')  # the survivor inherited the old lock file
    assert world.row(second)['status'] == 'succeeded' and world.state(job) == 'could_not_stop'
    survivor.clear()
    world.new().run(lambda *a: pytest.fail('Nothing to run'))
    assert world.state(job) == 'stopped' and world.row(job)['notices'][-1].startswith('Stopped:')


def test_a_job_that_finishes_first_is_reported_finished(world):
    world.cli('''begin('1', 'ls'); end('1', 'ls')
ready(); wait_for('go'); result('Really done'); time.sleep(0.3)''')
    job = world.request()
    world.start()
    world.ready()
    real = Repair.may_end

    def late(self, *args):  # the final result lands exactly while the stop is looked at
        (world.tmp / 'go').write_text('x')
        until(lambda: b'turn.completed' in Path(args[3].path).read_bytes())
        return real(self, *args)

    Repair.may_end, before = late, real
    try:
        world.repair.stop(job, 'page')
        world.finish()
    finally:
        Repair.may_end = before
    receipt = world.row(job)
    assert receipt['status'] == 'succeeded' and receipt['result'] == 'Really done' and world.state(job) == 'finished'
    assert world.repair.stop(job, 'page')['status'] == 'succeeded' and world.state(job) == 'finished'
    assert not any(text.startswith('Stopped') for text in receipt['notices'])


# ---- protected steps ------------------------------------------------------------------------------------------------------
PROTECTED = '''
command = "sudo bash -c 'apt-get install -y harmless-dummy'"
begin('1', command)
ready(); wait_for('go'); (home / 'finished').write_text('x'); end('1', command)
time.sleep(NEXT)
begin('2', 'touch later'); (home / 'later').write_text('x'); time.sleep(60)'''


def test_a_protected_step_finishes_and_nothing_starts_after_it(world):
    world.cli(PROTECTED.replace('NEXT', '1'))
    job = world.request()
    world.start()
    world.ready()
    world.repair.stop(job, 'page')
    state = until(lambda: (s := world.repair.stop_state(world.row(job)))['state'] == 'stopping_after_step' and s)
    assert state['step'] == 'Installing packages' and state['protected'] and not state['stop_anyway']
    time.sleep(0.5)
    assert world.state(job) == 'stopping_after_step'  # still waiting for that command
    with pytest.raises(ValueError, match='not offered'):
        world.repair.stop(job, 'page', anyway=True)
    (world.tmp / 'go').write_text('x')
    world.finish()
    assert world.state(job) == 'stopped' and (world.tmp / 'finished').exists() and not (world.tmp / 'later').exists()
    assert 'Done: Installing packages (apt-get)' in world.row(job)['notices'][-1]


def test_reading_with_a_protected_tool_is_ended_at_once(world):
    world.cli('begin("1", "apt list --installed"); child(); ready(); time.sleep(60)')
    job = world.request()
    world.start()
    world.ready()
    asked = time.monotonic()
    world.repair.stop(job, 'page')
    world.finish()
    assert world.state(job) == 'stopped' and time.monotonic() - asked < 6


def test_stop_anyway_is_offered_after_ten_minutes_and_only_then_accepted(world):
    assert launcher.ANYWAY_SECONDS == 600
    world.cli(PROTECTED.replace('NEXT', '1'))
    job = world.request()
    world.start()
    world.ready()
    # A request that claims "anyway" before it was offered stays an ordinary stop, also later.
    atomic(world.data / f'repair/stops/{job}.json', {'id': job, 'requested_at': time.time(), 'route': 'page', 'anyway_at': time.time()})
    until(lambda: world.state(job) == 'stopping_after_step')
    clock, real = [595], time.time
    world_time = type('Clock', (), {'time': staticmethod(lambda: real() + clock[0]), '__getattr__': lambda self, name: getattr(time, name)})()
    original, launcher.time = launcher.time, world_time
    try:
        time.sleep(0.4)
        assert not world.repair.stop_state(world.row(job))['stop_anyway']
        clock[0] = 601
        until(lambda: world.repair.stop_state(world.row(job))['stop_anyway'])
        time.sleep(0.3)
        assert world.state(job) == 'stopping_after_step'  # offered is not chosen
        world.repair.stop(job, 'page', anyway=True)
        world.finish()
    finally:
        launcher.time = original
    receipt = world.row(job)
    assert world.state(job) == 'stopped' and receipt['stop']['anyway'] and not (world.tmp / 'finished').exists()
    assert 'Stop anyway' in receipt['notices'][-1] and 'May be half-finished: Installing packages' in receipt['notices'][-1]


def test_a_marked_step_inside_a_script_is_protected_only_while_its_process_lives(world):
    script = world.tmp / 'work.sh'
    script.write_text(f'''{sys.executable} {ROOT / "scripts/emergency_repair.py"} protect "Moving the mail store" -- \\
  {sys.executable} -c 'import time,pathlib; pathlib.Path("{world.tmp}/ready").write_text("x"); time.sleep(60)'
''')
    world.cli(f'begin("1", "bash {script}"); subprocess.Popen(["bash", {str(script)!r}]); time.sleep(60)')
    job = world.request()
    world.start()
    world.ready()
    world.repair.stop(job, 'chat')
    state = until(lambda: (s := world.repair.stop_state(world.row(job)))['state'] == 'stopping_after_step' and s)
    assert state['step'] == 'Moving the mail store'
    marks = [pid for pid in launcher.process_table() if launcher.mark_label(_words(pid)) is not None and str(world.tmp) in ' '.join(_words(pid))]
    os.kill(marks[0], signal.SIGKILL)  # the mark cannot stay open after its process
    world.finish()
    assert world.state(job) == 'stopped'


def _words(pid):
    try:
        return Path(f'/proc/{pid}/cmdline').read_bytes().decode(errors='replace').rstrip('\0').split('\0')
    except OSError:
        return []


def test_protect_returns_the_commands_own_result(tmp_path):
    base = [sys.executable, str(ROOT / 'scripts/emergency_repair.py'), 'protect', 'Label', '--']
    assert subprocess.run([*base, 'sh', '-c', 'umask; exit 7'], capture_output=True, text=True, umask=0o022).stdout.strip() == '0022'
    assert subprocess.run([*base, 'sh', '-c', 'exit 7']).returncode == 7
    assert subprocess.run([*base, str(tmp_path / 'missing')], capture_output=True).returncode == 127
    assert subprocess.run(base[:-1], capture_output=True).returncode == 2


@pytest.mark.parametrize('phase,own,kind', [('testing', True, None), ('waiting_idle', True, None), ('restarting', True, 'deploy'),
                                            ('restarting', False, None)])
def test_a_deploy_inside_an_admin_job_is_withdrawn_before_its_backup_and_kept_after_it(world, phase, own, kind):
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', 'x/deploy.py'], start_new_session=True)
    try:
        row = {'id': 'a' * 32, 'attempts': 1, 'pid': process.pid, 'process_start': identity(process.pid), 'started_at': time.time() - 5}
        log = launcher.StepLog(world.tmp / 'none')
        log.start('1', 'Bash', {'command': 'python3 scripts/deploy.py --now'})
        deploy = world.data / 'deploy'
        atomic(deploy / 'request.json', {'id': 'x', 'source': 'owner', 'requested_at': time.time(), 'reason': 'manual run'})
        atomic(deploy / 'state.json', {'phase': phase, 'pid': process.pid if own else os.getpid()})
        job = world.repair.job(row)
        found = world.repair.protected_step(row, job, log)
        assert (found and found[0]) == kind
        assert (deploy / 'request.json').exists() == (phase == 'restarting')
        if kind:  # never "Stop anyway" for a deploy
            row['stop'] = {'waiting_since': time.time() - 9000}
            world.repair.save = lambda row: None
            request = {'route': 'page', 'requested_at': time.time(), 'anyway_at': time.time() + 9}
            assert not world.repair.may_end(row, request, job, log) and 'anyway_offered_at' not in row['stop']
        else:  # another program's deploy request is never touched
            atomic(deploy / 'request.json', {'id': 'y', 'source': 'auto', 'project_id': 'p', 'requested_at': time.time()})
            world.repair.protected_step(row, job, log)
            assert (deploy / 'request.json').exists()
    finally:
        process.kill()
        process.wait()


# ---- crashes, restarts and orphans ---------------------------------------------------------------------------------------
def crashed(world, *, stopping=False):
    """A launcher process that was killed while its CLI goes on and holds the line."""
    world.cli('begin("1", "sleep 60"); child(start_new_session=True); ready(); time.sleep(60)')
    job = world.request()
    atomic(world.data / 'repair/installed.json', world.config)
    parent = subprocess.Popen([sys.executable, str(ROOT / 'scripts/emergency_repair.py'), '--data', str(world.data), 'tick'])
    world.ready()
    until(lambda: world.row(job).get('launcher'))
    parent.kill()
    parent.wait()
    return job


def test_an_orphaned_cli_is_stopped_without_waiting_for_its_deadline(world):
    job = crashed(world)
    assert identity(world.row(job)['pid'])
    watcher = world.start(lambda *a: pytest.fail('Never a second attempt'))
    time.sleep(0.3)
    assert watcher.is_alive() and world.state(job) == 'running'  # followed, so a stop is noticed within a second
    world.repair.stop(job, 'page')
    world.finish()
    receipt = world.row(job)
    assert world.state(job) == 'stopped' and receipt['attempts'] == 1 and identity(receipt['pid']) is None
    assert all(identity(pid) is None for pid in world.pids())
    world.new().run(lambda *a: pytest.fail('Stopped is final'))


@pytest.mark.parametrize('ending', [False, True])
def test_a_stop_persisted_before_a_reboot_still_ends_in_stopped(world, ending):
    job, other = world.request(), world.request('other')
    row = world.row(job)
    row.update(status='running', attempts=1, pid=4_000_000, process_start='1', activated_at=time.time(),
               execution_attempts=[{'attempt': 1, 'status': 'launched'}])
    if ending:
        row['stop'] = {'state': 'stopping', 'ending_at': time.time()}
    world.repair.save(row)
    atomic(world.data / f'repair/stops/{job}.json', {'id': job, 'requested_at': time.time(), 'route': 'chat', 'anyway_at': None})
    ran = []
    world.new().run(lambda row, lock: ran.append(row['id']) or 'ok')
    assert ran == [other] and world.state(job) == 'stopped' and world.row(job)['attempts'] == 1
    assert 'unknown' in world.row(job)['notices'][-1]  # no log survived: said, not guessed


def test_a_failed_turn_with_a_stop_request_is_never_retried(world):
    job = world.request()

    def fails(row, lock):
        atomic(world.data / f'repair/stops/{job}.json', {'id': job, 'requested_at': time.time(), 'route': 'page', 'anyway_at': None})
        raise ConnectionError('connection lost')

    world.new().run(fails)
    assert world.state(job) == 'stopped' and world.row(job)['retry_at'] == 0


# ---- untrusted stop files and process proof ------------------------------------------------------------------------------
def test_forged_or_malformed_stop_files_are_ignored(world):
    job = world.request()
    good = {'id': job, 'requested_at': time.time(), 'route': 'page', 'anyway_at': None}
    folder = world.data / 'repair/stops'
    folder.mkdir(mode=0o700)
    path = folder / f'{job}.json'
    bad = ['', '{', '[]', '"x"', 'null', {**good, 'command': 'rm'}, {**good, 'id': 'b' * 32}, {**good, 'id': 1},
           {**good, 'requested_at': 'now'}, {**good, 'requested_at': True}, {**good, 'route': 'worker'}, {**good, 'route': ['page']},
           {**good, 'anyway_at': 'yes'}, {k: v for k, v in good.items() if k != 'route'}, json.dumps(good) + ' ' * 2000,
           '{"id": NaN}', json.dumps({**good, 'requested_at': 10 ** 400}), json.dumps({**good, 'anyway_at': float('nan')}), '[' * 900]
    for value in bad:
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        assert world.repair.stop_request(job) is None, value
        path.unlink()
    elsewhere = world.tmp / 'elsewhere.json'
    elsewhere.write_text(json.dumps(good))
    elsewhere.chmod(0o600)
    for place in (lambda: path.symlink_to(elsewhere), lambda: os.link(elsewhere, path), lambda: os.mkfifo(path), path.mkdir):
        place()
        assert world.repair.stop_request(job) is None
        path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
    path.write_text(json.dumps(good))
    path.chmod(0o666)
    assert world.repair.stop_request(job) is None  # somebody else could have written it
    path.chmod(0o600)
    folder.chmod(0o777)
    assert world.repair.stop_request(job) is None
    folder.chmod(0o700)
    assert world.repair.stop_request(job) == good
    for name in ('../requests/' + job, 'x' * 32, job.upper(), '', None):
        assert world.repair.stop_request(name) is None and world.repair.receipt(name) is None
    path.rename(folder / f'{"c" * 32}.json')  # names no existing job: nothing to stop
    world.new().run(lambda *a: 'Ran normally')
    assert world.row(job)['status'] == 'succeeded'


def test_a_receipt_cannot_point_root_at_a_foreign_process(world, monkeypatch):
    innocent = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    try:
        privileged = Repair(world.data, world.config, invoker=(os.getuid(), os.getgid()))
        for setter in ('seteuid', 'setegid'):
            monkeypatch.setattr(launcher.os, setter, lambda _identity: None)
        row = {'id': 'd' * 32, 'attempts': 1, 'pid': innocent.pid, 'process_start': identity(innocent.pid), 'provider': 'codex'}
        job = privileged.job(row)
        assert job.main is None and job.members() == {} and job.end() == []
        launcher.send_signal(innocent.pid, 'another start time', signal.SIGKILL)  # a reused PID
        assert innocent.poll() is None
    finally:
        innocent.kill()
        innocent.wait()


def test_processes_are_found_by_their_inherited_tag_without_a_cgroup(tmp_path):
    code = 'import os,sys,time\nif os.fork(): os._exit(0)\nos.setsid()\nprint(os.getpid(), flush=True)\ntime.sleep(60)'
    process = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True,
                               env={**os.environ, launcher.RUN_TAG: 'tag.1'})
    pid = int(process.stdout.readline())
    process.wait()
    assert Job('tag.10', group=tmp_path / 'none').members() == {}
    job = Job('tag.1', group=tmp_path / 'none')
    assert set(job.members()) == {pid}
    assert job.end() == [] and identity(pid) is None


def test_a_kernel_container_is_used_where_available(tmp_path):
    process = subprocess.Popen(['env', '-i', sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    job = Job(f'cgroup-test-{os.getpid()}.1')
    try:
        if not job.contain(process.pid):
            assert not job.group.exists()
            pytest.skip('no writable cgroup here; the fallback is covered above')
        assert set(job.members()) == {process.pid}  # proven without any tag
        assert job.end() == [] and process.wait(5) and not job.group.exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


# ---- an older launcher ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize('as_root', [False, True])
def test_an_older_launcher_is_named_and_new_jobs_still_start(world, monkeypatch, as_root):
    text = (ROOT / 'scripts/emergency_repair.py').read_text().replace('\nSTOP_PROTOCOL = 1', '\nOTHER = 1')
    path = world.data / 'repair/launcher.py'
    path.write_text(text)
    monkeypatch.setattr(launcher, 'ROOT_LAUNCHER', path)
    atomic(world.data / 'repair/heartbeat.json', {'selection_protocol': 3, 'as_root': as_root, 'providers': {'codex': {'ready': True}}})
    job = world.repair.submit('new', 'Work', 'origin', 'codex', 'm', 'low', rationale='Selected')['id']  # still accepted
    row = world.row(job)
    row.update(status='running', attempts=1)
    world.repair.save(row)
    command = 'scripts/install_worker_user.py install' if as_root else 'scripts/install_repair.py install'
    with pytest.raises(ValueError, match='older version that cannot stop a running admin job.*' + command):
        world.repair.stop(job, 'page')
    assert not (world.data / 'repair/stops').exists() and world.state(job) == 'running'  # nothing is pretended
    waiting = world.request('waiting')
    with locked(world.data / 'repair/run.lock', False), pytest.raises(ValueError, match='cannot withdraw a waiting admin job'):
        world.repair.stop(waiting, 'page')
    assert world.repair.stop_state(world.repair.stop(waiting, 'page'))['state'] == 'stopped'  # nothing holds the line now
    assert world.row(waiting)['status'] in {'succeeded', 'failed'}  # a status every launcher reads as final


def test_an_updated_launcher_must_have_run_once(world):
    world.beat(stop_protocol=None)
    assert 'first run' in world.repair.stop_unsupported()
    world.beat()
    assert world.repair.stop_unsupported() == ''


def test_stopped_exception_is_final_even_from_a_custom_provider(world):
    job = world.request()

    def stopped(row, lock):
        raise Stopped(['rsync (PID 5)'])

    world.new().run(stopped)
    assert world.state(job) == 'could_not_stop' and 'rsync (PID 5)' in world.row(job)['notices'][-1]
