"""Queue workers as a separate unprivileged Linux user. See README.md ("How work runs").

scripts/install_worker_user.py (run once with root) creates the worker user, writes CONFIG, a root-owned copy of
scripts/worker_launcher.py and a sudoers drop-in that lets the service user run only that launcher as the worker user.
The application then starts every worker provider process through it with a fixed argv, kills them through it (the
service user cannot signal another user's processes) and opens each task's workspace to the worker with ACLs on its own
files. Without the installation, workers keep the service user's rights and the application says so (WARNING).
"""
import json
import os
import pwd
import re
import select
import signal
import stat
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import fsmode, permissions

CONFIG = Path('/etc/linko/worker.json')
SUDO, PYTHON = '/usr/bin/sudo', '/usr/bin/python3'
SOCKET = Path('/run/linko-worker/launcher.sock')
SOCKET_CLIENT = Path('/usr/local/lib/linko/worker-socket.py')
WARNING = ("Workers run with your user's rights: the separate worker user is not installed "
           "(run scripts/install_worker_user.py install as root; see README \"How work runs\").")
SIGNAL_SECONDS, ACL_SECONDS = 15, 600
EXIT_SECONDS = 5
REQUEST_BYTES = 40_000  # file names per repair request; a whole request stays below the 64 KiB a pipe takes at once
# `sudo -l` lines granting every command without a password, e.g. "(ALL : ALL) NOPASSWD: ALL".
BLANKET = re.compile(r'^\s*\(\s*(ALL|root)\s*(:\s*\w+\s*)?\)\s*NOPASSWD:\s*ALL\s*$', re.M)


def no_new_privileges():
    try:
        return 'NoNewPrivs:\t1' in Path('/proc/self/status').read_text().splitlines()
    except OSError:
        return False


def check_launcher(found):
    if isinstance(found, Isolation) and not found.socket_client and no_new_privileges():
        raise PermissionError("Worker launch blocked: this service has NoNewPrivileges enabled and the "
                              "installed isolated worker launcher requires sudo. Check the worker socket installation.")


def blanket_nopasswd(listing):
    """True when `sudo -l` output grants the user every command as root without a password."""
    return bool(BLANKET.search(listing or ''))


