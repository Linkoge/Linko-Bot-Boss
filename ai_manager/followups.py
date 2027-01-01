"""Bounded automatic follow-ups: what a manager turn started by a worker result notice may do. See README.md.

A result notice is application transport; the authorization is the owner's ORIGINAL request, and only for finishing or
fixing that. It allows `delegate` and `continue` (a normal queued task) and, with stricter checks, a deploy retry or host
repair (routine_recovery.py): together at most LIMIT times per owner-typed request (the chain root), never twice for the
same failure cause in a row, never for paused or offline projects. It may also `release` an independent queued task of the
same project with `parallel` (authorize_release): that work is already authorized, so it is not counted.
Every other action is rejected here, by the application, whatever the manager model says. With the owner's auto
mode on (auto_mode.py), a notice turn may also `delegate` a NEW task with followup_trigger 'auto', within its limits.

Loop stop: every follow-up and auto task records the failure signature it was started to fix (failure_signature: the
failing test ids, else the normalized error line). When that task fails again with the same signature (two in a row),
automatic follow-ups for the whole task chain (every task linked by chain_parent) stop: an `autonomy.loop_stopped`
event, one plain line in the chat, and every later follow-up or auto task from that chain is refused.
"""

import hashlib
import json
import re
import time

from . import sensitive, stages
from .core import REPAIR_ROUNDS
from .routine_recovery import ACTIONS as RECOVERY
from .routine_recovery import AFTER_REPAIR, Recovery

LIMIT = 3
TRIGGERS = ("repair_exhausted", "incomplete", "deploy_failed")
# Read-only actions are harmless in a notice turn; save_todo is allowed only as an 'idea' (see authorize).
NOTICE_READS = {"deployment_status", "repair_status", "list_todos", "read_document", "list_files", "search_code",
                "screenshot", "read_memory", "read_project", "list_memory", "list_history", "read_task", "read_result",
                "list_tasks", "read_history", "auto_summary"}
REFUSED = "; a worker result notice is not explicit owner authorization, so the owner decides what happens next"
KIND = "task.auto_followup"
STOPPED = "autonomy.loop_stopped"
FAILED_TEST = re.compile(r"\b((?:[\w.-]+/)*test_[\w.-]*\.py::[\w\[\]./:-]+)")
ERROR_LINE = re.compile(r"\b\w*(error|exception|failed|failure|traceback|assert)\w*\b", re.I)


def refuse(why):
    return ValueError("Automatic follow-up refused: " + why + REFUSED)


def cause_key(trigger, text):
    """Stable identity of a failure cause: ids, hashes, numbers and spacing do not make a failure 'different'."""
    text = re.sub(r"\b[0-9a-f]{7,}\b", "#", (text or "").lower())
    text = re.sub(r"\d+", "#", text)
    return trigger + ":" + re.sub(r"\s+", " ", text).strip()[:240]


def failure_signature(text):
    """What makes two failures 'the same': the failing test ids when the text names any, else the first error line
    with ids, hashes and numbers normalized. None for an empty text."""
    text = text or ""
    tests = sorted({t.rstrip(":.") for t in FAILED_TEST.findall(text)})
    if tests:
        return "tests:" + ",".join(tests[:20])
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    line = next((x for x in lines if ERROR_LINE.search(x)), lines[0])
    return cause_key("error", line)


