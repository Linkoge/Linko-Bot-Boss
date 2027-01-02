import asyncio
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import weakref
from contextlib import closing, contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from .fsmode import private
from .history import SCHEMA as HISTORY_SCHEMA
from .history import install as install_history

# Every commit is fsynced (synchronous=FULL). Only disposable data may opt out: the test suite sets this to OFF
# (tests/conftest.py), because a check whose temporary directory is on a real disk otherwise spends most of its time in
# fsync. The switch is honoured only for a database inside the system temporary directory: a live service that inherits
# the variable (systemd's user environment, a shell or a deploy started from a test run) keeps FULL, because OFF lets a
# crash or power loss corrupt the file. Any other value, or any other location, keeps FULL.
SYNCHRONOUS_ENV = "AI_MANAGER_SQLITE_SYNCHRONOUS"


BUSY_SECONDS = 10  # how long one statement waits for another writer
# patiently(): how long a write is tried in all, one attempt's wait, and the pause in which the application runs on.
LOCK_SECONDS, ATTEMPT_SECONDS, PAUSE_SECONDS = 60, 1, .5
_busy = ContextVar("linko_busy_seconds", default=BUSY_SECONDS)


def locked(error):
    """Another writer holds the database. Nothing of the failed transaction was saved."""
    return isinstance(error, sqlite3.OperationalError) and bool(re.search(r"\b(locked|busy)\b", str(error)))


async def patiently(work, seconds=None):
    """work(), again while another writer holds the database, for at most `seconds` (LOCK_SECONDS).

    `work` must change nothing but the database, in one transaction, so that a failed attempt leaves nothing to repeat."""
    deadline = time.monotonic() + (LOCK_SECONDS if seconds is None else seconds)
    while True:
        token = _busy.set(ATTEMPT_SECONDS)
        try:
            return work()
        except sqlite3.OperationalError as error:
            if not locked(error) or time.monotonic() >= deadline:
                raise
        finally:
            _busy.reset(token)
        await asyncio.sleep(PAUSE_SECONDS)


def disposable(path) -> bool:
    """True when `path` lies inside the system temporary directory (tempfile.gettempdir(), /tmp, /var/tmp)."""
    return _disposable(str(path), tempfile.gettempdir())


@lru_cache(maxsize=512)  # one answer per database path: connect() runs on every query
def _disposable(path, tempdir) -> bool:
    try:
        target = Path(path).expanduser().resolve()
        roots = {Path(tempdir).resolve(), Path("/tmp").resolve(), Path("/var/tmp").resolve()}
    except (OSError, RuntimeError):
        return False
    return any(target.is_relative_to(root) for root in roots)