@dataclass(frozen=True)
class Isolation:
    user: str
    launcher: str
    service_user: str
    python: str = PYTHON
    toolchain: tuple = ()  # directories the worker always reads (the installer opened them); never closed
    codex_bin: str = None  # the launcher's configured executable, independent of AI_MANAGER_CODEX

    socket_client: tuple = ()

    def prefix(self):
        """The only command the sudoers rule allows: the root-owned launcher, as the worker user, no shell."""
        if self.socket_client:
            return list(self.socket_client)
        return [SUDO, '-n', '-u', self.user, self.python, '-I', self.launcher]

    def wrap(self, program, args, tag, cwd=None):
        """argv that runs the configured `program` (codex or claude) as the worker user, tagged for kill."""
        return [*self.prefix(), 'run', '--tag', tag, *(['--cwd', str(cwd)] if cwd else []), program, '--', *args]

    def signal(self, tag, sig, wait=True):
        """Signal every worker-user process carrying this run tag. Never raises."""
        argv = [*self.prefix(), 'kill', '--tag', tag, '--signal', str(int(sig))]
        try:
            if not wait:
                subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            return subprocess.run(argv, capture_output=True, timeout=SIGNAL_SECONDS).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def signalled(self, tag, sig):
        """signal() that also says how many processes with this tag it reached; 0 means none is left, None unknown."""
        argv = [*self.prefix(), 'kill', '--tag', tag, '--signal', str(int(sig))]
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=SIGNAL_SECONDS)
            count = json.loads(result.stdout)['signalled'] if result.returncode == 0 else None
            return count if type(count) is int else None
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            return None

    def repair_access(self, root, names, seconds):
        """As the worker user, restore both users' access to its files `names` below root (acl_repair.py).

        The installed launcher starts only codex or claude, so the fixed script goes through the Codex App Server's
        `command/exec`: no model, thread or login is involved. True when it ran; never raises, bounded by `seconds`."""
        until = time.monotonic() + seconds
        try:
            command = [PYTHON, '-I', '-c', Path(__file__).with_name('acl_repair.py').read_text(),
                       str(pwd.getpwnam(self.service_user).pw_uid), os.fsencode(root).hex()]
            size = 0
            for name in names:
                command.append(os.fsencode(name).hex())
                size += len(command[-1]) + 4
                if size > REQUEST_BYTES:
                    break
            tag = 'acl-' + uuid.uuid4().hex
            process = subprocess.Popen(self.wrap('codex', ['app-server', '--listen', 'stdio://'], tag), bufsize=0,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except (OSError, KeyError):
            return False
        try:
            self.app_server_call(process, until, 1, 'initialize', {
                'clientInfo': {'name': 'linko_bot_manager', 'version': '1'}, 'capabilities': {'experimentalApi': True}})
            result = self.app_server_call(process, until, 2, 'command/exec', {
                'command': command, 'cwd': '/', 'timeoutMs': max(1, int((until - time.monotonic()) * 1000)),
                'sandboxPolicy': {'type': 'dangerFullAccess'}})  # as every worker turn: the worker user is the boundary
            return result.get('exitCode') == 0
        except (OSError, ValueError, AttributeError):
            return False
        finally:
            process.stdin.close()  # the App Server exits at end of input
            try:
                process.wait(EXIT_SECONDS if time.monotonic() < until else 0)
            except subprocess.TimeoutExpired:
                self.signal(tag, signal.SIGKILL, wait=False)
                try:
                    process.wait(EXIT_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            process.stdout.close()

    @staticmethod
    def app_server_call(process, until, number, method, params):
        process.stdin.write((json.dumps({'id': number, 'method': method, 'params': params}) + '\n').encode())
        data = b''
        while True:
            if not select.select([process.stdout], [], [], max(0, until - time.monotonic()))[0]:
                raise TimeoutError('The worker did not answer in time')
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk or len(data) > 1_000_000:
                raise ValueError('The worker stopped without an answer')
            *lines, data = (data + chunk).split(b'\n')
            for line in lines:
                message = json.loads(line)
                if message.get('id') == number and 'method' not in message:
                    if 'result' not in message:
                        raise ValueError('The worker refused the request')
                    return message['result']

    # -- workspace access: the service user changes ACLs on its own files; no root needed ---------------------------
    def setfacl(self, *args):
        subprocess.run(['setfacl', *args], check=True, capture_output=True, timeout=ACL_SECONDS)

    @staticmethod
    def named_access(path, uid, need, attribute=fsmode.ACCESS):
        entries = fsmode.acl_entries(path, attribute, follow_symlinks=False) or []
        mask = next((perm for tag, perm, _ in entries if tag == fsmode.MASK), 0)
        return any(tag == fsmode.USER and who == uid and perm & mask & need == need
                   for tag, perm, who in entries)

    def grant_tree(self, root, writable, exclude=None, missing=None):
        """Apply ACLs where we own the inode and verify inherited access on worker-created entries.

        An entry without the required access is refused. With a list `missing`, those the worker user may repair (its own,
        below root and outside any .git) are added to it as names relative to root instead. An entry below root that
        disappears meanwhile needs no access: parallel tasks' Git commands create and remove lock and temporary files in
        the shared .git all the time."""
        uid = os.geteuid()
        until = time.monotonic() + ACL_SECONDS
        dirs, files = [], []
        worker_uid = None
        perms = 'rwX' if writable else 'rX'
        spec = f'u:{self.user}:{perms}'
        default = f'd:u:{self.user}:{perms},d:u:{self.service_user}:rwX'

        def apply(entries, paths):
            while paths:
                try:
                    return self.setfacl('-P', '-m', entries, '--', *paths)
                except subprocess.CalledProcessError:
                    left = [path for path in paths if os.path.lexists(path)]
                    if len(left) == len(paths):  # nothing disappeared: a real refusal
                        raise
                    paths = left

        def flush():
            apply(f'{spec},{default}', list(dirs))
            dirs.clear()
            apply(spec, list(files))
            files.clear()

        def refuse(path, repairable):
            parts = path.relative_to(root).parts
            if missing is None or not repairable or not parts or '.git' in parts:
                raise PermissionError(f'Required worker and service ACL access is missing on {path}')
            missing.append('/'.join(parts))

        def check(path):
            """True when the entry was added to `missing`."""
            try:
                return inspect(path)
            except FileNotFoundError:
                if path == root:
                    raise
                return False

        def inspect(path):
            nonlocal worker_uid
            if time.monotonic() >= until:
                raise TimeoutError('Worker workspace ACL preparation timed out')
            try:
                info = path.lstat()
            except PermissionError:  # below a closed directory: its owner is unknown, and the repair skips others' entries
                refuse(path, True)
                return True
            if stat.S_ISLNK(info.st_mode):
                return False
            directory = stat.S_ISDIR(info.st_mode)
            if info.st_uid == uid:
                (dirs if directory else files).append(str(path))
                if len(dirs) + len(files) >= 128:
                    flush()
                return False
            if worker_uid is None:
                worker_uid = pwd.getpwnam(self.user).pw_uid
            owner = (stat.S_IMODE(info.st_mode) >> 6) & 7
            need = 7 if directory else 4 | (owner & 3)
            ours = writable and info.st_uid == worker_uid
            if (not ours or owner & need != need
                    or not self.named_access(path, uid, need)
                    or directory and not all(self.named_access(path, who, 7, 'system.posix_acl_default')
                                             for who in (uid, worker_uid))):
                refuse(path, ours)
                return True
            return False

        def unreadable(error):
            if isinstance(error, FileNotFoundError) and Path(error.filename) != root:
                return
            if not isinstance(error, PermissionError) or not check(Path(error.filename)):
                raise error

        if root.is_symlink():
            raise PermissionError(f'Worker ACL root is a symbolic link: {root}')
        check(root)
        for current, children, names in os.walk(root, onerror=unreadable, followlinks=False):
            parent = Path(current)
            if parent == root and exclude in children:
                children.remove(exclude)
            if parent != root:
                check(parent)
            for name in names:
                if parent != root or name != exclude:
                    check(parent / name)
        flush()

    def grant_workspace(self, root, exclude=None):
        """grant_tree on the task's own workspace. Tools that replace a file (`sed -i`, an atomic rename) leave a
        worker-owned one without the ACL entries; only its owner can put them back, so the worker user does that first
        (permissions.reopen), and then the same strict check decides."""
        def find():
            missing = []
            self.grant_tree(root, True, exclude, missing)  # also reopens our own root and folders, shut by close()
            return missing

        if find():
            self.traverse(root)
            permissions.reopen(find, root, self, ACL_SECONDS)
            self.grant_tree(root, True, exclude)

    def traverse(self, path):
        """Let the worker pass through our own ancestors of path (search only, no listing)."""
        uid = os.getuid()
        for parent in reversed(Path(path).parents):
            try:
                if parent.stat().st_uid == uid:
                    self.setfacl('-m', f'u:{self.user}:--x', str(parent))
            except OSError:
                continue

    def open(self, root, shared=None, *, exclude_workspace=None):
        """Give the worker its task workspace (read/write) and, for a Git worktree, the project's checkout (read) and
        Git directory (read/write). Files either user creates stay usable by both through default ACLs."""
        targets = [(Path(root), True, exclude_workspace)]
        if shared and Path(shared).resolve() != Path(root).resolve():
            targets = [(Path(shared), False, '.git'), (Path(shared) / '.git', True, None), *targets]
        for path, writable, exclude in targets:
            if path == Path(root):
                self.grant_workspace(path, exclude)
            else:
                self.grant_tree(path, writable, exclude=exclude)
        for path, _, _ in targets:
            self.traverse(path)
        for path, writable, _ in targets:  # after every traversal entry, which would narrow a gate it passes through
            self.setfacl('-m', f'u:{self.user}:' + ('rwx' if writable else 'r-x'), str(path))

    def close(self, *paths):
        """Shut the gate on a finished task's directories; contents keep their ACLs for the next open."""
        for path in paths:
            keep = any(Path(path).resolve() == Path(t).resolve() for t in self.toolchain)
            try:
                self.setfacl('-m', f'u:{self.user}:' + ('r-x' if keep else '---'), str(path))
            except (OSError, subprocess.SubprocessError):
                pass

    def share(self, files):
        """Let the worker read specific files outside its workspace (attached images)."""
        for path in files:
            self.traverse(path)
            self.setfacl('-m', f'u:{self.user}:r--', str(path))


def detect(path=CONFIG, root_uid=0):
    """The installed isolation, or None (same-user mode). AI_MANAGER_WORKER_ISOLATION=off forces same-user mode."""
    if os.getenv('AI_MANAGER_WORKER_ISOLATION', 'auto') == 'off':
        return None
    try:
        config = json.loads(Path(path).read_text())
        user, launcher = config['worker_user'], config['launcher']
        service = config['service_user']
        info = os.stat(launcher)
        pwd.getpwnam(user)
        me = pwd.getpwuid(os.getuid()).pw_name
    except (OSError, ValueError, KeyError, TypeError):
        return None
    # A launcher the service or worker user could change is no boundary; another service user's install is not ours.
    if info.st_uid != root_uid or info.st_mode & 0o022 or service != me or user == me:
        return None
    try:
        client, directory, listener = SOCKET_CLIENT.stat(), SOCKET.parent.lstat(), SOCKET.lstat()
        ready = (stat.S_ISREG(client.st_mode) and stat.S_ISDIR(directory.st_mode) and stat.S_ISSOCK(listener.st_mode)
                 and client.st_uid == directory.st_uid == root_uid
                 and not (client.st_mode | directory.st_mode) & 0o022
                 and listener.st_uid == os.getuid() and stat.S_IMODE(listener.st_mode) == 0o600)
    except OSError:
        ready = False
    prefix = (PYTHON, '-I', str(SOCKET_CLIENT), 'client', str(SOCKET)) if ready else ()
    return Isolation(user, launcher, service, config.get('python', PYTHON), tuple(config.get('toolchain', ())),
                     codex_bin=(config.get('programs') or {}).get('codex'), socket_client=prefix)


def status(path=CONFIG):
    found = detect(path)
    return {'active': bool(found), 'user': found.user if found else None, 'warning': '' if found else WARNING}
