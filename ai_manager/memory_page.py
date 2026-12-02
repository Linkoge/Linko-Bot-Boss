"""Data for the Memory page: chat memory items, repo lessons, rules. Deleting only archives (nothing is lost)."""
import time
from pathlib import Path

from . import chat_memory, lessons
from .codex import RULES


def _lesson_rows(source):
    return [{"title": i.title, "date": i.date, "body": i.body} for i in lessons.lessons_of(source)]


def _read(path):
    try:
        return Path(path).read_text()
    except (OSError, UnicodeError):
        return ""


def chat_items(db, scope):
    items, archived = chat_memory.sweep(db, scope)
    rows = [{"id": i["id"], "text": i["text"], "tier": i["tier"]} for i in
            sorted(items, key=lambda i: (i["tier"] != "long", -i.get("last_used", 0)))]
    return {"items": rows, "archived": archived, "tokens": lessons.tokens("\n".join(r["text"] for r in rows))}


def page(db, scope, root):
    source = _read(Path(root) / lessons.DOCUMENT)
    rows = _lesson_rows(source)
    span = lessons.section(source, lessons.LESSONS_TITLE)
    arch_source = _read(Path(root) / lessons.ARCHIVE)
    archive = [{"title": i.title, "date": i.date, "body": i.body}
               for i in map(lessons.Lesson, [m[0] for m in lessons.ENTRY.finditer(arch_source)])]
    return {
        "chat": chat_items(db, scope),
        "lessons": {"about": lessons.about(root), "items": rows, "archived": archive,
                    "tokens": lessons.tokens(source[span[0]:span[1]]) if span else 0, "limit": lessons.MAX_TOKENS},
        "rules": {"text": RULES, "tokens": lessons.tokens(RULES)},
    }


def edit(db, scope, item_id, text):
    text = chat_memory.scrub(" ".join(str(text).split()))[:chat_memory.ITEM_CHARS]
    if not text:
        raise ValueError("Memory text cannot be empty")
    with db.transaction() as conn:
        active = chat_memory.read_row(conn, scope, chat_memory.ACTIVE)
        item = next((i for i in active["items"] if i["id"] == item_id), None)
        if not item:
            raise ValueError("Unknown memory item")
        item["text"] = text
        chat_memory.write_row(conn, scope, chat_memory.ACTIVE, active)
        db.event(conn, "chat_memory.edited", {"item": item_id}, scope)


def archive(db, scope, item_id):
    with db.transaction() as conn:
        active = chat_memory.read_row(conn, scope, chat_memory.ACTIVE)
        old = chat_memory.read_row(conn, scope, chat_memory.ARCHIVE)
        item = next((i for i in active["items"] if i["id"] == item_id), None)
        if not item:
            raise ValueError("Unknown memory item")
        active["items"] = [i for i in active["items"] if i["id"] != item_id]
        old["items"] = old["items"] + [{**item, "archived_at": time.time(), "archive_reason": "owner"}]
        chat_memory.write_row(conn, scope, chat_memory.ACTIVE, active)
        chat_memory.write_row(conn, scope, chat_memory.ARCHIVE, old)
        db.event(conn, "chat_memory.archived", {"items": [item_id], "reason": "owner"}, scope)
