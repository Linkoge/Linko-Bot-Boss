#!/usr/bin/env python3
"""Main's daily check of what the owner needs only now and then: both host agent runtimes, and the VM look-up of the cloud approver.

Run by linko-daily-check.timer as root from the installed copy (scripts/cloud_approver.py installs and updates it). It only
reads, asks no AI model and stays silent when all is well. A problem is written into the chat that also gets the host agent's
own notices (DATA/repair/installed.json), at most once a day. Standard library only.

  sudo python3 -I daily_check.py [--print]     --print: show the outcome instead of writing into the chat
"""
import argparse
import json
import os
import pwd
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

VERSION = '2026.12.29.1'  # the installed copy runs outside the repository: bump on every change
LAUNCHER, SOCKET, CONFIG = '/usr/local/lib/linko/repair-launcher.py', '/run/linko-cloud-approver/approver.sock', '/etc/linko/cloud-approver/config.json'


def runtimes(launcher=LAUNCHER):
    """What the launcher's own runtime check finds wrong, for each provider."""
    problems = []
    for provider in ('Claude', 'Codex'):
        try:
            done = subprocess.run([sys.executable, '-I', launcher, 'runtime-check', '--provider', provider.lower()], capture_output=True, text=True,
                                  timeout=180, stdin=subprocess.DEVNULL, cwd='/')
            said = next((line for line in done.stdout.splitlines() if line.startswith(provider + ':')), 'the runtime check gave no answer')
            if done.returncode:
                problems.append(f'The host agent cannot run on {said.replace(":", " -", 1) if said.startswith(provider) else f"{provider}: {said}"}')
        except (OSError, subprocess.SubprocessError) as error:
            problems.append(f'The host agent check for {provider} did not run ({type(error).__name__})')
    return problems


def vms(path=SOCKET):
    """What stands in the way of finding a VM by its name."""
    try:
        with socket.socket(socket.AF_UNIX) as link:
            link.settimeout(90)
            link.connect(str(path))
            link.sendall(b'{"action": "vms", "args": {}}\n')
            with link.makefile('rb') as stream:
                found = json.loads(stream.readline(2_000_000))
        if not found['ok']:
            return [f'The Tailscale tool could not look up the VMs: {found["error"]}']
        return found['result']['problems'] or ([] if found['result']['vms'] else ['The Tailscale tool finds no VM on Main'])
    except (OSError, ValueError, KeyError, TypeError) as error:
        return [f'The Tailscale tool (linko-cloud-approver.service) does not answer ({type(error).__name__})']


def message(problems):
    return '\n'.join(['**Daily check on Main: something needs attention.**', '', *(f'- {p.rstrip(".")}.' for p in problems), '',
                      'Nothing was changed. Answer "fix it" and I will have the host agent look at it.'])


def data_folder(home):
    """Where this user's Bot Boss keeps its data: AI_MANAGER_DATA of its env file, or the default."""
    try:
        for line in (Path(home) / '.config/linko-bot-manager.env').read_text().splitlines():
            if line.startswith('AI_MANAGER_DATA='):
                return Path(line.partition('=')[2].strip().strip('"\'')).expanduser()
    except OSError:
        pass
    return Path(home) / '.local/share/linko-bot-manager'


def deliver(data, text, now=None):
    """Into the chat of the host agent's notices, as the app user. The id makes a second message of the same day impossible."""
    now = now or time.time()
    chat = json.loads((Path(data) / 'repair/installed.json').read_text())['conversation_id']
    with sqlite3.connect(f'file:{Path(data) / "manager.sqlite3"}?mode=rw', uri=True, timeout=30) as db:
        # That chat may be archived by now; the present one of the same project (or of the main manager) took its place.
        current = db.execute("SELECT id FROM conversations WHERE context=(SELECT COALESCE(project_id,'global') FROM conversations WHERE id=?)", (chat,)).fetchone()
        if not current:
            raise ValueError('the chat for host notices no longer exists')
        db.execute('INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) VALUES(?,?,?,?,?,?)',
                   ('daily-check-' + time.strftime('%Y%m%d', time.localtime(now)), current[0], 'assistant', text, 'completed', now))


def tell(text, uid):
    """The database belongs to the app user, so only a process of that user opens it."""
    user = pwd.getpwuid(uid)
    drop = {'user': uid, 'group': user.pw_gid, 'extra_groups': []} if os.geteuid() == 0 else {}
    subprocess.run([sys.executable, '-I', __file__, 'deliver'], input=text, text=True, check=True, timeout=60, cwd='/',
                   env={'HOME': user.pw_dir, 'PATH': '/usr/bin:/bin'}, **drop)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--print', action='store_true', dest='show')
    parser.add_argument('--launcher', default=LAUNCHER, help=argparse.SUPPRESS)  # to try a failure
    parser.add_argument('--socket', default=SOCKET, help=argparse.SUPPRESS)
    parser.add_argument('--config', default=CONFIG, help=argparse.SUPPRESS)
    parser.add_argument('--data', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('step', nargs='?', choices=('deliver',), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.step:
        deliver(args.data or data_folder(Path.home()), sys.stdin.read())
        return 0
    problems = runtimes(args.launcher) + vms(args.socket)
    print(message(problems) if problems else 'Daily check: all is well.')
    if problems and not args.show:
        tell(message(problems), json.loads(Path(args.config).read_text())['uid'])
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
