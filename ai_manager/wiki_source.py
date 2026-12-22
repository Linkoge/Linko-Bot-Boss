"""Descriptor-relative access to owner-designated Markdown directories."""
import ctypes
import hashlib
import os
import platform
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from .autonomy import secret_shaped
from .push_diagnosis import ASSIGNMENT, USERINFO

MAX_BYTES = 48 * 1024
MAX_DEPTH = 8
MAX_SCAN = 512
DIRECTORY_NAME = "Wiki"
LEGACY_DIRECTORY = "WikiLinko"
RECOVERY = ".wiki"
BLOCKED = re.compile(
    r"^(?:agents?|claude|codex|gemini|skills?|rules?|instructions?|prompts?|system|developer|"
    r"readme|project|state|tasks|decisions|handoff|security|license|contributing|"
    r"git|github|internal|config|src|source|code|scripts|tests|deploy|ai[-_]manager|"
    r"harness(?:es)?|node[-_]modules|vendor|build|dist)(?:$|[-_ ])"
    r"|secret|credential|password|passphrase|(?:api|access|private|deploy|auth)[-_ ]?(?:key|token)",
    re.I,
)
MARKDOWN = re.compile(r"(.+)\.(?:md|markdown)", re.I)
UNSAFE = "Wiki path is unavailable or unsafe"
CHANGED = "Wiki source changed during this request. Read it again"


def parts(value, note=False):
    names = value.split("/")
    if not 1 <= len(names) <= MAX_DEPTH or len(value) > 320:
        raise ValueError(f"Wiki path is unsafe: use at most {MAX_DEPTH} levels and 320 characters")
    for index, name in enumerate(names):
        if note and index == len(names) - 1:
            match = MARKDOWN.fullmatch(name)
            if not match:
                raise ValueError("Wiki notes need a path ending in .md, such as hiring.md")
            name = match[1]
        if (not 1 <= len(name.encode("utf-8", errors="surrogatepass")) <= 80
                or not name[0].isalnum() or name.endswith(" ")
                or any(not c.isalnum() and c not in " _-" for c in name)):
            raise ValueError("Wiki path is unsafe: each name must start with a letter or digit and use only letters, "
                             "digits, spaces, hyphens and underscores, up to 80 bytes")
        if BLOCKED.search(name) or secret_shaped(name):
            raise ValueError("Wiki path uses a reserved name. Names cannot start with words such as project, readme, "
                             "system, rules, security or deploy, or mention credentials. Choose another name")
    return names


def markdown(text, allow_empty=False):
    try:
        length = len(text.encode("utf-8"))
    except UnicodeError:
        raise ValueError("Wiki requires UTF-8 Markdown") from None
    if length > MAX_BYTES or any(ord(c) < 32 and c not in "\t\r\n" for c in text):
        raise ValueError("Wiki requires text Markdown up to 48 KiB")
    if not allow_empty and not text.strip():
        raise ValueError("Wiki requires nonempty Markdown. Use archive to hide a note")
    if secret_shaped(text) or ASSIGNMENT.search(text) or USERINFO.search(text):
        raise ValueError("Wiki refuses credential-shaped content")
    return text


# Linux openat2 checks the whole lookup against a directory descriptor in the kernel,
# including concurrent renames, magic links and bind mounts on the same filesystem.
OPENAT2 = 437
NO_XDEV, NO_SYMLINKS, BENEATH = 0x01, 0x04, 0x08
DIRECTORY = os.O_DIRECTORY | os.O_RDONLY
LIBC = ctypes.CDLL(None, use_errno=True)
LIBC.syscall.restype = ctypes.c_long


@contextmanager
def opened(base, path, flags, *, same_mount=True):
    if platform.system() != "Linux" or platform.machine() not in {"x86_64", "aarch64"}:
        raise ValueError("Wiki needs Linux openat2 support")
    resolve = BENEATH | NO_SYMLINKS | (NO_XDEV if same_mount else 0)
    how = (ctypes.c_uint64 * 3)(flags | os.O_CLOEXEC, 0, resolve)
    fd = LIBC.syscall(OPENAT2, base, os.fsencode(path), ctypes.byref(how), ctypes.sizeof(how))
    if fd < 0:
        raise OSError(ctypes.get_errno(), "Wiki safe open failed")
    try:
        yield fd
    finally:
        os.close(fd)


def inode(info):
    return info.st_dev, info.st_ino


