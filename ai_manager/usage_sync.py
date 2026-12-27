"""Main's durable staging, read-only collection and offline dashboard data."""

import fcntl
import re
import sqlite3
import tarfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import usage_archive as archive
from . import usage_prices as prices
from .usage_protocol import (
    MAX_ID,
    SOURCE_FIELDS,
    STATE_BYTES,
    VERSION,
    WIRE_BYTES,
    array,
    decode,
    encode,
    fields,
    merge_witnesses,
    model_witness,
    number,
    require,
    snapshot,
    source_ids,
)
from .usage_summary import COLUMNS, WORKER_TYPES, atomic, build_summary, date_key, day

INTERVAL = 15 * 60
STALE = INTERVAL * 3
CONFIG_ENV = "AI_MANAGER_USAGE_CONFIG"
NAME_KEY = re.compile(r"[1-9][0-9]{0,15}")
NAME_LENGTH = 60
SSH_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
ERRORS = (OSError, ValueError, sqlite3.Error, RecursionError, tarfile.TarError)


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
    return Path(data_dir) / "usage" / "main-v2.json"


def load(data_dir):
    try:
        return read_json(state_path(data_dir), STATE_BYTES)
    except FileNotFoundError:
        return {"base": {}, "pending": {}, "statuses": {}, "repo": "", "archive_error": "",
                "archive_day": 0, "publish_day": 0, "pricing_day": 0, "pricing_seen": [], "collected_at": 0}


def save(data_dir, state):
    require(len(encode(state)) <= STATE_BYTES)
    atomic(state_path(data_dir), state)


@contextmanager
def writer(data_dir):
    path = state_path(data_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (path.parent / "sync.lock").open("a") as lock:
        # CLI and scheduler share a cache. Readers always see one complete atomic file.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield load(data_dir)


def pull_ssh(alias, checkpoint):
    # These aliases point to separately provisioned, pinned SSH endpoints with a forced
    # export command. No instance path or shell fragment is accepted from a VM.
    raw = archive.bounded(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                           "-o", "StrictHostKeyChecking=yes", "-o", "ClearAllForwardings=yes",
                           "-o", "ForwardAgent=no", "-o", "PermitLocalCommand=no", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                           alias, "usage-export-v2", str(checkpoint)], seconds=17)
    return decode(raw, WIRE_BYTES)


def source_capture(data_dir, src, pull, checkpoint):
    try:
        result = (pull(src.ssh, checkpoint) if src.ssh
                  else build_summary(data_dir, None, None, checkpoint=checkpoint)[0])
        require(len(encode(result)) <= WIRE_BYTES)
        snapshot(result)
        require(result["checkpoint"] == checkpoint)
        return result, "ok"
    except (ValueError, RecursionError):
        return None, "invalid"
    except (OSError, sqlite3.Error):
        return None, "offline"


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


def collect(state, config, data_dir, pull, now):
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
    def capture(src):
        checkpoint = history.get(src.slot, {}).get("event_watermark", 0)
        return source_capture(data_dir, src, pull, checkpoint)

    with ThreadPoolExecutor(max_workers=8) as executor:
        captures = list(executor.map(capture, config.sources))
    for src, (doc, _) in zip(config.sources, captures):
        if doc:
            for key in ownership(doc):
                owners[key].add(src.slot)
    ambiguous = {slot for slots in owners.values() if len(slots) > 1 for slot in slots}
    statuses = {}
    updates = {}
    for src, (doc, status) in zip(config.sources, captures):
        slot = src.slot
        old = history.get(slot)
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
                merge_witnesses(known, snapshot(doc))
                changed = docs_for(slot, src.machine, doc, old, now, past[slot])
                if changed[f"sources/{slot}.json"]["retained_gap"]:
                    # A trimmed/replaced history can also contain incomplete days.
                    # Preserve any prior overlapping days until the retained gap is resolved.
                    changed = {path: value for path, value in changed.items()
                               if not archive.DAILY.fullmatch(path) or path not in current}
                    status = "retained_gap"
                updates.update(changed)
            except (KeyError, ValueError):
                status = "ambiguous"
        previous = state["statuses"].get(str(slot), {})
        statuses[str(slot)] = {"state": status, "checked_at": now,
                               "last_ok": now if status == "ok" else previous.get("last_ok", 0)}
    state.update(statuses=statuses, collected_at=now)
    stage(state, updates)


