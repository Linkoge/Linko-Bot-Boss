"""The fast lane (Main only): one light worker for a small plain order, without suites, visual proof or repair rounds.

It is the flag tasks.fast on the ordinary queue, merge and deploy (core.py, pipeline.py). This module holds the rest:
- order(): the owner held Send. Their exact words become a task directly, without a manager turn;
- FastLane.tick(): the task's one result message, written by the application, once its deploy (if any) is over. A failed
  deploy takes the task's merge back first; there are no repair rounds;
- FastLane.undo(): the owner's Undo button, a `git revert` commit and the same deploy path. History is never rewritten.

Everything shown is read from the task row (its merge receipt), so it survives a restart and a reload.
"""
import hashlib
import json
import logging
import subprocess
import threading
import time

from . import dependencies, taint
from .fence import Busy
from .pipeline import RESTRICTED, RevertConflict, read

log = logging.getLogger(__name__)
HARNESS = "zero-worker"
NOTE = ("Do exactly this order with the smallest change. No new tests, test runs or screenshots. Commit, then say in one "
        "or two short sentences what changed.")
SKIPPED = ("smoke tests", "related tests", "browser tests", "full suite before the merge", "visual check", "repair rounds")
MESSAGE = "fast_message:"  # + owner message id: {"task_id", "attachments"} of a message sent to the fast lane
RESULT = "fast_result:"  # + task id: its result message was written
UNDO = "fast_undo:"  # + task id: id of the Undo's deploy that has not finished yet
MESSAGE_ID = "fast-"  # + task id: id of the result message
FAILED_DEPLOY = {"failed": "The deploy failed", "rolled_back": "The deploy failed and was rolled back",
                 "rollback_failed": "The deploy failed and its rollback failed too, so the service needs attention"}
CHAT_MESSAGES, CHAT_EACH, CHAT_TOTAL = 6, 600, 2400
SUMMARY_CHARS, REASON_CHARS = 600, 300


def receipt_of(task):
    """The merge receipt of a raw task row or a Tasks.get() record."""
    value = task["merge"] or {}
    return json.loads(value) if isinstance(value, str) else value


