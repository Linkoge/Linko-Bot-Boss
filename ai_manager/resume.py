"""Automatic resume of an interrupted task: the same task, the same workspace, no new job. README "Interrupted tasks".

An interruption is not the task's own failure: the worker connection was lost, the worker process crashed or stalled
without a result. (A provider usage limit never fails a task: runner.py already keeps it queued and retries.) With the
scope's autonomy on Finish request, or the machine on Full, an interrupted task goes back in the queue instead of
ending failed. With Ask nothing resumes: the task fails as before and the result notice says why.

The queue checks autonomy and known usage limits before a retry. Provider readiness is checked by
the selected worker's normal startup, using its launch identity and credentials. A bounded wait
also covers attempts that fail before a turn starts. Started attempts count toward the autonomy
daily job limit, and the same interruption twice in a row from started attempts stops and reports.
State lives in the `resume:<task id>` setting; the manager is told through the result notice, never the tool text.
"""
import asyncio
import time
from datetime import datetime, timezone

from . import autonomy_level, harness as harnesses

MAX_RESUMES = 2
FIRST_DELAY = 180  # a few minutes before the first try after a connection loss or crash
CHECK_STEPS = (300, 600, 900)  # re-check after a failed pre-check: backoff, never more than 15 minutes
WAIT_LIMIT = 24 * 3600
EVENT = "task.auto_resumed"
SETTING = "resume:"
LABELS = {"connection": "worker connection lost", "crash": "worker process crashed or stalled"}
WAITING = {"connection": "Waiting for connection", "login": "Waiting for worker login",
           "usage": "Waiting for usage limit reset"}
CONTINUATION = ("This task was interrupted and resumed. Inspect the workspace and git log first; do not repeat "
                "finished work or replay uncertain operations. Run tests in the foreground and do not wait idle "
                "on background jobs.")


def kind_of(error):
    """'connection' or 'crash' for a run that ended because the worker went away, else None (a real failure)."""
    details = getattr(error, "details", None) or (error if isinstance(error, dict) else {})
    if details.get("codexErrorInfo") != "transportLost":
        return None
    text = str(details.get("message") or error).lower()
    return "crash" if "process" in text else "connection"


def load(db, task_id):
    value = db.setting(SETTING + task_id)
    return value if isinstance(value, dict) else {}


def restart_wait(conn, task_id, at):
    """The owner scheduled a task that waits to resume: its 24-hour wait limit counts from the new start time."""
    conn.execute("""UPDATE settings SET value=json_set(value,'$.waiting_since',?) WHERE key=?
        AND json_extract(value,'$.waiting_since') IS NOT NULL""", (at, SETTING + task_id))


def note(db, task_id):
    """What the manager's result notice says about interruptions of this task, or None."""
    rec = load(db, task_id)
    if not rec.get("kinds") and not rec.get("last"):
        return None
    label = LABELS.get(rec.get("last"), "interrupted")
    resumed = rec.get("resumes", 0)
    text = f"The task was interrupted ({label})"
    if rec.get("stopped"):
        return f"{text} and was not resumed automatically: {rec['stopped']}."
    return text + (f" and auto-resumed {resumed} time{'s' if resumed != 1 else ''}." if resumed else " and will be auto-resumed.")


