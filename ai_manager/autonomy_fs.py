"""The autonomy file tools' operations (ai_manager/autonomy.py). Standard library only and self-contained: on a full-
control VM the app runs this file's source as the worker user (`python3 -I -c SOURCE`, request JSON on stdin, reply
JSON on stdout), so the tools reach exactly what that user reaches. Elsewhere it runs in-process with a `deny` check.
"""
import base64
import fnmatch
import json
import os
import stat
import sys

LIST_MAX, FIND_MAX, FIND_VISIT = 500, 200, 50000
READ_MAX, WRITE_MAX, IMAGE_MAX = 200 * 1024, 2 * 1024 * 1024, 8 * 1024 * 1024
IMAGE_TYPES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"))


def _never(path):
    return None


def absolute(path):
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path is required")
    return os.path.abspath(os.path.expanduser(path.strip()))


def check(path, deny):
    """Refuse a denied path, both as written and after resolving every symlink."""
    for candidate in (path, os.path.realpath(path)):
        reason = deny(candidate)
        if reason:
            raise PermissionError(f"blocked: {reason}")
    return path


def _entry(path, name):
    try:
        info = os.lstat(os.path.join(path, name))
    except OSError:
        return {"name": name, "type": "unknown"}
    kind = ("dir" if stat.S_ISDIR(info.st_mode) else "link" if stat.S_ISLNK(info.st_mode)
            else "file" if stat.S_ISREG(info.st_mode) else "other")
    return {"name": name, "type": kind, "size": info.st_size, "mtime": int(info.st_mtime)}


def list_dir(args, deny=_never):
    path = check(absolute(args.get("path", "")), deny)
    limit = max(1, min(int(args.get("limit") or LIST_MAX), LIST_MAX))
    names = sorted(os.listdir(path))
    entries = [_entry(path, n) for n in names if not deny(os.path.join(path, n))
               and not deny(os.path.realpath(os.path.join(path, n)))]
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"]))
    return {"path": path, "entries": entries[:limit], "truncated": len(entries) > limit}


def find_files(args, deny=_never):
    root = check(absolute(args.get("path", "")), deny)
    pattern = args.get("pattern") or "*"
    if not isinstance(pattern, str):
        raise ValueError("pattern must be a glob string")
    limit = max(1, min(int(args.get("limit") or FIND_MAX), FIND_MAX))
    found, visited = [], 0
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not deny(os.path.join(directory, d))]
        for name in files:
            visited += 1
            full = os.path.join(directory, name)
            rel = os.path.relpath(full, root)
            if (fnmatch.fnmatch(rel, pattern) if "/" in pattern else fnmatch.fnmatch(name, pattern)) \
                    and not deny(full) and not deny(os.path.realpath(full)):
                try:
                    found.append((os.stat(full).st_mtime, full))
                except OSError:
                    continue
        if visited >= FIND_VISIT:
            break
    found.sort(reverse=True)
    return {"path": root, "pattern": pattern, "files": [{"path": p, "mtime": int(m)} for m, p in found[:limit]],
            "truncated": len(found) > limit or visited >= FIND_VISIT}


def read_file(args, deny=_never):
    path = check(absolute(args.get("path", "")), deny)
    offset = max(0, int(args.get("offset") or 0))
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read(READ_MAX + 1)
    if b"\0" in data[:8192]:
        raise ValueError("binary file: use view_image for images")
    text = data[:READ_MAX].decode("utf-8", "replace")
    return {"path": path, "offset": offset, "text": text, "truncated": len(data) > READ_MAX,
            "next_offset": offset + min(len(data), READ_MAX)}


def write_file(args, deny=_never):
    path = check(absolute(args.get("path", "")), deny)
    content = args.get("content")
    if not isinstance(content, str):
        raise ValueError("content must be text")
    data = content.encode()
    if len(data) > WRITE_MAX:
        raise ValueError(f"content is over {WRITE_MAX} bytes")
    os.makedirs(os.path.dirname(path) or "/", exist_ok=True)
    with open(path, "ab" if args.get("append") else "wb") as handle:
        handle.write(data)
    return {"path": path, "written": len(data), "append": bool(args.get("append"))}


def image_type(data):
    for magic, mime in IMAGE_TYPES:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def view_image(args, deny=_never):
    path = check(absolute(args.get("path", "")), deny)
    if os.path.getsize(path) > IMAGE_MAX:
        raise ValueError(f"image is over {IMAGE_MAX} bytes")
    with open(path, "rb") as handle:
        data = handle.read(IMAGE_MAX + 1)
    mime = image_type(data)
    if not mime:
        raise ValueError("not a PNG, JPEG, GIF or WebP image")
    return {"path": path, "mime": mime, "bytes": len(data), "data": base64.b64encode(data).decode()}


OPS = {"list_dir": list_dir, "find_files": find_files, "read_file": read_file, "write_file": write_file,
       "view_image": view_image}


def run(op, args, deny=_never):
    try:
        return {"ok": True, "result": OPS[op](args, deny)}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"ok": False, "error": f"{type(error).__name__}: {error}"[:2000]}


if __name__ == "__main__":
    request = json.loads(sys.stdin.read())
    sys.stdout.write(json.dumps(run(request["op"], request.get("args") or {})))