class Followups:
    KIND = KIND

    def __init__(self, db, registry, pipeline, level=None):
        from .auto_mode import AutoMode
        self.db, self.registry, self.pipeline = db, registry, pipeline
        self.auto = AutoMode(db, registry, level)
        self.recovery = Recovery(self)
        self.checked = {}  # task id -> updated_at already looked at by check_loops
        self.loops_at = float("-inf")

    # Loop stop ---------------------------------------------------------------------------------------------------------

    def chain_of(self, task_id):
        """The first task of the chain (followed through chain_parent)."""
        seen = []
        while task_id and task_id not in seen and len(seen) < 100:
            seen.append(task_id)
            row = self.db.one("SELECT chain_parent FROM tasks WHERE id=?", (task_id,))
            task_id = row and row["chain_parent"]
        return seen[-1] if seen else None

    def stopped(self, task_id):
        chain = self.chain_of(task_id)
        return bool(chain and self.db.one("SELECT 1 FROM events WHERE kind=? AND json_extract(history_text(payload),"
                                          "'$.chain')=?", (STOPPED, chain)))

    def last_step(self, task_id):
        """The latest automatic step recorded for this task: what started or continued it, or a recovery step after it."""
        row = self.db.one("SELECT payload FROM events WHERE kind IN (?,?) AND task_id=? ORDER BY seq DESC LIMIT 1",
                          (KIND, "task.auto_started", task_id))
        return row and json.loads(row["payload"])

    def made_for(self, task_id):
        """The failure signature the latest automatic step for this task was meant to fix, or None."""
        return (self.last_step(task_id) or {}).get("failure")

    def stop(self, task_id, signature, conversation=None):
        """Stop automatic follow-ups for the task's chain, once, and say so in the chat."""
        chain = self.chain_of(task_id)
        if not chain or self.stopped(task_id):
            return False
        task = self.db.one("SELECT project_id,origin_conversation FROM tasks WHERE id=?", (task_id,))
        shown = signature.split(":", 1)[-1][:160]
        text = (f"Stopped automatic follow-ups: the same failure came back twice in a row ({shown}). "
                "I will not start another fix for it on my own; tell me how to continue.")
        with self.db.transaction() as conn:
            self.db.event(conn, STOPPED, {"chain": chain, "task": task_id, "signature": signature},
                          task and task["project_id"], task_id)
            for candidate in (conversation, task and task["origin_conversation"]):
                if candidate and conn.execute("SELECT 1 FROM conversations WHERE id=?", (candidate,)).fetchone():
                    key = hashlib.sha256(chain.encode()).hexdigest()[:24]
                    conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) "
                                 "VALUES(?,?,'assistant',?,'completed',?)", ("loop-stop-" + key, candidate, text,
                                                                               time.time()))
                    break
        return True

    def guard_loop(self, source, signature, conversation=None):
        """Refuse a follow-up from a stopped chain, or stop the chain when the source failed the same way again."""
        if self.stopped(source["task_id"]):
            raise refuse("automatic follow-ups for this task chain were stopped after the same failure repeated; "
                         "tell the owner what is still open")
        if signature and self.made_for(source["task_id"]) == signature:
            self.stop(source["task_id"], signature, conversation)
            raise refuse("the same failure repeated twice in a row, so automatic follow-ups for this task chain "
                         "stop here; tell the owner what failed")

    def check_loops(self, days=2, every=30):
        """From the scheduler (at most every `every` seconds): stop chains whose follow-up just failed with the
        failure it was started to fix."""
        if time.monotonic() - self.loops_at < every:
            return []
        self.loops_at = time.monotonic()
        rows = self.db.all(
            """SELECT e.task_id,e.payload,t.blocker,t.updated_at FROM events e JOIN tasks t ON t.id=e.task_id
            WHERE e.kind IN (?,?) AND t.state='failed' AND e.created_at>? ORDER BY e.seq""",
            (KIND, "task.auto_started", time.time() - days * 86400))
        stopped = []
        for row in rows:
            if self.checked.get(row["task_id"]) == row["updated_at"]:
                continue
            self.checked[row["task_id"]] = row["updated_at"]
            if (self.last_step(row["task_id"]) or {}).get("action") in RECOVERY:
                continue  # the task has not run since that step: its old failure is not a new one
            signature = failure_signature(row["blocker"])
            if signature and self.made_for(row["task_id"]) == signature and self.stop(row["task_id"], signature):
                stopped.append(row["task_id"])
        return stopped

    def source(self, execution_id):
        """The worker result a notice turn reports (the application's own delivery link), or None."""
        return self.db.one(
            """SELECT e.id AS execution_id,e.task_id,t.project_id,t.state,t.rounds,t.blocker,t.chain_root,t.revision,t.fast
            FROM executions e JOIN tasks t ON t.id=e.task_id WHERE e.delivery_execution=?""", (execution_id,))

    def used(self, root):
        rows = self.db.all("SELECT payload FROM events WHERE kind=? AND json_extract(history_text(payload),'$.root')=? "
                           "ORDER BY seq", (KIND, root))
        return [json.loads(r["payload"]) for r in rows]

    def require_open(self, project_id):
        project = self.registry.get(project_id)
        if project["status"] != "active":
            raise refuse(f"the project is {project['status']}")
        if project.get("github_tier") == "offline":
            raise refuse("the project is offline")

    def authorize(self, action, args, selected_project, params):
        """Gate for a manager action triggered by a result notice. Returns None, or the follow-up plan for delegate, continue,
        deploy and emergency_repair (the limit and the loop guard are applied by reserve(), inside the task's own transaction)."""
        if action == "save_todo":
            if args.get("kind") != "idea":
                raise refuse("a notice may only record suggestions as To-Dos of kind 'idea'")
            if args.get("todo_id"):
                entry = self.db.one("SELECT kind FROM todos WHERE id=?", (args["todo_id"],))
                if not entry or entry["kind"] != "idea":
                    raise refuse("a notice may not change a To-Do that is not an idea")
            return None
        if action == "archive_todo":  # finished work clears its leftover copy; Todos.remove checks the task and the project
            if not self.source(params.get("manager_execution_id")):
                raise refuse("there is no worker result in this turn")
            entry = self.db.one("SELECT kind FROM todos WHERE id=?", (args.get("todo_id"),))
            if not entry or entry["kind"] != "ready" or not args.get("task_id"):
                raise refuse("a notice may only archive a ready To-Do, with the task_id of the done task that finished it")
            return None
        if action in NOTICE_READS:
            return None
        if action in RECOVERY:
            return self.recovery.authorize(action, args, selected_project, params)
        if action == "release" and args.get("parallel") is True:
            return self.authorize_release(args, selected_project, params)
        if action not in {"delegate", "continue"}:
            raise refuse(f"{action} always needs an owner-typed message")
        if args.get("todos"):
            raise refuse("starting To-Dos needs an owner-typed message")
        # The always-ask list (sensitive.py, RULES.md rule 14) holds even on Full: the owner decides these.
        intended = "\n".join(str(args.get(k) or "") for k in ("objective", "details", "acceptance", "reason"))
        if categories := sensitive.classify_text(intended):
            raise refuse(sensitive.refusal(categories))
        source = self.source(params.get("manager_execution_id"))
        if source and source["state"] == "failed" and source["blocker"].startswith("Cancelled by owner"):
            raise refuse("the owner stopped that task: no repair rounds or follow-ups")
        if source and source["chain_root"] and self.db.setting(stages.STOPPED + source["chain_root"]):
            raise refuse("the owner stopped this whole request")
        if action == "continue" and args.get("dependencies") is not None:
            raise refuse("only the owner's typed message changes what a task waits for")
        if self.recovery.step_of_turn(params.get("manager_execution_id")):
            raise refuse("this result already started a recovery step; wait for its outcome")
        if args.get("followup_trigger") == "auto":
            plan = self.auto.authorize(action, args, selected_project, source)
            self.guard_loop(source, plan.get("failure"), params.get("conversation_id"))
            return plan
        if not source:
            raise refuse("there is no worker result to follow up")
        if not source["chain_root"]:
            raise refuse("that task did not come from an owner-typed request")
        project_id = args.get("project_id") or selected_project
        if project_id != source["project_id"]:
            raise refuse("a follow-up stays in the project of the result")
        self.require_open(project_id)
        if source["state"] not in {"done", "failed"}:
            raise refuse("the result is no longer current")
        if action == "continue":
            task = self.db.one("SELECT project_id,chain_root,state,blocker,held FROM tasks WHERE id=?", (args.get("task_id"),))
            if not task or task["project_id"] != project_id or task["chain_root"] != source["chain_root"]:
                raise refuse("continue is only for a task of the same request")
            if task["state"] == "failed" and task["blocker"].startswith("Cancelled"):
                raise refuse("that task was stopped; only the owner continues it")
            if task["state"] == "queued" and task["held"]:
                raise refuse("that task is held; only the owner's typed message releases it")
        elif args.get("task_id"):
            raise refuse("use continue to add instructions to an existing task")
        trigger = args.get("followup_trigger")
        failure = self.recovery.failure(source)
        if self.recovery.repaired(failure) == "succeeded":  # the host was the cause and is fixed: the task may finish now
            self.guard_loop(source, None, params.get("conversation_id"))
            return {"root": source["chain_root"], "parent": source["task_id"], "trigger": AFTER_REPAIR, "action": action,
                    "cause": f"{AFTER_REPAIR}:{failure['id']}", "failure": failure["text"] and failure_signature(failure["text"])}
        if trigger not in TRIGGERS:
            raise refuse("followup_trigger must be one of " + ", ".join(TRIGGERS))
        if trigger == "repair_exhausted":
            if source["state"] != "failed" or source["rounds"] < REPAIR_ROUNDS or "Cancelled" in source["blocker"]:
                raise refuse("the task did not fail after using all its repair rounds")
            text = source["blocker"]
        elif trigger == "deploy_failed":
            last = (self.pipeline.status(project_id) or {}).get("last_result") or {}
            if (last.get("task_id") != source["task_id"] or last.get("status") not in {"failed", "rolled_back"}
                    or not last.get("repairable") or self.db.setting(f"stop:deploy:{last.get('id')}")):
                raise refuse("no failed or rolled-back deploy for a code reason is recorded for this task")
            text = last.get("reason", "")
        else:
            text = args.get("reason", "").strip()
            if source["state"] != "done" or not text:
                raise refuse("incomplete needs a finished task and a reason naming what is not done")
        signature = failure_signature(text) if trigger != "incomplete" else None
        self.guard_loop(source, signature, params.get("conversation_id"))
        return {"root": source["chain_root"], "parent": source["task_id"], "trigger": trigger,
                "cause": cause_key(trigger, text), "action": action, "failure": signature}

    def authorize_release(self, args, selected_project, params):
        """A result turn lets a QUEUED task of the same project start beside running work. It only sets that task's flag, once
        (Tasks.run_beside, which also refuses a held, scheduled, running or finished task), so it is no follow-up."""
        source = self.source(params.get("manager_execution_id"))
        if not source:
            raise refuse("there is no worker result in this turn")
        project_id = args.get("project_id") or selected_project
        task = self.db.one("SELECT id,project_id,chain_root FROM tasks WHERE id=?", (args.get("task_id"),))
        if not task or project_id != source["project_id"] or task["project_id"] != project_id:
            raise refuse("a parallel start stays in the project of the result")
        self.require_open(project_id)
        if (source["blocker"].startswith("Cancelled") or any(self.db.setting("stop:task:" + i) for i in (source["task_id"], task["id"]))
                or any(root and self.recovery.stopped_by_owner(root) for root in (source["chain_root"], task["chain_root"]))):
            raise refuse("the owner stopped this work")

    def reserve(self, conn, plan, task_id, params, summary):
        """Count this follow-up against its chain (limit, loop guard), record it and tell the originating chat.
        Runs inside the caller's transaction, so a refusal leaves no task behind. Returns the follow-up number."""
        if plan.get("auto"):
            return self.auto.reserve(conn, plan, task_id, params, summary)
        previous = self.used(plan["root"])
        if len(previous) >= LIMIT:
            raise refuse(f"the limit of {LIMIT} automatic follow-ups for this request is reached; tell the owner what is still open")
        if previous and previous[-1]["cause"] == plan["cause"]:
            raise refuse("it would repeat the failure cause of the previous follow-up; tell the owner what is still open")
        number = len(previous) + 1
        task = conn.execute("SELECT project_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        request = conn.execute("SELECT id,content FROM messages WHERE execution_id=? AND role='user' ORDER BY rowid LIMIT 1",
                               (plan["root"],)).fetchone()
        self.db.event(conn, KIND, {"root": plan["root"], "number": number, "cause": plan["cause"], "trigger": plan["trigger"],
                                   "action": plan["action"], "source_task": plan["parent"],
                                   "failure": plan.get("failure"), "reason": plan.get("reason") or summary[:300],
                                   "request": request and request["id"], **plan.get("extra", {})},
                      task["project_id"], task_id, params.get("manager_execution_id"))
        line = " ".join((summary or "").split())[:120] or "continuing the original request"
        if request:  # which request this step belongs to
            line += f' (for your request: "{" ".join(request["content"].split())[:80]}")'
        conversation = params.get("conversation_id")
        if conversation and conn.execute("SELECT 1 FROM conversations WHERE id=?", (conversation,)).fetchone():
            key = hashlib.sha256(f"{plan['root']}:{number}".encode()).hexdigest()[:24]
            conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) "
                         "VALUES(?,?,'assistant',?,'completed',?)",
                         ("followup-" + key, conversation, f"Auto follow-up {number}/{LIMIT}: {line}", time.time()))
        return number