class Resume:
    def __init__(self, core, check=None):
        self.core, self.check = core, check  # check() -> (ok, "connection"|"login"|"usage"|"")
        self.level = None  # autonomy_level.Level, set by create_app (None: only the scope's own autonomy counts)

    @property
    def db(self):
        return self.core.db

    def save(self, task_id, rec):
        self.db.set_setting(SETTING + task_id, rec)

    def active(self, project_id):
        """Resuming is on for Finish request and Full; Ask (and any unusable choice) never resumes."""
        if self.level and self.level.full():
            return True
        try:
            return harnesses.manager_turn(self.db, project_id)[1] in ("finish_request", "full")
        except ValueError:
            return False

    def over(self):
        if self.level:
            return self.level.over()
        limit = autonomy_level.limits(self.db)["finish_request"]["jobs"]
        return (f"the limit of {limit} autonomous jobs per 24 hours is reached"
                if autonomy_level.used(self.db)["jobs"] >= limit else "")

    def began(self, eid):
        return bool(self.db.one("SELECT 1 FROM events WHERE execution_id=? AND kind='worker.started'", (eid,)))

    # Interruption -----------------------------------------------------------------------------------------------------
    def interrupt(self, task, eid, kind, why, reset_at=None):
        """The run `eid` was interrupted. Requeue the same task to wait for its resume, or end it failed (and say why)."""
        if self.core.stops.open("task", task["id"]):
            self.core.end(eid, "failed", why)
            return False
        rec = load(self.db, task["id"])
        rec.update(last=kind, stopped="")
        if self.began(eid):
            rec["kinds"] = (rec.get("kinds") or []) + [kind]
        self.core.event(task, eid, "worker.interrupted", {"kind": kind, "reason": why})
        stop = self.stop_reason(task, rec)
        if stop:
            rec.update(pending=False, stopped=stop)
            self.save(task["id"], rec)
            self.core.end(eid, "failed", why)
            self.report(task, kind, stop)
            return False
        now = time.time()
        rec |= {"pending": True, "waiting_since": rec.get("waiting_since") or now, "checks": 0, "reset_at": reset_at}
        self.save(task["id"], rec)
        self.core.requeue(eid, WAITING["connection"] + f"; resuming at {self.clock(now + FIRST_DELAY)}", now + FIRST_DELAY)
        return True

    def stop_reason(self, task, rec):
        if not self.active(task["project_id"]):
            return "autonomy is Ask, so nothing resumes on its own"
        if rec.get("waiting_since") and time.time() - rec["waiting_since"] >= WAIT_LIMIT:
            return "worker startup or connection has been interrupted for 24 hours"
        kinds = rec.get("kinds") or []
        if rec.get("resumes", 0) >= MAX_RESUMES:
            return f"it was already resumed {MAX_RESUMES} times"
        if len(kinds) >= 2 and kinds[-1] == kinds[-2]:
            return "it was interrupted the same way twice in a row"
        if reason := self.over():
            if self.level:
                self.level.limit_reached(reason)
            return reason
        return ""

    @staticmethod
    def clock(at):
        return datetime.fromtimestamp(at, timezone.utc).strftime("%H:%M UTC")

    def report(self, task, kind, reason):
        """One short plain line in the chat the task came from (the global chat when it has none)."""
        title = task["description"].strip().split("\n", 1)[0][:100]
        text = f'The task "{title}" was interrupted ({LABELS.get(kind, "interrupted")}) and I did not resume it: {reason}.'
        with self.db.transaction() as conn:
            row = conn.execute("SELECT origin_conversation,fast FROM tasks WHERE id=?", (task["id"],)).fetchone()
            conversation = row and row["origin_conversation"]
            if not conversation or not conn.execute("SELECT 1 FROM conversations WHERE id=?", (conversation,)).fetchone():
                found = conn.execute("SELECT id FROM conversations WHERE context=?", (task["project_id"],)).fetchone() \
                    or conn.execute("SELECT id FROM conversations WHERE context='global'").fetchone()
                conversation = found and found["id"]
            if conversation and not row["fast"]:  # fast_lane.py writes a fast task's one result
                conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) "
                             "VALUES(?,?,'assistant',?,'completed',?)",
                             (f"resume-{task['id']}-{int(time.time())}", conversation, text, time.time()))
            self.db.event(conn, "task.resume_stopped", {"kind": kind, "reason": reason}, task["project_id"], task["id"])

    # Waiting ----------------------------------------------------------------------------------------------------------
    async def gate(self):
        """Before the queue claims work: a task waiting to resume starts only when every free pre-check passes."""
        now = time.time()
        for task in self.db.all("SELECT * FROM tasks WHERE state='queued' AND COALESCE(retry_at,0)<=? "
                                "AND COALESCE(start_at,0)<=?", (now, now)):
            rec = load(self.db, task["id"])
            if not rec.get("pending"):
                continue
            if not self.active(task["project_id"]):
                self.give_up(task, rec, "autonomy is Ask, so nothing resumes on its own")
            elif reason := self.over():
                self.give_up(task, rec, reason)
            elif rec.get("reset_at") and rec["reset_at"] > now:
                self.wait(task, rec, "usage", rec["reset_at"] + 5)
            elif self.check is not None:
                ok, why = await asyncio.to_thread(self.check)
                if ok:
                    continue  # the claim below starts it; started() counts the attempt
                self.wait(task, rec, why or "connection")

    def wait(self, task, rec, why, until=None):
        now = time.time()
        if now - rec.get("waiting_since", now) >= WAIT_LIMIT:
            return self.give_up(task, rec, f"still waiting for the {why} after 24 hours")
        rec["checks"] = rec.get("checks", 0) + 1
        until = until or now + CHECK_STEPS[min(rec["checks"] - 1, len(CHECK_STEPS) - 1)]
        self.save(task["id"], rec)
        self.db.run("UPDATE tasks SET retry_at=?,blocker=?,updated_at=? WHERE id=? AND state='queued'",
                    (until, f"{WAITING.get(why, 'Waiting')}; checking again at {self.clock(until)}", now, task["id"]))

    def give_up(self, task, rec, reason):
        rec |= {"pending": False, "stopped": reason}
        self.save(task["id"], rec)
        with self.db.transaction() as conn:
            current = conn.execute("SELECT * FROM tasks WHERE id=? AND state='queued'", (task["id"],)).fetchone()
            if current:
                self.core.tasks.fail_queued(conn, current, f"Interrupted and not resumed: {reason}")
        self.report(task, rec.get("last"), reason)

    # Start ------------------------------------------------------------------------------------------------------------
    def started(self, task, eid):
        """The worker of run `eid` began a turn: a pending resume attempt now counts (and counts toward the daily limit)."""
        rec = load(self.db, task["id"])
        if not rec.get("pending"):
            return
        rec |= {"pending": False, "resumes": rec.get("resumes", 0) + 1, "waiting_since": None, "reset_at": None}
        self.save(task["id"], rec)
        self.core.event(task, eid, EVENT, {"kind": rec.get("last"), "attempt": rec["resumes"]})

    def continuation(self, task):
        return CONTINUATION if load(self.db, task["id"]).get("pending") else None
