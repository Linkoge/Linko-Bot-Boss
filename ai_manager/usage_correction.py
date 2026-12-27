"""Correct, once, what earlier versions recorded for resumed Claude sessions.

They took the session's whole counter for the usage of its last turn (usage_session.py). The reports are retained, so each
final report and the usage stored with its execution are reduced to their own turn when the upgraded application starts.
What was reported stays beside it, so the correction always starts from the original. usage_ledger.correct() does the same
for days that are already folded. This is separate from the recovery of details from logs, which never changes a token count.

Only Claude's reports with counts per model are touched. A session that cannot be read is skipped, logged and tried again at
the next starts, and never holds up the others."""

import json
import logging
import time
from pathlib import Path

from . import usage_base as base
from . import usage_session as session
from .usage_base import count, epoch, obj

CORRECTED_KEY = "usage_sessions_corrected_v2"
FIRST_KEY = "usage_sessions_corrected_v1"  # its rule took a turn after a refused or stopped one for its messages alone
TRIES = 3  # starts that try a session which could not be read
OVERLAP = 7 * 86400  # longest accepted run
FIELDS = ("cachedInputTokens", "cacheCreationInputTokens", "outputTokens")
REPORTED = ("total", "last", "modelUsage", "sessionUsage", "noStableMessages")
MARKS = ("sessionUsage", "noStableMessages", "corrected", "reported")
log = logging.getLogger(__name__)


def has(conn, key):
    return conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()


def revision(conn):
    """How often this database was corrected. The ledger follows when it has seen fewer (usage_summary.maintain)."""
    row = has(conn, CORRECTED_KEY)
    return count(obj(row["value"]).get("revision")) if row else 0


# -- one report ---------------------------------------------------------------------------------------------------------

def measure(raw):
    """[fresh, read, write, output] of the protocol's counts."""
    read, write, output = (count(raw.get(field)) for field in FIELDS)
    return [max(0, count(raw.get("inputTokens")) - read - write), read, write, output]


def measures(models):
    """{model: [fresh, read, write, output]} of a report's `modelUsage`, which not every report has."""
    if not isinstance(models, (dict, type(None))) or not all(isinstance(raw, dict) for raw in (models or {}).values()):
        raise TypeError("Unexpected counts per model")
    return {name: measure(raw) for name, raw in (models or {}).items()}


def used(models):
    return any(session.size(models))


def nonzero(models):
    return {name: list(counts) for name, counts in models.items() if any(counts)}


def unnamed(usage):
    """A report's total where its models are not known."""
    return nonzero({"": measure(obj(usage.get("total")))})


def messages(usage):
    """What a report tells about the messages of its run."""
    return session.request_totals(obj(usage.get("requests"))) or measures(usage.get("modelUsage"))


def counter(usage):
    """The session's counter in an original final report."""
    if not (total := usage.get("sessionUsage")):
        return measures(usage.get("modelUsage"))
    if not all(len(counts) == 4 and all(type(value) is int and value >= 0 for value in counts) for counts in total.values()):
        raise ValueError("Unexpected session counter")
    return total


def report(usage, models):
    """A final report with these tokens per model."""
    named = {name: dict(zip(("inputTokens", *FIELDS), (fresh + read + write, read, write, output)))
             for name, (fresh, read, write, output) in models.items()} if models.keys() != {""} else {}
    fresh, read, write, output = session.size(models)
    total = {**dict(zip(("inputTokens", *FIELDS), (fresh + read + write, read, write, output))),
             "totalTokens": fresh + read + write + output}
    return {**{key: value for key, value in usage.items() if key not in MARKS}, "total": total, "last": total, "modelUsage": named}


def as_reported(usage):
    """A report as it was before any correction."""
    if not usage.get("corrected"):
        return usage
    if "reported" not in usage:  # corrected by the first version, which kept only the counter
        return report(usage, usage["sessionUsage"])
    return {**{key: value for key, value in usage.items() if key not in MARKS}, **usage["reported"]}


def corrected(original, own, total, share):
    """The original report with the usage of its own turn, or itself when it already tells that."""
    gap = share is None and not own  # nothing tells what this turn used: a gap, not a guess
    share = own if share is None else share
    if nonzero(share) == nonzero(measures(original.get("modelUsage"))):
        return original
    if "sessionUsage" in original and sum(session.size(share)) <= sum(session.size(unnamed(original))):
        return original  # reduced by claude_host.py, which knew at least as much
    return {**report(original, share), **({"noStableMessages": True} if gap else {}), "sessionUsage": total, "corrected": True,
            "reported": {key: original[key] for key in REPORTED if key in original}}


