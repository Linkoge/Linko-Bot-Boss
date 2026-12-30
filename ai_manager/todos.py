"""Deferred project ideas; explicit Start atomically hands their source to a queued task."""

import json
import time

from .db import new_id

DEFERRED_ASSIGNMENT = "2b15765038784009b8f6ad8e0e7008ea"
DEFERRED_TITLE = "Keep project memory concise; archive detailed history"
DEFERRED_NOTE = """Recorded at the owner's request on 2026-10-12. Deferred / not scheduled. This is a backlog note only, not an executable assignment; do not automatically implement, investigate, dispatch follow-up development or deploy. Resume only when the owner explicitly schedules it.

Future objective: keep continually growing Markdown memory/context concise for manager reading, covering core purpose, functions, current decisions and current state. Summarize or archive historical change logs and detailed evidence separately, with retrievable references that preserve audit history. Preserve existing authoritative documents and unrelated records.

When scheduled, evaluate architectural options and retention/summarization rules before choosing an approach. Also consider the owner's suggestion of a future to-do list capability, first checking what the existing backlog/task facilities already support; no new list, architecture or capability is authorized now."""


def migrate_deferred(conn):
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (DEFERRED_ASSIGNMENT,)).fetchone()
    if task and not conn.execute("SELECT 1 FROM todos WHERE source_task_id=?", (DEFERRED_ASSIGNMENT,)).fetchone():
        entry_id = "deferred-" + DEFERRED_ASSIGNMENT
        conn.execute(
            """INSERT INTO todos(id,project_id,title,details,source_task_id,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?)""",
            (
                entry_id,
                task["project_id"],
                DEFERRED_TITLE,
                DEFERRED_NOTE + "\n\nOriginal recording assignment (preserved):\n" + task["description"],
                task["id"],
                task["created_at"],
                task["updated_at"],
            ),
        )
        # Original assignment, history and evidence remain byte-for-byte intact.
        conn.execute(
            """INSERT INTO events(kind,project_id,task_id,payload,created_at)
            VALUES('todo.migrated',?,?,?,?)""",
            (
                task["project_id"],
                task["id"],
                '{"todo_id":"' + entry_id + '","source":"TASKS.md deferred backlog"}',
                time.time(),
            ),
        )


KINDS = ("idea", "ready")


def migrate_kind(conn):
    """Schema 17: a To-Do is an 'idea' (brainstorm in chat, never startable) or 'ready' (a complete brief).

    The old "Draft:" title prefix becomes kind 'idea' and is removed from the title; everything else is 'ready'.
    """
    if "kind" not in {r[1] for r in conn.execute("PRAGMA table_info(todos)")}:
        conn.execute("ALTER TABLE todos ADD COLUMN kind TEXT NOT NULL DEFAULT 'ready'")
    for row in conn.execute("SELECT id,title FROM todos WHERE title LIKE 'Draft:%'").fetchall():
        title = row["title"][len("Draft:"):].strip() or row["title"]
        conn.execute("UPDATE todos SET kind='idea',title=? WHERE id=?", (title, row["id"]))


