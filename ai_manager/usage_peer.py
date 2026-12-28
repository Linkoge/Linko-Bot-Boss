"""One machine's usage for Main over Tailscale: its own Bot Boss and the instances registered on it.

`reply` is the machine's half: a list of its installations with their project names, or one installation's numeric
snapshot. The caller has already been recognised as Main. `machine_listing` and `machine_snapshot` are Main's half; an
answer is untrusted data and is checked here. Paths, chats and error texts are never sent, only fixed reason codes."""

import os
import sqlite3
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from . import machine_projects as peers
from . import machines
from . import usage_archive as archive
from . import usage_ledger as ledger
from .config import CODE_ROOT
from .usage_base import encode, identity
from .usage_protocol import MAX_ID, WIRE_BYTES, array, calendar, decode, number, require
from .usage_summary import INSTANCE_KEY, history_tail, opened

PATH = "/api/peer/usage"
FORMAT = 1
LIST_BYTES = 2 * 1024 * 1024
LIST_SECONDS = 15
LOOK_SECONDS = 2  # one installation in the list
SNAPSHOT_SECONDS = 15  # less than Main waits for a reply
MAX_LISTED = 65  # a machine's own Bot Boss and 64 registered instances
MAX_NAMES = 500  # projects per installation; a list this long may be incomplete
MAX_DAYS = 40
KINDS = ("machine", "instance")
STATES = ("ok", "unreadable", "no_data")
REASONS = ("permission", "closed", "busy", "damaged", "not_started")


class PeerError(OSError):
    """A machine that gave no usable answer. `state` is what the owner is told."""

    def __init__(self, state):
        super().__init__(f"Usage peer: {state}")
        self.state = state


# ---- the machine's half ------------------------------------------------------------------------------------------------
def present(path):
    """Whether a file or folder is there; PermissionError when it cannot be read. It is never opened: closing a second
    handle would drop the locks that SQLite holds on this process's own database."""
    try:
        path.stat()
    except FileNotFoundError:
        return False
    if not os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0)):
        raise PermissionError
    return True


def project_names(conn):
    """[[numeric project ID, current display name]] of the projects that still exist, newest first."""
    rows = conn.execute("SELECT id,COALESCE(display_name,name) FROM projects WHERE status!='removed' "
                        "ORDER BY created_at DESC,id LIMIT ?", (MAX_NAMES,))
    return [[identity("project", ident)[0], peers.clean_name(name) or "Project"] for ident, name in rows]