# -- one session --------------------------------------------------------------------------------------------------------

def plus(left, right):
    return {name: [a + b for a, b in zip(left.get(name, [0] * 4), right.get(name, [0] * 4))]
            for name in {**left, **right}}


def named(models, total):
    """`models` under the names of `total`: messages can name a model with its release date, and old totals name none."""
    def plain(name):
        return base.undated(base.model_key("", name)[1])

    found = {}
    for name, counts in nonzero(models).items():
        same = [name] if name in total else [other for other in total if not name or plain(other) == plain(name) != ""]
        if len(same) != 1:
            return None
        found = plus(found, {same[0]: counts})
    return found


def run_share(total, own, earlier, stopped, certain=True):
    """usage_session.run_usage() where `stopped` was already counted for runs since the last total that brought none.

    Their part may or may not be in the counter. It is taken off unless the messages of this run show that it is not. What
    is left then belongs to one of these runs and is counted nowhere else. `certain` is false when it could belong to a time
    or a run that is not counted."""
    if certain and not used(stopped):
        return session.run_usage(total, own, earlier)
    last, stopped = earlier[-1] if earlier else {}, named(stopped, total)
    bases = [last] if stopped is None else [plus(last, stopped), last]
    share = session.run_usage(total, own, [*earlier, bases[0]], False)
    if share is None and certain and stopped is not None:
        for start in bases:
            rest = session.since(total, start)
            if rest is not None and all(a >= b for a, b in zip(session.size(rest), session.size(own))):
                return rest
    return share


class Session:
    """The reports of one native session in the order they came."""

    def __init__(self):
        self.totals = []  # the counter after each run that reported it
        self.finals = {}  # slot -> its report as it should be
        self.attempts = {}  # turn -> the attempt it is in
        self.slot, self.ended = None, True
        self.settle()

    def settle(self, total=None):
        """The counter is known here."""
        self.totals = [*self.totals, *([total] if total else [])][-session.KEPT:]
        self.stopped, self.open, self.early, self.ended = {}, False, False, True

    def leave(self):
        """The run ends without telling the counter. One that used nothing, such as a refused login, leaves it as it was."""
        if not self.ended and (used(self.own) or not self.heard):
            self.stopped, self.open = plus(self.stopped, self.own), True
            self.early |= self.at < epoch(base.START_DAY)
        self.ended = True

    def enter(self, turn, attempt, at):
        """The slot of this event. An event without an attempt belongs to the one its turn is in."""
        attempt = attempt or self.attempts.get(turn, 0)
        self.attempts[turn], slot = attempt, (turn, attempt)
        if self.slot == (turn, 0) and not self.ended:
            self.slot = slot
        if slot != self.slot and slot not in self.finals:
            self.leave()
            self.slot, self.at, self.own, self.heard, self.ended = slot, at, {}, False, False
        return slot

    def observe(self, turn, attempt, at, usage):
        """Returns a final report as it should be."""
        slot = self.enter(turn, attempt, at)
        if not usage.get("final"):
            if usage and slot not in self.finals:
                self.heard, self.own = True, messages(usage) or unnamed(usage) or self.own
            return None
        if slot not in self.finals:  # otherwise a replay
            self.heard = True
            self.finals[slot] = self.finish(as_reported(usage))
        return self.finals[slot]

    def finish(self, original):
        if "modelUsage" not in original:  # an old version's sum over all models of the counter
            self.settle(unnamed(original))
            return original
        self.own = own = session.request_totals(obj(original.get("requests"))) or self.own
        if not used(total := counter(original)):
            alone = unnamed(original)  # of this run, without its sub-agents
            self.own = own or alone
            self.leave()
            # An error without counts does not undo what the messages reported.
            return corrected(original, own, {}, own) if used(own) and not alone else original
        earlier = [found for each in self.totals if (found := named(each, total)) is not None]
        certain = not self.early and not (self.totals and "" in self.totals[-1] and named(self.totals[-1], total) is None)
        share = run_share(total, own, earlier, self.stopped, certain)
        self.settle(total)
        return corrected(original, own, total, share)

    def counter(self):
        """What claude_host.py keeps of a session between its runs."""
        self.leave()
        unclear = self.open or bool(self.totals) and "" in self.totals[-1]
        return {"totals": [total for total in self.totals if "" not in total], "open": unclear}


