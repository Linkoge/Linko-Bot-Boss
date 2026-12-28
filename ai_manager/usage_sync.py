"""Main's durable staging and read-only collection, each installation's price list, and offline dashboard data."""

import fcntl
import logging
import re
import sqlite3
import tarfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from . import usage_archive as archive
from . import usage_base as base
from . import usage_detail as detail
from . import usage_fleet as fleet
from . import usage_ledger as ledger
from . import usage_peer as peer
from . import usage_prices as prices
from .usage_base import VERSION, day, detail_digest, detail_floor, encode, epoch, from_row
from .usage_protocol import (
    DAILY_ONLY,
    MAX_ID,
    SOURCE_FIELDS,
    STATE_BYTES,
    WIRE_BYTES,
    accept,
    array,
    dated_witness,
    day_sums,
    decode,
    export,
    fields,
    merge_witnesses,
    model_witness,
    number,
    require,
    source_ids,
    witness_parts,
)
from .usage_recovery import recover
from .usage_summary import Capture, atomic, maintain
from .usage_view import (  # noqa: F401  (RangeError is part of this API)
    DAILY_SOURCE,
    NOT_COLLECTED,
    Range,
    RangeError,
    Report,
    view,
)
from .usage_weekly import weekly_view

INTERVAL = 15 * 60
STALE = INTERVAL * 3
PULL_SECONDS = 17  # one reply
SOURCE_SECONDS = 60  # no further reply of the same source is asked for after this
COLLECT_SECONDS = 170  # nor of any source, so that a collection always ends in time to be saved
MAX_REPLIES = 8
REFUSED = 1  # how an installation from before minute detail answers a request it does not know
RETRY = 30 * 60
READING_CHARS = 48_000  # a longer pricing section is not given to an AI
MAX_NEWS = 200
DATED_DAYS = 4 * 366
CONFIG_ENV = "AI_MANAGER_USAGE_CONFIG"
NAME_KEY = re.compile(r"[1-9][0-9]{0,15}")
NAME_LENGTH = 60
SSH_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
ERRORS = (OSError, ValueError, sqlite3.Error, RecursionError, tarfile.TarError)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Source:
    slot: int
    machine: int
    ssh: str = ""


@dataclass(frozen=True)
class Config:
    sources: tuple[Source, ...] = (Source(1, 1),)
    repo: str = ""
    publish: bool = False
    catalog: tuple = ()


def read_config(path):
    if not path:
        return Config()
    doc = read_json(Path(path), 65536)
    require(type(doc) is dict and doc.keys() <= {"local", "sources", "archive", "catalog"})
    local = doc.get("local", {"slot": 1, "machine": 1})
    fields(local, {"slot", "machine"})
    sources = [Source(number(local["slot"], 1, MAX_ID), number(local["machine"], 1, MAX_ID))]
    for remote in array(doc.get("sources", []), 31):
        fields(remote, {"slot", "machine", "ssh"})
        ssh = remote["ssh"]
        require(type(ssh) is str and SSH_ALIAS.fullmatch(ssh))
        sources.append(Source(number(remote["slot"], 1, MAX_ID), number(remote["machine"], 1, MAX_ID), ssh))
    require(len({src.slot for src in sources}) == len(sources))
    remote = doc.get("archive", {"repo": "", "publish": False})
    fields(remote, {"repo", "publish"})
    repo, publish = remote["repo"], remote["publish"]
    require(type(repo) is str and (not repo or archive.REPO.fullmatch(repo)) and type(publish) is bool
            and (not publish or repo))
    catalog = []
    for pair in array(doc.get("catalog", []), 512):
        require(len(array(pair, 2)) == 2)
        provider, name = pair
        require(type(provider) is str and provider in prices.URLS and type(name) is str
                and re.fullmatch(prices.MODEL_PATTERNS[provider], name))
        catalog.append((provider, name))
    return Config(tuple(sources), repo, publish, tuple(catalog))


def read_json(path, limit):
    with path.open("rb") as stream:
        return decode(stream.read(limit + 1), limit)


def display_name(value):
    """One trimmed line of printable text, or nothing when the value cannot be shown as a name."""
    if type(value) is not str:
        return ""
    return "".join(char for char in " ".join(value.split()) if char.isprintable())[:NAME_LENGTH].strip()


def read_names(config_path):
    """The owner's optional display names, for the combined API response only. Never store or export them."""
    names = {"machines": {}, "installations": {}}
    if not config_path:
        return names
    try:
        path = Path(config_path)
        path = path.with_name(path.stem + "-names.json")
        doc = read_json(path, 65536) if path.is_file() else {}
    except ERRORS:
        return names
    for group, found in names.items():
        entries = doc.get(group) if type(doc) is dict else None
        if type(entries) is dict:
            found.update((key, name) for key, value in entries.items()
                         if NAME_KEY.fullmatch(key) and (name := display_name(value)))
    return names


def state_path(data_dir):
    return Path(data_dir) / "usage" / "state-v3.json"


def earlier_state_path(data_dir):
    return Path(data_dir) / "usage" / "main-v2.json"


def new_state():
    return {"base": {}, "pending": {}, "statuses": {}, "detail": {}, "pricing": {}, "repo": "", "archive_error": "",
            "archive_day": 0, "publish_day": 0, "collected_at": 0}


