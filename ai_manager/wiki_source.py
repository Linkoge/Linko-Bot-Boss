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

from . import wiki_secrets
from .autonomy import secret_shaped
from .wiki_errors import explain, ownership, step

MAX_BYTES = 48 * 1024
MAX_DEPTH = 8
MAX_SCAN = 512
DIRECTORY_NAME = "Wiki"
LEGACY_DIRECTORY = "WikiLinko"
RECOVERY = ".wiki"
# Names coding tools load as instructions, and the generated index's own names.
BLOCKED = re.compile(
    r"(?:agents?|claude|gemini|codex|skills?|qwen|copilot|cursor|windsurf|cline|warp)"
    r"(?:[-_ ](?:local|override|instructions|rules))?"
    r"|(?:cursor|windsurf|cline)rules"
    r"|readme(?:[-_ ]wiki(?:[-_ ]\d+)?)?",
    re.I,
)
MARKDOWN = re.compile(r"(.+)\.(?:md|markdown)", re.I)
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
        if secret_shaped(name):
            raise ValueError("Wiki path contains a value shaped like a credential. Choose another name")
        if note and index == len(names) - 1 and BLOCKED.fullmatch(name):
            raise ValueError("Wiki path uses a reserved file name: coding tools load names such as AGENTS.md, CLAUDE.md "
                             "and SKILL.md as instructions, and README.md is the generated index. Choose another name")
    return names


def markdown(text, allow_empty=False):
    """Check the format only. Existing notes always open, whatever they contain."""
    try:
        length = len(text.encode("utf-8"))
    except UnicodeError:
        raise ValueError("Wiki requires UTF-8 Markdown") from None
    if length > MAX_BYTES or any(ord(c) < 32 and c not in "\t\r\n" for c in text):
        raise ValueError("Wiki requires text Markdown up to 48 KiB")
    if not allow_empty and not text.strip():
        raise ValueError("Wiki requires nonempty Markdown. Use archive to hide a note")
    return text


def refuse_secrets(text, known=""):
    """Refuse a confident secret in text being saved, unless the known current note already has it."""
    if found := wiki_secrets.find(text, known):
        raise ValueError(f"Wiki refuses credentials: line {found[0]} has {found[1]}. Remove the value or use a "
                         "placeholder such as <token>. Setting names and prose are fine")


# Linux openat2 checks the whole lookup against a directory descriptor in the kernel,
# including concurrent renames, magic links and bind mounts on the same filesystem.
OPENAT2 = 437
NO_XDEV, NO_SYMLINKS, BENEATH = 0x01, 0x04, 0x08
DIRECTORY = os.O_DIRECTORY | os.O_RDONLY
AT_EACCESS = 0x200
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


@contextmanager
def located(base, path, label, **options):
    """Open a directory, naming it by its place in the project if that fails."""
    places = ((path, label[:1].upper() + label[1:]),) if "/" not in path else ()
    directory = opened(base, path, DIRECTORY, **options)
    with step(f"open {label}", base, *places):
        fd = directory.__enter__()
    try:
        yield fd
    finally:
        directory.__exit__(None, None, None)


def inode(info):
    return info.st_dev, info.st_ino


