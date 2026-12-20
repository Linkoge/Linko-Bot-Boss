#!/usr/bin/env python3
"""Systemd socket-activated transport for the existing unprivileged worker launcher."""

import array
import contextlib
import json
import os
import pwd
import select
import signal
import socket
import struct
import subprocess
import sys
from pathlib import Path

CONFIG = Path('/etc/linko/worker.json')
LAUNCHER = '/usr/local/lib/linko/worker-launcher.py'
MAX_PACKET = 128 * 1024
FD_SIZE = array.array('i').itemsize


def validate(args, config, home):
    if not isinstance(args, list) or not args or not all(isinstance(arg, str) and '\0' not in arg for arg in args):
        raise ValueError('invalid operation')
    if args[0] == 'run' and '--' in args:
        split = args.index('--')
        head, cli = args[1:split - 1], args[split + 1:]
        if split < 4 or head[:1] != ['--tag'] or len(head) not in (2, 4):
            raise ValueError('expected a run tag and optional working directory')
        if len(head) == 4 and (head[2] != '--cwd' or not Path(head[3]).is_absolute()):
            raise ValueError('invalid working directory')
        if args[split - 1] == 'codex' and cli[:3] == ['app-server', '--listen', 'stdio://'] and len(head) == 2:
            options = {'forced_login_method="chatgpt"', 'features.shell_tool=true',
                       'features.unified_exec=true', 'features.apply_patch_freeform=true',
                       'approvals_reviewer="user"'}
            values = cli[3:]
            if len(values) % 2 == 0 and all(flag == '-c' and value in options
                                            for flag, value in zip(values[::2], values[1::2])):
                return
        if (args[split - 1] == 'claude' and cli[:1] == ['-p'] and len(head) == 4
                and '--strict-mcp-config' in cli):
            return
        if args[split - 1] == 'claude' and cli == ['auth', 'status', '--json'] and len(head) == 2:
            return
    elif (args[0] == 'kill' and len(args) == 5 and args[1] == '--tag' and args[3] == '--signal'
          and args[4] in {str(int(sig)) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL)}):
        return
    elif args == ['probe', '--read', str(home / '.config/linko-bot-manager.env'), '--read', str(home / '.ssh'),
                  '--read', str(Path(config['data']) / 'manager.sqlite3'),
                  '--write', str(Path(config['data']) / 'repair')]:
        return
    raise ValueError('operation or provider invocation is not allowed')


def serve(connection, config, launcher=LAUNCHER):
    service = pwd.getpwnam(config['service_user'])
    worker = pwd.getpwnam(config['worker_user'])
    _, peer_uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if (peer_uid != service.pw_uid or worker.pw_uid in {0, peer_uid}
            or os.getuid() != worker.pw_uid or os.geteuid() != worker.pw_uid
            or os.getgid() != worker.pw_gid or os.getegid() != worker.pw_gid):
        raise PermissionError('worker socket identity rejected')
    connection.settimeout(5)
    fds = array.array('i')
    try:
        data, ancillary, flags, _ = connection.recvmsg(MAX_PACKET, socket.CMSG_SPACE(3 * FD_SIZE),
                                                      socket.MSG_CMSG_CLOEXEC)
        for level, kind, payload in ancillary:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                fds.frombytes(payload[:len(payload) - len(payload) % FD_SIZE])
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != 3:
            raise ValueError('invalid worker socket request')
        args = json.loads(data)
        validate(args, config, Path(service.pw_dir))
        child = subprocess.Popen(['/usr/bin/python3', '-I', launcher, *args],
                                 stdin=fds[0], stdout=fds[1], stderr=fds[2], start_new_session=True)
    finally:
        for fd in fds:
            os.close(fd)
    try:
        while child.poll() is None:
            if select.select([connection], [], [], 0.2)[0]:
                # EOF or a second packet: this connection owns exactly one operation.
                return
        status = child.returncode
        connection.sendall(str(status if status >= 0 else 128 - status).encode())
    finally:
        if child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        # The systemd instance also reaps any descendants that moved to another process group.


def client(path, args):
    data = json.dumps(args).encode()
    if len(data) > MAX_PACKET:
        raise ValueError('worker socket request too large')
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
        connection.settimeout(5)
        connection.connect(path)
        connection.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [0, 1, 2]))])
        connection.settimeout(None)
        status = connection.recv(8)
    if not status.isdigit() or int(status) > 255:
        raise ValueError('worker socket rejected the request or stopped without an exit status')
    return int(status)


def main(args):
    try:
        if args == ['serve']:
            config = json.loads(CONFIG.read_text())
            with socket.socket(fileno=os.dup(0)) as connection:
                serve(connection, config)
            return 0
        if len(args) >= 3 and args[0] == 'client':
            return client(args[1], args[2:])
        raise ValueError('expected serve or client')
    except (ValueError, OSError, KeyError) as error:
        # Never log request payloads or inherited environment fields.
        detail = type(error).__name__
        if isinstance(error, OSError) and error.errno:
            detail += f' (errno {error.errno})'
        print(f'worker socket: {detail}', file=sys.stderr)
        return 125


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