def migrate_lifecycle(conn):
    """Schema 19: a started To-Do keeps its row (task_id set, hidden); `note` is the short "last try failed" line;
    `auto` is 1 for an auto-created To-Do the manager has not been told about yet, 2 once announced."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(todos)")}
    for name, definition in (("task_id", "TEXT"), ("note", "TEXT NOT NULL DEFAULT ''"), ("auto", "INTEGER NOT NULL DEFAULT 0"),
                                  ("last_task_id", "TEXT")):
        if name not in have:
            conn.execute(f"ALTER TABLE todos ADD COLUMN {name} {definition}")


# All Projects lists leave out removed and deleted projects; their entries return when the project is added again.
LIVE = " AND project_id IN (SELECT id FROM projects WHERE status!='removed')"


class Todos:
    def __init__(self, db):
        self.db = db

    def ready_count(self, project_id=None):
        return self.db.one(
            "SELECT COUNT(*) AS n FROM todos WHERE kind='ready' AND archived_at IS NULL AND task_id IS NULL"
            + (" AND project_id=?" if project_id else LIVE),
            (project_id,) if project_id else (),
        )["n"]

    def list(self, project_id=None):
        """The active list: not archived and not in progress."""
        return self.db.all(
            "SELECT * FROM todos WHERE archived_at IS NULL AND task_id IS NULL"
            + (" AND project_id=?" if project_id else LIVE)
            + " ORDER BY created_at,id",
            (project_id,) if project_id else (),
        )

    def in_progress(self, project_id=None):
        """start_at: the owner's scheduled start of its task, while that task still waits for it."""
        return self.db.all(
            "SELECT *,(SELECT start_at FROM tasks WHERE tasks.id=todos.task_id) AS start_at FROM todos "
            "WHERE archived_at IS NULL AND task_id IS NOT NULL"
            + (" AND project_id=?" if project_id else LIVE) + " ORDER BY created_at,id",
            (project_id,) if project_id else (),
        )

    def archived(self, project_id=None):
        """The latest 100 of each kind: archived To-Dos never push archived ideas out of reach."""
        return [row for kind in KINDS for row in self.db.all(
            "SELECT * FROM todos WHERE archived_at IS NOT NULL AND kind=?"
            + (" AND project_id=?" if project_id else LIVE) + " ORDER BY archived_at DESC,id LIMIT 100",
            (kind, project_id) if project_id else (kind,),
        )]

    def restore(self, entry_id, project_id=None):
        """Archived -> active again; the old handoff record goes so the To-Do can be started afresh."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM todos WHERE id=? AND archived_at IS NOT NULL", (entry_id,)).fetchone()
            if not row or (project_id and row["project_id"] != project_id):
                raise ValueError("Archived To-Do not found in this project; refresh and try again")
            conn.execute("DELETE FROM settings WHERE key=?", ("todo_handoff:" + entry_id,))
            conn.execute("UPDATE todos SET archived_at=NULL,task_id=NULL,note='',updated_at=? WHERE id=?",
                         (time.time(), entry_id))
            self.db.event(conn, "todo.restored", {"todo_id": entry_id}, row["project_id"])
        return self.db.one("SELECT * FROM todos WHERE id=?", (entry_id,))

    def reconcile(self):
        """Follow the linked tasks: done -> archive the To-Do; failed/cancelled -> back to the active list with a note."""
        changed = []
        request = {}
        try:
            request = json.loads((self.db.path.parent / "deploy" / "request.json").read_text())
        except (OSError, ValueError, AttributeError):
            pass
        for row in self.db.all("""SELECT t.id,t.project_id,t.task_id,k.state,k.blocker FROM todos t
                JOIN tasks k ON k.id=t.task_id WHERE t.archived_at IS NULL AND k.state IN ('done','failed')"""):
            now = time.time()
            deploy = None
            if row["state"] == "done":
                if request.get("task_id") == row["task_id"]:
                    continue  # its deploy is still running: stay "running"
                for event in self.db.all("SELECT payload FROM events WHERE kind='deployment.result' AND task_id=? "
                                         "ORDER BY seq DESC LIMIT 1", (row["task_id"],)):
                    status = json.loads(event["payload"]).get("status")
                    deploy = None if status == "success" else status
            with self.db.transaction() as conn:
                if row["state"] == "done" and not deploy:
                    conn.execute("UPDATE todos SET archived_at=?,updated_at=?,note='' WHERE id=? AND task_id=?",
                                 (now, now, row["id"], row["task_id"]))
                else:
                    reason = " ".join(((row["blocker"] or "") if not deploy else "deploy " + deploy).split())[:120]
                    conn.execute("UPDATE todos SET task_id=NULL,note=?,updated_at=?,last_task_id=? WHERE id=? AND task_id=?",
                                 ("Last try failed" + (": " + reason if reason else ""), now, row["task_id"],
                                  row["id"], row["task_id"]))
                    conn.execute("DELETE FROM settings WHERE key=?", ("todo_handoff:" + row["id"],))
                    tries = conn.execute("SELECT value FROM settings WHERE key=?", ("todo_tries:" + row["id"],)).fetchone()
                    conn.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",
                                 ("todo_tries:" + row["id"], json.dumps((json.loads(tries["value"]) if tries else 0) + 1)))
                self.db.event(conn, "todo.finished" if row["state"] == "done" and not deploy else "todo.returned",
                              {"todo_id": row["id"], "task_id": row["task_id"]}, row["project_id"], row["task_id"])
            changed.append(row["id"])
        return changed

    def announce(self):
        """New auto-created To-Dos for the manager's context (once): [{id,title}]; marks them announced."""
        rows = self.db.all("SELECT id,project_id,title FROM todos WHERE auto=1 AND archived_at IS NULL ORDER BY created_at")
        if rows:
            with self.db.transaction() as conn:
                conn.executemany("UPDATE todos SET auto=2 WHERE id=?", [(r["id"],) for r in rows])
        return rows

    def new_auto(self):
        return self.db.all("SELECT id,project_id,title FROM todos WHERE auto=1 AND archived_at IS NULL ORDER BY created_at")

    @staticmethod
    def validate(title, details):
        if not isinstance(title, str) or not title.strip() or len(title) > 200 or any(ord(c) < 32 for c in title):
            raise ValueError("To-Do title must be 1–200 characters on one line")
        if not isinstance(details, str) or len(details) > 24000:
            raise ValueError("To-Do details must be at most 24000 characters")
        return title.strip(), details

    @staticmethod
    def check_kind(kind):
        if kind is not None and kind not in KINDS:
            raise ValueError("To-Do kind must be 'idea' or 'ready'")
        return kind

    @staticmethod
    def require_ready(row):
        if row["kind"] == "idea":
            raise ValueError(
                "To-Do \"" + row["title"] + "\" is an Idea, not a ready worker brief. Refine it in chat, then "
                "rewrite it with save_todo as kind 'ready' before starting it")

    def save(self, project_id, title, details="", entry_id=None, kind=None):
        """Create (kind defaults to 'ready') or update (kind defaults to the current one) a To-Do."""
        title, details = self.validate(title, details)
        kind = self.check_kind(kind)
        now = time.time()
        with self.db.transaction() as conn:
            if not conn.execute("SELECT 1 FROM projects WHERE id=? AND status!='removed'", (project_id,)).fetchone():
                raise ValueError("Select an available project for this To-Do")
            previous = None
            updating = bool(entry_id)
            if entry_id:
                previous = conn.execute(
                    "SELECT * FROM todos WHERE id=? AND project_id=? AND archived_at IS NULL", (entry_id, project_id)
                ).fetchone()
                if not previous:
                    raise ValueError("To-Do not found in this project (it may be archived)")
                kind = kind or previous["kind"]
                conn.execute("UPDATE todos SET title=?,details=?,kind=?,updated_at=? WHERE id=?",
                             (title, details, kind, now, entry_id))
            else:
                entry_id = new_id()
                kind = kind or "ready"
                conn.execute(
                    "INSERT INTO todos(id,project_id,title,details,kind,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (entry_id, project_id, title, details, kind, now, now),
                )
            self.db.event(
                conn,
                "todo.updated" if updating else "todo.created",
                {
                    "todo_id": entry_id,
                    "title": title,
                    "details": details,
                    "kind": kind,
                    "previous": dict(previous) if previous else None,
                },
                project_id,
            )
        return self.db.one("SELECT * FROM todos WHERE id=?", (entry_id,))

    def archive(self, ids, project_id=None):
        if not ids or len(ids) > 200 or len(set(ids)) != len(ids):
            raise ValueError("Select 1–200 distinct To-Do entries")
        with self.db.transaction() as conn:
            for entry_id in ids:
                row = conn.execute("SELECT * FROM todos WHERE id=? AND archived_at IS NULL", (entry_id,)).fetchone()
                if not row or (project_id and row["project_id"] != project_id):
                    raise ValueError("Selection changed or belongs to another project; refresh and select again")
                conn.execute(
                    "UPDATE todos SET archived_at=?,updated_at=? WHERE id=?",
                    (time.time(), time.time(), row["id"]),
                )
                self.db.event(conn, "todo.archived", {"todo_id": row["id"]}, row["project_id"])
        return {"archived": len(ids)}

    def remove(self, entry_id, project_id, done_task=None, execution_id=None):
        """The manager's archive_todo: the same reversible archive for one entry; repeating it changes nothing.
        done_task: the finished task that made the entry unnecessary, kept in the event as the reason."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM todos WHERE id=?", (entry_id,)).fetchone()
            if not row or row["project_id"] != project_id:
                raise ValueError("To-Do belongs to another project or does not exist")
            if done_task:
                task = conn.execute("SELECT project_id,state FROM tasks WHERE id=?", (done_task,)).fetchone()
                if not task or task["project_id"] != project_id:
                    raise ValueError("That task belongs to another project or does not exist")
                if task["state"] != "done":
                    raise ValueError("That task is not done, so it cannot be the reason to archive a To-Do")
            if row["archived_at"] is None:
                # last_task_id: a failed try that was continued works on this entry again.
                if conn.execute("SELECT 1 FROM tasks WHERE id IN (?,?) AND state IN ('queued','running')",
                                (row["task_id"], row["last_task_id"])).fetchone():
                    raise ValueError("This To-Do's task is still queued or running; cancel or finish that task first")
                now = time.time()
                conn.execute("UPDATE todos SET archived_at=?,updated_at=? WHERE id=?", (now, now, entry_id))
                self.db.event(conn, "todo.archived", {"todo_id": entry_id, "by": "manager",
                                                      **({"completed_by": done_task} if done_task else {})},
                              project_id, done_task, execution_id)
        return {"todo_id": entry_id, "title": row["title"], "kind": row["kind"], "status": "archived",
                "already": row["archived_at"] is not None, "restore": "the owner can restore it from Archive"}

    def consume(self, conn, ids, project_id, task_id, reason="Started on owner request"):
        """Mark the started To-Dos in progress (task_id set, hidden from the list) inside the accepting task transaction; a replayed start is a no-op."""
        if not ids or len(ids) > 200 or len(set(ids)) != len(ids):
            raise ValueError("Select 1–200 distinct To-Do entries")
        task = conn.execute("SELECT project_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task or task["project_id"] != project_id:
            raise ValueError("To-Do handoff needs an accepted assignment in the same project")
        for entry_id in ids:
            key = "todo_handoff:" + entry_id
            prior = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if prior:
                if json.loads(prior["value"])["task_id"] == task_id:
                    continue
                raise ValueError("To-Do already started in another assignment; continue that assignment")
            row = conn.execute("SELECT * FROM todos WHERE id=? AND archived_at IS NULL", (entry_id,)).fetchone()
            if not row or row["project_id"] != project_id:
                raise ValueError("To-Do not found in this project (it may be archived); refresh before starting")
            self.require_ready(row)
            record = {"task_id": task_id, "source": dict(row), "reason": reason, "at": time.time()}
            conn.execute("INSERT INTO settings VALUES(?,?)", (key, json.dumps(record)))
            conn.execute("UPDATE todos SET task_id=?,note='',updated_at=? WHERE id=?",
                         (task_id, record["at"], row["id"]))
            self.db.event(conn, "todo.consumed", record, project_id, task_id)