def price_capture(provider, fetch):
    try:
        return prices.parse(provider, fetch(provider))
    except ERRORS:
        return {}


def refresh_prices(state, config, fetch, now):
    current, conflicts = effective(state)
    if conflicts or not current:
        return
    days = [doc for path, doc in current.items() if archive.DAILY.fullmatch(path)]
    seen = {row[2] for doc in days for row in doc["rows"]} - {0}
    known = {item[0]: tuple(item[1:]) for doc in days for item in doc["ids"] if item[0] in seen}
    cutoff = day(now)
    docs = {int(match[1]): doc for path, doc in current.items() if (match := archive.MODEL.fullmatch(path))}
    # Public fetches are fixed per provider, never interpolated with a seen ID or name.
    # Retry any unresolved ID on the next daily refresh, and coalesce discoveries within this collection.
    refresh = (seen or docs) and (state["pricing_day"] != cutoff or not seen.issubset(state["pricing_seen"]))
    if refresh:
        with ThreadPoolExecutor(max_workers=2) as pool:
            tables = dict(zip(prices.URLS, pool.map(lambda p: price_capture(p, fetch), prices.URLS)))
        for provider, table in tables.items():
            for name, rates in table.items():
                key, witness = model_witness(provider, name)
                if (key in seen or key in docs) and known.get(key, witness) == witness:
                    old = docs.get(key, prices.model_doc(provider, name))
                    if (old["provider"], old["model"]) == (provider, name):
                        docs[key] = prices.record(old, rates, cutoff, now)
            for key, doc in list(docs.items()):
                if doc["provider"] == provider and doc["model"] not in table and doc["verified"]:
                    docs[key] = {**doc, "verified": False}
        state.update(pricing_day=cutoff, pricing_seen=sorted(seen))
    for provider, name in config.catalog:
        key, witness = model_witness(provider, name)
        if known.get(key) == witness:
            docs.setdefault(key, prices.model_doc(provider, name))
    stage(state, {f"models/{key}.json": doc for key, doc in docs.items()})


def cycle(data_dir, config, *, pull=pull_ssh, fetch=prices.fetch, remote=None, now=None):
    now = int(time.time()) if now is None else now
    today = day(now)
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
        collect(state, config, data_dir, pull, now)
        # Checkpoint the accepted data before any price or publication operation.
        save(data_dir, state)
        refresh_prices(state, config, fetch, now)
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


def restore(data_dir, files, *, repo=""):
    archive.validate(files)
    with writer(data_dir) as state:
        require(not state["repo"] or state["repo"] == repo)
        reconcile(state, files)
        state.update(repo=repo, archive_error="")
        save(data_dir, state)


def selected_days(start, end):
    first, last = date_key(start, 0), date_key(end, 99991231)
    require(first <= last)
    return first, last


def model_info(key, doc):
    names = {"provider": doc["provider"], "model": doc["model"]} if doc else {}
    return {"model_id": key, **names, "price_verified_at": doc["verified_at"] if doc else None,
            "resolved": bool(doc)}


