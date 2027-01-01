"""Routine recovery inside the owner's own request: what a result notice turn may do beyond `delegate` and `continue`.

A clear owner request to fix something or finish a deployment covers the whole job. When a later step needs a failed deploy
retried or the host repaired, the turn started by the result may call `deploy` or `emergency_repair` without a second
message. The application, not the manager, checks the link (authorize): the task chain has a root message the owner typed;
the step stays in that task's project; nothing in the chain is untrusted, stopped or still queued; and the application's own
records show the need. Each step counts in the one limit of automatic follow-ups (followups.LIMIT) and obeys the same loop
stop. A step on the always-ask list (sensitive.py) is refused, and the owner is asked.

Neither a deploy that failed for a host reason nor a finished host repair ends a task run, so tick() and deploy_failed()
hand the manager one more result for that task (wake). See docs/SECURITY.md, "Routine recovery".
"""

import hashlib
import json
import re
import time

from . import confirm, harness, risk, sensitive, stages, taint
from .db import new_id
from .emergency_repair import Repair

DEPLOY, REPAIR = "deploy", "emergency_repair"
ACTIONS = (DEPLOY, REPAIR)
FAILED = ("failed", "rolled_back", "rollback_failed")
EXPIRED = "deploy request expired"  # the reason of a withdrawn request nobody finished (deploy.py, Pipeline.expire)
REPORTED = "task.recovery_reported"
AFTER_REPAIR = "after_repair"
COPIED_WORDS = 12
DAYS = 2
ASK = ("; end your reply with one short question to the owner, and act only after their next typed message agrees. Their "
       "original request is not that answer")


def repair_key(execution_id):
    """The one host repair a manager turn can submit (idempotent)."""
    return "manager:" + str(execution_id)


def repair_id(execution_id):
    return hashlib.sha256(repair_key(execution_id).encode()).hexdigest()[:32]  # as Repair.submit names its receipt


def owner_request(db, root):
    """The owner's own typed message at the root of a task chain, else None. Fails closed when its origin is not recorded."""
    from .chat import owner_authored
    if (not root or not owner_authored(db, root) or db.setting(confirm.TYPED + root) is not True
            or db.setting(taint.HANDOFF_KEY + root) or taint.turn_untrusted(db, root)):
        return None
    row = db.one("SELECT id,content FROM messages WHERE execution_id=? AND role='user' ORDER BY rowid LIMIT 1", (root,))
    return None if not row or risk.looks_pasted(row["content"]) else row


# An order to a root agent is read more strictly than a queued task's objective.
WEAKENS = re.compile(r"\b(world[- ](readable|writ(e)?able)|chmod\s+(-\w+\s+)*[0-7]?77[67]|a\+rwx|expos(e|es|ing)\b|public(ly)?\s+(\w+\s+)?"
                     r"(reachable|accessible|available|access)|unauthenticated|remote\s+access|funnel|open(ing)?\s+(\w+\s+){0,3}ports?|"
                     r"(disable|turn\s+off|switch\s+off|bypass)\s+(\w+\s+){0,3}(auth\w*|firewall|logins?|passwords?))", re.I)
FILE_ACLS = re.compile(r"\b(file(system)?|folder|directory)\s+acls?\b", re.I)  # scoped permissions, not who can get in


def always_ask(text):
    """The always-ask categories of a host repair order ([] when none)."""
    text = FILE_ACLS.sub("file permissions", text)
    found = set(sensitive.classify_text(text))
    if WEAKENS.search(text) or sensitive.SENSITIVE_PATHS.search(text):
        found.add(sensitive.ACCOUNTS)
    if sensitive.DELETES.search(text):
        found.add(sensitive.DELETION)
    if sensitive.HIDDEN.search(text):
        found.add(sensitive.UNCLEAR)
    return sorted(found)


def runs_of_words(text):
    words = (text or "").lower().split()
    return {" ".join(words[i:i + COPIED_WORDS]) for i in range(len(words) - COPIED_WORDS + 1)}


