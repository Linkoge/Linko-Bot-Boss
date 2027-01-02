"""Main's directory of installations: which ones exist, their stable slots, groups and names.

An installation is recognised by the durable identity in its own database, never by its name or address. The directory is
private data of Main (`usage/installations-v1.json`): names stay here and never enter the usage cache or the archive."""

import logging
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from . import machines
from . import usage_peer as peer
from .machine_projects import clean_name
from .usage_protocol import MAX_ID, WIRE_BYTES, decode
from .usage_summary import atomic

# Machines, by their name on Main's machine list, whose own Bot Boss is an instance. Only needed for an instance that was set
# up from scratch on its own VM: one that Main already knows as an instance stays one wherever it moves.
INSTANCE_MACHINES: tuple[str, ...] = ()

MAX_SOURCES = 32  # hand-configured and automatic together
FIRST_NUMBER = 1001  # automatic slots and machine numbers leave the small ones to the configuration file
PARALLEL = 3  # requests to one machine at a time
DIRECTORY_BYTES = 16 * 1024 * 1024
FRESH_NAMES = 30 * 60  # names this much older than the usage cannot tell a deleted project from a new one
DELETED = "Deleted project"
ERRORS = (OSError, ValueError, sqlite3.Error, RecursionError)
REASONS = {
    "offline": "It could not be reached at the last collection. The last figures are kept.",
    "needs_update": "Its Bot Boss is too old to hand over usage. Update it.",
    "refused": "It refused: its machine list does not mark this Main, or it cannot confirm this Main's Tailscale address.",
    "invalid": "Its answer could not be understood, so it was not counted. The last figures are kept.",
    "ambiguous": "Another installation has the same identity but a different history, so it is not counted.",
    "regressed": "Its records are older than what was already collected. The last figures are kept.",
    "retained_gap": "A part of its earlier records is gone. The collected figures are kept.",
    "archive_conflict": "The archive holds different figures. The archived ones are shown.",
    "unsupported": "Its address on the machine list is not a Tailscale address, so Main does not ask it.",
    "limit": f"Not collected: Main collects at most {MAX_SOURCES} installations.",
    "storage_full": "Not collected: Main's usage storage is almost full.",
    "archived": "It is no longer listed. Its collected figures are kept.",
    "pending": "Nothing has been collected yet.",
    "permission": "The Bot Boss of its machine has no read access to its data.",
    "closed": "Its database cannot be opened for reading: it is stopped, or its machine's Bot Boss cannot read the WAL files.",
    "busy": "Its database was busy.",
    "damaged": "Its data could not be read.",
    "registry": "The list of registered instances on its machine could not be read completely.",
    "not_started": "It has not been started with a version that records usage.",
}
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Listing:
    """What one machine says it has. The empty URL is Main itself."""

    url: str
    name: str
    state: str = "ok"
    entries: list = field(default_factory=list)
    complete: bool = True
    ask: Callable | None = None  # (instance name, checkpoint, days) -> snapshot


@dataclass(frozen=True)
class Copy:
    """One automatic way to an installation, with the end of its history when it was listed."""

    instance_id: int
    watermark: int
    tail: int
    ask: Callable  # (checkpoint, days) -> snapshot


def instance_name(kind, name, machine, known=""):
    """The one rule for what an installation is: its name as an instance, or "" for a machine's own Bot Boss.

    `kind` and `name` are how its machine lists it now, and `known` is the name it already had as an instance. That one
    stays, also when the installation becomes the own Bot Boss of another machine."""
    if kind == "instance":
        return name
    marked = machine.casefold() in {item.casefold() for item in INSTANCE_MACHINES}
    return known or (machine if marked else "")


def known_as(record):
    """The name a saved record has as an instance. Records saved before `instance` existed tell it by their kind."""
    return record.get("instance", record["name"] if record["kind"] == "instance" else "")


# ---- the saved directory -----------------------------------------------------------------------------------------------
def path_of(data_dir):
    return Path(data_dir) / "usage" / "installations-v1.json"