def saved_state(doc):
    fresh = new_state()
    require(type(doc) is dict and doc.keys() == fresh.keys()
            and all(type(doc[key]) is type(value) for key, value in fresh.items()))
    return doc


def import_state(old):
    """The accepted totals of the earlier cache, without pre-start and undated days. Nothing was published by it."""
    state = {**new_state(), **{key: old[key] for key in ("statuses", "repo", "collected_at")}}
    docs = {archive.FORMAT: {"version": VERSION}}
    for path, doc in effective(old)[0].items():
        if archive.SOURCE.fullmatch(path):
            docs[path] = doc
        elif match := archive.DAILY.fullmatch(path):
            if int(match[2]) >= base.START_DAY:
                docs[path] = {**doc, "rows": [[*row, 0, 0, 0] for row in doc["rows"]]}
        elif archive.MODEL.fullmatch(path):
            # Only the day of these observations was kept, so each counts from the start of its day.
            docs[path] = {**prices.model_doc(doc["provider"], doc["model"]), "verified": doc["verified"],
                          "verified_at": doc["verified_at"], "history": [
                              {"at": epoch(entry["effective_day"]), "source": prices.URLS[doc["provider"]],
                               "rates": entry["rates"], "over": 0} for entry in doc["history"]]}
    if len(docs) > 1:
        archive.validate(docs)
        stage(state, docs)
    return state


def load(data_dir):
    for path, prepare in ((state_path(data_dir), saved_state), (earlier_state_path(data_dir), import_state)):
        try:
            return prepare(read_json(path, STATE_BYTES))
        except FileNotFoundError:
            pass
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("The usage cache is unreadable") from error
    return new_state()


_CACHED = {}


def load_view(data_dir):
    """load() for read-only dashboard requests, parsed again only when the atomic file was replaced."""
    path = state_path(data_dir)
    try:
        info = path.stat()
    except FileNotFoundError:
        return load(data_dir)
    mark = info.st_ino, info.st_mtime_ns, info.st_size
    held = _CACHED.get(path)
    if held is None or held[0] != mark:
        _CACHED.clear()
        held = _CACHED[path] = mark, load(data_dir)
    return held[1]


def save(data_dir, state):
    require(len(encode(state)) <= STATE_BYTES)
    atomic(state_path(data_dir), state)
    earlier_state_path(data_dir).unlink(missing_ok=True)


@contextmanager
def writer(data_dir, *, wait=False):
    path = state_path(data_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (path.parent / "sync.lock").open("a") as lock:
        # CLI and scheduler share a cache. Readers always see one complete atomic file.
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield load(data_dir)


def pull_ssh(alias, checkpoint, days=()):
    """One snapshot over a separately provisioned, pinned SSH endpoint with a forced export command.

    An installation from before minute detail refuses the current request, and is then asked in its own protocol.
    No instance path or shell fragment is accepted from a VM."""
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "Compression=yes",
           "-o", "StrictHostKeyChecking=yes", "-o", "ClearAllForwardings=yes",
           "-o", "ForwardAgent=no", "-o", "PermitLocalCommand=no", "-o", "ControlMaster=no", "-o", "ControlPath=none",
           alias]
    try:
        raw = archive.bounded([*ssh, "usage-export-v3", str(checkpoint), *map(str, days)], seconds=PULL_SECONDS)
    except archive.CommandFailed as error:
        if error.status != REFUSED:
            raise
        raw = archive.bounded([*ssh, "usage-export-v2", str(checkpoint)], seconds=PULL_SECONDS)
    return decode(raw, WIRE_BYTES)


def bounded_ask(ask):
    """One checked reply: (daily totals document, day digests, minutes)."""
    def asked(checkpoint, days):
        result = ask(checkpoint, days)
        require(len(encode(result)) <= WIRE_BYTES)
        result = accept(result)
        require(result[0]["checkpoint"] == checkpoint)
        return result
    return asked


def source_capture(ask, checkpoint, held, now, stop):
    """Collect one source: ((document, digests), new minute days, status).

    The first reply names every day's minute digest. Days that differ from what Main holds, such as the first
    collection and late corrections, are then asked for, newest first, within a time limit. The rest follow next time."""
    try:
        deadline = min(stop, time.monotonic() + SOURCE_SECONDS)
        if time.monotonic() > stop:
            raise TimeoutError
        doc, digests, minutes = ask(checkpoint, (day(now),))
        for _ in range(MAX_REPLIES):
            wanted = [when for when, digest in sorted((digests or {}).items(), reverse=True)
                      if digest != held.get(when) and when not in minutes]
            if not wanted or time.monotonic() > deadline:
                break
            try:
                latest, digests, more = ask(checkpoint, wanted)
            except (OSError, sqlite3.Error):
                break  # keep the complete first reply
            require(digests is not None and ownership(latest) == ownership(doc))
            doc = latest
            # A day can grow between two replies. Only minutes that match the last daily totals are kept.
            minutes = {when: entries for when, entries in {**minutes, **more}.items()
                       if detail_digest(entries) == digests.get(when)}
            if not more:
                break
        return (doc, digests), minutes, "ok"
    except (ValueError, KeyError, RecursionError):
        return None, {}, "invalid"
    except (OSError, sqlite3.Error):
        return None, {}, "offline"