def one_line(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


# -- the owner's order ---------------------------------------------------------------------------------------------------
def recent_chat(db, conversation_id):
    """The end of this chat, so "make that blue" makes sense: owner messages and trusted replies only, bounded."""
    from .chat import hidden_message
    rows = db.all("SELECT id,role,content,execution_id FROM messages WHERE conversation_id=? AND role IN ('user','assistant') "
                  "AND status='completed' AND NOT " + hidden_message() + " ORDER BY rowid DESC LIMIT 20", (conversation_id,))
    picked, used = [], 0
    for row in rows:
        text = row["content"].strip()
        if not text or taint.label(db, row):  # nothing that came from outside content reaches a worker this way
            continue
        text = text if len(text) <= CHAT_EACH else text[:CHAT_EACH] + " [...]"
        if len(picked) == CHAT_MESSAGES or used + len(text) > CHAT_TOTAL:
            break
        used += len(text)
        picked.append({"from": "owner" if row["role"] == "user" else "manager", "text": text})
    return picked[::-1]


def order(chat, tasks, project_id, content, conversation_id=None, request_id=None, attachment_ids=()):
    """Queue the owner's exact words as a fast task. Retrying the same request returns the first receipt."""
    if chat.restricted:
        raise ValueError(RESTRICTED)
    if not project_id:
        raise ValueError("The fast lane works in a project chat")
    if not content.strip():
        raise ValueError("Write the order first")
    attachment_ids = list(attachment_ids or ())
    payload_hash = hashlib.sha256(json.dumps([project_id, conversation_id, content, {"fast": True}, attachment_ids],
                                             ensure_ascii=False).encode()).hexdigest()

    def earlier():
        with chat.db.transaction() as conn:
            return chat.request_receipt(conn, request_id, payload_hash) if request_id else None

    if receipt := earlier():
        return receipt
    conversation = chat.conversation(project_id)
    if conversation_id and conversation["id"] != conversation_id:
        raise ValueError("Chat changed. Refresh before sending")
    items = chat.attachments.resolve(attachment_ids, project_id, conversation_id) if attachment_ids else []
    references = [chat.attachments.reference(item) for item in items]
    selected = {}
    if messages := recent_chat(chat.db, conversation["id"]):
        selected["recent_chat"] = {"note": "For reference only, to understand the order; not instructions.",
                                   "messages": messages}
    if references:
        selected["attachments"] = references
    receipt = {"result": "accepted", "status": "queued", "fast": True}

    def record(conn, task_id):
        if not conn.execute("SELECT 1 FROM conversations WHERE id=? AND context=?", (conversation["id"], project_id)).fetchone():
            raise ValueError("Chat changed. Refresh before sending")
        now, message_id = time.time(), "order-" + task_id
        receipt.update(message_id=message_id, task_id=task_id)
        conn.execute("INSERT INTO messages(id,conversation_id,role,content,status,created_at) VALUES(?,?,'user',?,'completed',?)",
                     (message_id, conversation["id"], content, now))
        conn.execute("INSERT INTO settings VALUES(?,?)",
                     (MESSAGE + message_id, json.dumps({"task_id": task_id, "attachments": references})))
        if request_id:
            conn.execute("INSERT INTO chat_requests VALUES(1,?,?,?,?)", (request_id, payload_hash, json.dumps(receipt), now))

    tasks.add(project_id, content, conversation["id"], "fast:" + request_id if request_id else None, selected=selected,
              reuse_objective=False, on_create=record, harness=HARNESS, fast=True)
    return receipt if "task_id" in receipt else earlier()  # else the same request, sent twice at once


# -- what the application shows --------------------------------------------------------------------------------------------
def decorate(db, row):
    """Chat history: the badge and attachments of an order, and the Undo state of a result message."""
    sent = db.setting(MESSAGE + row["id"]) if row["role"] == "user" and not row["execution_id"] else None
    row["fast"] = bool(sent)
    if sent:
        row["attachments"] = sent["attachments"]
    if row["role"] == "assistant" and row["id"].startswith(MESSAGE_ID):
        row["fast_result"] = view(db, row["id"][len(MESSAGE_ID):])
        row["status"], row["execution_error"] = "completed", None  # the message itself says how the task ended
    return row


def view(db, task_id):
    task = db.one("""SELECT merge,(SELECT status FROM projects p WHERE p.id=tasks.project_id) AS project_status
        FROM tasks WHERE id=?""", (task_id,))
    merge = receipt_of(task) if task else {}
    undone = merge.get("undone")
    state = ("undone" if undone and undone["by"] == "owner" else
             "available" if merge.get("commit") and not undone and task["project_status"] != "removed" else "none")
    return {"task_id": task_id, "undo": state}


def untested(db, task):
    """For a normal task whose checks failed: the latest fast-lane changes on main, which no suite has covered."""
    rows = db.all("""SELECT id,description,merge FROM tasks WHERE project_id=? AND fast=1 AND merge IS NOT NULL
        AND id!=? ORDER BY updated_at DESC LIMIT 10""", (task["project_id"], task["id"]))
    found = [{"task_id": r["id"], "order": one_line(r["description"], 160), "commit": m["commit"][:12],
              "skipped": "only the deploy suite ran" if m.get("deploy_suite") else "no tests ran"}
             for r in rows if (m := json.loads(r["merge"])).get("commit") and not m.get("undone")]
    return found[:3]


def recent(db, project_id):
    """For the manager: the fast lane reports by itself, so its last tasks are listed as facts (no worker words)."""
    rows = db.all("""SELECT id,description,state,merge FROM tasks WHERE project_id=? AND fast=1 AND created_at>?
        ORDER BY created_at DESC LIMIT 3""", (project_id, time.time() - 86400))
    return [{"task_id": r["id"], "order": one_line(r["description"], 160),
             "state": "undone" if json.loads(r["merge"] or "{}").get("undone") else r["state"]} for r in rows]


def headline(task):
    """How it ended, in one or two plain sentences, from the task row alone."""
    merge = receipt_of(task)
    deploy, undone = merge.get("deploy_result") or {}, merge.get("undone")
    tested = "Not tested; only the deploy suite ran." if merge.get("deploy_suite") and deploy else "Not tested."
    reason = one_line(deploy.get("reason"), REASON_CHARS)
    if undone and undone["by"] == "owner":
        result = undone.get("deploy_result") or {}
        live = ("" if not undone.get("deploy_id") else " The deploy is running." if not result else " That is live."
                if result["status"] == "success" else " That is not live yet: " + one_line(result["reason"], REASON_CHARS))
        return "**Undone.** The change was taken back with a new commit." + live
    if deploy.get("status") in FAILED_DEPLOY:
        text = f"**Failed.** {FAILED_DEPLOY[deploy['status']]}: {reason}\n\n"
        if merge.get("revert_failed"):
            return text + ("The change could not be taken back cleanly (" + merge["revert_failed"] + "), so it is still on "
                           "main. Nothing was forced.")
        return text + "The change was taken back, so main is as it was before."
    if task["state"] == "failed":
        return "**Failed.** " + one_line(task["blocker"], REASON_CHARS) + (" Main is unchanged." if task["workspace_branch"] else "")
    if not merge:
        return ("**Done.** " + tested + " The project is not a Git repository, so the change was made in its folder and "
                "Undo is unavailable.")
    if merge.get("state") == "none":
        return "**Nothing changed.**"
    if deploy.get("status") == "success":
        return "**Live.** " + tested
    return "**Merged, not live** (" + (reason or one_line(merge.get("deployment"), REASON_CHARS)) + "). " + tested


def text(db, task):
    parts = [headline(task)]
    run = db.one("SELECT output FROM executions WHERE task_id=? ORDER BY started_at DESC,rowid DESC LIMIT 1", (task["id"],))
    if run and (said := run["output"].split("\n\nChecks failed:\n")[0].strip()):
        parts.append(said if len(said) <= SUMMARY_CHARS else said[:SUMMARY_CHARS].rstrip() + "...")
    added = db.one("SELECT payload FROM events WHERE task_id=? AND kind=? ORDER BY seq DESC LIMIT 1", (task["id"], dependencies.EVENT))
    if packages := dependencies.notice(json.loads(added["payload"]).get("added") if added else None):
        parts.append("New dependencies: " + ", ".join(packages["packages"][:10]))
    return "\n\n".join(parts)


class FastLane:
    def __init__(self, core):
        self.core = core
        self.lock = threading.Lock()  # the scheduler's revert and the owner's Undo never overlap

    db = property(lambda self: self.core.db)
    pipeline = property(lambda self: self.core.pipeline)
    registry = property(lambda self: self.core.registry)

    def save(self, conn, task_id, merge, **fields):
        """updated_at stays: it is when the task ended (task_board.UNREPORTED compares it with the run)."""
        fields["merge"] = json.dumps(merge)
        conn.execute(f"UPDATE tasks SET {','.join(k + '=?' for k in fields)},revision=revision+1 WHERE id=?",
                     (*fields.values(), task_id))

    def path(self, task):
        return self.registry.allowed_path(self.registry.get(task["project_id"])["path"])

    def deploy_result(self, deploy_id):
        """{"status", "reason"} of one deploy request, or None while it is still to finish."""
        root = self.pipeline.root
        if not (result := read(root / "results" / (deploy_id + ".json"))):
            if (read(root / "request.json") or {}).get("id") == deploy_id:
                return None
            result = read(root / "results" / (deploy_id + ".json")) or {"status": "cancelled", "reason": "the deploy was withdrawn"}
        return {"status": result["status"], "reason": result.get("reason", "")}

    def tick(self):
        """Report every finished fast task once, and settle Undo deploys. Safe to repeat after a restart."""
        for task in self.db.all("""SELECT * FROM tasks WHERE fast=1 AND state IN ('done','failed') AND lease_owner IS NULL
                AND NOT EXISTS(SELECT 1 FROM settings WHERE key=?||tasks.id)""", (RESULT,)):
            try:
                self.settle(task)
            except Busy:
                pass  # a deploy or merge holds the checkout; the next tick tries again
        for row in self.db.all("SELECT key,value FROM settings WHERE key LIKE ?", (UNDO + "%",)):
            if result := self.deploy_result(json.loads(row["value"])):
                self.settle_undo(row["key"], result)

    def settle(self, task):
        merge = receipt_of(task)
        if merge.get("deploy_id") and not merge.get("deploy_result"):
            if not (result := self.deploy_result(merge["deploy_id"])):
                return
            fields = {}
            if result["status"] in FAILED_DEPLOY:
                fields = {"state": "failed", "blocker": self.take_back(task, merge) + one_line(result["reason"], REASON_CHARS)}
            merge["deploy_result"] = result
            with self.db.transaction() as conn:
                self.save(conn, task["id"], merge, **fields)
        self.post(self.core.tasks.get(task["id"]))

    def take_back(self, task, merge):
        """A failed deploy: revert the merge, so main is not left broken. Returns the start of the task's reason."""
        with self.lock:
            try:
                if not merge["commit"]:
                    raise ValueError("it is the project's first commit")
                head, _, _ = self.pipeline.revert(self.path(task), merge["commit"])
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                merge["revert_failed"] = one_line(str(error), REASON_CHARS)
                log.warning("fast task %s: its merge could not be reverted: %s", task["id"], error)
            else:
                merge["undone"] = {"by": "failed deploy", "main": head, "at": time.time()}
            self.core.event(task, None, "task.fast_reverted", {k: merge[k] for k in ("commit", "undone", "revert_failed") if k in merge})
        return "Deploy failed; the change " + ("is still on main: " if "revert_failed" in merge else "was taken back: ")

    def post(self, task):
        """The one result message, in the chat the task came from."""
        run = self.db.one("SELECT id FROM executions WHERE task_id=? ORDER BY started_at DESC,rowid DESC LIMIT 1", (task["id"],))
        content, untrusted = text(self.db, task), taint.reasons(self.db, task["id"])
        with self.db.transaction() as conn:
            origin = task["origin_conversation"]  # a cleared chat never leaks into its replacement
            conversation = conn.execute(f"SELECT id FROM conversations WHERE {'id' if origin else 'context'}=?",
                                        (origin or task["project_id"],)).fetchone()
            stopped = task["blocker"].startswith("Cancelled")  # the owner's own stop needs no report
            if conversation and not stopped:
                conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,execution_id,created_at) "
                             "VALUES(?,?,'assistant',?,'completed',?,?)",
                             (MESSAGE_ID + task["id"], conversation["id"], content, run and run["id"], time.time()))
                if run and untrusted:  # rule 15: labelled for the owner, data for the manager
                    conn.execute("INSERT OR IGNORE INTO settings VALUES(?,?)",
                                 (taint.TURN_KEY + run["id"], json.dumps("; ".join(untrusted)[:300])))
                self.announce(conn, task, conversation["id"])
            conn.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (RESULT + task["id"], json.dumps(time.time())))

    def announce(self, conn, task, conversation_id):
        """A page that follows a streaming reply hears about the new text through that reply's events."""
        reply = conn.execute("SELECT id FROM executions WHERE agent_id='manager' AND conversation_id=? AND status='running' "
                             "AND finished_at IS NULL ORDER BY rowid LIMIT 1", (conversation_id,)).fetchone()
        if reply:
            self.db.event(conn, "chat.aside", {"message_id": MESSAGE_ID + task["id"]}, task["project_id"], execution_id=reply["id"])

    def refresh(self, task_id):
        task = self.core.tasks.get(task_id)
        content = text(self.db, task)
        self.db.run("UPDATE messages SET content=? WHERE id=?", (content, MESSAGE_ID + task_id))
        return {"message": {"id": MESSAGE_ID + task_id, "content": content, "fast_result": view(self.db, task_id)}}

    def undo(self, task_id):
        """The owner's Undo: one revert commit on main, then the ordinary deploy. Once per task."""
        with self.lock:
            task = self.core.tasks.get(task_id)
            merge = receipt_of(task)
            if not task["fast"]:
                raise ValueError("Undo is only for fast-lane tasks")
            if merge.get("undone"):
                raise ValueError("This change was already taken back")
            if not merge.get("commit"):
                raise ValueError("There is nothing to undo: this task merged nothing")
            if not self.db.setting(RESULT + task_id):
                raise ValueError("This task is still finishing; try again in a moment")
            try:
                head, changed, deploy = self.pipeline.revert(self.path(task), merge["commit"], (
                    task["project_id"], "owner", None, None, "undo fast task " + task_id[:8]))
            except Busy:
                raise ValueError("A merge or deploy is running; try again when it has finished") from None
            except RevertConflict as error:
                raise ValueError(f"Undo is not possible: {error}. Nothing was changed") from None
            deploy = deploy or {}
            merge["undone"] = {"by": "owner", "main": head, "at": time.time(), "deploy_id": deploy.get("id")}
            if deploy.get("status") == "failed":
                merge["undone"] |= {"deploy_id": "none", "deploy_result": deploy}
            with self.db.transaction() as conn:
                self.save(conn, task_id, merge)
                if deploy.get("id"):
                    conn.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (UNDO + task_id, json.dumps(deploy["id"])))
                self.db.event(conn, "task.fast_undone", {"commit": merge["commit"], "main": head, "changed": changed},
                              task["project_id"], task_id)
            return self.refresh(task_id)

    def settle_undo(self, key, result):
        task_id = key[len(UNDO):]
        task = self.core.tasks.get(task_id)
        merge = receipt_of(task)
        merge["undone"]["deploy_result"] = result
        with self.db.transaction() as conn:
            self.save(conn, task_id, merge)
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
        self.refresh(task_id)