def new_directory():
    """`known`: {identity: record with a slot; its `instance` is the name it has as an instance}. `waiting`:
    installations and machines that have no identity or slot yet. `aliases`: {configured slot and SSH alias: the slot that
    installation already had}."""
    return {"version": 1, "next_slot": FIRST_NUMBER, "next_machine": FIRST_NUMBER, "main": "Main", "machines": {},
            "known": {}, "waiting": [], "aliases": {}}


def load(data_dir):
    """The directory, or a new one when it is missing or damaged: slots are then found again by identity in the cache."""
    fresh = new_directory()
    try:
        with path_of(data_dir).open("rb") as stream:
            doc = decode(stream.read(DIRECTORY_BYTES + 1), DIRECTORY_BYTES)
        if type(doc) is dict and doc.keys() == fresh.keys() and all(type(doc[key]) is type(fresh[key]) for key in fresh):
            return doc
        log.warning("The usage directory of installations is unreadable")
    except FileNotFoundError:
        pass
    except ERRORS:
        log.warning("The usage directory of installations is unreadable")
    return fresh


def save(data_dir, directory):
    atomic(path_of(data_dir), directory)


# ---- asking every machine ----------------------------------------------------------------------------------------------
def listings(data_dir, directory, stop):
    """Main's own registered instances and every other machine on its list, asked side by side."""
    from concurrent.futures import ThreadPoolExecutor

    from .instance_models import ExistingDatabase
    from .machine_discovery import run_status, self_hosts

    listed = machines.read(ExistingDatabase(data_dir), main=True)
    if not listed and any(directory["machines"]):
        raise ValueError("The machine list is empty or unreadable")
    port = int(os.getenv("AI_MANAGER_PORT") or machines.DEFAULT_PORT)
    marked = machines.mark_self(listed, self_hosts(run_status()), "", port)
    own = [entry for entry in marked if entry.get("self") or entry.get("main")]
    others = [entry for entry in marked if entry not in own]

    def here():
        name = clean_name(own[0]["name"]) if own else "Main"
        found, complete = peer.checked_listing(peer.describe(data_dir))
        places, _ = peer.registered(data_dir)
        return Listing("", name, "ok", [entry for entry in found if entry["kind"] == "instance"], complete,
                       lambda instance, checkpoint, days: decode(peer.snapshot(places[instance], checkpoint, days), WIRE_BYTES))

    def there(entry):
        url, name, gate = entry["url"], clean_name(entry["name"]) or "Machine", threading.Semaphore(PARALLEL)

        def ask(instance, checkpoint, days):
            if not gate.acquire(timeout=max(0, stop - time.monotonic())):
                raise TimeoutError("No time left in this collection")
            try:
                return peer.machine_snapshot(url, instance, checkpoint, days, peer.SNAPSHOT_SECONDS + 2)
            finally:
                gate.release()

        if not machines.tailnet_host(machines.host_of(url)):
            return Listing(url, name, "unsupported")
        try:
            found, complete = peer.machine_listing(url)
        except peer.PeerError as error:
            return Listing(url, name, error.state)
        return Listing(url, name, "ok", found, complete, ask)

    with ThreadPoolExecutor(max_workers=len(others) + 1) as pool:
        mine = pool.submit(here)
        return [mine.result(), *pool.map(there, others)]


def unanswered(directory):
    """Stand-ins when Main could not even read its machine list: every known machine keeps what it has."""
    return [Listing(url, saved["name"], "offline") for url, saved in directory["machines"].items()]


# ---- slots -------------------------------------------------------------------------------------------------------------
def substituted(sources, directory):
    """A source configured under a new slot although its installation already has one is collected under that one."""
    return tuple(replace(src, slot=directory["aliases"].get(f"{src.slot}:{src.ssh}", src.slot)) if src.ssh else src
                 for src in sources)