def furthest_copy(capture, ssh_ask, first, copies, stop):
    """One capture of an installation that can be reached in several ways, such as over SSH and through its machine.

    The copy whose history goes furthest is read, so an installation that moved is followed. Every other copy must be an
    earlier state of it. Copies that went separate ways are ambiguous, as two sources with one identity are."""
    found, _, _ = first
    lead = max(copies, key=lambda copy: copy.watermark)
    ends = {(copy.watermark, copy.tail) for copy in copies}
    if found:
        ends.add((found[0]["event_watermark"], found[0]["event_tail"]))
    ask = ssh_ask
    if not found or found[1] is None or found[0]["event_watermark"] < lead.watermark:
        ask = bounded_ask(lead.ask)
        first = capture(ask)
        if not first[0]:
            return first
        if first[0][0]["instance_id"] != lead.instance_id:
            return None, {}, "invalid"
    doc = first[0][0]
    try:
        for watermark, tail in ends - {(doc["event_watermark"], doc["event_tail"])}:
            if time.monotonic() > stop:
                raise TimeoutError
            if watermark and (watermark > doc["event_watermark"] or ask(watermark, ())[0]["checkpoint_tail"] != tail):
                return None, {}, "ambiguous"
    except (ValueError, KeyError, RecursionError):
        return None, {}, "invalid"
    except (OSError, sqlite3.Error):
        return None, {}, "offline"
    return first


def effective(state):
    base, pending = state["base"], state["pending"]
    conflicts = [path for path, item in pending.items()
                 if archive.digest(base.get(path)) != item["base"] and base.get(path) != item["value"]]
    if conflicts:
        # A source manifest and its day documents form one consistent view.
        return base, sorted(conflicts)
    return {**base, **{path: item["value"] for path, item in pending.items()}}, []


def stage(state, values):
    for path, value in values.items():
        if state["base"].get(path) == value:
            state["pending"].pop(path, None)
        else:
            state["pending"][path] = {"base": archive.digest(state["base"].get(path)), "value": value}


def reconcile(state, remote):
    require(state["base"].keys() <= remote.keys())
    state["base"] = remote
    for path in list(state["pending"]):
        if remote.get(path) == state["pending"][path]["value"]:
            del state["pending"][path]


def docs_for(slot, machine, result, current, now, past_days):
    """The archive documents of one accepted snapshot: daily totals and source metadata only."""
    ids = {entry[0]: entry for entry in result["ids"]}
    by_day = defaultdict(list)
    for row in result["rows"]:
        by_day[row[0]].append(row)
    docs = {archive.FORMAT: {"version": VERSION}}
    for when, values in by_day.items():
        used = {key for row in values for key in row[1:3]} - {0}
        docs[f"days/{slot}/{when}.json"] = {"rows": values, "ids": [ids[key] for key in sorted(used)]}
    # An empty or trimmed source does not erase days already captured. Keep their
    # totals and report a coverage gap. Likewise, keep a previously seen helper lineage.
    meta = {field: result[field] for field in SOURCE_FIELDS}
    if current and not meta["counter_lineage"]:
        meta["counter_lineage"] = current["counter_lineage"]
        meta["counter_revision"] = current["counter_revision"]
    old_ids = {entry[0]: entry for entry in current["ids"]} if current else {}
    meta.update(machine_id=machine, observed_at=current["observed_at"] if current else now,
                retained_gap=bool(past_days - by_day.keys()) or bool(current and current["counter_lineage"]
                                                                   and not result["counter_lineage"]),
                ids=[ids.get(key) or old_ids[key] for key in sorted(source_ids(meta))])
    if meta != current:
        meta["observed_at"] = now
    docs[f"sources/{slot}.json"] = meta
    return docs


def ownership(doc):
    return [(name, doc[field]) for name, field in (("instance", "instance_id"), ("history", "lineage"),
                                                   ("helper", "counter_lineage")) if doc[field]]


