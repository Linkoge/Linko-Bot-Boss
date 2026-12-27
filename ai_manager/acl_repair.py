"""Give the service user back its access to files the worker user replaced in a task workspace. Standard library only.
It must restore everything `Isolation.grant_tree` requires of a worker-owned entry.

Only a file's owner or root can change its ACL, so this runs as the worker user: `Isolation.repair_access` passes this
file's text to `python3 -I -c` with SERVICE_UID ROOT NAME... (paths hex-encoded, names relative to ROOT). It changes
ACL entries and nothing else: contents, owner and executable bits stay. Every path component is opened relative to its
parent without following symlinks and the ACL is set on that open inode, so swapping a path cannot redirect it.
"""
import errno
import os
import stat
import struct
import sys

ACCESS, DEFAULT = 'system.posix_acl_access', 'system.posix_acl_default'
VERSION, NO_ID = 2, 0xffffffff
USER_OBJ, USER, GROUP_OBJ, GROUP, MASK, OTHER = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20
ENTRY = struct.Struct('<HHI')


def read(path, attribute):
    try:
        raw = os.getxattr(path, attribute)
    except OSError as error:
        if error.errno == errno.ENODATA:
            return {}
        raise
    return {(tag, ident): perm for tag, perm, ident in ENTRY.iter_unpack(raw[4:])}


def write(path, attribute, entries):
    os.setxattr(path, attribute, struct.pack('<I', VERSION)
                + b''.join(ENTRY.pack(tag, perm, ident) for (tag, ident), perm in sorted(entries.items())))


def grant(entries, users):
    """entries plus named users. Widening the mask must not wake up entries it was hiding: they keep their effect."""
    old = entries.get((MASK, NO_ID), 7)
    new = {key: perm & old if key[0] in (USER, GROUP_OBJ, GROUP) else perm for key, perm in entries.items()}
    for uid, perm in users.items():
        new[USER, uid] = new.get((USER, uid), 0) | perm
    new[MASK, NO_ID] = 0
    for (tag, _), perm in new.items():
        if tag in (USER, GROUP_OBJ, GROUP):
            new[MASK, NO_ID] |= perm
    return new


def repair(fd, service):
    info, me = os.fstat(fd), os.geteuid()
    directory = stat.S_ISDIR(info.st_mode)
    # A second hard link may be a file outside the workspace.
    if info.st_uid != me or not directory and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        return
    path, mode = f'/proc/self/fd/{fd}', info.st_mode
    before = read(path, ACCESS)
    entries = before or {(USER_OBJ, NO_ID): mode >> 6 & 7, (GROUP_OBJ, NO_ID): mode >> 3 & 7, (OTHER, NO_ID): mode & 7}
    owner = entries[USER_OBJ, NO_ID] | (7 if directory else 4)
    after = grant({**entries, (USER_OBJ, NO_ID): owner}, {service: owner})
    if after != before:
        write(path, ACCESS, after)
    if directory:  # what is created in it later stays usable by both users
        before = read(path, DEFAULT)
        entries = before or {(GROUP_OBJ, NO_ID): 0, (OTHER, NO_ID): 0}
        after = grant({**entries, (USER_OBJ, NO_ID): 7}, {service: 7, me: 7})
        if after != before:
            write(path, DEFAULT, after)


def visit(root, name, service):
    """Repair every component of name below the open directory root; stop at a symlink."""
    parts = name.split('/')
    if any(part in ('', '.', '..', '.git') for part in parts):
        return
    fd = os.dup(root)
    try:
        for part in parts:
            child = os.open(part, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                return
            repair(fd, service)
    finally:
        os.close(fd)


def main(argv):
    service = int(argv[0])
    root, *names = (os.fsdecode(bytes.fromhex(value)) for value in argv[1:])
    if os.geteuid() in (0, service):
        return 2
    fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    for name in names:
        try:
            visit(fd, name, service)
        except OSError:
            continue  # the caller checks again and names whatever is left
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
