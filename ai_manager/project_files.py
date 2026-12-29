"""Read-only access to the files of one project for a connected project (project_reads.py), and the one safe way a file of
another project is written into a worker's own workspace.

Only regular files that Git tracks or would track are visible; hidden names, secrets, databases, browser profiles, app data
and other registered projects never are. Every lookup is done by the kernel against the open project folder without
following any symlink (wiki_source.opened), so neither `..` nor a link that is swapped in later leaves the project.
"""
import base64
import fnmatch
import hashlib
import os
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from . import wiki_secrets
from .autonomy import private_name, secret_shaped
from .autonomy_fs import image_type
from .push_diagnosis import redact
from .wiki_source import DIRECTORY, fingerprint, opened

MAX_FILE = 8 * 1024 * 1024  # as an attachment
MAX_IMAGE = 3 * 1024 * 1024  # shown to a model; a larger one can still be copied
MAX_TEXT = 2 * 1024 * 1024
MAX_SEARCHED = 1024 * 1024
LIST_MAX, SEARCH_MAX, READ_LINES, READ_CHARS, LINE_CHARS = 200, 50, 500, 40_000, 240
MAX_PATHS = 50_000
SEARCH_SECONDS, GIT_SECONDS = 5, 10
SCRATCH = ".linko-work"
# Private names besides autonomy.DENY_PARTS and DENY_NAMES. Every hidden name is private already.
PRIVATE_NAMES = ("*credential*", "service-account*.json", "service_account*.json", "*.ppk", "*.jks", "*.keystore", "*.kdb",
                 "*.tfstate", "*.tfstate.*", "*.sqlite-*", "*.mdb", "*.accdb", "*.rdb", "*.dump", "login data*", "web data*",
                 "local state", "cookies", "cookies-journal", "user data", "logins.json")


def components(path):
    """The names of a project-relative path."""
    names = path.split("/")
    if len(path) > 500 or not path.isprintable() or any(name in {"", ".", ".."} for name in names):
        raise ValueError("Use a path inside the project, such as images/banner.png")
    return names


def private(names):
    """Why a path is never shown, from its names alone, else None."""
    for name in names:
        if name.startswith("."):
            return f"{name} is a hidden name"
        if reason := private_name(name):
            return reason
        if any(fnmatch.fnmatch(name.lower(), pattern) for pattern in PRIVATE_NAMES):
            return f"{name} looks like a secret, database or browser profile"
    return None


def masked(text):
    return redact(wiki_secrets.mask(text), generic=False)


def text_of(data):
    """The text of a file, or None for a binary one."""
    try:
        return data.decode("utf-16" if data[:2] in {b"\xff\xfe", b"\xfe\xff"} else "utf-8") if (
            data[:2] in {b"\xff\xfe", b"\xfe\xff"} or b"\0" not in data) else None
    except UnicodeDecodeError:
        return None


def holds_secret(data):
    text = text_of(data)
    return secret_shaped(data.decode("latin-1")) or text is not None and (
        secret_shaped(text) or len(text) <= MAX_TEXT and wiki_secrets.find(text) is not None)


