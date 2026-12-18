"""Automatic resume of an interrupted task: the same task, the same workspace, no new job. README "Interrupted tasks".

An interruption is not the task's own failure: the worker connection was lost, the worker process crashed or stalled
without a result. (A provider usage limit never fails a task: runner.py already keeps it queued and retries.) With the
scope's autonomy on Finish request, or the machine on Full, an interrupted task goes back in the queue instead of
ending failed. With Ask nothing resumes: the task fails as before and the result notice says why.

Free pre-checks gate every resume (no model call, no tokens): the provider endpoint is reachable, the worker login is
present, and no known usage-limit reset time is still ahead. A failing pre-check counts nothing: the task keeps waiting
("Waiting for connection") and is checked again every few minutes (backoff up to CHECK_CAP) for WAIT_LIMIT, then one
plain line goes to the owner and the task stops. Only an attempt whose worker really began a turn counts: at most
MAX_RESUMES per task, one `task.auto_resumed` event each (it counts toward the autonomy daily job limit,
autonomy_level.used), and the same interruption twice in a row from started attempts stops and reports.
State lives in the `resume:<task id>` setting; the manager is told through the result notice, never the tool text.
"""
import asyncio
import json
import socket
import subprocess
import time
from datetime import datetime, timezone

from . import autonomy_level, claude_host, harness as harnesses, isolation, model_settings
from .config import Settings
from .providers import provider_of

MAX_RESUMES = 2
FIRST_DELAY = 180  # a few minutes before the first try after a connection loss or crash
CHECK_STEPS = (300, 600, 900)  # re-check after a failed pre-check: backoff, never more than 15 minutes
WAIT_LIMIT = 24 * 3600
EVENT = "task.auto_resumed"
SETTING = "resume:"
HOST, PORT, CONNECT_SECONDS = "api.anthropic.com", 443, 4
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


def reachable(provider="claude"):
    """(ok, why): a short TCP connect to the provider endpoint. No request is sent."""
    try:
        host = "chatgpt.com" if provider == "codex" else HOST
        socket.create_connection((host, PORT), CONNECT_SECONDS).close()
        return True, ""
    except OSError:
        return False, "connection"


def login_ok(provider="claude", settings=None):
    """(ok, why): the worker login exists. Reads the local credentials only; never calls the model."""
    if provider == "codex":
        settings = settings or Settings()
        installed = isolation.detect()
        args = [settings.codex_bin, "login", "status"]
        if installed:
            args = installed.wrap("codex", ["login", "status"], "resume-login")
        try:
            result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            return (True, "") if result.returncode == 0 else (False, "login")
        except (OSError, subprocess.SubprocessError):
            return False, "login"
    if claude_host.owner_token():
        return True, ""
    try:
        oauth = json.loads(claude_host.owner_login().read_text())["claudeAiOauth"]
    except (OSError, ValueError, KeyError, TypeError):
        return False, "login"
    return (True, "") if oauth.get("accessToken") or oauth.get("refreshToken") else (False, "login")


def probe(provider="claude", settings=None):
    for check in (lambda: reachable(provider), lambda: login_ok(provider, settings)):
        ok, why = check()
        if not ok:
            return False, why
    return True, ""


def load(db, task_id):
    value = db.setting(SETTING + task_id)
    return value if isinstance(value, dict) else {}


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
        rec = load(self.db, task["id"])
        rec.update(last=kind, stopped="")
        if self.began(eid):
            rec["kinds"] = (rec.get("kinds") or []) + [kind]
        stop = self.stop_reason(task, rec)
        if stop:
            rec["stopped"] = stop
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
        text = f"A task was interrupted ({LABELS.get(kind, 'interrupted')}) and I did not resume it: {reason}."
        with self.db.transaction() as conn:
            row = conn.execute("SELECT origin_conversation FROM tasks WHERE id=?", (task["id"],)).fetchone()
            conversation = row and row["origin_conversation"]
            if not conversation or not conn.execute("SELECT 1 FROM conversations WHERE id=?", (conversation,)).fetchone():
                found = conn.execute("SELECT id FROM conversations WHERE context=?", (task["project_id"],)).fetchone() \
                    or conn.execute("SELECT id FROM conversations WHERE context='global'").fetchone()
                conversation = found and found["id"]
            if conversation:
                conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) "
                             "VALUES(?,?,'assistant',?,'completed',?)",
                             (f"resume-{task['id']}-{int(time.time())}", conversation, text, time.time()))
            self.db.event(conn, "task.resume_stopped", {"kind": kind, "reason": reason}, task["project_id"], task["id"])

    # Waiting ----------------------------------------------------------------------------------------------------------
    async def gate(self):
        """Before the queue claims work: a task waiting to resume starts only when every free pre-check passes."""
        now = time.time()
        for task in self.db.all("SELECT * FROM tasks WHERE state='queued' AND COALESCE(retry_at,0)<=?", (now,)):
            rec = load(self.db, task["id"])
            if not rec.get("pending"):
                continue
            if not self.active(task["project_id"]):
                self.give_up(task, rec, "autonomy is Ask, so nothing resumes on its own")
            elif reason := self.over():
                self.give_up(task, rec, reason)
            elif rec.get("reset_at") and rec["reset_at"] > now:
                self.wait(task, rec, "usage", rec["reset_at"] + 5)
            else:
                if self.check is not None:
                    ok, why = await asyncio.to_thread(self.check)
                else:
                    # A retained assignment keeps its provider after the owner's selection changes.
                    selected = self.core.tasks.get(task["id"]).get("worker_route")
                    worker = model_settings.saved(self.db, task["project_id"]).get("worker") or {}
                    provider = provider_of(selected["model"]) if selected else (
                        worker.get("provider") or provider_of(worker.get("model")))
                    ok, why = await asyncio.to_thread(probe, provider, self.core.settings)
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
