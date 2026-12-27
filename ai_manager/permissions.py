"""File permissions between the worker user and the gate (the service user), fixed by the application.

A worker running as another user may leave files the gate cannot read (mode 600) or git objects the shared repository's
other writers cannot use. After each worker turn, before the checks, `normalize` repairs what the service can already
change: files it owns get owner rw and group/other read (execute where the owner has it). `restore` then has the worker
user put the gate's named ACL entry back on its own files that lost it (`sed -i` and other tools replace the file);
`Isolation.open` uses the same repair (`reopen`) when a task workspace is opened again.
Nothing is chowned and no privilege is used. `unreadable` is the pre-flight: changed files that are still unreadable are
named, and the failure carries `free` so it does not use a repair round (the worker can fix its own files). `git_lock` serializes writers of
the shared .git across processes."""
import contextlib
import fcntl
import os
import pwd
import shlex
import stat
import subprocess
import time
from pathlib import Path

from .fsmode import acl_entries

LOCK_WAIT = 60
RESTORE_SECONDS = 30
SKIP = {'.git'}
FREE_LIMIT = 3  # permission pre-flight failures per task that cost no repair round


def _git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, timeout=60,
                            env={**os.environ, 'LC_ALL': 'C'})
    return result.stdout.decode(errors='surrogateescape') if result.returncode == 0 else ''


def readable(path):
    return os.access(path, os.R_OK | (os.X_OK if os.path.isdir(path) and not os.path.islink(path) else 0))


def _fix(path, group_write=False):
    """Make one path we own readable by others; True when something changed. Never touches symlinks."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or info.st_uid != os.geteuid():
        return False
    mode = stat.S_IMODE(info.st_mode)
    want = mode | 0o600
    if stat.S_ISDIR(info.st_mode):
        want |= 0o700
    want |= 0o044 | (0o020 if group_write else 0)
    if want & 0o100:
        want |= 0o011
    if acl_entries(path) is None and want == mode:
        return False
    if want != mode:
        os.chmod(path, want)
        return True
    return False


def normalize(root, base=None):
    """Repair modes in the worktree and the git objects/refs it wrote. Returns the number of paths changed."""
    root, changed = Path(root), 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not (Path(current) == root and d in SKIP)]
        for name in [*dirs, *files]:
            with contextlib.suppress(OSError):
                changed += _fix(os.path.join(current, name))
    with contextlib.suppress(OSError):
        changed += _fix(root)
    common = _git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()
    if common:
        for part in ('objects', 'refs', 'logs'):
            for current, dirs, files in os.walk(Path(common) / part):
                for name in [*dirs, *files]:
                    with contextlib.suppress(OSError):
                        changed += _fix(os.path.join(current, name), group_write=True)
    return changed


def changed_paths(root, base):
    names = set(_git(root, 'diff', '--name-only', '-z', base).split('\0'))
    names |= set(_git(root, 'ls-files', '--others', '--exclude-standard', '-z').split('\0'))
    return sorted(n for n in names if n)


def closed_directories(root):
    """Directories the gate cannot enter, except Git-ignored ones. Git silently leaves out the files below them."""
    found = []
    for current, dirs, _ in os.walk(root):
        if Path(current) == Path(root):
            dirs[:] = [d for d in dirs if d not in SKIP]
        paths = [os.path.join(current, d) for d in dirs]
        found += [os.path.relpath(p, root) for p in paths if not os.path.islink(p) and not readable(p)]
    return [name for name in found if not _git(root, 'check-ignore', '--', './' + name + '/')]


def unreadable(root, base):
    """Changed (or new) files, plus their directories, the gate user cannot read."""
    bad = closed_directories(root)
    for name in changed_paths(root, base):
        path = Path(root) / name
        if not os.path.lexists(path) or path.is_symlink():
            continue
        if not readable(path) or not readable(path.parent):
            bad.append(name)
    return bad


def reopen(find, root, worker, seconds):
    """Have the worker user (isolation.Isolation) repair the names below root that find() lists. Repeats while it helps:
    opening a directory can reveal more, and a long list goes in parts. One attempt gets at most RESTORE_SECONDS, all of
    them together `seconds`; a failed attempt is the last. Whatever is left is the caller's to name."""
    until, previous = time.monotonic() + seconds, None
    while (bad := find()) and bad != previous and (left := until - time.monotonic()) > 0:
        if not worker.repair_access(root, bad, min(left, RESTORE_SECONDS)):
            return
        previous = bad


def restore(root, base, worker, seconds=RESTORE_SECONDS):
    """Before the checks: reopen the changed files the gate cannot read. The pre-flight names whatever is left."""
    reopen(lambda: unreadable(root, base), root, worker, seconds)


def advice(root, name):
    """The command that reopens name, for its owner: chmod cannot restore a lost named entry when the gate user is in the
    file's group, because the group entry then decides."""
    path = Path(root)
    for part in Path(name).parts:
        path /= part
        if not readable(path):
            break
    return f'setfacl -m u:{pwd.getpwuid(os.geteuid()).pw_name}:rwX -- {shlex.quote(str(path.relative_to(root)))}'


def preflight(root, base):
    """None when every changed file is readable, else a failing result that costs no repair round."""
    bad = unreadable(root, base)
    if not bad:
        return None
    failures = [f'permissions: {name} is not readable by the checks; as its owner run {advice(root, name)}'
                for name in bad[:20]]
    return {'check': 'permissions', 'free': True, 'failures': failures,
            'output': '\n'.join(failures) + '\nThe checks run as another user and cannot read these files, so they were not run. '
                      'This does not count as a repair round.'}


@contextlib.contextmanager
def git_lock(root, wait=LOCK_WAIT):
    """Exclusive cross-process lock on writes to the shared .git (merges, commits from parallel tasks)."""
    common = _git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()
    if not common or not os.access(common, os.W_OK):
        yield
        return
    path = Path(common) / 'linko-write.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o664)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o664)
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError('another git operation holds the repository lock')
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)