def look(data):
    """What one installation's data directory shows about it, read-only."""
    data = Path(data)
    try:
        if not present(data / "manager.sqlite3"):
            return {"state": "no_data", "reason": "not_started"}
        for path in (data / "manager.sqlite3-wal", data / "manager.sqlite3-shm", ledger.path_of(data),
                     data / "repair" / "requests"):
            present(path)  # an unreadable part would otherwise be counted as no usage
    except PermissionError:
        return {"state": "unreadable", "reason": "permission"}
    except OSError:
        return {"state": "unreadable", "reason": "damaged"}
    try:
        with closing(opened(data, LOOK_SECONDS)) as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT value FROM settings WHERE key=?", (INSTANCE_KEY,)).fetchone()
            if not row:
                return {"state": "no_data", "reason": "not_started"}
            instance, origin = decode(row[0].encode(), 4096)
            last = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
            watermark = last[0] if last else 0
            return {"state": "ok", "instance_id": identity("machine", instance)[0], "event_watermark": watermark,
                    "event_tail": history_tail(conn, origin, watermark), "projects": project_names(conn)}
    except sqlite3.Error as error:
        code = (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF
        return {"state": "unreadable", "reason": {
            sqlite3.SQLITE_BUSY: "busy", sqlite3.SQLITE_LOCKED: "busy", sqlite3.SQLITE_INTERRUPT: "busy",
            sqlite3.SQLITE_CANTOPEN: "closed", sqlite3.SQLITE_READONLY: "closed"}.get(code, "damaged")}
    except (OSError, ValueError, TypeError):
        return {"state": "unreadable", "reason": "damaged"}


def registered(data_dir):
    """({name: data directory} of the registered instances, whether that is all of them)."""
    from .instance_models import instances  # loads the settings modules, which the plain exports do not need
    try:
        entries = instances(Path(data_dir))
    except (OSError, ValueError):
        return {}, False
    found = {entry["name"]: entry["data"] for entry in entries if peers.clean_name(entry["name"]) == entry["name"]}
    kept = dict(list(found.items())[:MAX_LISTED - 1])
    return kept, len(kept) == len(entries)


def describe(data_dir):
    """This Bot Boss and its registered instances. One that cannot be read is listed with the reason."""
    instances, complete = registered(data_dir)
    places = [("machine", "", data_dir), *(("instance", name, data) for name, data in instances.items())]
    with ThreadPoolExecutor(max_workers=8) as pool:
        looks = list(pool.map(look, (data for _, _, data in places)))
    return {"version": FORMAT, "complete": complete,
            "installations": [{"kind": kind, "name": name, **found} for (kind, name, _), found in zip(places, looks)]}


def snapshot(data, checkpoint, days):
    """One installation's numeric export as bytes. It runs in its own process, so it never holds up the application."""
    request = " ".join(("usage-export-v3", str(number(checkpoint)), *(str(calendar(when)) for when in array(list(days), MAX_DAYS))))
    return archive.bounded([sys.executable, "-m", "ai_manager.usage_cli", "--data", str(data), "export-ssh"], cwd=CODE_ROOT,
                           seconds=SNAPSHOT_SECONDS, env={**os.environ, "SSH_ORIGINAL_COMMAND": request})


def reply(data_dir, instance, checkpoint, days):
    """Bytes for Main: the list without a checkpoint, else the snapshot of this Bot Boss ("") or a registered instance."""
    if checkpoint is None:
        doc = describe(data_dir)
        for item in reversed(doc["installations"]):
            if len(raw := encode(doc)) <= LIST_BYTES:
                break
            item["projects"] = None  # usage matters more than names
        return raw
    if instance:
        instances, _ = registered(data_dir)
        require(instance in instances)
        data_dir = instances[instance]
    return snapshot(data_dir, checkpoint, [int(when) for when in days.split(",") if when])


# ---- Main's half -------------------------------------------------------------------------------------------------------
def fetch(url, query, limit, seconds):
    if not machines.tailnet_host(machines.host_of(url)):
        raise PeerError("invalid")
    request = urllib.request.Request(f"{url.rstrip('/')}{PATH}{query}", headers={"Accept": "application/json"})
    try:
        return peers.read_reply(request, limit, time.monotonic() + seconds)
    except Exception as error:
        state = peers.failure(error)
        raise PeerError({"update": "needs_update", "unavailable": "invalid"}.get(state, state)) from None


def checked_listing(doc):
    """The known fields of a machine's list. Anything else a newer version adds is dropped; a wrong value is an error."""
    require(type(doc) is dict and doc.get("version") == FORMAT and type(doc.get("complete")) is bool)
    entries, seen = [], set()
    for item in array(doc.get("installations"), MAX_LISTED):
        require(type(item) is dict)
        kind, name, state = item.get("kind"), item.get("name"), item.get("state")
        require(kind in KINDS and type(name) is str and state in STATES and (kind, name) not in seen)
        require(name == "" if kind == "machine" else name and peers.clean_name(name) == name)
        seen.add((kind, name))
        entry = {"kind": kind, "name": name, "state": state, "reason": ""}
        if state == "ok":
            entry.update(instance_id=number(item.get("instance_id"), 1, MAX_ID), projects=None,
                         event_watermark=number(item.get("event_watermark")), event_tail=number(item.get("event_tail"), high=MAX_ID))
            if item.get("projects") is not None:
                pairs = array(item["projects"], MAX_NAMES)
                require(all(type(pair) is list and len(pair) == 2 for pair in pairs))
                entry["projects"] = {str(number(ident, 1, MAX_ID)): peers.clean_name(label) or "Project" for ident, label in pairs}
        else:
            entry["reason"] = item.get("reason") if item.get("reason") in REASONS else "damaged"
        entries.append(entry)
    return entries, doc["complete"]


def machine_listing(url):
    try:
        return checked_listing(decode(fetch(url, "", LIST_BYTES, LIST_SECONDS), LIST_BYTES))
    except (ValueError, TypeError, RecursionError):
        raise PeerError("invalid") from None


def machine_snapshot(url, instance, checkpoint, days, seconds):
    query = urlencode({"instance": instance, "checkpoint": checkpoint, "days": ",".join(map(str, days))})
    return decode(fetch(url, "?" + query, WIRE_BYTES, seconds), WIRE_BYTES)