class Enrollment:
    """One collection's update of the directory. Afterwards `copies` has the automatic ways to each slot, and `added` the
    automatic slots as {slot: (machine number, state when there is no way to it now)}."""

    def __init__(self, directory, found, configured, owned, numbers, now):
        """`configured` are Main's own source and the hand-written ones, `owned` is {identity: slot} of everything collected,
        and `numbers` {slot: machine number}."""
        self.directory, self.now, self.numbers = directory, now, numbers
        self.own, self.fixed = configured[0].slot, {src.slot for src in configured}
        self.known, self.owned = directory["known"], owned
        self.slots = {**{int(key): record["slot"] for key, record in self.known.items()}, **owned}
        directory["next_slot"] = max([directory["next_slot"], *(slot + 1 for slot in (*numbers, *self.slots.values()))])
        self.copies, self.added, waiting = defaultdict(list), {}, []
        places = defaultdict(list)
        for listing in found:
            for entry in listing.entries:
                if entry["state"] == "ok":
                    places[entry["instance_id"]].append((listing, entry))
        self.register_machines(found, configured[0].machine)
        self.settle_absent(found, places, waiting)
        # What is enrolled keeps its place. New installations take what is left, in the order of the list.
        active = {record["slot"] for record in self.known.values() if record["active"]} | self.fixed
        for instance_id, ways in sorted(places.items(), key=lambda item: item[0] not in self.slots):
            self.enroll(instance_id, ways, active, waiting)
        directory["waiting"] = waiting
        for record in self.known.values():
            if record["active"] and record["slot"] not in self.fixed:
                self.added[record["slot"]] = record["machine_id"], record["state"]

    def register_machines(self, found, own_number):
        """A number per machine. It follows the identity of the machine's own Bot Boss, so a new address keeps it."""
        saved, current = self.directory["machines"], {}
        by_identity = {item["identity"]: item["number"] for item in saved.values() if item["identity"]}
        for listing in found:
            if not listing.url:
                self.directory["main"] = listing.name
                current[""] = {"name": listing.name, "identity": 0, "number": own_number}
                continue
            before = saved.get(listing.url, {"identity": 0, "number": 0})
            identity = next((entry["instance_id"] for entry in listing.entries
                             if entry["kind"] == "machine" and entry["state"] == "ok"), before["identity"])
            # The number in an instance's figures can be that of the machine it moved away from.
            moved = known_as(self.known[str(identity)]) if str(identity) in self.known else ""
            number = (not moved and self.numbers.get(self.slots.get(identity))) or by_identity.get(identity) or before["number"]
            if not number:
                number = max([self.directory["next_machine"], *(value + 1 for value in self.numbers.values())])
                self.directory["next_machine"] = number + 1
            current[listing.url] = {"name": listing.name, "identity": identity, "number": number}
        self.directory["machines"] = current

    def settle_absent(self, found, places, waiting):
        """Everything that no machine offers now: why, and whether it still exists."""
        by_url = {listing.url: listing for listing in found}
        before, absent = self.directory["waiting"], defaultdict(dict)
        for key, record in self.known.items():
            if int(key) in places:
                continue
            listing = by_url.get(record["machine"])
            if listing is None:
                record.update(active=False, state="archived", reason="")
                continue
            record["machine_name"] = listing.name
            if listing.state != "ok":
                if record["active"]:
                    record.update(state=listing.state, reason="")
                if record["active"] or int(key) in self.owned:  # otherwise only a waiting row shows it
                    absent[listing.url][record["kind"], record["name"]] = record
                continue
            entry = next((item for item in listing.entries if item["state"] != "ok" and record["active"]
                          and (item["kind"], item["name"]) == (record["kind"], record["name"])), None)
            if entry:
                absent[listing.url][entry["kind"], entry["name"]] = record
                record.update(state=entry["state"], reason=entry["reason"])
            elif listing.complete:
                record.update(active=False, state="archived", reason="")
            elif record["active"]:
                record.update(state="unreadable", reason="registry")
        for listing in found:
            if listing.state != "ok":
                items = [{**item, "state": listing.state, "reason": ""} for item in before
                         if item["machine"] == listing.url and item["kind"] == "instance"]
                if listing.url:
                    items.insert(0, {"kind": "machine", "name": "", "state": listing.state, "reason": ""})
            else:
                items = [item for item in listing.entries if item["state"] != "ok"]
            for item in items:
                if (item["kind"], item["name"]) not in absent[listing.url]:
                    waiting.append(self.waiting(listing, item, item["state"], item["reason"]))

    def waiting(self, listing, entry, state, reason=""):
        """A row for what cannot be collected now. A machine whose own Bot Boss is a known instance keeps that name."""
        place = self.directory["machines"][listing.url]
        before = self.known.get(str(entry.get("instance_id", place["identity"])))
        return {"machine": listing.url, "machine_name": listing.name, "kind": entry["kind"], "name": entry["name"],
                "instance": instance_name(entry["kind"], entry["name"], listing.name, known_as(before) if before else ""),
                "machine_id": place["number"], "state": state, "reason": reason}

    def enroll(self, instance_id, ways, active, waiting):
        # The copy furthest ahead tells where it lives. An instance can be registered and on the machine list at once.
        listing, entry = max(ways, key=lambda way: (way[1]["event_watermark"], way[1]["kind"] == "instance"))
        before = self.known.get(str(instance_id), {})
        known = known_as(before) if before else ""
        slot = self.slots.get(instance_id)
        if slot == self.own:
            waiting.append(self.waiting(listing, entry, "ambiguous"))
            return
        if slot not in active and len(active) >= MAX_SOURCES:
            if before:
                before.update(active=False, state="limit", reason="")
            if not before or instance_id not in self.owned:  # one with figures keeps its own row
                waiting.append(self.waiting(listing, entry, "limit"))
            return
        if slot is None:
            if self.directory["next_slot"] > MAX_ID:
                return
            slot = self.slots[instance_id] = self.directory["next_slot"]
            self.directory["next_slot"] += 1
        active.add(slot)
        number = self.directory["machines"][listing.url]["number"]
        self.known[str(instance_id)] = {
            "slot": slot, "active": True, "state": "pending", "reason": "", "kind": entry["kind"], "name": entry["name"],
            "instance": instance_name(entry["kind"], entry["name"], listing.name, known), "machine": listing.url,
            "machine_name": listing.name,
            "machine_id": self.numbers[slot] if slot in self.fixed and slot in self.numbers else number,
            "projects": before.get("projects") if entry["projects"] is None else entry["projects"],
            "names_at": before.get("names_at", 0) if entry["projects"] is None else self.now}
        for source, item in ways:
            self.copies[slot].append(Copy(instance_id, item["event_watermark"], item["event_tail"],
                                          lambda checkpoint, days, ask=source.ask, name=item["name"]: ask(name, checkpoint, days)))