def synchronous(path=None):
    """FULL, except OFF when the env switch says so AND `path` (the database file) is disposable test data."""
    wanted = os.environ.get(SYNCHRONOUS_ENV, "").strip().upper() == "OFF"
    return "OFF" if wanted and path is not None and disposable(path) else "FULL"

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS projects(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, repository TEXT NOT NULL DEFAULT '',
 description TEXT NOT NULL DEFAULT '', objective TEXT NOT NULL DEFAULT '', success_criteria TEXT NOT NULL DEFAULT '',
 instructions TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 50,
 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused','archived','removed')),
 agent_id TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS project_renames(
 side TEXT NOT NULL CHECK(side IN ('main','host')), id TEXT NOT NULL,
 machine TEXT NOT NULL, project_id TEXT NOT NULL, phase TEXT NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(side,id));
CREATE INDEX IF NOT EXISTS project_renames_active ON project_renames(side,machine,project_id,phase);
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), description TEXT NOT NULL,
 acceptance TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
 blocker TEXT NOT NULL DEFAULT '', lease_owner TEXT, revision INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS executions(
 id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id), project_id TEXT REFERENCES projects(id),
 agent_id TEXT NOT NULL, thread_id TEXT, turn_id TEXT, pid INTEGER, process_start TEXT,
 worktree TEXT, branch TEXT, commit_ref TEXT, model TEXT, effort TEXT,
 status TEXT NOT NULL, output TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
 started_at REAL NOT NULL, finished_at REAL, latency_ms REAL, usage TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS memory(
 project_id TEXT REFERENCES projects(id), name TEXT NOT NULL, content TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, PRIMARY KEY(project_id,name));
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, project_id TEXT, task_id TEXT,
 execution_id TEXT, payload TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS owner(id INTEGER PRIMARY KEY CHECK(id=1), username TEXT NOT NULL, password_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS login_attempts(ip TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS conversations(
 id TEXT PRIMARY KEY, context TEXT NOT NULL UNIQUE, project_id TEXT REFERENCES projects(id),
 thread_id TEXT, session_cwd TEXT, summary TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
 id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id), role TEXT NOT NULL,
 content TEXT NOT NULL, status TEXT NOT NULL, execution_id TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS events_execution ON events(execution_id, seq);
CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation_id,created_at);
CREATE TABLE IF NOT EXISTS token_diagnostics(
    execution_id TEXT NOT NULL REFERENCES executions(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL, role TEXT NOT NULL, counts TEXT NOT NULL,
    PRIMARY KEY(execution_id,turn_id));
CREATE TABLE IF NOT EXISTS chat_requests(
 owner_id INTEGER NOT NULL, request_id TEXT NOT NULL, payload_hash TEXT NOT NULL,
 receipt TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(owner_id,request_id));

CREATE TABLE IF NOT EXISTS share_batches(
 id TEXT PRIMARY KEY, request_id TEXT NOT NULL, manifest_hash TEXT NOT NULL,
 sender_id INTEGER NOT NULL, sender TEXT NOT NULL, project_id TEXT, conversation_id TEXT NOT NULL,
 created_at REAL NOT NULL, expires_at REAL NOT NULL, received_at REAL,
 UNIQUE(sender_id,sender,request_id));
CREATE INDEX IF NOT EXISTS share_batches_scope ON share_batches(sender_id,sender,conversation_id,received_at);
CREATE INDEX IF NOT EXISTS share_batches_expiry ON share_batches(expires_at);
CREATE TABLE IF NOT EXISTS share_files(
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES share_batches(id) ON DELETE CASCADE,
 position INTEGER NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL,
 offset INTEGER NOT NULL DEFAULT 0, received_at REAL,
 UNIQUE(batch_id,position));

CREATE TABLE IF NOT EXISTS project_connections(
 left_endpoint TEXT NOT NULL, right_endpoint TEXT NOT NULL,
 PRIMARY KEY(left_endpoint,right_endpoint), CHECK(left_endpoint<right_endpoint));
CREATE TABLE IF NOT EXISTS project_connection_stages(
 left_endpoint TEXT NOT NULL, right_endpoint TEXT NOT NULL, stage TEXT NOT NULL,
 PRIMARY KEY(left_endpoint,right_endpoint));
CREATE TRIGGER IF NOT EXISTS project_connection_deleted AFTER DELETE ON project_connections BEGIN
 DELETE FROM project_connection_stages WHERE left_endpoint=OLD.left_endpoint AND right_endpoint=OLD.right_endpoint;
END;
CREATE TABLE IF NOT EXISTS project_requests(
 id TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL, goal TEXT NOT NULL,
 reason TEXT NOT NULL, owner_words TEXT NOT NULL, provenance TEXT NOT NULL,
 origin_chat TEXT, origin_task TEXT, incoming INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'open', deadline REAL NOT NULL, turn_id TEXT, target_task TEXT,
 question_used INTEGER NOT NULL DEFAULT 0, decision TEXT,
 cursor INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS project_requests_origin_task ON project_requests(origin_task,state);
CREATE INDEX IF NOT EXISTS project_requests_target_task ON project_requests(target_task);
CREATE TABLE IF NOT EXISTS project_messages(
 seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, request_id TEXT NOT NULL REFERENCES project_requests(id),
 kind TEXT NOT NULL, text TEXT NOT NULL, peer TEXT, acked INTEGER NOT NULL DEFAULT 0,
 seen INTEGER NOT NULL DEFAULT 0, wake_id TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS project_messages_delivery ON project_messages(peer,acked,seq);
CREATE INDEX IF NOT EXISTS project_messages_request ON project_messages(request_id,seq);
CREATE TABLE IF NOT EXISTS wiki_versions(
 project_id TEXT NOT NULL REFERENCES projects(id), root TEXT NOT NULL, path TEXT NOT NULL,
 generation INTEGER NOT NULL, version TEXT NOT NULL, content TEXT NOT NULL,
 archived INTEGER NOT NULL CHECK(archived IN (0,1)), operation TEXT NOT NULL, created_at REAL NOT NULL,
 PRIMARY KEY(project_id,root,path,generation), UNIQUE(project_id,root,path,version));
CREATE TABLE IF NOT EXISTS wiki_chat(
 message_id TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wiki_file_roots(
 project_id TEXT NOT NULL REFERENCES projects(id), root TEXT NOT NULL, PRIMARY KEY(project_id,root));
CREATE TABLE IF NOT EXISTS wiki_file_heads(
 project_id TEXT NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL, disk_version TEXT,
 PRIMARY KEY(project_id,root,path), FOREIGN KEY(project_id,root) REFERENCES wiki_file_roots(project_id,root));
CREATE TABLE IF NOT EXISTS wiki_file_pending(
 project_id TEXT NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL, plan TEXT NOT NULL,
 PRIMARY KEY(project_id,root,path), FOREIGN KEY(project_id,root) REFERENCES wiki_file_roots(project_id,root));
CREATE TABLE IF NOT EXISTS todos(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), title TEXT NOT NULL,
 details TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'ready',
 source_task_id TEXT UNIQUE REFERENCES tasks(id), created_at REAL NOT NULL, updated_at REAL NOT NULL,
 archived_at REAL, task_id TEXT, note TEXT NOT NULL DEFAULT '', auto INTEGER NOT NULL DEFAULT 0, last_task_id TEXT);
CREATE INDEX IF NOT EXISTS todos_project ON todos(project_id,archived_at);
CREATE TABLE IF NOT EXISTS project_ideas(
 id TEXT PRIMARY KEY, title TEXT NOT NULL, details TEXT NOT NULL,
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chat_archives(
 conversation_id TEXT PRIMARY KEY REFERENCES conversations(id),
 title TEXT NOT NULL, archived_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS onboarding(
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, email TEXT NOT NULL, windows_folder TEXT NOT NULL,
 domain TEXT NOT NULL DEFAULT '', memory_max TEXT NOT NULL DEFAULT '1G',
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','joining','provisioning','done','failed')),
 auto_apply INTEGER NOT NULL DEFAULT 0, device_id TEXT NOT NULL DEFAULT '', pc_hostname TEXT NOT NULL DEFAULT '',
 tailscale_ip TEXT NOT NULL DEFAULT '', token_hash TEXT, token_expires_at REAL,
 pending_action TEXT CHECK(pending_action IN ('plan','apply')), requested_at REAL,
 steps TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '', login_secret TEXT, port INTEGER,
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS autopilot_goals(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), title TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT '', checklist TEXT NOT NULL DEFAULT '[]', images TEXT NOT NULL DEFAULT '[]',
 daily_budget INTEGER, deadline REAL,
 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused','waiting','stopped','done')),
 score REAL NOT NULL DEFAULT 0, rounds INTEGER NOT NULL DEFAULT 0, task_id TEXT, next_wake REAL,
 pause_reason TEXT NOT NULL DEFAULT '', loop TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS autopilot_journal(
 id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL REFERENCES autopilot_goals(id), round INTEGER,
 kind TEXT NOT NULL, done TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '', score REAL, scores TEXT,
 next_idea TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', effort TEXT NOT NULL DEFAULT '',
 tokens INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS autopilot_journal_goal ON autopilot_journal(goal_id,id);
"""


def new_id() -> str:
    return uuid.uuid4().hex


IDLE_CONNECTIONS = 2  # read connections kept open per Database
_databases, _databases_lock = weakref.WeakSet(), threading.Lock()  # every Database that may keep some


def _close_idle(idle):
    while True:
        try:
            conn, _ = idle.pop()  # taken out first: a concurrent read never gets a connection that is being closed
        except IndexError:
            return
        conn.close()


def close_idle_connections():
    """Close the kept read connections of every Database in this process (the test suite does so after each test)."""
    with _databases_lock:
        databases = list(_databases)
    for db in databases:
        db.close_idle()


class Database:
    _idle = None  # stays so where __init__ is skipped (ExistingDatabase): every read opens and closes its own
    _closed = False

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._idle = []  # (connection, identity of the file it opened), for reading()
        weakref.finalize(self, _close_idle, self._idle)  # a fallback: collection may come late or never, so owners call close()
        with _databases_lock:
            _databases.add(self)
        with closing(self.connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.executescript(HISTORY_SCHEMA)
            if "port" not in {r[1] for r in conn.execute("PRAGMA table_info(onboarding)")}:
                conn.execute("ALTER TABLE onboarding ADD COLUMN port INTEGER")
            self.rename_joining(conn)
            if "session_cwd" not in {r[1] for r in conn.execute("PRAGMA table_info(conversations)")}:
                conn.execute("ALTER TABLE conversations ADD COLUMN session_cwd TEXT")
            columns = {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
            for name, definition in (("display_name", "TEXT"), ("last_used_at", "REAL NOT NULL DEFAULT 0")):
                if name not in columns:
                    conn.execute(f"ALTER TABLE projects ADD COLUMN {name} {definition}")
            if not conn.execute("SELECT 1 FROM schema_version WHERE version=4").fetchone():
                conn.execute("""UPDATE projects SET last_used_at=COALESCE(
                    (SELECT MAX(created_at) FROM events WHERE events.project_id=projects.id
                     AND kind IN ('chat.queued','task.created','task.claimed','worker.queued','plan.applied','manager.action')),0)""")
                conn.execute("INSERT INTO schema_version VALUES(4)")
            # Global context has no project row. Seed its durable recency once from
            # accepted global submissions without altering project history.
            if not conn.execute("SELECT 1 FROM settings WHERE key='global_last_used_at'").fetchone():
                conn.execute("""INSERT INTO settings(key,value)
                    SELECT 'global_last_used_at', CAST(COALESCE(MAX(created_at),0) AS TEXT)
                    FROM events WHERE project_id IS NULL AND kind='chat.queued'""")
            if "thread" not in {r[1] for r in conn.execute("PRAGMA table_info(project_requests)")}:
                conn.execute("ALTER TABLE project_requests ADD COLUMN thread TEXT")  # set: a manager's message, not a request
            conn.execute("CREATE INDEX IF NOT EXISTS project_requests_thread ON project_requests(thread) WHERE thread IS NOT NULL")
            task_columns = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            for name, definition in (
                ("origin_conversation", "TEXT"),
                ("request_key", "TEXT"),
                ("native_thread", "TEXT"),
                ("workspace", "TEXT"),
                ("workspace_branch", "TEXT"),
                ("workspace_base", "TEXT"),
                ("chain_root", "TEXT"),  # the owner-typed request this task belongs to; set once, never reset
                ("chain_parent", "TEXT"),  # the task whose result notice caused this automatic follow-up
                ("harness", "TEXT"),  # {"id","name"} of the worker harness, recorded once (ai_manager/harness.py)
                ("parallel_with", "TEXT"),  # JSON task IDs, partner first
                ("parallel", "INTEGER NOT NULL DEFAULT 0"),  # flagged parallel (Main only): may run beside others
                ("fast", "INTEGER NOT NULL DEFAULT 0"),  # owner's fast lane (Main only): no tests or repair rounds (fast_lane.py)
                ("start_at", "REAL"),  # owner's schedule: not before this time; never the recovery wait `retry_at`
                ("prerequisites", "TEXT"),  # JSON task IDs that must be done and merged first (stages.py)
                ("move", "TEXT"),  # the provider or pair the owner asked for, applied at the next run (model_settings.py)
            ):
                if name not in task_columns:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
            conn.executescript("""
                CREATE UNIQUE INDEX IF NOT EXISTS task_request ON tasks(request_key) WHERE request_key IS NOT NULL;
                CREATE TABLE IF NOT EXISTS questions(
                    id TEXT PRIMARY KEY, execution_id TEXT NOT NULL REFERENCES executions(id),
                    request TEXT NOT NULL, kind TEXT NOT NULL, answer TEXT,
                    status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL);
            """)
            execution_columns = {r[1] for r in conn.execute("PRAGMA table_info(executions)")}
            for name, definition in (
                ("delivery", "TEXT"),
                ("delivery_execution", "TEXT"),
                ("conversation_id", "TEXT"),
                ("input", "TEXT NOT NULL DEFAULT ''"),
                ("retry_at", "REAL"),
                ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("recovery_reason", "TEXT NOT NULL DEFAULT ''"),
                ("launch_input", "TEXT"),
                ("launch_key", "TEXT"),
                ("stop_requested", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in execution_columns:
                    conn.execute(f"ALTER TABLE executions ADD COLUMN {name} {definition}")
            if not conn.execute("SELECT 1 FROM schema_version WHERE version=9").fetchone():
                conn.execute("""UPDATE executions SET
                    launch_input=(SELECT json_extract(history_text(payload),'$.prompt') FROM events
                        WHERE execution_id=executions.id AND kind='model.context' ORDER BY seq DESC LIMIT 1)
                    WHERE finished_at IS NULL""")
                conn.execute("INSERT INTO schema_version VALUES(9)")
            if not conn.execute("SELECT 1 FROM schema_version WHERE version=11").fetchone():
                from .todos import migrate_deferred
                migrate_deferred(conn)
                conn.execute("INSERT INTO schema_version VALUES(11)")
            self.migrate_queue(conn, task_columns)
            if not conn.execute("SELECT 1 FROM schema_version WHERE version=16").fetchone():
                from .model_settings import migrate_repo_locks
                migrate_repo_locks(conn)
                conn.execute('INSERT INTO schema_version VALUES(16)')
            if not conn.execute("SELECT 1 FROM schema_version WHERE version=17").fetchone():
                from .todos import migrate_kind
                migrate_kind(conn)
                conn.execute("INSERT INTO schema_version VALUES(17)")
            if not conn.execute("SELECT 1 FROM schema_version WHERE version=18").fetchone():
                # The ID once treated as stray (gpt-6.1-sol) is now advertised by Codex.
                conn.execute("INSERT INTO schema_version VALUES(18)")
            # Idempotent (checks table_info first), so it also adds columns to databases already at 19.
            from .todos import migrate_lifecycle
            migrate_lifecycle(conn)
            if not conn.execute("SELECT 1 FROM schema_version WHERE version=19").fetchone():
                conn.execute("INSERT INTO schema_version VALUES(19)")
            from .usage_summary import initialize_identity
            initialize_identity(conn, self.path.parent)
            from .usage_correction import correct_sessions
            correct_sessions(conn, self.path.parent)
            conn.commit()
        private(self.path, 0o600)  # keeps Main's named ACL entry on an instance database (fsmode.py)

    @staticmethod
    def migrate_queue(conn, task_columns):
        """Schema 13: the per-project task queues; 14: the Auto-deploy setting is retired; 15: unused columns are dropped.
        Old columns (lifecycle, legacy, ...) stay as ignored history.

        Old non-final tasks are closed once (failed, reason says cancelled); branches, workspaces and rows are kept.
        """
        added = {
            "state": "TEXT NOT NULL DEFAULT 'queued'", "held": "INTEGER NOT NULL DEFAULT 0",
            "queued_at": "REAL NOT NULL DEFAULT 0", "rounds": "INTEGER NOT NULL DEFAULT 0",
            "stage": "TEXT NOT NULL DEFAULT 'work'",
            "requeues": "INTEGER NOT NULL DEFAULT 0", "retry_at": "REAL", "connection_waits": "INTEGER NOT NULL DEFAULT 0",
            "gate_history": "TEXT NOT NULL DEFAULT '[]'", "merge": "TEXT",
        }
        have = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        for name, definition in added.items():
            if name not in have:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
        conn.execute("DROP INDEX IF EXISTS project_worker")
        conn.execute("DROP INDEX IF EXISTS workspace_worker")
        if not conn.execute("SELECT 1 FROM schema_version WHERE version=13").fetchone():
            now = time.time()
            has_lifecycle = "lifecycle" in have  # absent on databases created after this rebuild
            conn.execute("UPDATE tasks SET queued_at=created_at")
            if has_lifecycle:
                conn.execute("UPDATE tasks SET state='done' WHERE lifecycle='completed'")
                conn.execute("UPDATE tasks SET state='failed' WHERE lifecycle IN ('failed','cancelled')")
                conn.execute("""UPDATE tasks SET state='failed',blocker=?,lease_owner=NULL,updated_at=?
                    WHERE lifecycle NOT IN ('completed','failed','cancelled')""",
                    ("Cancelled: closed when the task queue was rebuilt (branch and workspace kept)", now))
            conn.execute("""UPDATE executions SET status='interrupted',finished_at=?,
                error='Closed when the task queue was rebuilt'
                WHERE task_id IS NOT NULL AND finished_at IS NULL""", (now,))
            conn.execute("UPDATE questions SET status='expired' WHERE status='pending'")
            conn.execute("UPDATE tasks SET lease_owner=NULL WHERE state!='running'")
            conn.execute("INSERT INTO schema_version VALUES(13)")
        if not conn.execute("SELECT 1 FROM schema_version WHERE version=14").fetchone():
            # Schema 14: passing work always merges and deploys. The old per-project Auto-deploy values are dropped
            # unread; earlier unmerged ('skipped') tasks keep their branches and are never merged retroactively.
            conn.execute("DELETE FROM settings WHERE key LIKE 'auto_deploy:%' OR key='auto_deploy_seed'")
            conn.execute("INSERT INTO schema_version VALUES(14)")
        if not conn.execute("SELECT 1 FROM schema_version WHERE version=15").fetchone():
            # Schema 15: retries are plain (every 5 minutes, no counter), rounds have one fixed cap, a To-Do has no revision.
            for table, names in (("tasks", ("round_limit", "open_round", "checkpoints", "merge_requested", "waits")),
                                 ("todos", ("revision",))):
                present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                for name in names:
                    if name in present:
                        conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
            conn.execute("INSERT INTO schema_version VALUES(15)")
        conn.execute("UPDATE tasks SET lease_owner=NULL WHERE state IN ('done','failed')")
        conn.execute("DROP INDEX IF EXISTS one_running")  # was one running task in total; now one per project
        # One running task per project unless a task is flagged parallel (Main only, at most core.MAX_PARALLEL):
        # Tasks.claim enforces both, so the old unique index is replaced by a plain one.
        conn.execute("DROP INDEX IF EXISTS one_running_per_project")
        conn.execute("CREATE INDEX IF NOT EXISTS running_per_project ON tasks(project_id) WHERE state='running'")
        # Drop waiting pairings atomically across all completion paths, even a hold followed by immediate release.
        conn.execute("DROP TRIGGER IF EXISTS drop_waiting_pair")
        conn.execute("""CREATE TRIGGER drop_waiting_pair AFTER UPDATE OF state,held,description,acceptance ON tasks
            WHEN NEW.state IN ('done','failed') OR NEW.held
                OR NEW.description<>OLD.description OR NEW.acceptance<>OLD.acceptance
            BEGIN
                UPDATE tasks SET parallel=0,parallel_with=NULL
                WHERE state='queued' AND project_id=NEW.project_id AND parallel_with IS NOT NULL
                    AND (id=NEW.id OR json_extract(parallel_with,'$[0]')=NEW.id);
            END""")
        # Tasks.uncompared asks for these two on every queue tick while parallel work waits; events has no task index.
        conn.execute("CREATE INDEX IF NOT EXISTS events_parallel ON events(task_id,created_at) WHERE kind='task.parallel'")
        conn.execute("CREATE INDEX IF NOT EXISTS events_deploy_repair ON events(task_id,created_at) WHERE kind='task.deploy_repair'")
        conn.execute("CREATE INDEX IF NOT EXISTS task_queue ON tasks(state,held,queued_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS fast_tasks ON tasks(project_id,updated_at) WHERE fast=1")
        for prefix, scope in (('', ''), ('project_', 'project_id,')):
            conn.execute(f"CREATE INDEX IF NOT EXISTS tasks_{prefix}finished ON tasks({scope}updated_at DESC) WHERE state IN ('done','failed')")
            conn.execute(f"CREATE INDEX IF NOT EXISTS executions_{prefix}finished ON executions({scope}finished_at DESC) WHERE finished_at IS NOT NULL")

    @staticmethod
    def rename_joining(conn):
        """An older table has another name for the state 'joining'; its CHECK changes only by copying the table."""
        def old():
            return "'joining'" not in conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='onboarding'").fetchone()[0]
        if not old():
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            if old():  # not done by another process meanwhile
                conn.execute("ALTER TABLE onboarding RENAME TO onboarding_old")
                conn.execute(re.search(r"CREATE TABLE IF NOT EXISTS onboarding\(.*?\);", SCHEMA, re.S)[0])
                names = [r[1] for r in conn.execute("PRAGMA table_info(onboarding)")]
                values = ["CASE WHEN state IN ('pending','provisioning','done','failed') THEN state ELSE 'joining' END"
                          if n == "state" else n for n in names]
                conn.execute(f"INSERT INTO onboarding({','.join(names)}) SELECT {','.join(values)} FROM onboarding_old")
                conn.execute("DROP TABLE onboarding_old")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def connect(self, **options):
        wait = _busy.get()
        conn = sqlite3.connect(self.path, timeout=wait, **options)
        try:
            install_history(conn)  # its functions refer to conn: from here on only close() frees it, never the garbage collector
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout={int(wait * 1000)}")
            conn.execute(f"PRAGMA synchronous={synchronous(self.path)}")
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def transaction(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            # Drain in the same commit as completion, cancellation, hold or reschedule.
            # A later enqueue must never inherit the previous batch's setting.
            if conn.execute("SELECT 1 FROM settings WHERE key GLOB 'one_by_one:*' LIMIT 1").fetchone():
                conn.execute("""DELETE FROM settings WHERE key GLOB 'one_by_one:*' AND NOT EXISTS(
                    SELECT 1 FROM tasks WHERE project_id=substr(settings.key,length('one_by_one:')+1)
                    AND (state='running' OR (state='queued' AND held=0 AND (start_at IS NULL OR start_at<=?))))""",
                             (time.time(),))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def run(self, sql: str, params=()):
        with self.transaction() as conn:
            conn.execute(sql, params)

    def close_idle(self):
        """Close the kept read connections; the next read opens a new one."""
        if self._idle is not None:
            _close_idle(self._idle)

    def close(self):
        """Keep no read connection from now on. A thread that outlives the application can still read: it opens and closes
        its own."""
        self._closed = True
        self.close_idle()

    @contextmanager
    def reading(self):
        """A connection for one read, kept for the next one: every new one parses the whole schema again (~1 ms).

        It holds no transaction and no lock between reads. A database file that was replaced gets a new connection."""
        if self._idle is None:
            with closing(self.connect()) as conn:
                yield conn
            return
        status = os.stat(self.path)
        identity = (status.st_dev, status.st_ino)
        try:
            conn, opened = self._idle.pop()  # one thread at a time: pop takes it out of reach of the others
        except IndexError:
            conn, opened = None, identity
        if conn is not None and opened != identity:
            conn.close()
            conn = None
        if conn is None:
            conn = self.connect(check_same_thread=False)
        try:
            conn.execute(f"PRAGMA busy_timeout={int(_busy.get() * 1000)}")  # this read's own wait
            yield conn
            if conn.in_transaction:  # closing used to discard a write made through all()
                conn.rollback()
        except BaseException:
            conn.close()
            raise
        if self._closed or len(self._idle) >= IDLE_CONNECTIONS:
            conn.close()
            return
        self._idle.append((conn, identity))
        if self._closed:  # closed since the check above
            self.close_idle()

    def all(self, sql: str, params=()) -> list[dict]:
        with self.reading() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params=()) -> dict | None:
        rows = self.all(sql, params)
        return rows[0] if rows else None

    @staticmethod
    def event(conn, kind: str, payload: dict, project_id=None, task_id=None, execution_id=None):
        if project_id and kind in {
            "chat.queued",
            "task.created",
            "worker.queued",
        }:
            conn.execute("UPDATE projects SET last_used_at=MAX(last_used_at,?) WHERE id=?", (time.time(), project_id))
        elif project_id is None and kind == "chat.queued":
            conn.execute(
                """INSERT INTO settings(key,value) VALUES('global_last_used_at',?)
                ON CONFLICT(key) DO UPDATE SET value=CAST(MAX(CAST(value AS REAL),CAST(excluded.value AS REAL)) AS TEXT)""",
                (json.dumps(time.time()),),
            )
        conn.execute(
            "INSERT INTO events(kind,project_id,task_id,execution_id,payload,created_at) VALUES(?,?,?,?,?,?)",
            (kind, project_id, task_id, execution_id, json.dumps(payload), time.time()),
        )

    def one_by_one_projects(self):
        return [row["key"].removeprefix("one_by_one:") for row in
                self.all("SELECT key FROM settings WHERE key GLOB 'one_by_one:*' ORDER BY key")]

    def setting(self, key: str, default=None):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def settings(self, keys) -> dict:
        """The saved ones of several settings, read over one connection."""
        keys = list(keys)
        rows = self.all(f"SELECT key,value FROM settings WHERE key IN ({','.join('?' * len(keys))})", keys)
        return {row["key"]: json.loads(row["value"]) for row in rows}

    def set_setting(self, key: str, value):
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
            self.event(conn, "settings.changed", {"key": key})

    def backup(self, destination: Path):
        destination = Path(destination)
        if destination.resolve() == self.path.resolve() or destination.exists():
            raise ValueError("Backup must use a new destination")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if shutil.disk_usage(destination.parent).free < self.path.stat().st_size * 2 + 128 * 1024 * 1024:
            raise ValueError("Insufficient storage for verified backup and 128MB reserve")
        destination.touch(mode=0o600, exist_ok=False)
        try:
            with closing(self.connect()) as source, closing(sqlite3.connect(destination)) as target:
                source.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup integrity check failed")
                if target.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("Backup foreign key check failed")
        except BaseException:
            destination.unlink(missing_ok=True)
            raise

    @staticmethod
    def restore(source: Path, destination: Path):
        if destination.exists() or Path(str(destination) + "-wal").exists():
            raise ValueError("Restore only to a fresh path while service is stopped")
        with closing(sqlite3.connect(f"{Path(source).resolve().as_uri()}?mode=ro", uri=True)) as original:
            if original.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Invalid backup")
            if original.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Backup references missing records")
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            destination.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(destination)) as target:
                original.backup(target)