def collect(state, config, data_dir, pull, now, listings=None):
    stop = time.monotonic() + COLLECT_SECONDS
    current, conflicts = effective(state)
    owners = defaultdict(set)
    history = {}
    past = defaultdict(set)
    known = {}
    for path, doc in current.items():
        if match := archive.SOURCE.fullmatch(path):
            slot = int(match[1])
            history[slot] = doc
            for key in ownership(doc):
                owners[key].add(slot)
        if match := archive.DAILY.fullmatch(path):
            past[int(match[1])].add(int(match[2]))
        for entry in doc.get("ids", []):
            known[entry[0]] = tuple(entry[1:])
    directory = fleet.load(data_dir)
    found = None
    if listings:
        try:
            found = listings(data_dir, directory, stop)
        except ERRORS:
            log.warning("The machine list could not be read for usage collection")
            found = fleet.unanswered(directory)
    sources = fleet.substituted(config.sources, directory)

    def asker(src):
        if src.ssh:
            return bounded_ask(lambda checkpoint, days: pull(src.ssh, checkpoint, days))
        return lambda checkpoint, days: accept(export(data_dir, checkpoint, days, now=now, budget=2**40))

    def capture(slot, ask):
        return source_capture(ask, history.get(slot, {}).get("event_watermark", 0), held.get(slot, {}), now, stop)

    held = stored_digests(data_dir, [src.slot for src in sources])
    with ThreadPoolExecutor(max_workers=fleet.MAX_SOURCES) as executor:
        captures = dict(zip(sources, executor.map(lambda src: capture(src.slot, asker(src)), sources)))
    automatic = set()
    if found is not None:
        sources, captures = follow_fleet(data_dir, directory, found, sources, captures, history, now, capture, asker, held, stop)
        automatic = {src.slot for src in sources} - {src.slot for src in fleet.substituted(config.sources, directory)}
    newcomers = automatic - history.keys()
    for src, (taken, _, _) in captures.items():
        if taken:
            for key in ownership(taken[0]):
                owners[key].add(src.slot)
    ambiguous = set()
    for slots in owners.values():
        if len(slots) > 1:
            # An automatic addition never blocks the one installation that is already established.
            settled = slots - newcomers
            ambiguous |= slots - settled if len(settled) == 1 else slots
    room = STATE_BYTES * 3 // 4 - len(encode(state)) if automatic else 0
    statuses, updates, accepted = {}, {}, {}
    for src, (taken, minutes, status) in captures.items():
        slot = src.slot
        old = history.get(slot)
        doc, digests = taken or (None, None)
        if slot in ambiguous:
            status = "ambiguous"
        elif doc and old and (doc["instance_id"] != old["instance_id"] or doc["lineage"] != old["lineage"]
                              or (doc["counter_lineage"] and old["counter_lineage"]
                                  and doc["counter_lineage"] != old["counter_lineage"])):
            status = "ambiguous"
        elif doc and old and (doc["event_watermark"] < old["event_watermark"]
                              or doc["counter_revision"] < old["counter_revision"]):
            status = "regressed"
        elif doc and old and old["event_tail"] and doc["checkpoint_tail"] != old["event_tail"]:
            status = "ambiguous"
        elif doc and conflicts:
            status = "archive_conflict"
        elif doc:
            try:
                merge_witnesses(known, {entry[0]: tuple(entry[1:]) for entry in doc["ids"]})
                changed = docs_for(slot, src.machine, doc, old, now, past[slot])
                if changed[f"sources/{slot}.json"]["retained_gap"]:
                    # A trimmed/replaced history can also contain incomplete days.
                    # Preserve any prior overlapping days until the retained gap is resolved.
                    changed = {path: value for path, value in changed.items()
                               if not archive.DAILY.fullmatch(path) or path not in current}
                    status = "retained_gap"
                if slot in automatic:
                    size = sum(len(encode(value)) for path, value in changed.items() if value != current.get(path))
                    if size > room:
                        status = "storage_full"
                    else:
                        room -= size
                if status != "storage_full":
                    updates.update(changed)
                    accepted[slot] = changed, digests, minutes
            except (KeyError, ValueError):
                status = "ambiguous"
        previous = state["statuses"].get(str(slot), {})
        statuses[str(slot)] = {"state": status, "checked_at": now,
                               "last_ok": now if status == "ok" else previous.get("last_ok", 0)}
    store_minutes(state, data_dir, accepted, now)
    state.update(statuses=statuses, collected_at=now)
    stage(state, updates)


def follow_fleet(data_dir, directory, found, sources, captures, history, now, capture, asker, held, stop):
    """Add what the machines list to the configured captures: (sources, {source: capture}), each installation once."""
    owned = {doc["instance_id"]: slot for slot, doc in history.items()}
    known = {int(key): record["slot"] for key, record in directory["known"].items()}
    configured = {src.slot for src in sources}
    for src, (taken, _, _) in captures.items():
        if taken:
            slot = owned.setdefault(taken[0]["instance_id"], known.get(taken[0]["instance_id"], src.slot))
            if src.ssh and slot != src.slot and src.slot not in history and slot not in configured and slot in known.values():
                directory["aliases"][f"{src.slot}:{src.ssh}"] = slot
    # A source that turned out to be a known installation is collected under that slot from the next time on.
    captures = {src: taken for src, taken in captures.items() if f"{src.slot}:{src.ssh}" not in directory["aliases"]}
    sources = tuple(captures)
    numbers = {**{slot: doc["machine_id"] for slot, doc in history.items()}, **{src.slot: src.machine for src in sources}}
    plan = fleet.Enrollment(directory, found, sources, owned, numbers, now)
    fleet.save(data_dir, directory)  # before anything is stored under a new slot
    added = [Source(slot, number) for slot, (number, _) in sorted(plan.added.items())]
    held.update(stored_digests(data_dir, [src.slot for src in added]))

    def settle(src):
        first = captures.get(src) or (None, {}, plan.added[src.slot][1] if src.slot in plan.added else "offline")
        copies = plan.copies.get(src.slot)
        return furthest_copy(lambda ask: capture(src.slot, ask), asker(src), first, copies, stop) if copies else first

    everything = (*sources, *added)
    with ThreadPoolExecutor(max_workers=fleet.MAX_SOURCES) as executor:
        return everything, dict(zip(everything, executor.map(settle, everything)))


def stored_digests(data_dir, slots):
    try:
        with detail.writing(data_dir) as conn:
            return {slot: detail.digests(conn, slot) for slot in slots}
    except (OSError, sqlite3.Error):
        return {}