class Recovery:
    def __init__(self, followups):
        self.followups, self.db = followups, followups.db
        self.checked_at = float("-inf")

    # What the application knows ------------------------------------------------------------------------------------------

    def repair(self, job):
        return Repair(self.db.path.parent).receipt(job)

    def asks(self, project_id):
        level = self.followups.auto.level
        return harness.manager_turn(self.db, project_id)[1] == "ask" and not (level and level.full())

    def untrusted(self, root):
        return self.db.one("SELECT 1 FROM events e JOIN tasks t ON t.id=e.task_id WHERE t.chain_root=? AND e.kind=?",
                           (root, taint.EVENT))

    def stopped_by_owner(self, root):
        """The owner stopped a task, a deploy or a host repair of this request."""
        if self.db.one("SELECT 1 FROM tasks WHERE chain_root=? AND state='failed' AND blocker LIKE 'Cancelled by%'", (root,)):
            return True
        if self.db.setting(stages.STOPPED + root):
            return True
        return any(self.db.setting("stop:host:" + step["job"]) for step in self.followups.used(root) if step.get("job"))

    def expired(self, receipt):
        return receipt.get("status") == "cancelled" and str(receipt.get("reason", "")).startswith(EXPIRED)

    def failed_deploy(self, project_id, root):
        """The project's latest deploy receipt when it is a failed deploy of a task of this request, else None."""
        last = (self.followups.pipeline.status(project_id) or {}).get("last_result") or {}
        if not (last.get("status") in FAILED or self.expired(last)) or self.db.setting(f"stop:deploy:{last.get('id')}"):
            return None
        task = self.db.one("SELECT 1 FROM tasks WHERE id=? AND chain_root=? AND fast=0", (last.get("task_id"), root))
        return last if task else None

    def failure(self, source):
        """What is wrong now, from the application's records: the task it belongs to, an id that changes with every new
        failure, the recorded reason (None for a finished task) and the deploy receipt."""
        if last := self.failed_deploy(source["project_id"], source["chain_root"]):
            return {"task": last["task_id"], "id": "deploy:" + str(last["id"]), "text": last.get("reason", ""), "deploy": last}
        return {"task": source["task_id"], "id": f"task:{source['task_id']}:{source['revision']}", "deploy": None,
                "text": source["blocker"] if source["state"] == "failed" else None}

    def repaired(self, failure):
        """The status of the host repair already made for exactly this failure, else None."""
        step = self.followups.last_step(failure["task"])
        if not step or step.get("action") != REPAIR or step.get("failure_id") != failure["id"]:
            return None
        return (self.repair(step["job"]) or {}).get("status", "pending")

    # The gate ------------------------------------------------------------------------------------------------------------

    def step_of_turn(self, execution_id):
        row = self.db.one("SELECT payload FROM events WHERE kind=? AND execution_id=? AND json_extract(history_text(payload),"
                          "'$.action') IN (?,?)", (self.followups.KIND, execution_id, *ACTIONS))
        return row and json.loads(row["payload"])

    def allowed(self, source, project_id):
        """The link to the owner's request, checked when the step is planned and again when it is recorded."""
        from .followups import refuse
        root = source and source["chain_root"]
        if not source:
            raise refuse("there is no worker result to follow up")
        if not root:
            raise refuse("that task did not come from an owner-typed request")
        request = owner_request(self.db, root)
        if not request:
            raise refuse("the request behind that task is not a message the owner typed (pasted, automatic or unknown origin)")
        if project_id != source["project_id"]:
            raise refuse("a follow-up stays in the project of the result")
        self.followups.require_open(project_id)
        if self.asks(project_id):
            raise refuse("the project's autonomy is 'ask': report the result to the owner and wait")
        if self.stopped_by_owner(root):
            raise refuse("the owner stopped work of this request; only the owner continues it")
        if self.untrusted(root):
            raise refuse("a task of this request touched outside content (RULES.md rule 15)")
        # A stage that waits for the owner's answer or for the very work that failed is not work in progress.
        if self.db.one(f"""SELECT 1 FROM tasks t WHERE chain_root=? AND (state='running' OR
                (state='queued' AND held=0 AND NOT {stages.unmet_sql('t')}))""", (root,)):
            raise refuse("the normal queue is still working on this request; wait for its result")
        if self.followups.pipeline.pending():
            raise refuse("a deploy is already requested; wait for its result")
        return request

    def authorize(self, action, args, selected_project, params):
        """The plan of a deploy retry or host repair asked for in a notice turn, or a refusal."""
        from .followups import cause_key, failure_signature, refuse
        execution_id = params.get("manager_execution_id")
        if earlier := self.step_of_turn(execution_id):
            if earlier["action"] == action:
                return {"replay": True}
            raise refuse("this result already started a recovery step; wait for its outcome")
        source = self.followups.source(execution_id)
        project_id = args.get("project_id") or selected_project or (source and source["project_id"])
        request = self.allowed(source, project_id)
        if source["state"] not in {"done", "failed"} or source["fast"]:
            raise refuse("the result is no longer current")
        failure = self.failure(source)
        last, before = failure["deploy"], self.repaired(failure)
        if before and before != "succeeded":
            raise refuse("the host repair for this failure " + ("did not succeed" if before == "failed" else "is not finished"))
        reason = " ".join(str(args.get("reason") or "").split())
        code = last and last.get("repairable") and last["status"] != "rollback_failed"
        if action == DEPLOY:
            if not last:
                raise refuse("no failed deploy of this request is recorded")
            if args.get("task_id") not in (None, last["task_id"]):
                raise refuse("only the failed deploy of this request is retried")
            if code:
                raise refuse("that deploy failed for a code reason: fix it with delegate or continue")
            if last["status"] == "rollback_failed" and not before:
                raise refuse("the service was not restored, so it needs host repair before another deploy")
            if not self.followups.pipeline.deployable(project_id):
                raise refuse("the project has no deploy setup")
            reason = reason or failure["text"]
        else:
            if before:
                raise refuse("the host repair for this failure is done; finish with a deploy retry, continue or delegate")
            if code and source["state"] != "failed":
                raise refuse("that deploy failed for a code reason: the normal repair rounds come first")
            if not reason:
                raise refuse("a host repair needs a reason: why the normal queue and deploy path cannot do this work")
            self.check_words(args, reason, source["chain_root"], request)
        signature = failure_signature(failure["text"]) if failure["text"] else None
        self.followups.guard_loop({"task_id": failure["task"]}, None if before else signature, params.get("conversation_id"))
        trigger = "deploy_failed" if last else "repair_exhausted" if source["state"] == "failed" else "incomplete"
        return {"root": source["chain_root"], "parent": failure["task"], "trigger": AFTER_REPAIR if before else trigger,
                "cause": f"{AFTER_REPAIR}:{failure['id']}" if before else cause_key(trigger, failure["text"] or reason),
                "action": action, "failure": signature, "reason": reason, "project": project_id, "source": source,
                "extra": {"failure_id": failure["id"], **({"job": repair_id(execution_id)} if action == REPAIR else {})}}

    def check_words(self, args, reason, root, request):
        """The repair order is the manager's own words about the owner's request: none of the four things that always ask, no
        outside address and nothing copied from a worker's report."""
        from .followups import refuse
        text = "\n".join([*(str(args.get(k) or "") for k in ("objective", "details", "acceptance")), reason])
        if not str(args.get("objective") or "").strip():
            raise refuse("a host repair needs an objective")
        if categories := always_ask(text):
            raise refuse(sensitive.refusal(categories) + ASK)
        if outside := taint.at_creation(text):
            raise refuse("the repair " + outside[0])
        mine = runs_of_words(text) - runs_of_words(request["content"])
        for row in self.db.all("SELECT substr(e.output,-200000) AS output FROM executions e JOIN tasks t ON t.id=e.task_id "
                               "WHERE t.chain_root=? AND e.id NOT IN (SELECT execution_id FROM events WHERE kind=? AND "
                               "task_id=t.id) ORDER BY e.rowid DESC LIMIT 20", (root, REPORTED)):
            if mine & runs_of_words(row["output"]):
                raise refuse("the repair order repeats a worker's report; write it from the owner's request and the "
                             "application's own records")

    def reserve(self, conn, plan, params):
        """Inside the caller's transaction, right before the step starts: check the link again, then count and show it."""
        from .followups import refuse
        turn = conn.execute("SELECT stop_requested,finished_at FROM executions WHERE id=?",
                            (params.get("manager_execution_id"),)).fetchone()
        if not turn or turn["stop_requested"] or turn["finished_at"] is not None:
            raise refuse("this manager turn has stopped")
        self.allowed(plan["source"], plan["project"])
        label = "retrying the deploy" if plan["action"] == DEPLOY else "host repair"
        return self.followups.reserve(conn, plan, plan["parent"], params, f"{label}: {plan['reason']}")

    def order(self, objective, plan):
        """The host agent's instructions: the manager's objective plus the application's own frame and the owner's words."""
        project = self.followups.registry.get(plan["project"])
        request = owner_request(self.db, plan["root"])
        return (f"{objective.strip()}\n\n"
                "Added by the application: this is an automatic step of the owner's request quoted below. That request "
                "authorizes routine, reversible work inside its scope. It is not the owner's confirmation for any of the four "
                "things that always wait for them: stop and ask for those.\n"
                f"Stay with the project {project['name']} at {project['path']} and the host settings this work needs. Repair "
                "only what blocks the normal queue or deploy, and do not deploy yourself: the application retries through the "
                "normal path, which keeps its tests, backup, health check and rollback.\n"
                f"Why the normal path cannot do it: {plan['reason'][:600]}\n"
                f"The owner's request: {request['content'][:1500]}")

    # One more result for the manager -------------------------------------------------------------------------------------

    def wake(self, task_id, key, status, text):
        """Hand the manager one more result for this task, once per `key`, when a recovery step could be allowed."""
        task = self.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if (not task or task["fast"] or task["state"] not in {"done", "failed"} or not owner_request(self.db, task["chain_root"])
                or self.untrusted(task["chain_root"]) or self.stopped_by_owner(task["chain_root"]) or self.asks(task["project_id"])):
            return False
        last = self.db.one("SELECT output FROM executions WHERE task_id=? ORDER BY started_at DESC,rowid DESC LIMIT 1", (task_id,))
        now, eid = time.time(), new_id()
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM events WHERE kind=? AND task_id=? AND json_extract(history_text(payload),'$.of')=?",
                            (REPORTED, task_id, key)).fetchone():
                return False
            # A finished run of its own, as for a deploy that could not be fixed; the worker's report stays readable in it.
            conn.execute("""INSERT INTO executions(id,task_id,project_id,agent_id,status,output,error,started_at,finished_at,
                worktree,branch,delivery) VALUES(?,?,?,'execution',?,?,?,?,?,?,?,'pending')""",
                         (eid, task_id, task["project_id"], status, "\n\n".join(filter(None, ((last or {}).get("output"), text))),
                          text if status == "failed" else "", now, now, task["workspace"], task["workspace_branch"]))
            self.db.event(conn, REPORTED, {"of": key, "text": text}, task["project_id"], task_id, eid)
        return True

    def deploy_failed(self, receipt):
        """A new deploy receipt that no repair round can fix: the manager gets a result turn to finish the request."""
        if (not (receipt.get("status") in FAILED or self.expired(receipt)) or receipt.get("source") not in {"auto", "owner"}
                or receipt.get("repairable") and receipt["status"] != "rollback_failed"
                or self.db.setting(f"stop:deploy:{receipt.get('id')}")):
            return False
        return self.wake(receipt.get("task_id"), "deploy:" + str(receipt["id"]), "failed",
                         f"From the application: the deploy of this task {receipt['status'].replace('_', ' ')}, and not for a "
                         f"code reason: {str(receipt.get('reason', ''))[:300]}")

    def tick(self, every=10):
        """A host repair started by a notice turn has succeeded: the manager gets a result turn to finish the request."""
        if time.monotonic() - self.checked_at < every:
            return
        self.checked_at = time.monotonic()
        for row in self.db.all("SELECT task_id,payload FROM events WHERE kind=? AND created_at>? AND "
                               "json_extract(history_text(payload),'$.action')=?",
                               (self.followups.KIND, time.time() - DAYS * 86400, REPAIR)):
            job = json.loads(row["payload"])["job"]
            if (self.repair(job) or {}).get("status") == "succeeded":
                self.wake(row["task_id"], "repair:" + job, "completed",
                          "From the application: the host repair for this task succeeded. Finish the owner's request through "
                          "the normal path: retry its failed deploy, or continue the task if work is left.")
