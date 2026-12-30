"""Chat compaction with two-tier chat memory, on the existing stores only.

- The summarised messages move into a normal named chat archive (`conversations` + `chat_archives`), so they stay
  retrievable through Search in chat, list_history and read_history. Nothing is deleted. The latest 10 or 20 messages
  (the ticks beside Compact) and messages sent while a compaction runs stay in the chat after the summary message.
- Memory items live in the existing `memory` table, two rows per chat scope (a project, or All Projects with
  project_id NULL): `chat_memory` holds the active items fed to the manager every turn, `chat_memory_archive` holds
  expired or dropped items, searchable on demand with read_memory (path + query).
- Items carry last_used; a compaction that reuses an item refreshes it; one reused in PROMOTE_AFTER compactions becomes
  long-term. Size is the only reason to archive: age never removes anything. A tier over its cap (MAX_LONG_TERM /
  MAX_SHORT_TERM) moves its least recently used items to the archive with reason "capacity".
- The compaction model sees memory as plain numbered lines (L1.., S1..) and answers with those refs; the server maps
  them back to the real ids. The chat model gets the item texts only.
- One settings record `chat_compaction`: an optional model/effort override and the automatic threshold.
  The default is the smallest tier of the provider in use, at low effort. The settings panel and compaction resolve it
  the same way.
- The saved tick beside Compact (wiki_update.py) also starts a separate Wiki update from the same captured messages, for
  a click and for the automatic threshold. Neither job waits for the other or fails because of it.
"""

import asyncio
import json
import re
import time
from datetime import datetime, timezone

from .db import new_id
from .model_settings import (
    default_provider,
    global_choice,
    manager_route,
    migrate_record,
    resolve_pair,
    tier_id,
    tier_route,
)
from .providers import provider_of, route_provider, start_for
from .push_diagnosis import PEM_BLOCK, SECRET_PATTERNS, USERINFO
from .usage_transport import start_helper

ACTIVE, ARCHIVE = "chat_memory", "chat_memory_archive"
NAMES = (ACTIVE, ARCHIVE)
SETTINGS_KEY = "chat_compaction"
NOTICE = "chat_compaction_notice:"  # + conversation id: the latest automatic-compaction notice for that chat
AUTO_STATE = "chat_autocompact:"  # + conversation id: {"next_at": chars} after an automatic attempt
MANAGER_DEFAULT = "latest-haiku"  # settings wire value for the default: the smallest tier of the provider in use
DEFAULTS = {"model": MANAGER_DEFAULT, "effort": "low", "threshold_tokens": 150000,
            # Office mode, memory on leaving a chat (ai_manager/office_chats.py): update when the chat has
            # leave_messages new messages, OR leave_min_messages and leave_minutes since its last memory update.
            "leave_messages": 10, "leave_min_messages": 2, "leave_minutes": 15}
THRESHOLD_RANGE = (10000, 1000000)  # tokens, estimated as characters / CHARS_PER_TOKEN
LEAVE_RANGES = {"leave_messages": (1, 1000), "leave_min_messages": (1, 1000), "leave_minutes": (0, 10080)}
CHARS_PER_TOKEN = 4
PROMOTE_AFTER = 3  # reuses (compactions that kept an item) before a short-term item becomes long-term
MAX_SHORT_TERM = 5  # active short-term items; the least recently used beyond this are archived
MAX_LONG_TERM = 50  # active long-term items; the least recently used beyond this are archived
CAPS = {"long": MAX_LONG_TERM, "short": MAX_SHORT_TERM}
FULL_MARGINS = {"long": 3, "short": 1}  # a tier within this many items of its cap counts as nearly full
LONG_HEADER = "Long-term memory (lasting facts: decisions, preferences, how things work):"
SHORT_HEADER = "Short-term memory (current state, may become outdated):"
MAX_OUTPUT_ITEMS = 60
ITEM_CHARS = 400
SUMMARY_CHARS = 2000
INPUT_CHARS = 200000  # newest chat text given to the compaction call; older text stays in the archive
MESSAGE_CHARS = 6000
TIMEOUT_SECONDS = 300
CHECK_SECONDS = 10
WAIT_SECONDS = 1800  # a ready summary waits this long for a running turn to end before the attempt fails
POLL_SECONDS = 2
RUNNING_TEXT = "Compacting chat in the background… You can keep using the chat."
TIERS = ("short", "long")
ACTIONS = ("new", "update", "keep", "drop")
MASK = "[redacted]"
EXTRA_SECRETS = re.compile(r"\b(?:tskey-[A-Za-z0-9-]{10,}|xox[abpr]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,})")
# `password: hunter2x9` style assignments; a value needs 8+ characters and a digit, so prose stays readable.
ASSIGNED = re.compile(r"(?i)\b([A-Za-z0-9_]*(?:key|token|secret|passw(?:or)?d|credential)[A-Za-z0-9_]*)(\s*[=:]\s*)"
                      r"(?=[^\s]*\d)[^\s\"']{8,}")