def fingerprint(info):
    return (*inode(info), info.st_nlink, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def reject_repository(fd):
    try:
        os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError(UNSAFE)


@contextmanager
def seed_directory(project, relative, *, create=False):
    """Verify every component of the configured scope, and reopen it before returning data."""
    names = parts(relative)
    base = os.open("/", DIRECTORY | os.O_CLOEXEC)
    try:
        def project_dir():
            return opened(base, str(project).lstrip("/"), DIRECTORY, same_mount=False)

        def reject_nested(project_fd):
            for index in range(1, len(names) + 1):
                with opened(project_fd, "/".join(names[:index]), DIRECTORY) as fd:
                    reject_repository(fd)

        with project_dir() as project_fd:
            if create:
                mkdir(project_fd, relative)
            with opened(project_fd, relative, DIRECTORY) as root_fd:
                reject_nested(project_fd)
                seed = Seed(root_fd, RECOVERY if relative == DIRECTORY_NAME else ".wikilinko")
                yield seed
            with project_dir() as current_project, opened(current_project, relative, DIRECTORY) as current_root:
                if inode(os.fstat(current_project)) != inode(os.fstat(project_fd)) or (
                    inode(os.fstat(current_root)) != seed.identity
                ):
                    raise ValueError(CHANGED)
                reject_nested(current_project)
    except OSError:
        raise ValueError(UNSAFE) from None
    finally:
        os.close(base)


def mkdir(parent, name):
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
        os.fsync(parent)
    except FileExistsError:
        pass


class Seed:
    def __init__(self, fd, recovery=RECOVERY):
        self.fd = fd
        self.identity = inode(os.fstat(fd))
        self.recovery = recovery

    def _parents(self, names):
        for index in range(1, len(names)):
            with opened(self.fd, "/".join(names[:index]), DIRECTORY) as fd:
                reject_repository(fd)

    def note(self, path, *, metadata_only=False):
        names = parts(path, note=True)
        return self._note(path, names, metadata_only)

    @contextmanager
    def parent(self, path, *, create=False):
        names = parts(path, note=True)
        if create:
            for index, name in enumerate(names[:-1]):
                with opened(self.fd, "/".join(names[:index]) or ".", DIRECTORY) as fd:
                    reject_repository(fd)
                    mkdir(fd, name)
        self._parents(names)
        parent = "/".join(names[:-1]) or "."
        with opened(self.fd, parent, DIRECTORY) as fd:
            yield fd, names[-1]

    @contextmanager
    def recovery_directory(self, create=False):
        name = self.recovery
        if create:
            mkdir(self.fd, name)
        with opened(self.fd, name, DIRECTORY) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError(UNSAFE)
            yield fd

    def recovery_note(self, parent, name):
        # The caller supplies an application-generated name and the private recovery directory descriptor.
        return Seed(parent)._note(name, [name], False)

    def _note(self, path, names, metadata_only):
        before = None
        try:
            self._parents(names)
            with opened(self.fd, path, os.O_PATH) as fd:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ValueError(UNSAFE)
                if metadata_only:
                    return None
                if before.st_size > MAX_BYTES:
                    raise ValueError("Wiki source note exceeds 48 KiB")
                # Reopen the verified regular inode, never the mutable path, for the actual read.
                with open(f"/proc/self/fd/{fd}", "rb") as source:
                    raw = source.read(MAX_BYTES + 1)
                    if fingerprint(os.fstat(source.fileno())) != fingerprint(before):
                        raise ValueError(CHANGED)
                self._parents(names)
                with opened(self.fd, path, os.O_PATH) as current:
                    if fingerprint(os.fstat(current)) != fingerprint(before):
                        raise ValueError(CHANGED)
        except FileNotFoundError:
            if before is not None:
                raise ValueError(CHANGED) from None
            return None
        except OSError:
            raise ValueError(UNSAFE) from None
        try:
            content = markdown(raw.decode("utf-8"), allow_empty=True)
        except UnicodeError:
            raise ValueError("Wiki requires UTF-8 Markdown") from None
        version = "seed-" + hashlib.sha256(repr(fingerprint(before)).encode() + raw).hexdigest()
        return {"version": version, "content": content, "archived": False, "operation": "source",
                "created_at": before.st_mtime, "identity": inode(before),
                "file_state": (*inode(before), before.st_mode, before.st_size, before.st_mtime_ns)}

    def paths(self, limit=MAX_SCAN, *, deadline=None):
        """Enumerate a bounded candidate set. Every result is reopened and checked before use."""
        todo, files, seen = [""], set(), 0
        while todo and (limit is None or seen < limit):
            parent = todo.pop()
            try:
                with opened(self.fd, parent or ".", DIRECTORY) as fd, os.scandir(fd) as entries:
                    reject_repository(fd)
                    for entry in entries:
                        if deadline is not None and time.monotonic() >= deadline:
                            return files, True
                        seen += 1
                        path = f"{parent}/{entry.name}" if parent else entry.name
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if len(parts(path)) < MAX_DEPTH:
                                    todo.append(path)
                            elif entry.is_file(follow_symlinks=False):
                                parts(path, note=True)
                                files.add(path)
                        except ValueError:
                            pass
                        if limit is not None and seen >= limit:
                            break
            except (ValueError, OSError):
                continue
        return files, limit is not None and seen >= limit


def overlaps(left: Path, right: Path):
    return left.is_relative_to(right) or right.is_relative_to(left)
