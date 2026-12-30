"""Several chats per project, including All on Main.

Storage is the existing tables only. Exactly one chat of the project is *open*: its conversation has the usual context
(the project id or 'global'), so sending, history, attachments, compaction and Clear work on it unchanged. Every other chat is
*parked* with context `chat:<id>`; opening one swaps the two contexts in one transaction. A running reply or a worker
result keeps writing to its chat by id. Deleting a chat turns it into a normal named chat archive (`archive:<id>` +
`chat_archives`), nothing is hard-deleted.

Per-chat metadata lives in one settings record per chat, `office_chat:<conversation id>`:
title / title_state (pending → running → done | failed; owner after a rename), pinned_at, and the memory mark:
memory_mark (the last message rowid a memory update read) and memory_at (when it ran).

- Title: after the first owner message, one background call on the project's manager route writes a short title
  from that message, once. A failed call leaves the placeholder (the message's first words).
- Memory on leave: switching to another chat or + New checks the chat being left. If it has at least
  `leave_messages` new owner/assistant messages since its mark, OR at least `leave_min_messages` and
  `leave_minutes` have passed since its last memory update (its creation if never), one background job runs the
  existing new/update/keep/drop pipeline on ONLY those new messages, merges the result into the instance's chat memory
  and advances the mark. It never archives, compacts or otherwise changes the chat. Memory jobs are serialized per project.
"""

import asyncio
import json
import re
import time

from . import chat_memory, office_work
from .db import new_id
from .model_settings import manager_route
from .providers import provider_of, resolve_route, start_for
from .usage_transport import start_helper

META = "office_chat:"
PARKED = "chat:"
TITLE_WORDS = 6
TITLE_CHARS = 80
PLACEHOLDER_WORDS = 6
TITLE_TIMEOUT = 60
LIST_LIMIT = 200
TITLE_INSTRUCTIONS = f"""You name a chat. Never call tools. Reply with the title only: at most {TITLE_WORDS} words, in
the language of the message, no quotes, no trailing punctuation. The title says what the owner wants, from their first
message below."""


def placeholder(text):
    words = " ".join((text or "").split()).split(" ")
    shown = " ".join(words[:PLACEHOLDER_WORDS])[:TITLE_CHARS]
    return (shown + ("…" if len(words) > PLACEHOLDER_WORDS else "")) if shown else "New chat"


def clean_title(text):
    line = next((line for line in (text or "").splitlines() if line.strip()), "")
    line = re.sub(r"^(title\s*:\s*)", "", line.strip(), flags=re.I).strip(" \"'`*#“”‘’")
    line = line.rstrip(".!?:;,")
    words = line.split()
    return " ".join(words[:TITLE_WORDS + 2])[:TITLE_CHARS].strip()


async def ask(server, workspace, instructions, text, route, timeout, images=(), *, no_tools=False,
              max_output=20000, project_id=None):
    """One model turn without application tool handlers. Explicitly disable built-in tools when requested."""
    thread = turn_id = None
    done = False

    async def run():
        nonlocal thread, turn_id, done
        await start_for(server, provider_of(route["model"]))
        kwargs = {"dynamic_tools": []} if no_tools else {}
        thread = await server.thread(workspace, instructions, None, route["model"], **kwargs)
        queue = asyncio.Queue()
        server.queues[thread] = queue
        turn = await start_helper(server, {
            "threadId": thread,
            "input": [{"type": "text", "text": text}, *(
                {"type": "localImage", "path": str(path)} for path in images)],
            **route, "serviceTierForTurn": "default",
        }, project_id)
        turn_id, output = turn["turn"]["id"], ""
        while True:
            event = await queue.get()
            method, params = event["method"], event.get("params", {})
            if method == "transport/lost":
                raise ValueError("The model connection was lost")
            event_turn = params.get("turnId") or (params.get("turn") or {}).get("id")
            if event_turn and event_turn != turn_id:
                continue
            if method == "item/agentMessage/delta":
                output += params.get("delta", "")
                if len(output) > max_output:
                    raise ValueError("Output exceeds its safety limit")
            if method == "turn/completed":
                done = True
                if params["turn"]["status"] != "completed":
                    detail = (params["turn"].get("error") or {}).get("message", "")
                    raise ValueError("The model turn did not complete" + (": " + str(detail) if detail else ""))
                return params.get("reconciled_output", output)

    try:
        return await asyncio.wait_for(run(), timeout)
    except asyncio.TimeoutError:
        raise ValueError(f"timed out after {timeout} seconds") from None
    finally:
        if thread:
            server.queues.pop(thread, None)
            if turn_id and not done:
                try:
                    await server.interrupt(thread, turn_id)
                except Exception:
                    pass


