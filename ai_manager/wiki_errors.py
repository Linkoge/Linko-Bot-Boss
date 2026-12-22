"""Name the failed Wiki step, the errno and the owner or mode behind it, without paths outside the project."""
import errno
import os
from contextlib import contextmanager

SUPPORT = "Wiki needs a Linux kernel and filesystem that support openat2 and atomic renameat2"
FIXES = {
    errno.EACCES: "Give the app's user read, write and search access there on the host",
    errno.EPERM: "Give the app's user ownership or write access there on the host",
    errno.EROFS: "Make the project folder writable for the app: its filesystem or service sandbox is read-only",
    errno.ENOSPC: "Free disk space, then retry",
    errno.EDQUOT: "Free disk space or raise the quota, then retry",
    errno.ELOOP: "Replace the symbolic link with a real file or folder",
    errno.EXDEV: "Wiki files must stay on the project's own filesystem: remove the mount there",
    errno.ENOTDIR: "Move the file that occupies the folder's name",
    errno.ENOENT: "It is missing or was moved: restore it, or retry",
    errno.EAGAIN: "The folder was changing: retry",
    errno.EINVAL: SUPPORT,
    errno.ENOSYS: SUPPORT,
    errno.EOPNOTSUPP: SUPPORT,
}


class Transient(ValueError):
    """A refusal caused by timing, which says nothing about whether later saves work."""


def ownership(info):
    return f"is owned by uid {info.st_uid} with mode {info.st_mode & 0o7777:04o}, and the app runs as uid {os.geteuid()}"


@contextmanager
def step(action, fd=None, *places):
    """Annotate an OSError with the innermost failed step. Its type stays intact for control flow.

    `places` are (name relative to fd, label) pairs: the first that exists supplies the owner and mode.
    """
    try:
        yield
    except OSError as error:
        if not hasattr(error, "wiki_step"):
            facts = ""
            if error.errno in {errno.EACCES, errno.EPERM}:
                for name, label in places:
                    try:
                        facts = f". {label} {ownership(os.stat(name, dir_fd=fd, follow_symlinks=False))}"
                        break
                    except OSError:
                        continue
            error.wiki_step = action, facts
        raise


def explain(error):
    action, facts = getattr(error, "wiki_step", ("finish a file operation", ""))
    code = errno.errorcode.get(error.errno, "unknown error")
    reason = f" ({os.strerror(error.errno)})" if error.errno else ""
    fix = FIXES.get(error.errno, "Check that folder on the host")
    return f"Wiki could not {action}: {code}{reason}{facts}. {fix}"