INSTRUCTIONS = f"""You compact a long owner/manager chat into durable memory. Never call tools; reply with JSON only.
Work in this order: first read existing_memory, then read the chat.
existing_memory is plain text: numbered lines under a long-term and a short-term header. L1, L2... are long-term items,
S1, S2... are short-term items; use these refs as "id" (never invent one).
For each point in the chat decide: new item, update of an existing item, reuse of an existing item that is still
relevant, or noise. Keep decisions together with their reasons, open items and what they wait for, owner preferences,
how the project works, and recurring lessons. Mention a dead end ("tried X, failed because Y") in the summary when it
matters for what comes next. Drop chit-chat, greetings and finished step-by-step details. Never store secrets,
credentials, tokens, passwords or keys: write [redacted] instead of any key-shaped value.
Mark each item "long" (decisions, preferences, how the project works, recurring lessons) or "short" (current state).
Short-term memory is tiny: at most {MAX_SHORT_TERM} items in total, covering only what we are doing now, what waits on the
owner and what is next. Update or drop an outdated short-term item instead of adding another one beside it, and list the most
important new items first. One fact per item, at most {ITEM_CHARS} characters.
Return exactly one JSON object:
{{"summary": "<= {SUMMARY_CHARS} characters: where the conversation stands and what happens next",
 "items": [
  {{"action": "new", "tier": "short|long", "text": "..."}},
  {{"action": "update", "id": "<ref, e.g. L2 or S4>", "tier": "short|long", "text": "..."}},
  {{"action": "keep", "id": "<ref of an item that the chat referenced or that is relevant again>"}},
  {{"action": "drop", "id": "<ref of an item that is now wrong or obsolete>"}}
 ]}}
Existing items you do not mention stay unchanged. At most {MAX_OUTPUT_ITEMS} entries.
"""

MERGE_NOTE = """
MEMORY IS FULL: {tiers}. In that tier, make room before adding new items: "drop" what is finished or wrong, and
merge similar or overlapping items into one "update" that carries the combined fact plus "drop" for the items it
replaces. Add a "new" item only when nothing existing can be merged with it. Items over the cap leave active memory.
"""


# The 10 and 20 ticks beside Archive and Compact: one saved list per action; with both ticked, 20 applies.
KEEP_CHOICES = (10, 20)
KEEP_ACTIONS = ("archive", "compact")
KEEP = "chat_keep:"  # + action


def keep_ticks(db):
    return {action: [n for n in KEEP_CHOICES if n in (db.setting(KEEP + action) or [])] for action in KEEP_ACTIONS}


def set_keep_tick(db, action, keep, enabled):
    ticked = set(keep_ticks(db)[action])
    db.set_setting(KEEP + action, sorted(ticked | {keep} if enabled else ticked - {keep}))


def keep_count(db, action):
    return max(keep_ticks(db)[action], default=0)


def first_kept(query, conversation_id, keep):
    """The one "keep the latest N messages" rule of Archive and Compact: the oldest of the latest `keep` visible
    messages (`position`, `id`), or None when the chat has no more than that. `query` is db.all or conn.execute."""
    from .chat import hidden_message
    rows = list(query("SELECT rowid AS position,id FROM messages WHERE conversation_id=? AND NOT " + hidden_message()
                      + " ORDER BY rowid DESC LIMIT ?", (conversation_id, keep + 1)))
    return rows[keep - 1] if len(rows) > keep else None


def plural(count):
    return f"{count} message" + ("" if count == 1 else "s")


def instructions(items):
    """INSTRUCTIONS, plus the merge-first note when a tier is at or near its cap (same call, no extra model call)."""
    full = [f"{tier}-term {sum(1 for i in items if i['tier'] == tier)} of {cap} items"
            for tier, cap in CAPS.items() if sum(1 for i in items if i["tier"] == tier) >= cap - FULL_MARGINS[tier]]
    return INSTRUCTIONS + (MERGE_NOTE.format(tiers="; ".join(full)) if full else "")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def scrub(text):
    """Mask key-shaped values (the shared secret patterns plus a few provider token shapes)."""
    text = PEM_BLOCK.sub(MASK, text)
    for _, pattern in SECRET_PATTERNS:
        text = pattern.sub(MASK, text)
    text = EXTRA_SECRETS.sub(MASK, USERINFO.sub(r"\1" + MASK + "@", text))
    return ASSIGNED.sub(lambda m: m[1] + m[2] + MASK, text)


def context_name(project_id):
    return project_id or "global"


# Settings: shown = saved = used.