class OfficeChats:
    def __init__(self, chat):
        self.chat, self.db = chat, chat.db
        self.title_jobs = {}  # conversation id -> running title task
        self.memory_jobs = {}
        self.memory_pending = {}
        self.title_timeout = TITLE_TIMEOUT

    @property
    def memory_job(self):
        return next(iter(self.memory_jobs.values()), None)

    # Metadata

    def meta(self, conversation_id):
        return self.db.setting(META + conversation_id) or {}

    def save_meta(self, conn, conversation_id, **changes):
        row = conn.execute("SELECT value FROM settings WHERE key=?", (META + conversation_id,)).fetchone()
        value = {**(json.loads(row["value"]) if row else {}), **changes}
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (META + conversation_id, json.dumps(value, ensure_ascii=False)))
        return value

    def chat_row(self, conn, project_id, conversation_id):
        """An office chat of this project: the open one or a parked one."""
        row = conn.execute("SELECT * FROM conversations WHERE id=? AND project_id IS ? AND (context=? OR context=?)",
                           (conversation_id, project_id, project_id or "global", PARKED + conversation_id)).fetchone()
        if not row:
            raise ValueError("Chat was not found")
        return row

    # Listing and search

    def list(self, project_id, search=""):
        from .chat import hidden_message
        search = (search or "").strip()[:500]
        current = self.chat.conversation(project_id)
        context = project_id or "global"
        visible = "m.conversation_id=c.id AND m.role IN ('user','assistant') AND NOT " + hidden_message("m")
        rows = self.db.all(
            f"""SELECT c.id,c.created_at,c.context=? AS open,s.value AS meta,
            COALESCE((SELECT max(m.created_at) FROM messages m WHERE {visible}),c.created_at) AS active_at,
            (json_extract(s.value,'$.notice_at') > json_extract(s.value,'$.left_at') OR
            EXISTS(SELECT 1 FROM messages m LEFT JOIN executions e ON e.id=m.execution_id
                   WHERE m.conversation_id=c.id AND m.role IN ('assistant','wiki','system')
                   AND NOT {hidden_message("m")} AND max(m.created_at,COALESCE(e.finished_at,0)) >
                       COALESCE(json_extract(s.value,'$.left_at'),c.created_at))) AS has_updates,
            (SELECT m.content FROM messages m WHERE {visible} AND m.role='user' ORDER BY m.rowid LIMIT 1) AS first,
            (SELECT count(*) FROM messages m WHERE {visible}) AS message_count
            FROM conversations c LEFT JOIN settings s ON s.key='{META}' || c.id
            WHERE c.project_id IS ? AND (c.context=? OR c.context='{PARKED}' || c.id)
            AND (NOT ? OR c.context=? OR EXISTS(SELECT 1 FROM messages m WHERE {visible}))
            AND (?='' OR instr(lower(COALESCE(json_extract(s.value,'$.title'),'')),lower(?))>0
                 OR EXISTS(SELECT 1 FROM messages m WHERE {visible} AND instr(lower(history_text(m.content)),lower(?))>0))
            ORDER BY json_extract(s.value,'$.pinned_at') IS NULL, active_at DESC, c.id LIMIT ?""",
            (context, project_id, context, self.chat.restricted, context, search, search, search, LIST_LIMIT))
        chats = []
        for row in rows:
            meta = json.loads(row["meta"]) if row["meta"] else {}
            title = meta.get("title") or ""
            chats.append({"id": row["id"], "title": title or placeholder(row["first"]), "titled": bool(title),
                          "title_state": meta.get("title_state", "pending"), "pinned": bool(meta.get("pinned_at")),
                          "open": bool(row["open"]), "unread": not row["open"] and bool(row["has_updates"]),
                          "active_at": row["active_at"], "created_at": row["created_at"],
                          "message_count": row["message_count"]})
        return {"chats": chats, "open_id": current["id"], "search": search,
                "memory_running": project_id in self.memory_jobs}

    # Switching

    def open(self, project_id, conversation_id):
        """Make a parked chat the open one; the chat being left gets the memory-on-leave check."""
        with self.db.transaction() as conn:
            current = conn.execute("SELECT * FROM conversations WHERE context=?", (project_id or "global",)).fetchone()
            target = self.chat_row(conn, project_id, conversation_id)
            if current and current["id"] == target["id"]:
                return {"result": "accepted", "conversation_id": target["id"], "memory_update": None}
            if current:
                self.park(conn, project_id, current["id"])
            conn.execute("UPDATE conversations SET context=? WHERE id=?", (project_id or "global", target["id"]))
            self.restore_trash(conn, project_id, target["id"])
            self.db.event(conn, "chat.opened", {"conversation_id": target["id"],
                          "left_conversation_id": current["id"] if current else None}, project_id)
        update = self.left(project_id, current["id"]) if current else None
        return {"result": "accepted", "conversation_id": target["id"], "memory_update": update}

    def new(self, project_id, expected=None):
        """+ New opens a blank chat. Office reuses an open chat that is still empty."""
        current = self.chat.conversation(project_id)
        if expected and expected != current["id"]:
            raise ValueError("Chat changed. Refresh before starting another chat")
        if self.chat.restricted and not self.has_messages(current["id"]):
            return {"result": "accepted", "conversation_id": current["id"], "memory_update": None}
        fresh = new_id()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT id FROM conversations WHERE context=?", (project_id or "global",)).fetchone()
            if not row or row["id"] != current["id"]:
                raise ValueError("Chat changed. Refresh before starting another chat")
            self.park(conn, project_id, row["id"])
            conn.execute("INSERT INTO conversations(id,context,project_id,created_at) VALUES(?,?,?,?)",
                         (fresh, project_id or "global", project_id, time.time()))
            self.save_meta(conn, fresh, title="", title_state="pending", memory_mark=0)
            self.db.event(conn, "chat.created", {"conversation_id": fresh,
                          "left_conversation_id": row["id"]}, project_id)
        update = self.left(project_id, row["id"])
        return {"result": "accepted", "conversation_id": fresh, "memory_update": update}

    def restore_trash(self, conn, project_id, conversation_id):
        if not self.chat.restricted:
            conn.execute("UPDATE settings SET key=? WHERE key=?",
                         ("chat_trash:" + (project_id or "global"), "chat_trash_parked:" + conversation_id))

    def stash_trash(self, conn, project_id, conversation_id):
        if not self.chat.restricted:
            conn.execute("UPDATE settings SET key=? WHERE key=?",
                         ("chat_trash_parked:" + conversation_id, "chat_trash:" + (project_id or "global")))

    def park(self, conn, project_id, conversation_id):
        self.stash_trash(conn, project_id, conversation_id)
        self.save_meta(conn, conversation_id, left_at=time.time())
        conn.execute("UPDATE conversations SET context=? WHERE id=?", (PARKED + conversation_id, conversation_id))

    def has_messages(self, conversation_id):
        from .chat import hidden_message
        return bool(self.db.one("SELECT 1 FROM messages WHERE conversation_id=? AND NOT " + hidden_message()
                                + " LIMIT 1", (conversation_id,)))

    # Pin, rename, delete

    def pin(self, project_id, conversation_id, pinned):
        with self.db.transaction() as conn:
            self.chat_row(conn, project_id, conversation_id)
            self.save_meta(conn, conversation_id, pinned_at=time.time() if pinned else None)
        return {"result": "accepted", "conversation_id": conversation_id, "pinned": bool(pinned)}

    def rename(self, project_id, conversation_id, title):
        title = " ".join((title or "").split())
        if not 1 <= len(title) <= 120:
            raise ValueError("Chat name must be 1–120 characters on one line")
        with self.db.transaction() as conn:
            self.chat_row(conn, project_id, conversation_id)
            self.save_meta(conn, conversation_id, title=title, title_state="owner")
        return {"result": "accepted", "conversation_id": conversation_id, "title": title}

    def delete(self, project_id, conversation_id):
        """Move the chat to the chat archive (never a hard delete). Deleting the open chat opens the most recently
        active other chat, or a fresh one."""
        if self.chat.compactor.busy(conversation_id):
            raise ValueError("Wait for the response to finish or stop it before deleting this chat")
        listed = {c["id"]: c for c in self.list(project_id)["chats"]}
        now = time.time()
        with self.db.transaction() as conn:
            row = self.chat_row(conn, project_id, conversation_id)
            title = (listed.get(conversation_id) or {}).get("title") or "Chat"
            conn.execute("UPDATE conversations SET context=? WHERE id=?", ("archive:" + conversation_id, conversation_id))
            conn.execute("INSERT INTO chat_archives VALUES(?,?,?)", (conversation_id, title[:120], now))
            self.save_meta(conn, conversation_id, pinned_at=None)
            opened = None
            if row["context"] == (project_id or "global"):
                self.stash_trash(conn, project_id, conversation_id)
                other = next((c["id"] for c in sorted(listed.values(), key=lambda c: -c["active_at"])
                              if c["id"] != conversation_id), None)
                if not other:  # an empty parked chat (left right after + New) is reused before making another
                    empty = conn.execute("SELECT id FROM conversations WHERE project_id IS ? AND context='chat:' || id "
                                         "ORDER BY created_at DESC LIMIT 1", (project_id,)).fetchone()
                    other = empty["id"] if empty else None
                if other:
                    conn.execute("UPDATE conversations SET context=? WHERE id=?", (project_id or "global", other))
                    self.restore_trash(conn, project_id, other)
                    opened = other
                else:
                    opened = new_id()
                    conn.execute("INSERT INTO conversations(id,context,project_id,created_at) VALUES(?,?,?,?)",
                                 (opened, project_id or "global", project_id, now))
                    self.save_meta(conn, opened, title="", title_state="pending", memory_mark=0)
            self.db.event(conn, "chat.deleted", {"conversation_id": conversation_id, "archived_as": title[:120],
                          "opened_conversation_id": opened, "evidence_retained": True}, project_id)
        return {"result": "accepted", "conversation_id": conversation_id, "opened_conversation_id": opened,
                "message": f"Chat moved to the archive as “{title[:120]}”."}

    # Title: once, in the background, never blocking the chat

    def owner_message(self, project_id, conversation_id):
        """Called after an owner message was accepted: start the one title call if this chat has none yet."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (META + conversation_id,)).fetchone()
            meta = json.loads(row["value"]) if row else {}
            if meta.get("title") or meta.get("title_state", "pending") != "pending":
                return False
            first = conn.execute("SELECT content FROM messages WHERE conversation_id=? AND role='user' ORDER BY rowid "
                                 "LIMIT 1", (conversation_id,)).fetchone()
            if not first or not first["content"].strip():
                return False
            self.save_meta(conn, conversation_id, title_state="running")
        task = asyncio.create_task(self.make_title(project_id, conversation_id, first["content"]))
        self.title_jobs[conversation_id] = task
        task.add_done_callback(lambda _: self.title_jobs.pop(conversation_id, None))
        return True

    async def make_title(self, project_id, conversation_id, message):
        try:
            server = self.chat.server
            route = await resolve_route(server, manager_route(self.db, project_id))
            reply = await ask(server, self.chat.compactor.workspace, TITLE_INSTRUCTIONS,
                              "First message:\n" + message[:4000], route, self.title_timeout, no_tools=True,
                              project_id=project_id)
            title = clean_title(chat_memory.scrub(reply))
            if not title:
                raise ValueError("empty title")
            state = {"title": title, "title_state": "done"}
        except asyncio.CancelledError:
            raise
        except Exception as error:
            state = {"title_state": "failed", "title_error": str(error)[:200]}
        with self.db.transaction() as conn:
            meta = json.loads((conn.execute("SELECT value FROM settings WHERE key=?",
                                            (META + conversation_id,)).fetchone() or {"value": "{}"})["value"])
            if meta.get("title_state") == "running":  # an owner rename meanwhile wins
                self.save_meta(conn, conversation_id, **state)
                self.db.event(conn, "chat.titled" if "title" in state else "chat.title_failed",
                              {"conversation_id": conversation_id, **state}, project_id)

    # Memory on leave

    def new_messages(self, conversation_id, mark):
        return self.chat.compactor.transcript(conversation_id, after=mark)

    def left(self, project_id, conversation_id, now=None):
        """The owner left this chat: start one memory update when the rule says so. Returns what happened."""
        now = time.time() if now is None else now
        settings = chat_memory.load_settings(self.db)
        meta = self.meta(conversation_id)
        rows = self.new_messages(conversation_id, meta.get("memory_mark", 0))
        created = self.db.one("SELECT created_at FROM conversations WHERE id=?", (conversation_id,))
        since = meta.get("memory_at") or (created["created_at"] if created else now)
        count = len(rows)
        due = count >= settings["leave_messages"] or (
            count >= settings["leave_min_messages"] and now - since >= settings["leave_minutes"] * 60)
        result = {"conversation_id": conversation_id, "new_messages": count, "started": False}
        if not due:
            return {**result, "reason": "not due"}
        if self.chat.restricted and (self.memory_job or self.chat.compactor.jobs):
            return {**result, "reason": "a memory job is already running"}
        if not self.chat.restricted:
            with self.db.transaction() as conn:
                self.save_meta(conn, conversation_id, memory_due=True)
        if project_id in self.memory_jobs:
            self.memory_pending.setdefault(project_id, {})[conversation_id] = None
            return {**result, "queued": True}
        self.memory_jobs[project_id] = asyncio.create_task(self.run_memory(project_id, conversation_id, rows))
        return {**result, "started": True}

    async def run_memory(self, project_id, conversation_id, rows):
        try:
            while True:
                if rows:
                    await self.update_memory(project_id, conversation_id, rows)
                pending = self.memory_pending.get(project_id)
                if not self.chat.restricted and conversation_id not in (pending or {}):
                    with self.db.transaction() as conn:
                        self.save_meta(conn, conversation_id, memory_due=False)
                if not pending:
                    break
                conversation_id = next(iter(pending))
                pending.pop(conversation_id)
                rows = self.new_messages(conversation_id, self.meta(conversation_id).get("memory_mark", 0))
        finally:
            self.memory_jobs.pop(project_id, None)
            self.memory_pending.pop(project_id, None)

    def recover_memory(self):
        """Resume queued leaves after startup, before a new turn reads project memory."""
        if self.chat.restricted:
            return
        for row in self.db.all(
            "SELECT c.id,c.project_id FROM settings s JOIN conversations c ON s.key=? || c.id "
            "WHERE json_extract(s.value,'$.memory_due')=1 AND (c.project_id IS NULL OR "
            "EXISTS (SELECT 1 FROM projects p WHERE p.id=c.project_id AND p.status!='removed'))",
            (META,),
        ):
            project_id, conversation_id = row["project_id"], row["id"]
            if project_id in self.memory_jobs:
                self.memory_pending.setdefault(project_id, {})[conversation_id] = None
            else:
                rows = self.new_messages(conversation_id, self.meta(conversation_id).get("memory_mark", 0))
                self.memory_jobs[project_id] = asyncio.create_task(self.run_memory(project_id, conversation_id, rows))

    async def update_memory(self, project_id, conversation_id, rows):
        """The existing pipeline on the new messages only; applies to memory and the mark, never to the chat."""
        try:
            result = await self.chat.compactor.generate(project_id, rows)
            now = time.time()
            with self.db.transaction() as conn:
                active = chat_memory.read_row(conn, project_id, chat_memory.ACTIVE)
                archive = chat_memory.read_row(conn, project_id, chat_memory.ARCHIVE)
                items, archived, report = chat_memory.merge(active["items"], archive["items"], result, now)
                chat_memory.write_row(conn, project_id, chat_memory.ACTIVE,
                                      {**active, "items": items, "updates": active.get("updates", 0) + 1})
                chat_memory.write_row(conn, project_id, chat_memory.ARCHIVE, {**archive, "items": archived})
                saved = conn.execute("SELECT value FROM settings WHERE key=?", (META + conversation_id,)).fetchone()
                mark = max((json.loads(saved["value"]) if saved else {}).get("memory_mark", 0), rows[-1]["position"])
                self.save_meta(conn, conversation_id, memory_mark=mark, memory_at=now)
                self.db.event(conn, "chat_memory.updated", {"conversation_id": conversation_id, "on_leave": True,
                              "messages": len(rows), "mark": mark,
                              "report": {k: len(v) for k, v in report.items()}}, project_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            with self.db.transaction() as conn:
                self.db.event(conn, "chat_memory.update_failed", {"conversation_id": conversation_id,
                              "error": str(error)[:500]}, project_id)

    # Files of a chat: references and measured sizes only

    def attached(self, conversation_id):
        rows = self.db.all("SELECT s.value FROM executions e JOIN settings s ON s.key='execution_attachments:' || e.id "
                           "WHERE e.conversation_id=? ORDER BY e.rowid", (conversation_id,))
        found = {}
        for row in rows:
            for item in json.loads(row["value"]):
                found.setdefault(item["id"], item)
        return list(found.values())[-40:]

    def files(self, conversation_id):
        """The chat's sent files as short references (name, type, where to read it, size); never their content."""
        return [{**{k: item[k] for k in ("name", "mime", "path", "text_path") if item.get(k)},
                 **office_work.file_size(self.db, item)} for item in self.attached(conversation_id)]

    async def measure_files(self, conversation_id):
        """Measure every file of the chat that has no size yet, before the turn that may use it."""
        slots = asyncio.Semaphore(4)

        async def measure(item):
            async with slots:
                self.db.set_setting(office_work.SIZE + item["id"], await asyncio.to_thread(office_work.measure_file, item))

        await asyncio.gather(*(measure(item) for item in self.attached(conversation_id)
                               if not self.db.setting(office_work.SIZE + item["id"])))

    def request_size(self, execution_id):
        message = self.db.one("SELECT content FROM messages WHERE execution_id=? AND role='user'", (execution_id,))
        return office_work.request_size(self.db, message["content"] if message else "",
                                        self.db.setting("execution_attachments:" + execution_id, []))

    async def close(self):
        jobs = [*self.title_jobs.values(), *self.memory_jobs.values()]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
