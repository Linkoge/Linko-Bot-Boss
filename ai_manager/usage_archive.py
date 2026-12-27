"""Validation and fast-forward publication for the dedicated usage Git archive."""

import hashlib
import io
import os
import re
import selectors
import signal
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from .usage_prices import validate_model
from .usage_protocol import (
    MAX_ID,
    SOURCE_FIELDS,
    STATE_BYTES,
    VERSION,
    WIRE_BYTES,
    calendar,
    decode,
    encode,
    fields,
    merge_witnesses,
    model_witness,
    number,
    require,
    rows,
    source_ids,
    witnesses,
)

FORMAT = "format.json"
SOURCE = re.compile(r"sources/([1-9][0-9]{0,15})\.json")
DAILY = re.compile(r"days/([1-9][0-9]{0,15})/([1-9][0-9]{7})\.json")
MODEL = re.compile(r"models/([1-9][0-9]{0,15})\.json")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
MAX_FILES = 30_000


class CommandFailed(OSError):
    def __init__(self, status):
        super().__init__("Usage command failed")
        self.status = status


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest() if value is not None else None


def bounded(argv, *, cwd=None, seconds=12, limit=WIRE_BYTES, env=None):
    """Read bounded stdout, discarding diagnostics and killing the command group on timeout."""
    deadline = time.monotonic() + seconds
    # Keep a command deadline even if the collector itself is killed mid-cycle.
    command = ["timeout", "--signal=KILL", f"{seconds}s", *argv]
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, start_new_session=True) as process, selectors.DefaultSelector() as sel:
        sel.register(process.stdout, selectors.EVENT_READ)
        data = bytearray()
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not sel.select(left):
                    raise TimeoutError("Usage command timed out")
                chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                require(len(data) <= limit)
            if status := process.wait(max(0, deadline - time.monotonic())):
                raise CommandFailed(status)
            return bytes(data)
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()


def validate(files):
    require(type(files) is dict and len(files) <= MAX_FILES)
    if not files:
        return
    fields(files.get(FORMAT), {"version"})
    require(number(files[FORMAT]["version"]) == VERSION)
    known, instances, lineages, helpers = {}, set(), set(), set()
    catalog = {}
    for path, doc in sorted(files.items()):
        if path == FORMAT:
            continue
        if match := SOURCE.fullmatch(path):
            number(int(match[1]), 1, MAX_ID)
            fields(doc, {*SOURCE_FIELDS, "machine_id", "observed_at", "retained_gap", "ids"})
            require(type(doc["retained_gap"]) is bool)
            number(doc["machine_id"], 1, MAX_ID)
            number(doc["observed_at"], 1)
            merge_witnesses(known, witnesses(doc["ids"], source_ids(doc)))
            for value, used in ((doc["instance_id"], instances), (doc["lineage"], lineages),
                                (doc["counter_lineage"], helpers)):
                if value:
                    require(value not in used)
                    used.add(value)
        elif match := DAILY.fullmatch(path):
            require(f"sources/{match[1]}.json" in files)
            when = calendar(int(match[2]))
            fields(doc, {"rows", "ids"})
            require(doc["rows"])
            merge_witnesses(known, witnesses(doc["ids"], rows(doc["rows"], when)))
        elif match := MODEL.fullmatch(path):
            validate_model(doc, number(int(match[1]), 1, MAX_ID))
            key, witness = model_witness(doc["provider"], doc["model"])
            catalog[key] = witness
        else:
            raise ValueError("Unknown usage archive path")
    require(all(known.get(key, witness) == witness for key, witness in catalog.items()))


def unpack(raw):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for entry in tar:
            if entry.isdir():
                continue
            require(entry.isfile() and entry.name not in files and len(files) < MAX_FILES)
            require(entry.size <= WIRE_BYTES)
            files[entry.name] = decode(tar.extractfile(entry).read(), WIRE_BYTES)
    validate(files)
    return files


class Archive:
    def __init__(self, repo, *, run=bounded):
        require(type(repo) is str and REPO.fullmatch(repo) and repo.split("/")[1] not in (".", ".."))
        self.repo = repo
        self.url = f"git@github.com:{repo}.git"
        self.run = run

    def check_private(self):
        # Use the service user's existing GitHub CLI authentication. A public, internal, or
        # unverifiable repository is ineligible even when SSH would allow a write.
        result = self.run(["gh", "repo", "view", f"https://github.com/{self.repo}",
                           "--json", "visibility"], limit=1024, env={**os.environ, "GH_PROMPT_DISABLED": "1"})
        fields(doc := decode(result, 1024), {"visibility"})
        require(doc["visibility"] == "PRIVATE")

    def transact(self, write=None):
        self.check_private()
        with tempfile.TemporaryDirectory(prefix="linko-usage-git-") as folder:
            root = Path(folder)
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes",
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")

            def git(*args, limit=WIRE_BYTES, seconds=15):
                return self.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=root,
                                env=env, limit=limit, seconds=seconds)

            git("init", "-q")
            heads = git("ls-remote", self.url, limit=65536)
            if heads:
                require(any(line.endswith(b"\trefs/heads/main") for line in heads.splitlines()))
                git("fetch", "-q", "--no-tags", "--depth=1", self.url, "refs/heads/main", seconds=25)
                current = read_tree(git, "FETCH_HEAD")
            else:
                current = {}
            if write is None:
                return current
            desired = write(current)
            if desired == current:
                return current
            validate(desired)
            # Read the parent tree into the index without checking out any remote files.
            # Only validated aggregate documents are written to the disposable worktree.
            if heads:
                git("update-ref", "HEAD", "FETCH_HEAD")
                git("read-tree", "FETCH_HEAD")
            changed = [name for name, value in desired.items() if value != current.get(name)]
            require(current.keys() <= desired.keys())
            for name in changed:
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(encode(desired[name]) + b"\n")
            for i in range(0, len(changed), 1024):
                git("add", "--", *changed[i:i + 1024])
            git("-c", "user.email=usage@bot-boss.invalid", "-c", "user.name=Bot Boss Usage",
                "commit", "-qm", "Update daily usage")
            # The server rejects a concurrent, non-fast-forward update. No lease override or retry with force.
            git("push", "-q", self.url, "HEAD:refs/heads/main", seconds=25)
            return desired


def from_clone(path):
    """Read the committed tree from a fresh clone without trusting its worktree."""
    def git(*args, limit=WIRE_BYTES):
        return bounded(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=path, limit=limit)

    return read_tree(git, "HEAD")


def read_tree(git, ref):
    paths = set()
    for entry in git("ls-tree", "-rz", ref).split(b"\0")[:-1]:
        info, name = entry.split(b"\t", 1)
        require(info.startswith(b"100644 blob ") and len(paths) < MAX_FILES)
        paths.add(name.decode("ascii"))
    files = unpack(git("archive", "--format=tar", ref, limit=STATE_BYTES))
    require(files.keys() == paths)
    return files
