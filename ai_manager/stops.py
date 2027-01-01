"""Stopping a job: the one operation behind the owner's page and the manager's `cancel` action. See README.md, "Stopping a job".

It covers worker tasks, admin jobs (host agent) and deploys. A request is saved (settings `stop:<kind>:<id>`) before
anything is signalled, so a crash in the middle still ends in stopped: Core.end/release, the runner and the resume policy
all look at the saved request, and tick() takes up any open one after a restart. Admin jobs are ended by their launcher
(ai_manager/emergency_repair.py), which reads the request from DATA/repair/stops; this module only writes that file.

States: waiting, running, stopping, stopping_after_step (a protected step or a merge finishes first), stopped,
could_not_stop, and finished for a job that reached its own end first.
"""
import asyncio
import contextlib
import contextvars
import json
import logging
import re
import signal
import threading
import time
from pathlib import Path

from . import fence, isolation, stages
from .emergency_repair import (
    ANYWAY_SECONDS,
    Job,
    Repair,
    StepLog,
    Steps,
    identity,
    stop_report,
    trim,
)

KEY, OFFER = "stop:", "stop_offer:"
OPEN = ("stopping", "stopping_after_step")
SETTLED = ("stopped", "could_not_stop", "finished")
KINDS = ("task", "host", "deploy")
WORKER_TAG = "LINKO_WORKER_TAG"  # the tag scripts/worker_launcher.py gives an isolated worker; same-user workers get it too
ANSWER_SECONDS = 600  # a question which job was meant is good this long
RECHECK_SECONDS = 60
GRACE_SECONDS = 10
AFTER_MERGE_SECONDS = 30
WHO = {"owner": "owner", "autopilot": "Autopilot"}
AFTER_MERGE = "Stopped by owner after the merge; not deployed"
NO_REQUEST = "That job does not belong to one request of the owner; stop it by its id."
CHOOSE = "Several jobs match. Ask the owner which one; never choose yourself."

RUN = contextvars.ContextVar("linko_run", default=None)  # the execution whose checks run in this thread (Core._run)
ENDED = set()  # executions being stopped: no further check command starts for them
log = logging.getLogger(__name__)

def words(text):
    return {w for w in re.findall(r"[^\W\d_]{3,}", (text or "").casefold())} - {
        "stop", "cancel", "the", "job", "task", "please", "and", "end", "kill", "abort", "halt", "that", "this", "now", "one"}


KIND_WORDS = {"host": re.compile(r"\b(?:admin|host|repair)\b|ადმინ|ჰოსტ", re.I), "deploy": re.compile(r"\bdeploy|დეპლო", re.I)}


def names(text, target, others):
    """The owner's own words identify `target` among `others`: its id (6 characters or more), a word of its title that no
    other candidate has, or its kind when it is the only one of that kind."""
    text = text or ""
    if any(len(part) >= 6 and target["id"].startswith(part) for part in re.findall(r"\b[0-9a-f]{6,32}\b", text.casefold())):
        return True
    rest = [o for o in others if (o["kind"], o["id"]) != (target["kind"], target["id"])]
    if words(text) & (words(target["title"]) - {w for o in rest for w in words(o["title"])}):
        return True
    pattern = KIND_WORDS.get(target["kind"])
    return bool(pattern and pattern.search(text) and not any(o["kind"] == target["kind"] for o in rest))


def blocker(record, detail="partial work retained on its branch"):
    return f"Cancelled by {WHO[record['by']]}" + (f"; {detail}" if detail else "")