class Files:
    def __init__(self, root, hidden=()):
        """`hidden`: absolute paths that are never shown, such as the app's own data and other registered projects."""
        self.root = Path(root)
        self.hidden = [Path(path).expanduser().resolve() for path in hidden]
        if any(self.root.is_relative_to(path) for path in self.hidden):
            raise ValueError("This project's files are private")
        self.checked = set()

    def refuse(self, path):
        names = components(path)
        if reason := private(names):
            raise ValueError(f"This file is private: {reason}")
        if any((self.root / path).is_relative_to(hidden) for hidden in self.hidden):
            raise ValueError("This file is private: it belongs to the app or to another project")
        return path

    def visible(self, path):
        try:
            return bool(self.refuse(path))
        except ValueError:
            return False

    @contextmanager
    def folder(self):
        base = os.open("/", DIRECTORY | os.O_CLOEXEC)
        try:
            with opened(base, str(self.root).lstrip("/"), DIRECTORY, same_mount=False) as fd:
                yield fd
        except OSError as error:
            raise ValueError(f"The project folder or file cannot be opened: {os.strerror(error.errno or 0)}") from None
        finally:
            os.close(base)

    def git(self, only):
        """The paths Git tracks or would track, or None where the project is not in a repository. Never runs a hook."""
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "--literal-pathspecs", "ls-files", "-z",
             "--cached", "--others", "--exclude-standard", "--", *([only] if only else [])],
            cwd=self.root, capture_output=True, timeout=GIT_SECONDS,
            env={**os.environ, "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})
        if result.returncode:
            if b"not a git repository" in result.stderr:
                return None
            raise ValueError("Git could not list this project's files")
        names = set()
        for raw in result.stdout.split(b"\0"):
            try:
                names.add(raw.decode())
            except UnicodeDecodeError:
                continue
        return names

    def walk(self, fd):
        todo, found = [""], set()
        while todo and len(found) < MAX_PATHS:
            parent = todo.pop()
            try:
                self.reject_repositories(fd, parent + "/x" if parent else "x")
                with opened(fd, parent or ".", DIRECTORY) as directory, os.scandir(directory) as entries:
                    for entry in entries:
                        path = f"{parent}/{entry.name}" if parent else entry.name
                        if self.visible(path):
                            if entry.is_dir(follow_symlinks=False):
                                todo.append(path)
                            elif entry.is_file(follow_symlinks=False):
                                found.add(path)
            except (OSError, ValueError):
                continue
        return found

    def paths(self, fd, under=""):
        """(visible file paths below a folder, whether some were left out)"""
        found = self.git(under)
        found = self.walk(fd) if found is None else found
        prefix = under + "/" if under else ""
        names = sorted(path for path in found if path.startswith(prefix) and self.visible(path))
        return names[:MAX_PATHS], len(names) > MAX_PATHS

    def reject_repositories(self, fd, path):
        """A repository inside the project is not part of it."""
        names = path.split("/")
        for index in range(1, len(names)):
            parent = "/".join(names[:index])
            if parent in self.checked:
                continue
            with opened(fd, parent, DIRECTORY) as directory:
                try:
                    os.stat(".git", dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    self.checked.add(parent)
                    continue
            raise ValueError("This file belongs to another repository inside the project")

    @staticmethod
    def regular(info):
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1

    def content(self, fd, path, limit):
        """The bytes of one file. The checked file itself is reopened, never its name."""
        self.reject_repositories(fd, path)
        with opened(fd, path, os.O_PATH) as handle:
            info = os.fstat(handle)
            if not self.regular(info):
                raise ValueError("Only regular files can be read: no folder, link, hard link or device")
            if info.st_size > limit:
                raise ValueError(f"This file is larger than {limit // 1024 // 1024} MB")
            with open(f"/proc/self/fd/{handle}", "rb") as source:
                data = source.read(limit + 1)
                if len(data) > limit or fingerprint(os.fstat(source.fileno())) != fingerprint(info):
                    raise ValueError("The file changed while it was read. Try again")
        return data

    def load(self, path):
        self.refuse(path)
        with self.folder() as fd:
            listed = self.git(path)
            if listed is not None and path not in listed:
                raise ValueError("No such file, or Git ignores it, so it is not shared")
            return self.content(fd, path, MAX_FILE)

    def list(self, path=""):
        """The folders and files directly inside one folder."""
        if path:
            self.refuse(path)
        with self.folder() as fd:
            names, partial = self.paths(fd, path)
            if path and not names:
                raise ValueError("No such folder, or it holds nothing that is shared")
            start = len(path) + 1 if path else 0
            folders, files = {}, []
            for name in names:
                child, slash, _ = name[start:].partition("/")
                if slash:
                    folders[child] = folders.get(child, 0) + 1
                else:
                    files.append(name)
            rows = [{"folder": name, "files": count} for name, count in sorted(folders.items())]
            partial |= len(rows) + len(files) > LIST_MAX
            for name in files[:max(0, LIST_MAX - len(rows))]:
                try:
                    with opened(fd, name, os.O_PATH) as handle:
                        info = os.fstat(handle)
                except OSError:
                    continue  # a link, or deleted since
                if self.regular(info):
                    rows.append({"file": name[start:], "size": info.st_size})
        return {"path": path, "entries": rows[:LIST_MAX], "partial": partial}

    def search(self, query, path=""):
        """Files whose name or text has the words as written. Only masked text is matched, so that a search cannot be used
        to guess a hidden value."""
        if path:
            self.refuse(path)
        until, wanted, found = time.monotonic() + SEARCH_SECONDS, query.casefold(), []
        with self.folder() as fd:
            names, partial = self.paths(fd, path)
            for name in names:
                if time.monotonic() > until or len(found) >= SEARCH_MAX:
                    partial = True
                    break
                if wanted in name.casefold():
                    found.append({"path": name})
                try:
                    text = text_of(self.content(fd, name, MAX_SEARCHED))
                except (OSError, ValueError):
                    continue
                if not text or wanted not in text.casefold():
                    continue
                hits = [{"path": name, "line": number, "text": line.strip()[:LINE_CHARS]}
                        for number, line in enumerate(masked(text).splitlines(), 1) if wanted in line.casefold()]
                found += hits[:5]
        return {"query": query, "matches": found[:SEARCH_MAX], "partial": partial or len(found) > SEARCH_MAX}

    def read(self, path, start_line=1, end_line=None):
        """Text with secrets masked, or an image as base64 in `data`."""
        data = self.load(path)
        text, mime = text_of(data), image_type(data)
        if mime and len(data) <= MAX_IMAGE:
            return {"path": path, "size": len(data), "image": mime, "data": base64.b64encode(data).decode()}
        if text is None:
            return {"path": path, "size": len(data), "binary": True,
                    "note": "Not text. A worker can copy this file into its own workspace"}
        if len(data) > MAX_TEXT:
            raise ValueError("This text is too large to show. A worker can copy the file")
        lines, chosen, room = masked(text).splitlines(), [], READ_CHARS
        for line in lines[start_line - 1:min(end_line or len(lines), start_line - 1 + READ_LINES)]:
            if len(line) > room:
                if not chosen:
                    chosen.append(line[:room])
                break
            chosen.append(line)
            room -= len(line) + 1
        last = start_line - 1 + len(chosen)
        return {"path": path, "size": len(data), "start_line": start_line, "end_line": last, "total_lines": len(lines),
                "text": "\n".join(chosen), "next_line": last + 1 if chosen and last < len(lines) else None}

    def copy(self, path):
        """The exact bytes. They cannot be masked, so a file with a secret in it is refused."""
        data = self.load(path)
        if holds_secret(data):
            raise ValueError("This file contains a value shaped like a secret, so it is not shared")
        return {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "data": base64.b64encode(data).decode()}


def destination(path):
    """Where a copied file may go in the worker's own workspace."""
    names = components(path)
    if any(name.startswith(".") for name in names[names[0] == SCRATCH:]) or names == [SCRATCH]:
        raise ValueError("Copy to a path in your workspace without hidden names, such as assets/banner.png")
    return names


def place(root, path, data):
    """Write a new file into the workspace. It never replaces a file and never follows a link the worker made."""
    *parents, name = destination(path)
    fd = os.open(root, DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        for parent in parents:
            try:
                os.mkdir(parent, 0o777, dir_fd=fd)
            except FileExistsError:
                pass
            with opened(fd, parent, DIRECTORY) as below:
                previous, fd = fd, os.dup(below)
            os.close(previous)
        handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o666, dir_fd=fd)
        try:
            with open(handle, "wb") as target:
                target.write(data)
        except OSError:
            os.unlink(name, dir_fd=fd)
            raise
    except FileExistsError:
        raise ValueError(f"{path} already exists in your workspace. Choose another name in `to`") from None
    except OSError as error:
        raise ValueError(f"The copy could not be written to {path}: {os.strerror(error.errno or 0)}") from None
    finally:
        os.close(fd)