def active_slots(directory):
    """{slot: machine number} of the installations that are collected automatically."""
    return {record["slot"]: record["machine_id"] for record in directory["known"].values() if record["active"]}


# ---- names and groups for the owner ------------------------------------------------------------------------------------
def names_it(label, word):
    """Whether a hand-written label is this name, alone or as its last word: `usage-vm-kaxa` names kaxa."""
    label, word = label.casefold(), word.casefold()
    return bool(word) and (label == word or label.endswith(tuple(mark + word for mark in "-_. ")))


def plain_alias(alias):
    return re.sub(r"^(usage[-_.])?(vm[-_.])?", "", alias) or alias


def with_deleted(projects, used):
    """The current names, and "Deleted project" for collected usage whose project no longer exists."""
    if len(projects) >= peer.MAX_NAMES:  # perhaps not all of them
        return projects
    return {**dict.fromkeys(map(str, sorted(used - {0})), DELETED), **projects}


def shown(kind, name, instance, label, machine, number, state, reason, **more):
    """One entry of `installations` in the owner's API."""
    return {"key": f"slot:{more['slot']}" if more.get("slot") else f"{kind}:{number}:{name}",
            "slot": None, "instance_id": None, "name": label, "kind": kind, "group": "instances" if instance else "machines",
            "machine_id": number, "machine": machine, "state": state, "reason": REASONS.get(reason or state),
            "has_data": False, "last_ok": None, "stale": True, "needs_update": state == "needs_update",
            "projects": None, "own": False, **more}


def own_row(source, used, projects):
    """The one entry of an installation's local API. Only Main knows its registered name, machine and group."""
    row = shown("machine", "", "", "This installation", None, source["machine_id"], "ok", "", slot=source["slot"],
                instance_id=source["instance_id"], has_data=True, last_ok=source["last_ok"], stale=False, own=True,
                projects=None if projects is None else with_deleted(projects, used))
    return row | {"kind": None, "group": None}