def store_minutes(state, data_dir, accepted, now):
    """Keep the accepted minutes on Main, and the digests that say which stored days match the daily totals."""
    floor = detail_floor(now)
    try:
        with detail.writing(data_dir) as conn:
            for slot, (_, digests, minutes) in accepted.items():
                for when, entries in minutes.items():
                    detail.replace(conn, slot, when, digests[when], entries)
            detail.prune(conn, floor)
    except (OSError, sqlite3.Error) as error:
        # Daily totals never wait for minute detail. A damaged store is replaced and filled again from the sources.
        if isinstance(error, sqlite3.DatabaseError) and not isinstance(error, sqlite3.OperationalError):
            detail.path_of(data_dir).unlink(missing_ok=True)
    for slot, (changed, digests, _) in accepted.items():
        entry = state["detail"].setdefault(str(slot), {})
        entry["protocol"] = DAILY_ONLY if digests is None else VERSION
        days = {when: digest for when, digest in entry.get("days", {}).items() if int(when) >= floor}
        for path in changed:
            if (match := archive.DAILY.fullmatch(path)) and int(match[2]) >= floor:
                # An empty digest: everything on this day is of unknown time.
                days[match[2]] = "" if digests is None else digests.get(int(match[2]), "")
        entry["days"] = {} if digests is None else days