def view(rows, sources, models, now, *, partial, **status):
    instances = {source["slot"]: source["instance_id"] for source in sources}
    by_model = {}
    result = []
    total_low, total_high, unpriced, price_stale = 0, 0, 0, False
    missing_usage = missing_elapsed = 0
    for slot, row in rows:
        key = row[2]
        missing_usage += row[9]
        missing_elapsed += row[13]
        price = models.get(key)
        estimated = prices.estimate(price, row[0], row[3:7], now)
        if estimated:
            price_stale |= estimated["stale"]
            if estimated["usd_low"] is None:
                unpriced += 1
            else:
                total_low += estimated["usd_low"]
                total_high += estimated["usd_high"]
        if key:
            by_model[key] = model_info(key, price)
        result.append([instances[slot], *row, estimated])
    price_partial = partial or bool(missing_usage or unpriced)
    return {"version": VERSION, "as_of": now, "columns": ["instance_id", *COLUMNS, "api_equivalent"],
            "sources": sources, "worker_types": WORKER_TYPES, "models": by_model, "rows": result, "partial": partial,
            "missing_elapsed": missing_elapsed, "missing_usage": missing_usage,
            "api_equivalent": {"usd_low": None if price_partial else total_low,
                               "usd_high": None if price_partial else total_high,
                               "unpriced_rows": unpriced, "stale": price_stale, "partial": price_partial}, **status}


def combined_view(data_dir, config, start=None, end=None, now=None):
    now = int(time.time()) if now is None else now
    first, last = selected_days(start, end)
    state = load(data_dir)
    files, conflicts = effective(state)
    sources, rows, models, known = {}, [], {}, {}
    for path, doc in files.items():
        if match := archive.SOURCE.fullmatch(path):
            slot = int(match[1])
            sources[slot] = {key: doc[key] for key in ("instance_id", "machine_id", "observed_at", "retained_gap")}
        if match := archive.DAILY.fullmatch(path):
            slot, when = map(int, match.groups())
            if not when or first <= when <= last:
                rows.extend((slot, row) for row in doc["rows"])
                known.update((item[0], tuple(item[1:])) for item in doc["ids"])
        if archive.MODEL.fullmatch(path):
            key, witness = model_witness(doc["provider"], doc["model"])
            models[key] = (doc, witness)
    models = {key: doc for key, (doc, witness) in models.items() if known.get(key) == witness}
    active = {src.slot: src.machine for src in config.sources}
    status_map = state["statuses"]
    for slot in sorted(active.keys() | sources.keys()):
        saved = status_map.get(str(slot), {})
        if slot not in sources:
            sources[slot] = {"instance_id": None, "machine_id": active[slot], "observed_at": 0, "retained_gap": False}
        meta = sources[slot]
        last_ok = saved.get("last_ok") or meta["observed_at"]
        status = saved.get("state", "cached" if meta["instance_id"] else "pending")
        if slot not in active:
            status = "archived"
        stale = status != "ok" or now - last_ok >= STALE
        meta.update(slot=slot, status=status, last_ok=last_ok, stale=stale)
    partial = not files or any(sources[slot]["stale"] for slot in active) or bool(conflicts)
    return view(sorted(rows), [sources[key] for key in sorted(sources)], models, now, partial=partial,
                collected_at=state["collected_at"], archive_status="conflict" if conflicts else state["archive_error"],
                archive_read_day=state["archive_day"] or None, archive_publish_day=state["publish_day"] or None,
                pricing_refresh_day=state["pricing_day"] or None, pending_documents=len(state["pending"]),
                archive_configured=bool(config.repo), archive_publish_enabled=config.publish)


def local_view(data_dir, config, start=None, end=None, now=None):
    now = int(time.time()) if now is None else now
    summary, observed = build_summary(data_dir, start, end)
    local = config.sources[0]
    files, _ = effective(load(data_dir))
    models = {int(match[1]): doc for path, doc in files.items() if (match := archive.MODEL.fullmatch(path))}
    for key, (provider, name) in observed.items():
        if provider in prices.URLS and re.fullmatch(prices.MODEL_PATTERNS[provider], name):
            models.setdefault(key, prices.model_doc(provider, name))
    src = {"slot": local.slot, "instance_id": summary["instance_id"], "machine_id": local.machine, "observed_at": now,
           "last_ok": now, "status": "ok", "stale": False}
    return view([(local.slot, row) for row in summary["rows"]], [src], models, now, partial=False)