class Described:
    """Readable rows for every installation, from the directory and the owner's own display names."""

    def __init__(self, directory, sources, configured, names=None):
        """`sources` are the shown slots, `configured` the configuration's sources with their real slots."""
        self.directory, self.sources = directory, sources
        self.names = names or {"machines": {}, "installations": {}}
        self.own, self.ssh = configured[0].slot, {src.slot: src.ssh for src in configured}
        self.records = {record["slot"]: record for record in directory["known"].values()}
        self.renamed = {str(slot): key.split(":")[0] for key, slot in directory["aliases"].items()}
        self.waiting = list(directory["waiting"])
        self.guessed = {slot: self.recognise(slot) for slot in sources if slot != self.own and slot not in self.records}

    def owner_name(self, slot):
        given = self.names["installations"]
        return given.get(str(slot)) or given.get(self.renamed.get(str(slot), ""), "")

    def recognise(self, slot):
        """(name as an instance, machine name) of a hand-configured source that no machine has identified yet, by the name the
        owner gave it. Its waiting row, if any, is then the same installation and is not shown a second time. Without a
        match nothing says that it is an instance."""
        labels = [label for label in (self.owner_name(slot), self.ssh.get(slot)) if label]
        items = [*self.waiting, *self.records.values()]
        for kind in ("instance", "machine"):
            for label in labels:
                for item in items:
                    word = item["name"] if kind == "instance" else item["machine_name"]
                    if item["kind"] == kind and names_it(label, word):
                        if item in self.waiting:
                            self.waiting.remove(item)
                        return known_as(item), item["machine_name"]
        return "", ""

    def machine_name(self, number, given=""):
        return self.names["machines"].get(str(number)) or given or f"Machine {number}"

    def row(self, slot, used, own_projects):
        source, record = self.sources[slot], self.records.get(slot)
        state, reason = source["status"], ""
        projects, fresh = None, False
        if slot == self.own:
            kind, name, instance, machine = "machine", "", "", self.directory["main"]
            projects, fresh = own_projects, own_projects is not None
        elif record:
            kind, name, instance, machine = record["kind"], record["name"], known_as(record), record["machine_name"]
            projects = record["projects"]
            fresh = projects is not None and record["names_at"] + FRESH_NAMES >= source["last_ok"]
            if state == record["state"]:
                reason = record["reason"]
            elif state == "archived" and record["state"] == "limit":
                state = "limit"
        else:
            instance, machine = self.guessed[slot]
            kind, name = "instance" if instance else "machine", instance
        number = source["machine_id"]
        alias = plain_alias(self.ssh.get(slot) or "")
        label = self.owner_name(slot) or instance or (machine if kind == "machine" else "") or alias or f"Installation {slot}"
        if fresh:
            projects = with_deleted(projects, used)
        return shown(kind, name, instance, label, self.machine_name(number, machine), number, state, reason, slot=slot,
                     instance_id=source["instance_id"], projects=projects, last_ok=source["last_ok"] or None,
                     stale=source["stale"], needs_update=source["needs_update"] or state == "needs_update",
                     has_data=source["instance_id"] is not None, own=slot == self.own)

    def rows(self, used, own_projects):
        """`used` is {slot: numeric project IDs in its collected usage}."""
        rows = [self.row(slot, used.get(slot, set()), own_projects) for slot in sorted(self.sources)]
        for item in self.waiting:
            machine = self.machine_name(item["machine_id"], item["machine_name"])
            instance = known_as(item)
            rows.append(shown(item["kind"], item["name"], instance, instance or machine, machine, item["machine_id"],
                              item["state"], item["reason"]))
        return rows

    def missing(self):
        """Whether usage may exist that Main does not have at all."""
        return any(item["state"] != "no_data" for item in self.waiting) or \
            any(record["state"] == "limit" for record in self.records.values())

    def labels(self, rows):
        """The owner's display names, completed for installations that a machine has listed."""
        labels = {kind: dict(found) for kind, found in self.names.items()}
        for row in rows:
            if row["slot"] in self.records:
                labels["machines"].setdefault(str(row["machine_id"]), row["machine"])
                labels["installations"].setdefault(str(row["slot"]), row["name"])
        return labels