def refresh_prices(state, seen, known, names, fetch, now):
    """Update the staged model documents. `known` and `names` are the witnesses and any names of the seen IDs."""
    current, conflicts = effective(state)
    if conflicts:
        return
    docs = {int(match[1]): doc for path, doc in current.items() if (match := archive.MODEL.fullmatch(path))}
    for key, (provider, name) in names.items():
        if provider in prices.URLS and re.fullmatch(prices.MODEL_PATTERNS[provider], name):
            if known.get(key) == model_witness(provider, name)[1]:
                docs.setdefault(key, prices.model_doc(provider, name))
    # Public fetches are fixed per provider, never interpolated with a seen ID or name.
    due = [provider for provider in prices.URLS
           if (seen or docs) and check_due(state["pricing"].get(provider, {}), seen, now)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pages = list(pool.map(lambda provider: price_capture(provider, fetch), due))
    for provider, page in zip(due, pages):
        check = state["pricing"].setdefault(provider, {"checked_at": 0, "skipped": {}, "seen": []})
        table, by_ai = with_answer(page, check)
        check.update(attempted_at=now, error="" if table else page.error, app=app_version(), page=page.digest)
        check.pop("recheck", None)
        if check["error"]:
            log.warning("Usage price check failed for %s: %s", provider, page.error)
        if table:
            found, skipped = table
            check.update(checked_at=now, skipped=skipped, seen=sorted(seen))
            apply_table(docs, provider, found, skipped, seen, known, now, check, by_ai)
            note_new_models(check, provider, found, skipped, now)
        else:
            for key, doc in docs.items():
                if doc["provider"] == provider and doc["verified"]:
                    docs[key] = {**doc, "verified": False}
        request_reading(check, provider, page, table, docs, seen)
    stage(state, {f"models/{key}.json": doc for key, doc in docs.items()})


@cache
def app_version():
    """The running version. An update may read a page that the previous version could not, or read more of it."""
    from .self_update import version_info  # not needed by the read-only exports
    return version_info()["commit"]


def check_due(check, seen, now):
    if check.get("app") != app_version() or check.get("recheck"):  # an AI has answered for the page
        return True
    if check.get("error"):
        # A failed provider alone is tried again soon, at most twice an hour.
        return now - check["attempted_at"] >= RETRY
    return day(check.get("checked_at", 0)) != day(now) or not seen.issubset(check["seen"])


def price_capture(provider, fetch):
    """The page as read by the script. Its error is a specific reason that is safe to show."""
    try:
        return prices.read_page(provider, fetch(provider))
    except prices.PageError as error:
        return prices.Page(None, str(error), "", "")
    except OSError:
        return prices.Page(None, "could not connect", "", "")
    except ERRORS:
        return prices.Page(None, "table not recognised: unexpected values", "", "")


def with_answer(page, check):
    """(table or None, names taken from an AI's answer). The answer for exactly this content fills only what the script
    could not read."""
    held = check.get("ai", {})
    answer = held.get("prices", {}) if page.digest and held.get("hash") == page.digest else {}
    if not answer:
        return page.table, set()
    found, skipped = page.table or ({}, {})
    taken = {name: prices.Price(*price) for name, price in answer.items() if not page.table or name in skipped}
    return ({**found, **taken}, {name: why for name, why in skipped.items() if name not in taken}), set(taken)


def request_reading(check, provider, page, table, docs, seen):
    """Leave the section for the application's one AI attempt when the script cannot read it, or cannot read a used model.

    Each content gets one attempt, whatever its result."""
    check.pop("reading", None)
    tried = check.get("ai", {})
    if not page.text or tried.get("hash") == page.digest and tried["attempted"]:
        return
    if table and not any(doc["provider"] == provider and key in seen and
                         {doc["model"], prices.undated(provider, doc["model"])} & table[1].keys()
                         for key, doc in docs.items()):
        return
    if len(page.text) > READING_CHARS:
        check["ai"] = answer_entry(page.digest, error="pricing section too long for AI")
    else:
        check["reading"] = {"hash": page.digest, "text": page.text}


def answer_entry(digest, found=None, error="", attempted=True):
    return {"hash": digest, "prices": {name: list(price) for name, price in (found or {}).items()}, "error": error,
            "attempted": attempted}


def note(check, kind, now, **facts):
    """News for the owner's next notice: validated model names and numbers only."""
    check["news"] = [*check.get("news", []), {"kind": kind, "at": now, **facts}][-MAX_NEWS:]


def note_new_models(check, provider, found, skipped, now):
    """The first table is the silent baseline. A new row without a readable price waits until it has one."""
    if "listed" not in check:
        check["listed"] = sorted(found.keys() | skipped.keys())
        return
    for name in sorted(found.keys() - set(check["listed"])):
        note(check, "new", now, provider=provider, model=name, price=list(found[name]))
    check["listed"] = sorted(found.keys() | set(check["listed"]))


def apply_table(docs, provider, found, skipped, seen, known, now, check, by_ai=()):
    wanted = seen | docs.keys()
    for name in found:
        key, witness = model_witness(provider, name)
        if key in wanted and known.get(key, witness) == witness:
            docs.setdefault(key, prices.model_doc(provider, name))
    for key, name in dated_names(provider, found, {key: known[key] for key in seen - docs.keys() if key in known}, now):
        docs[key] = prices.model_doc(provider, name)
    held = check.setdefault("held", {})
    for entry in held.values():
        entry["open"] = False
    for key, doc in docs.items():
        if doc["provider"] != provider:
            continue
        name = doc["model"]
        base_name = "" if name in found or name in skipped else prices.undated(provider, name)
        price = found.get(base_name or name)
        if price and prices.jumps(doc, price, now):
            if held.get(name, {}).get("price") != list(price):
                last = (doc["history"] or doc["corrections"])[-1]
                held[name] = {"price": list(price), "since": now}
                note(check, "held", now, model=name, old=[last["rates"], last["over"]], price=list(price))
            held[name]["open"] = True
            price = None
        if price:
            docs[key] = updated = prices.record(doc, price, now, base_name, (base_name or name) in by_ai)
            if key in seen and doc["history"] and len(updated["history"]) > len(doc["history"]):
                last = doc["history"][-1]
                note(check, "changed", now, model=name, old=[last["rates"], last["over"]], price=list(price))
        elif doc["verified"]:
            docs[key] = {**doc, "verified": False}


def dated_names(provider, found, unknown, now):
    """Recognize numeric IDs as dated releases of the page's own models, by their exact full witness.

    Installations send numbers instead of names, so the possible release dates are tried for each official name."""
    if unknown:
        dates = [time.strftime(prices.DATE_FORMATS[provider], time.gmtime(now + 86400 * offset))
                 for offset in range(-DATED_DAYS, 2)]
        for base_name in found:
            for text in dates:
                key, digest = dated_witness(provider, f"{base_name}-{text}")
                if key in unknown and unknown[key] == witness_parts(digest):
                    yield key, f"{base_name}-{text}"


def seen_models(files):
    days = [doc for path, doc in files.items() if archive.DAILY.fullmatch(path)]
    seen = {row[2] for doc in days for row in doc["rows"]} - {0}
    return seen, {item[0]: tuple(item[1:]) for doc in days for item in doc["ids"] if item[0] in seen}


def own_models(capture):
    keys = set(capture.totals.models)
    return keys, {key: witness_parts(capture.totals.ids[key]) for key in keys}, capture.totals.models


def tidy(data_dir, now):
    """Complete and bound the installation's own ledger. A busy or damaged ledger never stops collection or prices."""
    for work, failure in ((recover, "Usage details could not be recovered from session logs"),
                          (maintain, "Local usage ledger maintenance failed")):
        try:
            work(data_dir, now)
        except (*ERRORS, KeyError, TypeError):
            log.warning(failure)


def local_capture(data_dir):
    try:
        return Capture(data_dir)
    except (*ERRORS, KeyError, TypeError):
        return None


def refresh(data_dir, *, fetch=prices.fetch, now=None):
    """The periodic work of an installation that collects from nobody: its own ledger and its own price list."""
    now = int(time.time()) if now is None else now
    tidy(data_dir, now)
    with writer(data_dir) as state:
        if capture := local_capture(data_dir):
            refresh_prices(state, *own_models(capture), fetch, now)
            save(data_dir, state)
        return state


def cycle(data_dir, config, *, pull=pull_ssh, fetch=prices.fetch, remote=None, now=None, listings=None):
    """One collection on Main. `listings` asks the machines on its list; without it only configured sources are read."""
    now = int(time.time()) if now is None else now
    today = day(now)
    tidy(data_dir, now)
    with writer(data_dir) as state:
        require(not state["repo"] or not config.repo or state["repo"] == config.repo)
        if config.repo:
            state["repo"] = config.repo
        if config.repo and remote is None:
            remote = archive.Archive(config.repo)
        read_due = remote is not None and state["archive_day"] != today
        publish_due = remote is not None and config.publish and state["publish_day"] != today
        if read_due or publish_due:
            try:
                reconcile(state, remote.transact())
                state["archive_error"] = ""
                state["archive_day"] = today
            except ERRORS:
                state["archive_error"] = "unavailable"
        collect(state, config, data_dir, pull, now, listings)
        # Checkpoint the accepted data before any price or publication operation.
        save(data_dir, state)
        seen, known = seen_models(effective(state)[0])
        names = {model_witness(*pair)[0]: pair for pair in config.catalog}
        if capture := local_capture(data_dir):
            names.update(capture.totals.models)
        refresh_prices(state, seen, known, names, fetch, now)
        save(data_dir, state)
        if publish_due and not state["archive_error"]:
            try:
                def publish(current):
                    reconcile(state, current)
                    desired, conflicts = effective(state)
                    if conflicts:
                        raise ValueError("Unseen archive changes conflict with staged usage")
                    return desired

                reconcile(state, remote.transact(publish))
                state["publish_day"] = today
            except ERRORS:
                state["archive_error"] = "conflict" if effective(state)[1] else "unavailable"
            save(data_dir, state)
        return state


def correct_price(data_dir, provider, name, price, start, until, reason, *, now=None):
    """Append a price correction to this installation's list. Estimates follow, since tokens are stored without prices."""
    now = int(time.time()) if now is None else now
    require(provider in prices.URLS and re.fullmatch(prices.MODEL_PATTERNS[provider], name))
    key, _ = model_witness(provider, name)
    path = f"models/{key}.json"
    with writer(data_dir, wait=True) as state:
        current, conflicts = effective(state)
        require(not conflicts)
        doc = prices.correct(current.get(path) or prices.model_doc(provider, name), price, start, until, reason, now)
        prices.validate_model(doc, key)
        stage(state, {path: doc})
        save(data_dir, state)
    return doc


def take_reading(data_dir, provider, digest):
    """The section an AI may read now, or nothing. The attempt is spent before the call, so no failure can repeat it."""
    with writer(data_dir, wait=True) as state:
        check = state["pricing"].get(provider, {})
        if check.get("reading", {}).get("hash") != digest:
            return ""
        text = check.pop("reading")["text"]
        check["ai"] = answer_entry(digest, error="AI read was interrupted")
        save(data_dir, state)
        return text


def drop_reading(data_dir, provider, digest):
    """No AI could be asked. The attempt is not spent: the next check of the page offers it again."""
    with writer(data_dir, wait=True) as state:
        check = state["pricing"].get(provider, {})
        if check.get("reading", {}).get("hash") == digest:
            del check["reading"]
            check["ai"] = answer_entry(digest, error="no AI model available", attempted=False)
            save(data_dir, state)


def save_answer(data_dir, provider, digest, found, error, *, now=None):
    """Keep the verified answer with its page content. The next check applies it if the page still says the same."""
    with writer(data_dir, wait=True) as state:
        check = state["pricing"].get(provider, {})
        if check.get("ai", {}).get("hash") == digest:
            check["ai"] = answer_entry(digest, found, error)
            check["recheck"] = bool(found)
            note(check, "read", int(time.time()) if now is None else now, provider=provider, ok=bool(found))
            save(data_dir, state)


def price_work(data_dir):
    """({provider: hash of a section waiting for AI}, all news). The news waits while an answer is still to be applied."""
    checks = load_view(data_dir)["pricing"]
    waiting = {provider: check["reading"]["hash"] for provider, check in checks.items() if check.get("reading")}
    if waiting or any(check.get("recheck") for check in checks.values()):
        return waiting, []
    return waiting, [item for provider in prices.URLS for item in checks.get(provider, {}).get("news", [])]


def clear_news(data_dir, told):
    with writer(data_dir, wait=True) as state:
        for check in state["pricing"].values():
            if "news" in check:
                check["news"] = [item for item in check["news"] if item not in told]
        save(data_dir, state)


def restore(data_dir, files, *, repo=""):
    archive.validate(files)
    with writer(data_dir) as state:
        require(not state["repo"] or state["repo"] == repo)
        reconcile(state, files)
        state.update(repo=repo, archive_error="")
        save(data_dir, state)


def price_docs(files):
    return {int(match[1]): doc for path, doc in files.items() if (match := archive.MODEL.fullmatch(path))}


def evidence_of(models, entries):
    evidence = prices.Evidence({key: doc["provider"] for key, doc in models.items()})
    for (_, _, model, worker, band), values in entries:
        evidence.add(model, worker, band, values)
    return evidence


class Combined:
    """One consistent reading of Main's cache, for any number of reports."""

    def __init__(self, data_dir, config, now, names=None):
        self.now, self.state = now, load_view(data_dir)
        self.files, self.conflicts = effective(self.state)
        self.models, self.sources, self.days, known = price_docs(self.files), {}, [], {}
        for path, doc in self.files.items():
            if match := archive.SOURCE.fullmatch(path):
                self.sources[int(match[1])] = {key: doc[key] for key in
                                               ("instance_id", "machine_id", "observed_at", "retained_gap")}
            elif match := archive.DAILY.fullmatch(path):
                self.days.append((int(match[1]), int(match[2]), doc["rows"]))
                known.update((item[0], tuple(item[1:])) for item in doc["ids"])
        self.models = {key: doc for key, doc in self.models.items()
                       if known.get(key) == model_witness(doc["provider"], doc["model"])[1]}
        self.days.sort(key=lambda item: item[:2])
        directory = fleet.load(data_dir)
        configured = fleet.substituted(config.sources, directory)
        self.active = {**fleet.active_slots(directory), **{src.slot: src.machine for src in configured}}
        self.describe_sources()
        self.fleet = fleet.Described(directory, self.sources, configured, names)
        self.partial |= self.fleet.missing()
        # An archive conflict shows the published totals, which the minutes were not checked against.
        self.expected = {} if self.conflicts else {
            (int(slot), int(when)): digest for slot, entry in self.state["detail"].items()
            for when, digest in entry["days"].items()}
        self.reader = detail.Reader(data_dir, self.expected)
        self.evidence = evidence_of(self.models, (from_row(row) for _, _, rows in self.days for row in rows))

    def describe_sources(self):
        for slot in sorted(self.active.keys() | self.sources.keys()):
            saved = self.state["statuses"].get(str(slot), {})
            meta = self.sources.setdefault(slot, {"instance_id": None, "machine_id": self.active.get(slot), "observed_at": 0,
                                                  "retained_gap": False})
            last_ok = saved.get("last_ok") or meta["observed_at"]
            status = saved.get("state", "cached" if meta["instance_id"] else "pending")
            if slot not in self.active:
                status = "archived"
            protocol = self.state["detail"].get(str(slot), {}).get("protocol")
            meta.update(slot=slot, status=status, last_ok=last_ok, stale=status != "ok" or self.now - last_ok >= STALE,
                        protocol=protocol, detail={VERSION: "minute", DAILY_ONLY: "daily"}.get(protocol),
                        needs_update=protocol == DAILY_ONLY,
                        note="daily only, needs update" if protocol == DAILY_ONLY else None)
        self.partial = not self.files or bool(self.conflicts) or any(self.sources[slot]["stale"] for slot in self.active)

    def installations(self, own_projects):
        used = defaultdict(set)
        for slot, _, rows in self.days:
            used[slot].update(row[1] for row in rows)
        return self.fleet.rows(used, own_projects)

    def report(self, span):
        report = Report(span, self.models, self.now, self.evidence)
        for slot, when, rows in self.days:
            if span.holds(when):
                daily = {key[1:]: values for key, values in map(from_row, rows)}
                reason = DAILY_SOURCE if self.sources[slot]["needs_update"] else NOT_COLLECTED
                report.add_day(slot, when, daily, self.reader, reason)
        return report

    def described(self):
        return [self.sources[key] for key in sorted(self.sources)]

    def last_complete(self):
        """The time up to which every configured source was read."""
        return min((self.sources[slot]["last_ok"] for slot in self.active), default=0)

    def close(self):
        self.reader.close()


class Local:
    """One reading of this installation's own records, for any number of reports."""

    conflicts, partial = (), False

    def __init__(self, data_dir, config, now):
        self.now, local = now, config.sources[0]
        self.data_dir, self.capture = data_dir, (capture := Capture(data_dir))
        self.slot, self.state = local.slot, load_view(data_dir)
        self.models, self.names = price_docs(effective(self.state)[0]), capture.totals.models
        self.days = defaultdict(dict)
        daily = capture.daily()
        self.evidence = evidence_of(self.models, daily.items())
        for key, values in daily.items():
            self.days[key[0]][key[1:]] = tuple(values)
        self.sources = {self.slot: {
            "slot": self.slot, "instance_id": capture.source["instance_id"], "machine_id": local.machine, "observed_at": now,
            "last_ok": now, "status": "ok", "stale": False, "protocol": VERSION, "detail": "minute", "needs_update": False,
            "note": None}}

    def report(self, span):
        report = Report(span, self.models, self.now, self.evidence)
        for when, daily in self.days.items():
            report.add_day(self.slot, when, daily, self)
        return report

    def sums(self, _, when):
        if when < detail_floor(self.now):
            return None
        if when >= self.capture.settled:
            return {key[1:]: values for key, values in day_sums(self.capture.detail.get(when, [])).items()}
        return {key[1:]: values for key, values in self.capture.ledger.sums.items() if key[0] == when}

    def minutes(self, _, low, high, size):
        if low // 10000 < self.capture.settled:
            return ledger.minutes(self.data_dir, low, high, size)
        return [(key, values) for key, values in self.capture.detail.get(low // 10000, []) if low <= key[0] < high]

    def described(self):
        return list(self.sources.values())

    def installation(self, projects):
        source = self.sources[self.slot]
        used = {project for daily in self.days.values() for project, *_ in daily}
        return fleet.own_row(source, used, projects)

    def last_complete(self):
        return self.now

    def close(self):
        pass


def own_projects(data_dir):
    """This installation's current project names by numeric ID, or None when its database cannot be read."""
    pairs = peer.look(data_dir).get("projects")
    return None if pairs is None else {str(key): name for key, name in pairs}


def combined_view(data_dir, config, start=None, end=None, now=None, names=None, **chosen):
    """`names` are the owner's display names from read_names()."""
    now = int(time.time()) if now is None else now
    span = Range(start, end, **chosen, now=now)
    with closing(Combined(data_dir, config, now, names)) as main:
        state, rows = main.state, main.installations(own_projects(data_dir))
        return view(main.report(span), main.described(), main.models, state["pricing"], partial=main.partial,
                    collected_at=state["collected_at"],
                    archive_status="conflict" if main.conflicts else state["archive_error"],
                    archive_read_day=state["archive_day"] or None, archive_publish_day=state["publish_day"] or None,
                    pending_documents=len(state["pending"]),
                    archive_configured=bool(config.repo), archive_publish_enabled=config.publish) | {
                        "installations": rows, "names": main.fleet.labels(rows)}


def local_view(data_dir, config, start=None, end=None, now=None, **chosen):
    now = int(time.time()) if now is None else now
    span = Range(start, end, **chosen, now=now)
    local = Local(data_dir, config, now)
    return view(local.report(span), local.described(), local.models, local.state["pricing"], partial=False,
                names=local.names) | {"installations": [local.installation(own_projects(data_dir))]}


def weekly(data_dir, config, views, *, combined, now=None):
    now = int(time.time()) if now is None else now
    with closing((Combined if combined else Local)(data_dir, config, now)) as source:
        return weekly_view(data_dir, source, views, now, "combined" if combined else "local")