def fingerprint(info):
    return (*inode(info), info.st_nlink, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def reject_repository(fd, label):
    try:
        os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError(f"Wiki refuses {label} because it is a Git repository of its own (it has a .git entry). Move that "
                     "repository out of the Wiki folder")


@contextmanager
def seed_directory(project, relative, *, create=False):
    """Verify every component of the configured scope, and reopen it before returning data."""
    names = parts(relative)
    base = os.open("/", DIRECTORY | os.O_CLOEXEC)
    try:
        def project_dir():
            return located(base, str(project).lstrip("/"), "the project folder", same_mount=False)

        def reject_nested(project_fd):
            for index in range(1, len(names) + 1):
                label = "/".join(names[:index]) + "/"
                with located(project_fd, label[:-1], label) as fd:
                    reject_repository(fd, label)

        with project_dir() as project_fd:
            if create:
                mkdir(project_fd, relative, f"{relative}/", "The project folder")
            with located(project_fd, relative, f"{relative}/") as root_fd:
                reject_nested(project_fd)
                seed = Seed(root_fd, RECOVERY if relative == DIRECTORY_NAME else ".wikilinko", relative)
                yield seed
            with project_dir() as current_project, \
                    located(current_project, relative, f"{relative}/") as current_root:
                if inode(os.fstat(current_project)) != inode(os.fstat(project_fd)) or (
                    inode(os.fstat(current_root)) != seed.identity
                ):
                    raise ValueError(CHANGED)
                reject_nested(current_project)
    except OSError as error:
        raise ValueError(explain(error)) from None
    finally:
        os.close(base)


def mkdir(parent, name, label, parent_label):
    try:
        with step(f"create {label}", parent, (".", parent_label)):
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
    except FileExistsError:
        pass


def access(fd, label):
    """Raise the errno a write into this directory would meet, without touching it."""
    with step(f"write to {label}", fd, (".", label)):
        if LIBC.faccessat(fd, b".", os.W_OK | os.X_OK, AT_EACCESS):
            raise OSError(ctypes.get_errno(), "Wiki folder is not writable")


class Seed:
    def __init__(self, fd, recovery=RECOVERY, label=DIRECTORY_NAME):
        self.fd = fd
        self.identity = inode(os.fstat(fd))
        self.recovery = recovery
        self.label = label

    @property
    def recovery_label(self):
        return f"{self.label}/{self.recovery}/"

    def folder(self, names):
        return "/".join([self.label, *names]) + "/"

    def _parents(self, names):
        for index in range(1, len(names)):
            label = self.folder(names[:index])
            with located(self.fd, "/".join(names[:index]), label) as fd:
                reject_repository(fd, label)

    def note(self, path, *, metadata_only=False):
        names = parts(path, note=True)
        return self._note(path, names, metadata_only)

    @contextmanager
    def parent(self, path, *, create=False):
        names = parts(path, note=True)
        if create:
            for index, name in enumerate(names[:-1]):
                label = self.folder(names[:index])
                with located(self.fd, "/".join(names[:index]) or ".", label) as fd:
                    reject_repository(fd, label)
                    mkdir(fd, name, f"{label}{name}/", label)
        self._parents(names)
        parent = "/".join(names[:-1]) or "."
        with located(self.fd, parent, self.folder(names[:-1])) as fd:
            yield fd, names[-1]

    @contextmanager
    def recovery_directory(self, create=False):
        name, label = self.recovery, self.recovery_label
        if create:
            mkdir(self.fd, name, label, f"{self.label}/")
        with located(self.fd, name, label) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid():
                raise ValueError(f"Wiki cannot use its private recovery folder: {label} {ownership(info)}. Give that "
                                 "folder and its files back to the app's user with chown on the host")
            if info.st_mode & 0o077:
                # A later chmod or setfacl opened our own folder. Clearing the group bits also zeroes an ACL's mask,
                # so named entries grant nothing.
                with step(f"make {label} private again", fd, (".", label)):
                    os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o077)
                if (info := os.fstat(fd)).st_mode & 0o077:
                    raise ValueError(f"Wiki cannot make its recovery folder private: {label} {ownership(info)}. Its "
                                     "filesystem ignores permission changes")
            yield fd

    def check_writable(self):
        """Raise the reason a save would fail on these folders. Repairs an opened recovery folder like a save does."""
        access(self.fd, f"{self.label}/")
        try:
            with self.recovery_directory() as recovery:
                access(recovery, self.recovery_label)
        except FileNotFoundError:
            pass

    def recovery_note(self, parent, name):
        # The caller supplies an application-generated name and the private recovery directory descriptor.
        return Seed(parent, label=self.recovery_label[:-1])._note(name, [name], False)

    def _note(self, path, names, metadata_only):
        before = None
        label = f"{self.label}/{path}"
        try:
            self._parents(names)
            with step(f"open {label}"), opened(self.fd, path, os.O_PATH) as fd:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError(f"Wiki refuses {label} because it is not a regular file. Move it away or choose "
                                     "another path")
                if before.st_nlink != 1:
                    raise ValueError(f"Wiki refuses {label} because it has {before.st_nlink} hard links. Replace it with "
                                     "a separate copy")
                if metadata_only:
                    return None
                if before.st_size > MAX_BYTES:
                    raise ValueError("Wiki source note exceeds 48 KiB")
                # Reopen the verified regular inode, never the mutable path, for the actual read.
                with step(f"read {label}", self.fd, (path, label)), open(f"/proc/self/fd/{fd}", "rb") as source:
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
        except OSError as error:
            raise ValueError(explain(error)) from None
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
                    reject_repository(fd, self.label)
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
