"""Markdown files are the current notes. SQLite records snapshots and publication intents."""
import ctypes
import errno
import json
import os
import subprocess
import time
from contextlib import suppress

from . import wiki_source
from .db import new_id
from .registry import git_result
from .wiki_errors import Transient, explain, step

CONFLICT = "Wiki found an external edit during publication. Check the file and its history before editing again."
INTERRUPTED = "Wiki did not publish the edit. Read the current note before retrying."
RENAME_NOREPLACE = 1
RENAME_EXCHANGE = 2
IGNORE_RULES = b"/.gitignore\n/.wiki/\n*.[mM][dD]\n*.[mM][aA][rR][kK][dD][oO][wW][nN]\n"
GIT_TRACKED = ("This Wiki note or the Wiki recovery folder is tracked by Git. "
               "Only untracked, Git-ignored notes can be edited")
GIT_UNIGNORED = ("The project's ignore rules do not cover this Wiki note or the recovery folder. "
                 "Only Git-ignored notes can be edited. Add `/.wiki/` and `*.md` to Wiki/.gitignore")
GIT_UNAVAILABLE = "Wiki could not check with Git whether this note is private, so nothing was saved: "
SAVE_RECEIPT = "wiki_save:"


def rename(source_dir, source, destination_dir, destination, flags):
    atomic_rename = getattr(wiki_source.LIBC, "renameat2", None)
    if atomic_rename is None:
        raise ValueError("Wiki requires renameat2 for file writes")
    result = atomic_rename(source_dir, os.fsencode(source), destination_dir, os.fsencode(destination), flags)
    if result:
        raise OSError(ctypes.get_errno(), "Wiki atomic rename failed")


def identity(parent, name):
    try:
        return list(wiki_source.inode(os.stat(name, dir_fd=parent, follow_symlinks=False)))
    except FileNotFoundError:
        return None


def stage(recovery, name, body, mode=0o600):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600, dir_fd=recovery)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            return list(wiki_source.inode(os.fstat(stream.fileno())))
    except OSError:
        # A full disk must not leave a partial draft behind.
        with suppress(OSError):
            os.unlink(name, dir_fd=recovery)
        raise


def staging(seed, recovery):
    return step(f"write a draft in {seed.recovery_label}", recovery, (".", seed.recovery_label))


def moving(seed, parent, name):
    return step(f"move the draft to {name} in {seed.label}/", parent, (".", "The target folder"))


def install(seed, parent, name, body, mode=0o600):
    """Initialize a local file without replacing any existing entry."""
    with seed.recovery_directory(create=True) as recovery:
        candidate = new_id()
        with staging(seed, recovery):
            stage(recovery, candidate, body, mode)
        try:
            with moving(seed, parent, name):
                rename(recovery, candidate, parent, name, RENAME_NOREPLACE)
                os.fsync(parent)
        except FileExistsError:
            pass
        finally:
            if identity(recovery, candidate):
                os.unlink(candidate, dir_fd=recovery)
            os.fsync(recovery)