def correct_session(conn, executions):
    """Replace the wrong reports of one session with these executions {id: turn}. Returns (changed reports, its counter for
    later turns, or None when it is no Claude session)."""
    found, finals, events, changed, claude = Session(), {}, [], 0, False
    for eid in executions:
        events += conn.execute("""SELECT seq,execution_id,payload,created_at FROM events WHERE execution_id=?
            AND kind IN ('turn/started','thread/tokenUsage/updated')""", (eid,))
    for row in sorted(events, key=lambda row: row["seq"]):
        event = obj(row["payload"])
        usage = obj(event.get("tokenUsage"))
        if base.model_key(usage.get("accountingProvider"), "")[0] not in ("", "anthropic"):
            continue  # Codex counts each turn itself
        claude = claude or "modelUsage" in usage
        turn = event.get("turnId") or obj(event.get("turn")).get("id") or executions[row["execution_id"]]
        attempt = count(usage.get("usageAttempt") or event.get("usageAttempt"))
        if (right := found.observe(turn, attempt, row["created_at"], usage)) is None:
            continue
        finals.setdefault(row["execution_id"], []).append(right)
        if right != usage:
            conn.execute("UPDATE events SET payload=? WHERE seq=?", (json.dumps({**event, "tokenUsage": right}), row["seq"]))
            changed += 1
    for eid, reports in finals.items():
        old = obj(conn.execute("SELECT usage FROM executions WHERE id=?", (eid,)).fetchone()["usage"])
        # An execution can have had several turns. It stores the usage of the last one.
        same = [right for right in reports if old.get("final") and old.get("usageAttempt") == right.get("usageAttempt")
                and as_reported(right).get("total") == as_reported(old).get("total")]
        if same and (same[-1].get("corrected") or old.get("corrected")):
            turn = {} if same[-1].get("noStableMessages") else same[-1]["last"]
            new = {**{key: value for key, value in old.items() if key not in MARKS}, **same[-1], "turn": turn}
            if new != old:
                conn.execute("UPDATE executions SET usage=? WHERE id=?", (json.dumps(new), eid))
                changed += 1
    return changed, found.counter() if claude else None


def remember(data_dir, thread, known):
    """Tell claude_host.py where the counter of a session stands that it started before it kept this itself, or that it
    lost sight of after a run that used nothing."""
    path = Path(data_dir) / "claude-threads" / f"{thread}.json"
    try:
        if Path(thread).name != thread or not path.is_file():
            return
        state = json.loads(path.read_text())
        if kept := state.get("sessionUsage"):
            lost_sight = kept["open"] and not known["open"] and kept["totals"][-1:] == known["totals"][-1:]
            if not lost_sight and (kept["totals"] or not known["totals"]):
                return
        draft = path.with_suffix(".tmp")
        draft.write_text(json.dumps({**state, "sessionUsage": known}))
        draft.replace(path)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass  # its next turn then counts its own messages


# -- the database -------------------------------------------------------------------------------------------------------

def correct_sessions(conn, data_dir):
    """Once per database, for the sessions used since the statistics began. A failure leaves everything for the next start."""
    done = has(conn, CORRECTED_KEY)
    state = obj(done["value"]) if done else {}
    skipped = obj(state.get("skipped"))
    waiting = {thread for thread, tries in skipped.items() if tries < TRIES}
    if done and not waiting:
        return
    conn.execute("SAVEPOINT usage_sessions")
    try:
        threads, total = {}, 0
        for row in conn.execute("""SELECT id,thread_id,turn_id FROM executions WHERE thread_id IN
                (SELECT thread_id FROM executions WHERE started_at>=?)""", (epoch(base.START_DAY) - OVERLAP,)):
            if not done or row["thread_id"] in waiting:
                threads.setdefault(row["thread_id"], {})[row["id"]] = row["turn_id"]
        skipped = {thread: tries for thread, tries in skipped.items() if thread in threads or tries >= TRIES}
        for thread, executions in threads.items():
            conn.execute("SAVEPOINT usage_session")
            try:
                changed, known = correct_session(conn, executions)
            except Exception as error:
                conn.execute("ROLLBACK TO usage_session")
                skipped[thread] = skipped.get(thread, 0) + 1
                log.warning("Recorded usage of session %s could not be corrected (%s, attempt %d of %d)",
                            thread, type(error).__name__, skipped[thread], TRIES)
            else:
                skipped.pop(thread, None)
                total += changed
                if known:
                    remember(data_dir, thread, known)
            conn.execute("RELEASE usage_session")
        number = count(state.get("revision")) + bool(total) if done else 1 + bool(has(conn, FIRST_KEY))
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (
            CORRECTED_KEY, json.dumps({"at": time.time(), "revision": number, "skipped": skipped})))
    except Exception as error:
        conn.execute("ROLLBACK TO usage_sessions")
        log.warning("Recorded usage of resumed sessions could not be corrected (%s)", type(error).__name__)
    conn.execute("RELEASE usage_sessions")