class Stops:
    def __init__(self, core):
        self.core, self.db = core, core.db
        self.steps, self.logs = {}, {}  # execution id -> Steps of a live worker; host request id -> StepLog
        self.critical_steps, self.passed = {}, set()  # merge or file delivery being written, or already written
        self.drivers, self.checked = {}, {}
        self.lock = threading.Lock()  # one writer to the admin jobs' stop file at a time
        if core.pipeline is not None:
            core.pipeline.stopping = lambda task_id: bool(self.open("task", task_id))

    # ---- records -------------------------------------------------------------------------------------------------------
    def record(self, kind, job_id):
        return self.db.setting(f"{KEY}{kind}:{job_id}") if job_id else None

    def open(self, kind, job_id):
        """The saved stop request of a job that has not settled yet, else None."""
        record = self.record(kind, job_id)
        return record if record and record["state"] in OPEN else None

    @staticmethod
    def write(conn, record):
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (f"{KEY}{record['kind']}:{record['id']}", json.dumps(record)))

    def begin(self, conn, kind, job_id, by, route, project_id=None, conversation_id=None, title=""):
        """Save the request before anything is done about it. Runs inside the caller's transaction."""
        now = time.time()
        record = {"kind": kind, "id": job_id, "state": "stopping", "by": by, "route": route, "requested_at": now,
                  "step": "", "anyway": False, "remains": [], "project_id": project_id, "conversation_id": conversation_id,
                  "title": trim(title, 80)}
        self.write(conn, record)
        self.db.event(conn, "stop.requested", {"kind": kind, "id": job_id, "by": by, "route": route}, project_id,
                      job_id if kind == "task" else None)
        return record

    def update(self, record, **values):
        changed = {k: v for k, v in values.items() if record.get(k) != v}
        if changed:
            record.update(changed)
            with self.db.transaction() as conn:
                self.write(conn, record)
        return record

    def settle(self, record, state, *, remains=(), report="", outcome=""):
        """The verified end: final state, one event and one report in the chat that started the job. Never a manager turn."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (f"{KEY}{record['kind']}:{record['id']}",)).fetchone()
            saved = json.loads(row["value"]) if row else None
            if not saved or saved["requested_at"] != record["requested_at"] or saved["state"] == state:
                return record
            record.update(saved, state=state, step="", remains=list(remains), finished_at=time.time(), outcome=outcome)
            self.write(conn, record)
            self.db.event(conn, "stop.finished", {k: record.get(k) for k in (
                "kind", "id", "by", "route", "anyway", "state", "outcome", "remains")}, record["project_id"],
                record["id"] if record["kind"] == "task" else None)
            if report and record["by"] == "owner":
                key = f"{record['kind']}-{record['id']}-{int(record['requested_at'])}-{state}"
                self.post(conn, record, "stop-" + key, report)
        return record

    @staticmethod
    def post(conn, record, message_id, text):
        found = None
        for query, value in (("id=?", record.get("conversation_id")), ("context=?", record.get("project_id")),
                             ("context=?", "global")):
            if value and (found := conn.execute(f"SELECT id FROM conversations WHERE {query}", (value,)).fetchone()):
                break
        if found:
            conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) "
                         "VALUES(?,?,'assistant',?,'completed',?)", (message_id, found["id"], text, time.time()))

    # ---- what a worker is doing ----------------------------------------------------------------------------------------
    def observe(self, eid, method, params):
        """Follow one worker event (Core.stream)."""
        if method.startswith("item/"):
            self.follow(self.steps.setdefault(eid, Steps()), method, params)

    @staticmethod
    def follow(steps, method, params):
        """Claude's host names a call in item/started, describes it in item/updated and ends it there (claude_host.py);
        Codex sends the command with item/started and ends it with item/completed."""
        item = params.get("item") if isinstance(params, dict) else None
        if not isinstance(item, dict) or not item.get("id"):
            return
        key, kind = str(item["id"]), str(item.get("type"))
        if method == "item/updated":
            if isinstance(item.get("step"), dict):
                steps.serial = True
                steps.put(key, item["step"])
            elif item.get("status") in {"completed", "failed"}:
                steps.finish(key, item["status"] == "completed")
        elif kind in {"commandExecution", "fileChange", "webSearch", "mcpToolCall", "dynamicToolCall"} and (
                kind != "commandExecution" or "command" in item):
            if key not in steps.open:
                steps.start(key, kind, item)
            if method == "item/completed":
                steps.finish(key, item.get("status") not in {"failed", "declined"})

    def forget(self, eid):
        for known in (self.steps, self.critical_steps):
            known.pop(eid, None)
        self.passed.discard(eid)

    async def critical(self, eid, label, function, *args, **kwargs):
        """A step that is written completely or not at all (merge, file delivery). A stop waits for it."""
        future = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
        self.critical_steps[eid] = (label, future)

        def over(done):
            self.critical_steps.pop(eid, None)
            if not done.cancelled() and done.exception() is None:
                self.passed.add(eid)

        future.add_done_callback(over)
        return await asyncio.shield(future)

    def recorded(self, task_id):
        """Steps of every run of a task, from its saved events."""
        total, runs = Steps(), {}
        for row in reversed(self.db.all(
                """SELECT execution_id,kind,payload FROM events WHERE task_id=? AND kind IN ('item/started','item/updated',
                'item/completed') ORDER BY seq DESC LIMIT 4000""", (task_id,))):
            with contextlib.suppress(ValueError):
                self.follow(runs.setdefault(row["execution_id"], Steps()), row["kind"], json.loads(row["payload"]))
        for eid, found in runs.items():
            total.done += found.done
            total.open.update({(eid, key): step for key, step in enumerate(found.running())})
            total.services |= found.services
        return total

    # ---- the operation -------------------------------------------------------------------------------------------------
    async def stop(self, kind, job_id, *, by="owner", route="page", anyway=False, wait=20.0):
        """Stop one job and return its true state (view()). Harmless when repeated or when the job just finished."""
        if kind not in KINDS or not isinstance(job_id, str) or not job_id:
            raise ValueError("Unknown job")
        if anyway and (by != "owner" or route != "page"):
            raise ValueError("Stop anyway is only available on the owner's page")
        if kind == "host":
            await self.stop_host(job_id, route, anyway)
        elif kind == "deploy":
            await self.stop_deploy(job_id, by, route, anyway)
        else:
            await self.stop_task(job_id, by, route, anyway, wait)
        return await asyncio.to_thread(self.view, kind, job_id)

    # ---- worker tasks --------------------------------------------------------------------------------------------------
    def pending_deploy(self, task_id):
        from .pipeline import read
        request = read(self.core.pipeline.root / "request.json") if self.core.pipeline is not None else None
        return request if isinstance(request, dict) and request.get("task_id") == task_id and request.get("id") else None

    def stopped_deploy(self, task_id):
        """The deploy of this task's last run that the owner stopped: it is no longer pending, but it did not finish."""
        row = self.db.one("""SELECT json_extract(value,'$.id') AS id FROM settings WHERE key GLOB 'stop:deploy:*'
            AND json_extract(value,'$.task_id')=? AND json_extract(value,'$.requested_at')>=COALESCE(
            (SELECT MAX(started_at) FROM executions WHERE task_id=?),0)
            ORDER BY json_extract(value,'$.requested_at') DESC LIMIT 1""", (task_id, task_id))
        return row and row["id"]

    async def stop_task(self, task_id, by, route, anyway, wait):
        task = self.core.tasks.get(task_id)
        if task["state"] == "done" and (request := self.pending_deploy(task_id)):
            return await self.stop_deploy(request["id"], by, route, anyway)
        record = self.open("task", task_id)
        if anyway:
            if not record or not record.get("offered_at"):
                raise ValueError("Stop anyway is not offered for this job")
            self.update(record, anyway=True, state="stopping", step="")
            self.db.run("INSERT INTO events(kind,project_id,task_id,payload,created_at) VALUES('stop.anyway',?,?,?,?)",
                        (task["project_id"], task_id, json.dumps({"by": by, "route": route}), time.time()))
        if task["state"] == "queued":
            self.stop_queued(task_id, by, route)
            task = self.core.tasks.get(task_id)
        if task["state"] != "running":
            return None
        if not record:
            with self.db.transaction() as conn:
                current = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if current["state"] != "running":
                    return None
                self.begin(conn, "task", task_id, by, route, task["project_id"], task["origin_conversation"], self.title(task))
                if by == "owner":
                    self.pause_goal(conn, task_id)
        driver = self.drive(task_id)
        until = time.monotonic() + wait
        while not driver.done() and time.monotonic() < until:
            if (self.record("task", task_id) or {}).get("state") == "stopping_after_step":
                break
            await asyncio.wait({driver}, timeout=0.05)

    def check_continue(self, task_id):
        """The owner may continue a stopped task, but never beside what is left of it."""
        state = (self.record("task", task_id) or {}).get("state")
        if state in OPEN:
            raise ValueError("This task is still being stopped")
        if state == "could_not_stop":
            raise ValueError("Part of this task is still running, so it cannot continue yet")

    def stop_queued(self, task_id, by="owner", route="page", revision=None):
        """A waiting task (queued, held, scheduled, retrying) is removed in one transaction, so it can never start."""
        with self.db.transaction() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or task["state"] != "queued":
                return False
            if revision is not None and task["revision"] != revision:
                raise ValueError("Task changed; refresh before editing")
            removed = self.remove_queued(conn, task, by, route)
        self.report_removed(*removed)
        return True

    def remove_queued(self, conn, task, by, route):
        record = self.begin(conn, "task", task["id"], by, route, task["project_id"], task["origin_conversation"], self.title(task))
        conn.execute("UPDATE tasks SET state='failed',blocker=?,held=0,start_at=NULL,retry_at=NULL,revision=revision+1,"
                     "updated_at=? WHERE id=?", (blocker(record, ""), time.time(), task["id"]))
        self.db.event(conn, "task.cancel", {"by": by, "route": route}, task["project_id"], task["id"])
        if by == "owner":
            self.pause_goal(conn, task["id"])
        return record, task, bool(conn.execute("SELECT 1 FROM executions WHERE task_id=?", (task["id"],)).fetchone())

    def report_removed(self, record, task, started):
        self.settle(record, "stopped", report=stop_report(record["title"], self.recorded(task["id"]), started=started, notes=[
            *self.branch_note(task), *stages.stop_note(self.db, task["id"])]))

    async def stop_request(self, root, project_id=None, route="chat"):
        """Stop every unfinished task of one owner request (chain_root), its waiting stages included, and its pending deploy.
        All of it is saved in one transaction, so no stage can start in between and a restart carries it on (tick)."""
        removed, running = [], []
        with self.db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (stages.STOPPED + root, json.dumps(time.time())))
            for task in conn.execute("SELECT * FROM tasks WHERE chain_root=? AND (? IS NULL OR project_id=?) "
                                     "AND state IN ('queued','running') ORDER BY queued_at,rowid",
                                     (root, project_id, project_id)).fetchall():
                if task["state"] == "queued":
                    removed.append(self.remove_queued(conn, task, "owner", route))
                    continue
                running.append(task["id"])
                if not conn.execute("SELECT 1 FROM settings WHERE key=? AND json_extract(value,'$.state') IN (?,?)",
                                    (f"{KEY}task:{task['id']}", *OPEN)).fetchone():
                    self.begin(conn, "task", task["id"], "owner", route, task["project_id"], task["origin_conversation"],
                               self.title(task))
                    self.pause_goal(conn, task["id"])
        for entry in removed:
            self.report_removed(*entry)
        await asyncio.gather(*(self.stop("task", task_id, route=route) for task_id in running))
        from .pipeline import read
        deploy = (read(self.core.pipeline.root / "request.json") or {}) if self.core.pipeline is not None else {}
        if deploy.get("task_id") and self.db.one("SELECT 1 FROM tasks WHERE id=? AND chain_root=? AND (? IS NULL OR project_id=?)",
                                                 (deploy["task_id"], root, project_id, project_id)):
            deploying = {"title": "Deploy", **await self.stop("deploy", deploy["id"], route=route)}
        else:
            deploying = None
        jobs = [{"title": trim(self.title(self.core.tasks.get(i)), 80), **self.view("task", i)}
                for i in [record["id"] for record, _, _ in removed] + running] + ([deploying] if deploying else [])
        return {"status": "stop requested" if jobs else "nothing to stop", "note": "Each job's state is its own.", "jobs": jobs}

    @staticmethod
    def title(task):
        return (task["description"].strip().splitlines() or [""])[0]

    @staticmethod
    def branch_note(task):
        return [f"Its work so far is kept on branch {task['workspace_branch']}."] if task["workspace_branch"] else []

    @staticmethod
    def pause_goal(conn, task_id):
        """The owner stopped a step of an Autopilot goal: the goal waits for them instead of planning the next one."""
        goal = conn.execute("SELECT id,rounds,project_id FROM autopilot_goals WHERE task_id=? AND status='active'", (task_id,)).fetchone()
        if goal:
            from .autopilot import Goals
            conn.execute("UPDATE autopilot_goals SET status='paused',pause_reason=?,updated_at=? WHERE id=?",
                         ("You stopped its current step", time.time(), goal["id"]))
            Goals.note(conn, goal["id"], goal["rounds"], "cancel", "Step stopped by the owner", "The goal is paused", None, None)

    def drive(self, task_id):
        """The one task that carries out a running task's stop; it goes on when the caller stops waiting."""
        driver = self.drivers.get(task_id)
        if driver is None or driver.done():
            driver = self.drivers[task_id] = asyncio.create_task(self.end_task(task_id))

            def over(done):
                self.drivers.pop(task_id, None)
                if not done.cancelled() and done.exception():
                    log.error("stopping task %s failed; it is tried again", task_id, exc_info=done.exception())

            driver.add_done_callback(over)
        return driver

    def held_by_step(self, eid, record):
        """Whether a protected step of the worker must finish first; the record says which, and offers Stop anyway in time."""
        steps = self.steps.get(eid)
        found = steps.protected() if steps else None
        if not found or record.get("anyway"):
            return False
        now = time.time()
        waiting = record.get("waiting_since") or now
        self.update(record, state="stopping_after_step", step=found[1], waiting_since=waiting,
                    offered_at=record.get("offered_at") or (now if now - waiting >= ANYWAY_SECONDS else None))
        return True

    async def end_task(self, task_id):
        core, remains, eid, ended = self.core, [], None, set()
        while True:
            record, task = self.open("task", task_id), core.tasks.get(task_id)
            if not record:
                return
            if task["state"] != "running":
                break
            eid = task["lease_owner"]
            if step := self.critical_steps.get(eid):
                self.update(record, state="stopping_after_step", step=step[0])
                await asyncio.wait({step[1]}, timeout=1)
                continue
            job = core.jobs.get(eid)
            if eid in self.passed and job and not job.done():  # already written: let the run record that truthfully
                await asyncio.wait({job}, timeout=AFTER_MERGE_SECONDS)
                if job.done():
                    continue
            if self.held_by_step(eid, record):
                await asyncio.sleep(0.05)
                continue
            self.update(record, state="stopping", step="", offered_at=None)
            ENDED.add(eid)
            core.cancelling.add(eid)
            try:
                ending = asyncio.ensure_future(asyncio.to_thread(self.quit, eid, core.servers.get(eid)))
                if job:
                    job.cancel()
                    await asyncio.gather(job, return_exceptions=True)
                remains = await ending
                ended.add(eid)
                core.end(eid, "failed", blocker(record))
            finally:
                core.cancelling.discard(eid)
                self.forget(eid)
            break
        if eid is None or eid not in ended:
            last = self.db.one("SELECT id FROM executions WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (task_id,))
            remains = await asyncio.to_thread(self.quit, last["id"]) if last else []
        if record["by"] == "owner" and core.tasks.get(task_id)["state"] == "done" and (request := self.pending_deploy(task_id)):
            await self.stop_deploy(request["id"], record["by"], record["route"], False)  # requested just before the stop
            record["deploying"] = True
        self.finish_task(record, remains)

    def quit(self, eid, server=None):
        """Ask everything the run started to quit, force the rest after ten seconds and verify. Returns what is left."""
        row = self.db.one("SELECT pid,process_start FROM executions WHERE id=?", (eid,)) if eid else None
        if not row:
            return []
        job = Job(eid, name=WORKER_TAG, group=Path("/nonexistent"))
        if row["pid"] and row["process_start"] and identity(row["pid"]) == str(row["process_start"]):
            job.adopt(row["pid"], str(row["process_start"]))
        found = getattr(server, "isolation", None)
        if found is None and self.db.one("SELECT 1 FROM events WHERE execution_id=? AND kind='worker.isolation' "
                                         "AND json_extract(payload,'$.user') NOT IN ('owner')", (eid,)):
            found = isolation.detect()
        isolated, thread = [], None
        if isinstance(found, isolation.Isolation):
            thread = threading.Thread(target=lambda: isolated.extend(self.quit_isolated(found, eid)), daemon=True)
            thread.start()
        remains = job.end(GRACE_SECONDS)
        if thread:
            thread.join(GRACE_SECONDS + 60)
            if thread.is_alive():
                isolated.append("worker processes that could not be checked")
        return remains + isolated

    @staticmethod
    def quit_isolated(found, eid):
        """The same for processes of the separate worker user, through its launcher: it signals only this run's tag."""
        started, count = time.monotonic(), found.signalled(eid, signal.SIGTERM)
        while count and time.monotonic() - started < GRACE_SECONDS:
            time.sleep(0.5)
            count = found.signalled(eid, signal.SIGTERM)
        started = time.monotonic()
        while count and time.monotonic() - started < 5:
            found.signalled(eid, signal.SIGKILL)
            time.sleep(0.1)
            count = found.signalled(eid, signal.SIGKILL)
        if count is None:
            return ["worker processes that could not be checked"]
        return [f"{count} worker process{'es' if count > 1 else ''}"] if count else []

    def finish_task(self, record, remains):
        task = self.core.tasks.get(record["id"])
        merge = task["merge"] if isinstance(task["merge"], dict) else {}
        if task["state"] in {"queued", "running"}:  # left behind by a path that did not see the request: it still never starts
            self.db.run("UPDATE tasks SET state='failed',blocker=?,lease_owner=NULL,retry_at=NULL,revision=revision+1,updated_at=? WHERE id=?",
                        (blocker(record), time.time(), record["id"]))
            task = self.core.tasks.get(record["id"])
        deploying = record.pop("deploying", False)
        if task["state"] == "done" and merge.get("deployment") != AFTER_MERGE and not deploying:
            output = (self.db.one("SELECT output FROM executions WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (record["id"],)) or {}).get("output")
            text = f"Already finished before the stop: {record['title']}" + (f"\n{trim(output, 600)}" if output else "")
            return self.settle(record, "could_not_stop" if remains else "finished", remains=remains, report=text, outcome="finished")
        notes = self.branch_note(task)
        if merge.get("state") in {"merged", "already in main"}:
            notes = ["Its merge into main was already being written and is complete. " + (
                "The deploy it had requested is being stopped too; the result follows." if deploying else "It was not deployed.")]
        elif merge.get("state") == "delivered":
            notes = ["Its files were already being delivered and are complete."]
        notes += stages.stop_note(self.db, record["id"])
        report = stop_report(record["title"], self.recorded(record["id"]), remains=remains, anyway=record.get("anyway", False), notes=notes)
        return self.settle(record, "could_not_stop" if remains else "stopped", remains=remains, report=report,
                           outcome=merge.get("state") or "")

    # ---- admin jobs ----------------------------------------------------------------------------------------------------
    @property
    def repair(self):
        repair = Repair(self.core.settings.data_dir)
        repair.healthy = lambda: True  # this application is what the launcher would ask
        return repair

    def host_project(self, row):
        chat = self.db.one("SELECT project_id FROM conversations WHERE id=?", (row.get("conversation_id"),))
        return chat["project_id"] if chat else None

    async def stop_host(self, request_id, route, anyway):
        def act():
            with self.lock:
                repair = self.repair
                row = repair.receipt(request_id)
                if not row:
                    raise ValueError("Admin job not found")
                known = self.record("host", request_id)
                if repair.stop_state(row)["state"] in SETTLED:
                    return
                if not known and row["status"] == "running" and (reason := repair.stop_unsupported()):
                    raise ValueError(reason)
                if not known:
                    with self.db.transaction() as conn:
                        self.begin(conn, "host", request_id, "owner", route, self.host_project(row), row.get("conversation_id"),
                                   row.get("instructions") or "")
                try:
                    repair.stop(request_id, route, anyway=anyway)
                except ValueError:
                    if not known:  # refused: nothing was asked of the launcher, so nothing may look requested
                        self.db.run("DELETE FROM settings WHERE key=?", (f"{KEY}host:{request_id}",))
                    raise
                if anyway:
                    self.db.run("INSERT INTO events(kind,project_id,payload,created_at) VALUES('stop.anyway',?,?,?)",
                                (self.host_project(row), json.dumps({"kind": "host", "id": request_id, "by": "owner", "route": route}),
                                 time.time()))
                self.follow_host(self.record("host", request_id), repair)

        await asyncio.to_thread(act)

    def follow_host(self, record, repair=None):
        """Mirror what the launcher reports; it writes the report itself, also while the application is down."""
        repair = repair or self.repair
        row = repair.receipt(record["id"])
        if not row:
            return self.settle(record, "finished", outcome="no receipt")
        state = repair.stop_state(row)
        if state["state"] in SETTLED:
            return self.settle(record, state["state"], remains=state["remains"], outcome=row["status"])
        if not repair.stop_request(record["id"]) and record["state"] in OPEN and not repair.stop_unsupported():
            repair.stop(record["id"], record["route"])  # a crash fell between saving the request and writing the file
        return record

    def host_step(self, row):
        """The current step of a running admin job in plain words, from its log."""
        key = (row["id"], row["attempts"])
        if key not in self.logs:
            self.logs = {k: v for k, v in list(self.logs.items())[-20:]}
            self.logs[key] = StepLog(Path(self.core.settings.data_dir) / "repair" / "runs" / row["id"] / f"{row['attempts']}.jsonl",
                                     row.get("provider"))
        return self.logs[key].poll()

    # ---- deploys -------------------------------------------------------------------------------------------------------
    async def stop_deploy(self, request_id, by, route, anyway):
        if anyway:
            raise ValueError("Stop anyway is not available for a deploy: it finishes or rolls back")
        pipeline = self.core.pipeline

        def act():
            from .pipeline import read
            request = read(pipeline.root / "request.json") or {}
            record = self.open("deploy", request_id)
            if request.get("id") == request_id and not record:
                with self.db.transaction() as conn:
                    record = self.begin(conn, "deploy", request_id, by, route, request.get("project_id"),
                                        request.get("conversation_id"), "Deploy")
                    record["task_id"] = request.get("task_id")  # the page knows this deploy by its task (view)
                    self.write(conn, record)
            if record:
                self.follow_deploy(record)

        await asyncio.to_thread(act)

    def follow_deploy(self, record):
        """Withdraw it while nothing has changed; once its backup started it finishes or rolls back by its own rules."""
        from .pipeline import read
        from .progress import alive
        pipeline, request_id = self.core.pipeline, record["id"]
        request = read(pipeline.root / "request.json") or {}
        if request.get("id") == request_id:
            try:
                pipeline.withdraw(request_id)
            except fence.Busy:
                return record  # a merge, or the deploy itself just now: the next look tells which
            except ValueError:
                return self.update(record, state="stopping_after_step", step="Deploying")
        result = read(pipeline.root / "results" / f"{request_id}.json") or read(pipeline.root / "result.json") or {}
        if result.get("id") == request_id:
            stopped = result.get("status") == "cancelled"
            return self.settle(record, "stopped" if stopped else "finished", outcome=result.get("status"))  # report(): the message
        state = read(pipeline.root / "state.json") or {}
        if state.get("id") == request_id and state.get("pid") and alive(state["pid"]):
            return self.update(record, state="stopping", step="")
        with self.db.transaction() as conn:
            pipeline.post(conn, record["conversation_id"], "deploy_reported:" + request_id, pipeline.STOPPED_TEXT)
        return self.settle(record, "stopped", outcome="withdrawn")

    # ---- after restarts and in the background ------------------------------------------------------------------------------
    async def tick(self):
        """From the scheduler, every second: carry on every open stop, and look again at what could not be ended."""
        for row in self.db.all("SELECT value FROM settings WHERE key GLOB 'stop:*' "
                               "AND json_extract(value,'$.state') IN ('stopping','stopping_after_step','could_not_stop')"):
            record = json.loads(row["value"])
            try:
                if record["state"] == "could_not_stop":
                    await self.recheck(record)
                elif record["state"] in OPEN and record["kind"] == "task":
                    self.drive(record["id"])
                elif record["state"] in OPEN:
                    await asyncio.to_thread(self.follow_host if record["kind"] == "host" else self.follow_deploy, record)
            except (ValueError, OSError) as error:
                log.warning("stop of %s %s: %s", record["kind"], record["id"], error)

    async def recheck(self, record):
        if record["kind"] == "host":
            return await asyncio.to_thread(self.follow_host, record)
        key = record["id"]
        if time.monotonic() - self.checked.get(key, float("-inf")) < RECHECK_SECONDS:
            return
        self.checked[key] = time.monotonic()
        rows = self.db.all("SELECT id FROM executions WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (key,))
        remains = [name for row in rows for name in await asyncio.to_thread(self.quit, row["id"])]
        if not remains:
            self.settle(record, "stopped", report="Stopped: nothing of the earlier job runs any more.")
        elif remains != record["remains"]:
            self.update(record, remains=remains)

    async def close(self):
        for driver in list(self.drivers.values()):
            driver.cancel()
        await asyncio.gather(*self.drivers.values(), return_exceptions=True)

    # ---- what the page shows -------------------------------------------------------------------------------------------
    def view(self, kind, job_id):
        """The true state of one job."""
        state = {"kind": kind, "id": job_id, "state": "finished", "step": "", "protected": False, "stop_anyway": False, "remains": []}
        if kind == "host":
            row = self.repair.receipt(job_id)
            return {**state, **self.repair.stop_state(row)} if row else state
        record = self.record(kind, job_id)
        if kind == "task":
            task = self.core.tasks.get(job_id)
            if task["state"] == "done" and (request := self.pending_deploy(job_id)):
                return {**self.view("deploy", request["id"]), "kind": kind, "id": job_id}
            if task["state"] == "done" and not (record and record["state"] in ("stopped", "could_not_stop")) and (
                    deploy := self.stopped_deploy(job_id)):
                return {**self.view("deploy", deploy), "kind": kind, "id": job_id}
            if task["state"] == "failed" and not (record and record["state"] in SETTLED + OPEN):
                return state
            if not record or record["state"] == "finished" and task["state"] in {"queued", "running"}:
                state["state"] = {"queued": "waiting", "running": "running"}.get(task["state"], "finished")
                return state
        elif not record:
            from .pipeline import read
            request = read(self.core.pipeline.root / "request.json") or {}
            phase = (read(self.core.pipeline.root / "state.json") or {}).get("phase")
            if request.get("id") == job_id:
                state.update(state="running", protected=phase not in {None, "testing", "waiting_idle"})
            return state
        held = record["state"] == "stopping_after_step"
        return {**state, "state": record["state"], "step": record["step"] if held else "", "protected": held,
                "stop_anyway": held and bool(record.get("offered_at")), "remains": record["remains"]}

    def jobs(self, cards, activity, project_id=None, restricted=False, now=None):
        """Every job that can be stopped, from the tab's own reading (task_board.overview): its ongoing lines, then the
        waiting cards. README.md, "Stopping a job", documents each field."""
        now, found, seen = now or time.time(), [], set()
        cards = {card["id"]: card for card in cards}
        for line in activity["running"]:
            kind = line["kind"]
            job_id = line["task_id"] if kind == "task" else line["key"].removeprefix("host-") if kind == "host" else line.get("deploy_id")
            if not job_id or restricted and kind != "task":
                continue
            entry = {"kind": kind, "id": job_id, "project_id": line["project_id"], "title": trim(line["title"], 80),
                     "step": line["step"], "since": line["since"]}
            view = self.view(kind, job_id)
            if view["state"] in ("finished", "stopped"):
                continue  # only its report is still on the way
            if kind == "host":
                row = self.repair.receipt(job_id)
                entry["title"] = trim(row.get("instructions") or "Host agent", 80)
                if view["state"] == "running":
                    log = self.host_step(row)
                    entry["step"], view["protected"] = log.label(), bool(log.protected())
                    if reason := self.repair.stop_unsupported():
                        entry["cannot_stop"] = reason
            elif kind == "task" and view["state"] == "running" and job_id in cards and cards[job_id].get("phase") in {"agent", "repair"}:
                steps = self.steps.get((cards[job_id].get("execution") or {}).get("id"))
                if steps and steps.running():
                    entry["step"], view["protected"] = steps.label(), bool(steps.protected())
            seen.add((kind, job_id))
            found.append({**entry, **view, "step": view["step"] or entry["step"]})
        waiting = {"held": "Held", "scheduled": "Scheduled", "project": "Project paused", "retry": "Waiting to retry"}
        for card in cards.values():
            if card["state"] == "queued" and ("task", card["id"]) not in seen:
                found.append({**self.view("task", card["id"]), "project_id": card["project_id"], "title": trim(card["title"], 80),
                              "step": waiting.get(card["waiting"], "Queued"), "since": None})
        for row in self.db.all("SELECT value FROM settings WHERE key GLOB 'stop:*' AND json_extract(value,'$.state')='could_not_stop'"):
            record = json.loads(row["value"])  # not running for the queue, but not gone either: never hidden
            if (record["kind"], record["id"]) not in seen and (not project_id or record["project_id"] == project_id):
                found.append({**self.view(record["kind"], record["id"]), "project_id": record["project_id"], "title": record["title"],
                              "step": "Could not be ended", "since": record["requested_at"]})
        for entry in found:
            entry["elapsed"] = max(0, round(now - entry["since"])) if entry["since"] and entry["state"] != "waiting" else None
        return found

    # ---- the manager's cancel action --------------------------------------------------------------------------------------
    def candidates(self, conversation_id, restricted=False):
        """Jobs this chat started that have not ended."""
        found = [{"kind": "task", "id": row["id"], "title": trim(self.title(row), 80), "state": self.view("task", row["id"])["state"]}
                 for row in self.db.all("SELECT * FROM tasks WHERE origin_conversation=? AND state IN ('queued','running') "
                                        "ORDER BY queued_at,rowid", (conversation_id,))]
        if restricted:
            return found
        repair = self.repair
        found += [{"kind": "host", "id": row["id"], "title": trim(row.get("instructions") or "", 80), "state": repair.stop_state(row)["state"]}
                  for row in repair.line() if row.get("conversation_id") == conversation_id]
        from .pipeline import read
        request = read(self.core.pipeline.root / "request.json") or {}
        if request.get("id") and request.get("conversation_id") == conversation_id:
            found.append({"kind": "deploy", "id": request["id"], "title": "Deploy", "state": self.view("deploy", request["id"])["state"]})
        return found

    def locate(self, args, selected_project, restricted):
        """The job an action names by id, within the chat's scope."""
        if args.get("task_id"):
            task = self.core.tasks.get(args["task_id"])
            if selected_project and task["project_id"] != selected_project:
                raise ValueError("Task belongs to another project")
            return {"kind": "task", "id": task["id"], "title": trim(self.title(task), 80)}
        job_id = args["job_id"]
        if restricted:
            from .pipeline import RESTRICTED
            raise ValueError(RESTRICTED)
        if row := self.repair.receipt(job_id):
            if selected_project and self.host_project(row) != selected_project:
                raise ValueError("Admin job belongs to another project")
            return {"kind": "host", "id": job_id, "title": trim(row.get("instructions") or "", 80)}
        from .pipeline import read
        request = read(self.core.pipeline.root / "request.json") or {}
        if request.get("id") == job_id:
            if selected_project and request.get("project_id") != selected_project:
                raise ValueError("Deploy belongs to another project")
            return {"kind": "deploy", "id": job_id, "title": "Deploy"}
        if self.record("deploy", job_id):
            return {"kind": "deploy", "id": job_id, "title": "Deploy"}
        raise ValueError("Unknown job")

    async def from_chat(self, args, selected_project, params, restricted=False):
        """The manager's `cancel`: only for the owner's own typed message of this very turn, never to force a protected step.
        A waiting task of the chat's project named by its exact id is cancelled at once; anything else must be identified.
        Result notices are refused before this (followups.authorize, taint.refusal)."""
        execution_id, conversation = params.get("manager_execution_id"), params["conversation_id"]
        message = self.db.one("SELECT content FROM messages WHERE execution_id=? AND role='user' AND conversation_id=?",
                              (execution_id, conversation))
        from . import confirm, risk, taint
        if (params.get("internal") or not message or taint.turn_untrusted(self.db, execution_id)
                or self.db.setting(taint.HANDOFF_KEY + str(execution_id))):
            raise ValueError("Only the owner's own typed message can stop a job")
        text = message["content"]
        own = self.candidates(conversation, restricted)
        offer = self.db.setting(OFFER + conversation) or {}
        offered = offer.get("jobs", []) if offer.get("at", 0) > time.time() - ANSWER_SECONDS and offer.get("execution") != execution_id else []
        if args.get("whole_request"):
            return await self.request_from_chat(args, selected_project, params, restricted, text, own, offered)
        if args.get("task_id") or args.get("job_id"):
            target = self.locate(args, selected_project, restricted)
        elif len(own) == 1:
            target = own[0]
        elif not own:
            return {"status": "nothing to stop", "note": "No job of this chat is waiting or running. Name another job by its id."}
        else:
            return self.offer(conversation, execution_id, own, unnamed=True)
        # Not in answer to the question this very turn just raised, nor for a pasted text or a page the Browser opened.
        if (target["kind"] == "task" and selected_project and not (offer.get("execution") == execution_id and offer.get("unnamed"))
                and not risk.looks_pasted(text) and not confirm.not_owner_page(self.db, execution_id)
                and self.stop_queued(target["id"], route="chat")):  # False once it started: then the rule below holds
            self.db.run("DELETE FROM settings WHERE key=?", (OFFER + conversation,))
            return self.stopped_from_chat(target, self.view("task", target["id"]))
        is_own = any((c["kind"], c["id"]) == (target["kind"], target["id"]) for c in own)
        answered = [target["kind"], target["id"]] in offered
        if not (answered or len(own) == 1 and is_own or names(text, target, own)):
            view = self.view(target["kind"], target["id"])
            return self.offer(conversation, execution_id, own if is_own else [*own, {**target, "state": view["state"]}])
        self.db.run("DELETE FROM settings WHERE key=?", (OFFER + conversation,))
        return self.stopped_from_chat(target, await self.stop(target["kind"], target["id"], route="chat"))

    async def request_from_chat(self, args, selected_project, params, restricted, text, own, offered):
        """`cancel` with whole_request: the named task's request, or this chat's only one. The owner's words must fit it."""
        from . import confirm, risk
        conversation, execution_id = params["conversation_id"], params.get("manager_execution_id")
        roots = {job["id"]: self.core.tasks.get(job["id"])["chain_root"] for job in own if job["kind"] == "task"}
        if args.get("task_id"):
            target = self.locate({"task_id": args["task_id"]}, selected_project, restricted)
            root = self.core.tasks.get(target["id"])["chain_root"]
        else:
            found = set(roots.values())
            if len(found) > 1:
                return self.offer(conversation, execution_id, own, unnamed=True)
            root = next(iter(found), None)
        if not root:
            raise ValueError(NO_REQUEST)
        members = [{"kind": "task", "id": row["id"], "title": trim(self.title(row), 80)} for row in self.db.all(
            "SELECT id,description FROM tasks WHERE chain_root=? AND (? IS NULL OR project_id=?)",
            (root, selected_project, selected_project))]
        from .pipeline import read
        deploying = (read(self.core.pipeline.root / "request.json") or {}).get("task_id") if self.core.pipeline is not None else None
        others = [job for job in own if (roots[job["id"]] != root if job["kind"] == "task"
                                         else job["kind"] != "deploy" or deploying not in {m["id"] for m in members})]
        mine = [job for job in own if job not in others]
        if (risk.looks_pasted(text) or confirm.not_owner_page(self.db, execution_id) or not (
                mine and not others or any([job["kind"], job["id"]] in offered or names(text, job, others) for job in members))):
            return self.offer(conversation, execution_id, own if mine else [*own, *members[:10]])
        self.db.run("DELETE FROM settings WHERE key=?", (OFFER + conversation,))
        return await self.stop_request(root, selected_project, route="chat")

    def stopped_from_chat(self, target, state):
        context = self.core.tasks.context(self.core.tasks.get(target["id"])) if target["kind"] == "task" else {}
        return {**context, **state, "title": target["title"]}

    def offer(self, conversation, execution_id, jobs, unnamed=False):
        before = self.db.setting(OFFER + conversation) or {}
        unnamed = unnamed or before.get("execution") == execution_id and before.get("unnamed", False)
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (OFFER + conversation, json.dumps({"at": time.time(), "execution": execution_id, "unnamed": unnamed,
                                                            "jobs": [[j["kind"], j["id"]] for j in jobs]})))
        return {"status": "choose", "note": CHOOSE, "candidates": jobs}