def protect_from_git(project, seed, path, *, deadline=None):
    directory = wiki_source.DIRECTORY_NAME
    note, recovery = f"{directory}/{path}", f"{directory}/{seed.recovery}"
    needs_ignore = identity(seed.fd, ".gitignore") is None
    in_repo = any(os.path.lexists(base / ".git") for base in (project, *project.parents))
    # A fixed project can be writable to the service user without being owned by it.
    git_scope = ("-c", f"safe.directory={project}")

    def git(*args, input_data=None):
        timeout = 15 if deadline is None else deadline - time.monotonic()
        try:
            if timeout <= 0:
                raise subprocess.TimeoutExpired("git", 0)
            return git_result(project, *git_scope, *args, input_data=input_data, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Transient(GIT_UNAVAILABLE + f"git {args[0]} did not finish in time. Retry") from None
        except OSError as error:
            code = errno.errorcode.get(error.errno, "unknown error")
            raise ValueError(GIT_UNAVAILABLE + f"git could not start ({code}). Install or repair Git on the host"
                             ) from None

    def failed(command, result):
        return ValueError(GIT_UNAVAILABLE + f"git {command} exited with status {result.returncode}. Check the project's "
                          "repository on the host")

    if in_repo:
        targets = [note, recovery, f"{directory}/.gitignore"] if needs_ignore else [note, recovery]

        def tracked(command, result):
            if result.returncode:
                raise failed(command, result)
            return any(
                entry == target or entry.startswith(target + "/") or target.startswith(entry + "/")
                for entry in result.stdout.split("\0") if entry for target in targets)

        index = git("ls-files", "-z", "--", directory)
        head = git("rev-parse", "--verify", "HEAD")
        if tracked("ls-files", index):
            raise ValueError(GIT_TRACKED)
        if not head.returncode:
            tree = git("ls-tree", "-rz", "--name-only", "HEAD", "--", directory)
            if tracked("ls-tree", tree):
                raise ValueError(GIT_TRACKED)
    if needs_ignore:
        install(seed, seed.fd, ".gitignore", IGNORE_RULES)
    if in_repo:
        probes = [note, recovery + "/"]
        ignored = git("check-ignore", "--no-index", "-z", "--stdin", input_data="\0".join(probes) + "\0")
        if ignored.returncode > 1:
            raise failed("check-ignore", ignored)
        if ignored.returncode or ignored.stdout.split("\0")[:-1] != probes:
            raise ValueError(GIT_UNIGNORED)


def latest(conn, key):
    return conn.execute(
        """SELECT * FROM wiki_versions WHERE project_id=? AND root=? AND path=?
           ORDER BY generation DESC LIMIT 1""", key,
    ).fetchone()


def set_head(conn, key, disk_version):
    conn.execute("INSERT OR REPLACE INTO wiki_file_heads VALUES(?,?,?,?)", (*key, disk_version))


class FileNotes:
    def __init__(self, write):
        self.write = write

    def current(self, conn, key, seed):
        self.settle(conn, key, seed)
        disk = seed.note(key[-1])
        previous = latest(conn, key)
        head = conn.execute("SELECT disk_version FROM wiki_file_heads WHERE project_id=? AND root=? AND path=?",
                            key).fetchone()
        if head and head["disk_version"] == (disk["version"] if disk else None):
            return previous
        if disk:
            self.write(conn, key, previous, "external" if previous else "source", disk["content"])
        elif previous and not previous["archived"]:
            self.write(conn, key, previous, "archive", previous["content"])
        set_head(conn, key, disk["version"] if disk else None)
        return latest(conn, key)

    def publish(self, conn, key, seed, operation, content, authorize, *, receipt=None):
        version = new_id()
        head = conn.execute("SELECT disk_version FROM wiki_file_heads WHERE project_id=? AND root=? AND path=?",
                            key).fetchone()
        source = seed.note(key[-1])
        expected = source["version"] if source else None
        if expected != head["disk_version"]:
            raise ValueError(wiki_source.CHANGED)

        # The durable intent precedes any change to the note name. The candidate and note share a filesystem.
        with seed.parent(key[-1], create=source is None and operation != "archive") as (parent, name), \
                seed.recovery_directory(create=True) as recovery:
            # Refuse before staging, so an unwritable folder leaves neither a draft nor an intent.
            wiki_source.access(parent, seed.folder(key[-1].split("/")[:-1]))
            candidate = None
            if operation != "archive":
                mode = source["file_state"][2] & 0o777 if source else 0o600
                with staging(seed, recovery):
                    candidate = stage(recovery, version, content.encode("utf-8"), mode)
            os.fsync(recovery)
            plan = {"version": version, "operation": operation, "content": content,
                    "before": source["file_state"] if source else None, "candidate": candidate,
                    "root": list(seed.identity), "parent": list(wiki_source.inode(os.fstat(parent))),
                    "recovery": list(wiki_source.inode(os.fstat(recovery))),
                    "receipt": receipt}
            if receipt:
                conn.execute("INSERT INTO settings VALUES(?,?)",
                             (receipt, json.dumps({"path": key[-1]})))
            conn.execute("INSERT INTO wiki_file_pending VALUES(?,?,?,?)", (*key, json.dumps(plan)))
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            if (self.pending(conn, key) or {}).get("version") != version:
                # Another app process observed the prepared intent and resolved it as interrupted.
                return None, INTERRUPTED
            error = ""
            attempted = False
            try:
                authorize()
                with seed.parent(key[-1]) as (verified, _), seed.recovery_directory() as verified_recovery:
                    if (list(wiki_source.inode(os.fstat(verified))) != plan["parent"]
                            or list(wiki_source.inode(os.fstat(verified_recovery))) != plan["recovery"]):
                        raise ValueError(wiki_source.CHANGED)
                    observed = seed.note(key[-1])
                    if (observed["version"] if observed else None) != expected:
                        raise ValueError(wiki_source.CHANGED)
                    if operation == "archive":
                        attempted = True
                        with step(f"archive {name} in {seed.recovery_label}", verified, (".", "The note's folder")):
                            rename(verified, name, verified_recovery, version, RENAME_NOREPLACE)
                    else:
                        staged = seed.recovery_note(verified_recovery, version)
                        if not staged or list(staged["identity"]) != candidate or staged["content"] != content:
                            raise ValueError(wiki_source.CHANGED)
                        flags = RENAME_EXCHANGE if source else RENAME_NOREPLACE
                        attempted = True
                        with moving(seed, verified, name):
                            rename(verified_recovery, version, verified, name, flags)
            except ValueError as failure:
                error = str(failure)
            except OSError as failure:
                raced = failure.errno in {errno.ENOENT, errno.EEXIST}
                error = wiki_source.CHANGED if raced else explain(failure)
            return self.settle(conn, key, seed, error, attempted=attempted)

    @staticmethod
    def pending(conn, key):
        row = conn.execute("SELECT plan FROM wiki_file_pending WHERE project_id=? AND root=? AND path=?", key).fetchone()
        return json.loads(row["plan"]) if row else None

    def settle(self, conn, key, seed, error="", *, attempted=True):
        """Observe an interrupted publication. Recovery never executes the requested rename again."""
        plan = self.pending(conn, key)
        if not plan:
            return None, error
        backup = plan["version"]
        with seed.parent(key[-1]) as (parent, _), seed.recovery_directory() as recovery:
            if (plan["root"] != list(seed.identity)
                    or plan["parent"] != list(wiki_source.inode(os.fstat(parent)))
                    or plan["recovery"] != list(wiki_source.inode(os.fstat(recovery)))):
                raise ValueError("Wiki has an interrupted edit in a moved directory. Restore that directory first")
            staged = identity(recovery, backup)
            applied = attempted and staged != plan["candidate"]
            if attempted and plan["before"] and plan["candidate"] and staged is None:
                raise ValueError("Wiki recovery entry is missing. Check the directory before editing again")
            if applied:
                # The exchange keeps the displaced inode, including an external writer's still-open descriptor.
                os.fsync(parent)
                os.fsync(recovery)
                previous = latest(conn, key)
                conflict, content = False, plan["content"]
                if plan["before"]:
                    try:
                        old = seed.recovery_note(recovery, backup)
                    except ValueError:
                        old = None
                    conflict = (not old or list(old["file_state"]) != plan["before"]
                                or old["content"] != previous["content"])
                    if conflict and old:
                        self.write(conn, key, previous, "external", old["content"])
                        previous = latest(conn, key)
                    if plan["operation"] == "archive" and old:
                        content = old["content"]
                result = self.write(conn, key, previous, plan["operation"], content, version=plan["version"])
                try:
                    disk = seed.note(key[-1])
                except ValueError:
                    disk, conflict = None, True
                if disk and list(disk["identity"]) == plan["candidate"] and disk["content"] == content:
                    set_head(conn, key, disk["version"])
                else:
                    # A mismatch must be sampled again as an external revision, including a missing active file.
                    set_head(conn, key, None if plan["operation"] == "archive" and not disk else "")
                    conflict |= bool(disk) or plan["operation"] != "archive"
                error = CONFLICT if conflict else ""
                if conflict:
                    result["recovery_entry"] = seed.recovery + "/" + backup if staged else None
            else:
                result, error = None, error or INTERRUPTED
            conn.execute("DELETE FROM wiki_file_pending WHERE project_id=? AND root=? AND path=?", key)
            if receipt := plan.get("receipt"):
                if result:
                    conn.execute("UPDATE settings SET value=? WHERE key=?",
                                 (json.dumps({"path": key[-1], "version": result["version"], "error": error}), receipt))
                else:
                    conn.execute("DELETE FROM settings WHERE key=?", (receipt,))
            return result, error