def migrate(saved):
    """Convert old character thresholds and retain concrete model choices."""
    if "threshold_chars" not in saved:
        return saved
    saved = dict(saved)
    chars = saved.pop("threshold_chars")
    saved.setdefault("threshold_tokens", DEFAULTS["threshold_tokens"] if chars in (150000, 60000)
                     or not isinstance(chars, int) else chars // CHARS_PER_TOKEN)
    return saved


def load_settings(db):
    raw = db.setting(SETTINGS_KEY) or {}
    saved = migrate(raw)
    if saved.get("model"):
        saved = {**saved, "model": tier_id(saved["model"])}
        migrate_record(db, SETTINGS_KEY, raw, saved)
    value = {**DEFAULTS, "revision": 0, **{k: v for k, v in saved.items() if k in (*DEFAULTS, "revision")}}
    value["model"] = value["model"] or DEFAULTS["model"]
    value["effort"] = value["effort"] or DEFAULTS["effort"]
    if saved.get("inherit_instance") and value["model"] == MANAGER_DEFAULT:
        value["inherit_instance"] = True
    return value


def selection(db, saved, project_id):
    """The saved pair, or without a model of its own the provider in use and the saved effort."""
    if saved["model"] == MANAGER_DEFAULT:
        choice = global_choice(db.setting)
        inherits = saved.get("inherit_instance") or "default_provider" in choice
        return {"provider": default_provider(choice) if inherits else route_provider(manager_route(db, project_id)),
                "effort": saved["effort"]}
    return {key: saved[key] for key in ("model", "effort")}


async def route(db, server, project_id=None, *, saved=None):
    """Resolve the same exact pair for display, validation and execution."""
    settings = saved if saved is not None else load_settings(db)
    pair = selection(db, settings, project_id)
    backend = await start_for(server, route_provider(pair))
    if not pair.get("model"):
        return tier_route(backend, pair["provider"], pair["effort"])
    result = backend.route(**resolve_pair(backend, pair))
    if result["effort"] != pair["effort"] and "revision" in settings:
        raw = db.setting(SETTINGS_KEY) or {}
        if (raw.get("revision", 0) == settings["revision"] and raw.get("model") == pair["model"]
                and raw.get("effort") == pair["effort"]):
            migrate_record(db, SETTINGS_KEY, raw, {**raw, "effort": result["effort"]})
    return result


async def save_settings(db, server, body, project_id=None):
    current = load_settings(db)
    if body.get("revision") != current["revision"]:
        raise ValueError("Chat memory settings changed; refresh and try again")
    value = {k: body.get(k, current[k]) for k in DEFAULTS}
    for key in LEAVE_RANGES:  # older clients do not send these: keep the saved values
        if value[key] is None:
            value[key] = current[key]
    value["model"] = (value["model"] or "").strip() or MANAGER_DEFAULT
    value["effort"] = (value["effort"] or "").strip() or DEFAULTS["effort"]
    if current.get("inherit_instance") and value["model"] == MANAGER_DEFAULT:
        value["inherit_instance"] = True
    low, high = THRESHOLD_RANGE
    if not isinstance(value["threshold_tokens"], int) or isinstance(value["threshold_tokens"], bool) \
            or not low <= value["threshold_tokens"] <= high:
        raise ValueError(f"threshold_tokens must be a whole number from {low} to {high}")
    for key, (low, high) in LEAVE_RANGES.items():
        if not isinstance(value[key], int) or isinstance(value[key], bool) or not low <= value[key] <= high:
            raise ValueError(f"{key} must be a whole number from {low} to {high}")
    value["model"] = tier_id(value["model"])
    resolved = await route(db, server, project_id, saved=value)
    value["effort"] = resolved["effort"]
    return write_settings(db, current["revision"], value)


def reset_route(db, revision):
    current = load_settings(db)
    return write_settings(db, revision, {**current, "model": MANAGER_DEFAULT, "effort": DEFAULTS["effort"],
                                         "inherit_instance": True})


def follow_default(conn, provider):
    """Inside the caller's transaction: drop a compaction model of another provider and keep effort and thresholds."""
    row = conn.execute("SELECT value FROM settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
    saved = migrate(json.loads(row["value"])) if row else {}
    model = saved.get("model")
    if not model or model == MANAGER_DEFAULT or provider_of(tier_id(model)) == provider:
        return False
    conn.execute("UPDATE settings SET value=? WHERE key=?", (encode(
        {**saved, "model": MANAGER_DEFAULT, "inherit_instance": True, "revision": saved.get("revision", 0) + 1}), SETTINGS_KEY))
    return True


def write_settings(db, expected_revision, value):
    with db.transaction() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
        revision = json.loads(row["value"]).get("revision", 0) if row else 0
        if revision != expected_revision:
            raise ValueError("Chat memory settings changed; refresh and try again")
        value["revision"] = revision + 1
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (SETTINGS_KEY, encode(value)))
    return value


# Storage: two rows of the existing memory table per scope.

def read_row(conn, scope, name):
    row = conn.execute("SELECT content FROM memory WHERE project_id IS ? AND name=?", (scope, name)).fetchone()
    return json.loads(row[0]) if row else {"items": []}


def write_row(conn, scope, name, value):
    now = time.time()
    if not conn.execute("UPDATE memory SET content=?,revision=revision+1,updated_at=? WHERE project_id IS ? AND name=?",
                        (encode(value), now, scope, name)).rowcount:
        conn.execute("INSERT INTO memory VALUES(?,?,?,0,?)", (scope, name, encode(value), now))


def enforce(items, archive, now):
    """Capacity is the only reason to archive: per tier, the least recently used items beyond the cap move to the
    archive. Returns (active, archive, moved)."""
    over = set()
    for tier, cap in CAPS.items():
        ranked = sorted((i for i in items if i["tier"] == tier),
                        key=lambda i: (i["last_used"], i.get("created_at", 0)), reverse=True)
        over.update(i["id"] for i in ranked[cap:])
    keep = [i for i in items if i["id"] not in over]
    moved = [i for i in items if i["id"] in over]
    return keep, archive + [{**i, "archived_at": now, "archive_reason": "capacity"} for i in moved], moved


def sweep(db, scope, now=None):
    """Apply the caps to one scope (only matters for data stored over a cap); writes only when something moved.
    Returns (active items, archived count)."""
    now = time.time() if now is None else now
    with db.transaction() as conn:
        active, archive = read_row(conn, scope, ACTIVE), read_row(conn, scope, ARCHIVE)
        items, archived, moved = enforce(active["items"], archive["items"], now)
        if moved:
            write_row(conn, scope, ACTIVE, {**active, "items": items})
            write_row(conn, scope, ARCHIVE, {**archive, "items": archived})
            db.event(conn, "chat_memory.archived", {"items": [i["id"] for i in moved], "reason": "capacity"}, scope)
    return items, len(archived)


def lines(items, tier, numbered):
    texts = [i["text"] for i in items if i["tier"] == tier]
    return [f"{'LS'[tier == 'short']}{n} {t}" if numbered else t for n, t in enumerate(texts, 1)] or (
        ["(none)"] if numbered else [])


def memory_text(items, numbered):
    """Plain lines under the two headers. numbered: L1.. / S1.. refs for the compaction model, none for the chat."""
    return "\n".join([LONG_HEADER, *lines(items, "long", numbered), SHORT_HEADER, *lines(items, "short", numbered)])


def refs(items):
    """ref -> real id, in the order memory_text numbers them."""
    return {f"{'LS'[tier == 'short']}{n}": i["id"] for tier in ("long", "short")
            for n, i in enumerate((i for i in items if i["tier"] == tier), 1)}


def manager_view(db, scope):
    """The active memory sent with the manager's context: item texts as plain lines. Archived items are only counted."""
    items, archived = sweep(db, scope)
    if not items and not archived:
        return None
    return (memory_text(items, False) + f"\nArchived items: {archived}. Search them with read_memory path={ARCHIVE} "
            "and a query; older chats: list_history/read_history.")


def search(db, scope, name, query, offset=0):
    """read_memory with a query over chat memory: matching items only, 20 per page."""
    with db.transaction() as conn:
        items = read_row(conn, scope, name)["items"]
    words = [w for w in query.lower().split() if w]
    hits = [i for i in items if all(w in i["text"].lower() for w in words)]
    return {"path": name, "query": query, "items": hits[offset:offset + 20],
            "next_offset": offset + 20 if len(hits) > offset + 20 else None}


# Compaction result: validated before anything is applied.

def parse(text):
    try:
        return json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                pass
    raise ValueError("Compaction did not return JSON: " + scrub(text[:200]).replace("\n", " "))


def validate(result, known_refs):
    """known_refs maps the short refs (L1, S2) the model saw to real item ids; refs are mapped back here."""
    if not isinstance(result, dict) or not isinstance(result.get("summary"), str) or not result["summary"].strip():
        raise ValueError("Compaction result needs a summary text")
    entries = result.get("items")
    if not isinstance(entries, list) or len(entries) > MAX_OUTPUT_ITEMS:
        raise ValueError(f"Compaction result needs an items list of at most {MAX_OUTPUT_ITEMS} entries")
    clean, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("action") not in ACTIONS:
            raise ValueError("Every compaction item needs an action: new, update, keep or drop")
        action = entry["action"]
        out = {"action": action}
        if action != "new":
            ref = entry.get("id")
            real = known_refs.get(ref) if isinstance(ref, str) else None
            if real is None:
                raise ValueError(f"Compaction referenced an unknown memory item: {str(ref)[:40]}")
            if real in seen:
                raise ValueError("Compaction referenced one memory item twice")
            seen.add(real)
            out["id"] = real
        if action in ("new", "update"):
            text = entry.get("text")
            if entry.get("tier") not in TIERS or not isinstance(text, str) or not text.strip():
                raise ValueError("New and updated items need a tier (short or long) and text")
            out.update(tier=entry["tier"], text=scrub(" ".join(text.split()))[:ITEM_CHARS])
        clean.append(out)
    return {"summary": scrub(result["summary"].strip())[:SUMMARY_CHARS], "items": clean}


def merge(items, archive, result, now):
    """Apply a validated result to active items; pure. Returns (active, archive, report)."""
    by_id = {i["id"]: dict(i) for i in items}
    report = {"new": [], "updated": [], "reused": [], "dropped": [], "promoted": []}
    archived = list(archive)
    for entry in result["items"]:
        item = by_id.get(entry.get("id"))
        if entry["action"] == "drop":
            if item:
                archived.append({**by_id.pop(item["id"]), "archived_at": now, "archive_reason": "dropped"})
                report["dropped"].append(item["text"])
            continue
        if entry["action"] == "new" or (entry["action"] == "update" and not item):
            fresh = {"id": "m_" + new_id()[:12], "text": entry["text"], "tier": entry["tier"], "created_at": now,
                     "last_used": now, "reuses": 0}
            by_id[fresh["id"]] = fresh
            report["new"].append(fresh["text"])
            continue
        if not item:
            continue  # A kept item that was archived meanwhile stays archived.
        if entry["action"] == "update":
            item.update(text=entry["text"], tier="long" if item["tier"] == "long" else entry["tier"])
            report["updated"].append(item["text"])
        else:
            report["reused"].append(item["text"])
        item.update(last_used=now, reuses=item.get("reuses", 0) + 1)
        if item["tier"] == "short" and item["reuses"] >= PROMOTE_AFTER:
            item.update(tier="long", promoted_at=now)
            report["promoted"].append(item["text"])
        by_id[item["id"]] = item
    active, archived, moved = enforce(list(by_id.values()), archived, now)
    report["archived"] = [i["text"] for i in moved]
    return active, archived, report


class Compactor:
    """Chat compaction: a Compact click or the automatic threshold starts one background job per chat that makes one
    model call and applies the result itself (no proposal, no confirm step)."""

    def __init__(self, chat):
        self.chat, self.db = chat, chat.db
        self.jobs = {}  # conversation id -> the running background job; one per chat
        self.sizes = {}  # conversation id -> (last rowid, characters)
        self.checked = 0.0
        self.timeout, self.wait, self.poll = TIMEOUT_SECONDS, WAIT_SECONDS, POLL_SECONDS
        self.workspace = self.db.path.parent / "chat-compaction-workspace"
        self.workspace.mkdir(exist_ok=True, mode=0o700)

    # Chat state

    def busy(self, conversation_id):
        """A turn is queued, running, held or recovering in this chat: compaction never runs mid-turn."""
        if any(job_conversation == conversation_id for job_conversation in self.chat_jobs()):
            return True
        if any(json.loads(r["value"]).get("conversation_id") == conversation_id
               for r in self.db.all("SELECT value FROM settings WHERE key LIKE 'chat_held:%'")):
            return True
        return bool(self.db.one(
            """SELECT 1 FROM messages m LEFT JOIN executions e ON e.id=m.execution_id WHERE m.conversation_id=?
            AND (m.status IN ('queued','streaming','waiting','held') OR (e.id IS NOT NULL AND e.finished_at IS NULL))
            UNION ALL SELECT 1 FROM executions WHERE agent_id='manager' AND conversation_id=? AND finished_at IS NULL
            LIMIT 1""", (conversation_id, conversation_id)))

    def chat_jobs(self):
        for execution_id in list(self.chat.jobs):
            row = self.db.one("SELECT conversation_id FROM executions WHERE id=?", (execution_id,))
            if row:
                yield row["conversation_id"]

    def transcript(self, conversation_id, after=0):
        """Owner messages and the manager's saved replies only: no reasoning, tool output or internal notices."""
        from .chat import hidden_message
        from .taint import TURN_KEY, WIKI_REFERENCE
        from .project_messaging import TURN as PROJECT_TURN
        # Untrusted Browser replies and Wiki-derived replies never become instructions in memory.
        rows = self.db.all("SELECT rowid AS position,id,role,content,created_at FROM messages "
                           "WHERE conversation_id=? AND rowid>? AND role IN "
                           "('user','assistant') AND status='completed' AND id NOT GLOB 'project-message-*' AND NOT " + hidden_message()
                           + " AND NOT (role='assistant' AND EXISTS(SELECT 1 FROM settings WHERE "
                           "key IN (? || messages.execution_id, ? || messages.execution_id))) "
                           "AND NOT EXISTS(SELECT 1 FROM settings "
                           "WHERE key IN ('browser_handoff:' || messages.execution_id, ? || messages.execution_id)) ORDER BY rowid",
                           (conversation_id, after, TURN_KEY, WIKI_REFERENCE, PROJECT_TURN))
        return [r for r in rows if r["content"].strip()]

    def size(self, conversation_id):
        """Characters of the chat history the manager carries: every owner message and reply in the current chat."""
        from .chat import hidden_message
        last = self.db.one("SELECT max(rowid) AS position FROM messages WHERE conversation_id=?", (conversation_id,))
        cached = self.sizes.get(conversation_id)
        if cached and cached[0] == last["position"]:
            return cached[1]
        row = self.db.one("SELECT COALESCE(sum(length(history_text(content))),0) AS chars FROM messages WHERE "
                          "conversation_id=? AND role IN ('user','assistant') AND id NOT GLOB 'project-message-*' AND NOT " + hidden_message(),
                          (conversation_id,))
        self.sizes[conversation_id] = (last["position"], row["chars"])
        return row["chars"]

    # Model call

    def prompt(self, project_id, messages):
        with self.db.transaction() as conn:
            items = read_row(conn, project_id, ACTIVE)["items"]
        items, _, _ = enforce(items, [], time.time())
        chat, used = [], 0
        for row in reversed(messages):
            content = row["content"] if len(row["content"]) <= MESSAGE_CHARS else (
                row["content"][:MESSAGE_CHARS // 2] + " [...] " + row["content"][-MESSAGE_CHARS // 2:])
            if used + len(content) > INPUT_CHARS:
                break
            used += len(content)
            chat.append({"role": "owner" if row["role"] == "user" else "manager", "text": content,
                         "at": datetime.fromtimestamp(row["created_at"], timezone.utc).strftime("%Y-%m-%d %H:%M")})
        chat.reverse()
        prompt = {
            "existing_memory": memory_text(items, True),
            "chat": chat,
            "earlier_messages_omitted": len(messages) - len(chat),
        }
        if project_id:
            from .lessons import about
            if text := about(self.chat.registry.get(project_id)["path"]):
                prompt["project_about"] = text
        return prompt, refs(items), items

    async def generate(self, project_id, messages):
        """One model call, bounded by the timeout; returns a validated result. Never changes anything."""
        server = self.chat.server
        prompt, known, items = self.prompt(project_id, messages)
        thread = turn_id = None
        done = False

        async def run():
            nonlocal thread, turn_id, done
            chosen = await route(self.db, server, project_id)
            thread = await server.thread(self.workspace, instructions(items), None, chosen["model"])
            queue = asyncio.Queue()
            server.queues[thread] = queue
            turn = await start_helper(server, {
                "threadId": thread, "input": [{"type": "text", "text": encode(prompt)}],
                **chosen, "serviceTierForTurn": "default",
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
                    if len(output) > 200000:
                        raise ValueError("Compaction output exceeds its safety limit")
                if method == "turn/completed":
                    done = True
                    if params["turn"]["status"] != "completed":
                        detail = (params["turn"].get("error") or {}).get("message", "")
                        raise ValueError("Compaction did not complete" + (": " + str(detail) if detail else ""))
                    return validate(parse(params.get("reconciled_output", output)), known)

        try:
            return await asyncio.wait_for(run(), self.timeout)
        except asyncio.TimeoutError:
            raise ValueError(f"Compaction timed out after {self.timeout} seconds") from None
        finally:
            if thread:
                server.queues.pop(thread, None)
                if turn_id and not done:
                    try:
                        await server.interrupt(thread, turn_id)
                    except Exception:
                        pass  # Best effort: the turn is abandoned either way.

    # Starting (manual Compact click and automatic threshold share one background path)

    def notice(self, project_id, text, state, conn=None, *, conversation_id=None):
        conversation_id = conversation_id or self.chat.conversation(project_id)["id"]
        value = json.dumps({"text": text, "state": state, "at": time.time()})
        sql = "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        if conn is not None:
            conn.execute(sql, (NOTICE + conversation_id, value))
        else:
            with self.db.transaction() as own:
                own.execute(sql, (NOTICE + conversation_id, value))

    def start(self, project_id, *, wiki=True, conversation_id=None):
        """Compact click: start the background job and return at once. The result is applied automatically. Raises
        with the owner's message when there is nothing to compact."""
        conversation = self.chat.conversation(project_id)
        if conversation_id and conversation_id != conversation["id"]:
            raise ValueError("Chat changed. Refresh before compacting")
        if conversation["id"] in self.jobs:
            return {"status": "running", "already_running": True,
                    "message": "A compaction is already running for this chat"}
        started = self.launch(project_id, conversation["id"], automatic=False, wiki=wiki)
        return {"status": "running", "already_running": False, "message": RUNNING_TEXT, **started}

    def fitting(self, conversation_id, keep):
        """How many of the latest `keep` messages an automatic compaction can leave: together they stay under half the
        threshold, so it always frees space and does not start again at once."""
        from .chat import hidden_message
        room = load_settings(self.db)["threshold_tokens"] * CHARS_PER_TOKEN // 2
        rows = self.db.all("SELECT CASE WHEN role IN ('user','assistant') THEN length(history_text(content)) ELSE 0 END "
                           "AS chars FROM messages WHERE conversation_id=? AND NOT " + hidden_message()
                           + " ORDER BY rowid DESC LIMIT ?", (conversation_id, keep))
        for count, row in enumerate(rows):
            room -= row["chars"]
            if room < 0:
                return count
        return keep

    def capture(self, conversation_id, automatic):
        """What one compaction covers now: (the messages to summarise, what stays). Raises with the owner's message
        when there is nothing to compact."""
        wanted = keep = keep_count(self.db, "compact")
        if automatic and keep:
            keep = self.fitting(conversation_id, keep)
        messages = self.transcript(conversation_id)
        first = None
        if keep and messages:
            first = first_kept(self.db.all, conversation_id, keep)
            if not first:
                raise ValueError(f"This chat has {plural(keep)} or fewer, so nothing was compacted.")
            messages = [m for m in messages if m["position"] < first["position"]]
        if not messages:
            raise ValueError(f"There is nothing to compact before the latest {plural(keep)}." if first
                             else "This chat has nothing to compact yet")
        end = self.db.one("SELECT max(rowid) AS position FROM messages WHERE conversation_id=?", (conversation_id,))
        return messages, {"wanted": wanted, "keep": keep, "from": first and first["id"], "end": end["position"]}

    def launch(self, project_id, conversation_id, automatic, *, wiki=True):
        """Capture the chat now (the summary covers it up to its last message, or up to the latest messages the ticks
        keep) and compact it in the background. With the saved Wiki tick on, a separate Wiki update starts from the
        same captured messages. Returns {"wiki": its receipt or None}. With nothing to compact, a click raises and an
        automatic start returns None."""
        try:
            messages, stays = self.capture(conversation_id, automatic)
        except ValueError:
            if automatic:
                return None
            raise
        key = conversation_id
        self.notice(project_id, RUNNING_TEXT, "running", conversation_id=conversation_id)
        task = asyncio.create_task(self.run(project_id, conversation_id, messages, automatic, stays))
        self.jobs[key] = task
        task.add_done_callback(lambda _: self.jobs.pop(key, None))
        updates = self.chat.wiki_updates if wiki else None
        return {"wiki": updates.with_compaction(project_id, conversation_id, messages) if updates else None}

    def current_notice(self, project_id, conversation_id=None):
        """The chat's compaction notice; a "running" one left by a restart (no live job) reads as interrupted."""
        conversation_id = conversation_id or self.chat.conversation(project_id)["id"]
        notice = self.db.setting(NOTICE + conversation_id)
        if notice and notice.get("state") == "running" and conversation_id not in self.jobs:
            notice = {**notice, "state": "failed",
                      "text": "Chat compaction was interrupted by a restart; the chat is unchanged. Use Compact to retry."}
        return notice

    def status(self, project_id):
        conversation_id = self.chat.conversation(project_id)["id"]
        return {"running": conversation_id in self.jobs, "notice": self.current_notice(project_id, conversation_id)}

    async def run(self, project_id, conversation_id, messages, automatic, stays=None):
        """One model call, then apply once the chat is between turns. Any failure leaves the chat unchanged."""
        try:
            result = await self.generate(project_id, messages)
            deadline = time.monotonic() + self.wait
            while self.busy(conversation_id):  # messages sent meanwhile: apply between turns, keep them
                if time.monotonic() > deadline:
                    raise ValueError(f"the chat stayed busy for {int(self.wait)} seconds after the summary was ready")
                await asyncio.sleep(self.poll)
            self.apply(project_id, conversation_id, messages[-1]["id"], result, automatic=automatic, stays=stays)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            label = "Automatic chat compaction" if automatic else "Chat compaction"
            text = f"{label} failed; the chat is unchanged ({str(error)[:200]}). Use Compact to retry."
            self.notice(project_id, text, "failed", conversation_id=conversation_id)
            with self.db.transaction() as conn:
                self.chat.office.save_meta(conn, conversation_id, notice_at=time.time())
                self.db.event(conn, "chat.compaction_failed", {"conversation_id": conversation_id,
                              "automatic": automatic, "error": str(error)[:500]}, project_id)

    # Applying

    def apply(self, project_id, conversation_id, last_message_id, result, title="", automatic=False, stays=None):
        """One transaction: archive what the summary covers (the chat up to and including `last_message_id`, or all
        before the first message the ticks keep, `stays` from capture), update memory, post the summary; the kept and
        newer messages stay in the chat after the summary. Refuses mid-turn."""
        from .chat import hidden_message
        title = " ".join(title.split())[:120]
        now = time.time()
        if self.busy(conversation_id):
            raise ValueError("Wait for the response to finish or stop it before compacting this chat")
        with self.db.transaction() as conn:
            # The chat's own row: open, or (office mode) parked as chat:<id> while another chat is open.
            conversation = conn.execute("SELECT * FROM conversations WHERE id=? AND context IN (?,?)",
                                        (conversation_id, context_name(project_id), "chat:" + conversation_id)).fetchone()
            if not conversation:
                raise ValueError("the chat was cleared or archived meanwhile")
            cut = conn.execute("SELECT rowid AS position FROM messages WHERE id=? AND conversation_id=?",
                               (last_message_id, conversation_id)).fetchone()
            first = stays and stays["from"] and conn.execute(
                "SELECT rowid AS position FROM messages WHERE id=? AND conversation_id=?",
                (stays["from"], conversation_id)).fetchone()
            if not cut or (stays and stays["from"] and not first):
                raise ValueError("the chat was cleared or archived meanwhile")
            if not title:
                project = self.chat.registry.get(project_id) if project_id else None
                label = (project["display_name"] or project["name"]) if project else "All"
                title = f"{label} · {datetime.fromtimestamp(now, timezone.utc):%Y-%m-%d %H:%M UTC} · before compaction"
            archive_id, count = self.chat.archive_messages(conn, conversation, project_id, title, now,
                                                           first["position"] if first else cut["position"] + 1)
            kept = conn.execute("SELECT count(*) AS n FROM messages WHERE conversation_id=?",
                                (conversation_id,)).fetchone()["n"]
            if kept:
                # Chat order is rowid order. The newer messages keep their rows (ids, positions, cursors); the archived
                # rows are re-appended in order, unchanged, so the summary can take the freed position before them.
                moved = conn.execute("SELECT id,conversation_id,role,content,status,execution_id,created_at FROM "
                                     "messages WHERE conversation_id=? ORDER BY rowid", (archive_id,)).fetchall()
                conn.execute("DELETE FROM messages WHERE conversation_id=?", (archive_id,))
                conn.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?)", [tuple(r) for r in moved])
            active, archive = read_row(conn, project_id, ACTIVE), read_row(conn, project_id, ARCHIVE)
            items, archived, report = merge(active["items"], archive["items"], result, now)
            write_row(conn, project_id, ACTIVE, {**active, "items": items, "compactions": active.get("compactions", 0) + 1})
            write_row(conn, project_id, ARCHIVE, {**archive, "items": archived})
            long_count = sum(1 for i in items if i["tier"] == "long")
            archived_what = f"{'Earlier messages' if first else 'The full previous chat'} ({plural(count)})"
            notice = (f"Chat compacted: {len(items)} items kept ({long_count} long-term, {len(items) - long_count} "
                      f"short-term). {archived_what} {'are' if first else 'is'} archived as “{title}”.")
            # Messages kept on purpose are told apart from those sent while the summary was being written.
            sent_after = stays["end"] if first else 0
            if first:
                stayed = conn.execute(
                    "SELECT count(*) AS n FROM messages WHERE conversation_id=? AND rowid<=? AND NOT "
                    + hidden_message(), (conversation_id, sent_after)).fetchone()["n"]
                notice += f" The latest {plural(stayed)} {'stays' if stayed == 1 else 'stay'} in the chat."
            if stays and stays["keep"] < stays["wanted"]:
                notice += (f" {'Only ' + str(stays['keep']) if stays['keep'] else 'None'} of the latest "
                           f"{plural(stays['wanted'])} {'was' if stays['keep'] < 2 else 'were'} kept: more would stay "
                           "near the automatic compaction threshold.")
            newer = conn.execute("SELECT count(*) AS n FROM messages WHERE conversation_id=? AND rowid>? AND "
                                 "role!='wiki' AND NOT " + hidden_message(), (conversation_id, sent_after)
                                 ).fetchone()["n"]
            if newer:
                notice += f" {newer} newer messages sent during compaction stay in the chat."
            summary = notice + "\n\n**Summary:** " + result["summary"]
            message_id = new_id()
            # Readers order by rowid or by (created_at, rowid): the summary sorts before the remaining messages in both.
            oldest = conn.execute("SELECT min(created_at) AS at FROM messages WHERE conversation_id=?",
                                  (conversation_id,)).fetchone()["at"]
            conn.execute("INSERT INTO messages(rowid,id,conversation_id,role,content,status,execution_id,created_at) "
                         "VALUES(?,?,?,?,?,?,?,?)", (cut["position"] if kept else None, message_id, conversation_id,
                                                     "assistant", summary, "completed", None, min(now, oldest or now)))
            conn.execute("DELETE FROM settings WHERE key=?", (AUTO_STATE + conversation_id,))
            self.notice(project_id, notice, "done", conn, conversation_id=conversation_id)
            self.chat.office.save_meta(conn, conversation_id, notice_at=now)
            self.db.event(conn, "chat.compacted", {"conversation_id": conversation_id, "automatic": automatic,
                          "archive_conversation_id": archive_id, "title": title, "message_count": count,
                          "kept_messages": kept, "kept": len(items),
                          "report": {k: len(v) for k, v in report.items()}}, project_id)
        self.sizes.pop(conversation_id, None)
        return {"result": "accepted", "message": notice, "conversation_id": conversation_id,
                "archive_conversation_id": archive_id, "summary_message_id": message_id, "kept": len(items)}

    # Automatic compaction

    def due(self):
        """Current chats past their threshold, idle, not yet attempted at this crossing, not already compacting."""
        threshold = load_settings(self.db)["threshold_tokens"] * CHARS_PER_TOKEN  # chars
        for conversation in self.db.all(
                "SELECT * FROM conversations WHERE context IN (COALESCE(project_id,'global'),'chat:' || id) AND (project_id IS NULL "
                "OR project_id IN (SELECT id FROM projects WHERE status!='removed'))"):
            if conversation["id"] in self.jobs:
                continue
            chars = self.size(conversation["id"])
            state = self.db.setting(AUTO_STATE + conversation["id"]) or {}
            if chars < max(threshold, state.get("next_at", 0)) or self.busy(conversation["id"]):
                continue
            yield conversation, chars, threshold

    def check(self, now=None):
        """Scheduler tick hook: start at most one automatic compaction per due chat, between turns only."""
        now = time.monotonic() if now is None else now
        if now - self.checked < CHECK_SECONDS:
            return
        self.checked = now
        for conversation, chars, threshold in list(self.due()):
            # Recorded before the model call: one attempt per threshold crossing, even across a crash.
            self.db.set_setting(AUTO_STATE + conversation["id"], {"next_at": chars + threshold, "at": time.time()})
            self.launch(conversation["project_id"], conversation["id"], automatic=True)

    async def close(self):
        for job in list(self.jobs.values()):
            job.cancel()
        await asyncio.gather(*list(self.jobs.values()), return_exceptions=True)
