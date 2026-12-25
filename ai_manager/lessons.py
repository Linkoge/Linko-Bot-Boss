"""Project memory that lives in the repo: `## About this project` and `## Known pitfalls` of the root AGENTS.md.

The application, not a prompt, keeps both small. About holds at most ABOUT_LINES non-blank lines; further lines move
verbatim to AGENTS-archive.md under a dated heading. A lesson carries one date, `(last helped YYYY-MM-DD)`; it
helps when a failing check hits the error it describes or when the worker's report names it. A lesson not helped
for DAYS days, or the one that helped longest ago while the section is over its limit, moves to AGENTS-archive.md
(committed, never loaded into prompts, searchable). Nothing is ever deleted.
"""
import datetime
import re
from pathlib import Path

DOCUMENT, ARCHIVE = "AGENTS.md", "AGENTS-archive.md"
LESSONS_TITLE, ABOUT_TITLE = "## Known pitfalls", "## About this project"
MAX_TOKENS, MAX_LESSONS, DAYS = 2000, 12, 90
ABOUT_LINES, ABOUT_LINE_CHARS = 5, 200
ARCHIVE_HEAD = ("# Archived lessons\n\nText moved out of AGENTS.md by the application: Known pitfalls not helped for 90 days "
                "or over the size limit, and About lines over its limit. Never loaded into prompts; search here when "
                "an old error looks familiar, and move a lesson back to AGENTS.md if it helps again.\n")
DATE = re.compile(r"\d{4}-\d\d-\d\d")
ENTRY = re.compile(r"(?m)^### [^\n]*\n(?:(?!### ).*\n?)*")


def tokens(text):
    """A conservative token estimate: one token per four UTF-8 bytes, rounded up."""
    return -(-len(text.encode()) // 4)


def section(source, title):
    """(start, end) of the body of a `## title` section, or None."""
    found = re.search(rf"(?ms)^{re.escape(title)}[ \t]*\r?\n(.*?)(?=^#{{1,2}} |\Z)", source)
    return found.span(1) if found else None


class Lesson:
    def __init__(self, block):
        heading, _, self.body = block.partition("\n")
        heading = heading[4:].strip()
        paren = re.search(r"\s*\(([^()]*)\)\s*$", heading)
        stamp = DATE.search(paren[1]) if paren else None
        self.date = stamp[0] if stamp else None
        self.title = heading[:paren.start()].strip() if stamp else heading
        self.body = self.body.strip("\n")

    def render(self, note=None):
        return f"### {self.title} ({note or 'last helped ' + self.date})\n{self.body}\n"

    def keys(self):
        """Error text that identifies this lesson in a failure: test ids anywhere, backticked text in its Symptom."""
        text = "\n".join([self.title, self.body])
        found = re.findall(r"tests?/[\w/.-]+\.py(?:::\w+)?|\btest_\w{6,}", text)
        for line in self.body.splitlines():
            if line.startswith("Symptom:"):
                found += re.findall(r"`([^`\n]+)`", line)
        keys = {k.strip().rstrip(".").strip() for k in found}
        return {k for k in keys if len(k) >= 8}


def lessons_of(source):
    span = section(source, LESSONS_TITLE)
    if not span:
        return []
    return [Lesson(m[0]) for m in ENTRY.finditer(source[span[0]:span[1]])]


def helped(source, failures="", report=""):
    """Titles of the lessons a failing check (its test names / error text) or the worker's report points at."""
    out = []
    for lesson in lessons_of(source):
        named = len(lesson.title) >= 10 and lesson.title.lower() in (report or "").lower()
        if named or any(key in (failures or "") for key in lesson.keys()):
            out.append(lesson.title)
    return out


def trim_about(source):
    """(source, overflow): About cut after its ABOUT_LINES-th non-blank line; overflow is the rest, verbatim."""
    span = section(source, ABOUT_TITLE)
    if not span:
        return source, ""
    lines = source[span[0]:span[1]].splitlines(keepends=True)
    filled = [n for n, line in enumerate(lines) if line.strip()]
    if len(filled) <= ABOUT_LINES:
        return source, ""
    cut, tail = filled[ABOUT_LINES], source[span[1]:]
    kept = "".join(lines[:cut]).rstrip() + "\n"
    return source[:span[0]] + kept + ("\n" + tail if tail else ""), "".join(lines[cut:]).strip("\n")


def archived(archive, blocks):
    """The archive with `blocks` appended (and its head, when new)."""
    return (archive if archive.strip() else ARCHIVE_HEAD).rstrip("\n") + "\n\n" + "\n".join(blocks)


def maintain(source, archive, hits=(), today=None):
    """Return (source, archive, changes): About overflow and aged or surplus lessons moved to the archive, dates
    refreshed for `hits`. `changes["about"]`, present only when About was cut, counts the non-blank lines moved."""
    today = today or datetime.date.today()
    source, overflow = trim_about(source)
    about_changes = {}
    if overflow:
        # A `###` entry, so the Memory page does not read it as part of the lesson above it.
        archive = archived(archive, [f"### About overflow (archived {today.isoformat()})\n{overflow}\n"])
        about_changes["about"] = sum(1 for line in overflow.splitlines() if line.strip())
    span = section(source, LESSONS_TITLE)
    if not span:
        return source, archive, {"helped": [], "archived": [], **about_changes}
    body = source[span[0]:span[1]]
    first = ENTRY.search(body)
    prelude = body[:first.start()] if first else body
    lessons = [Lesson(m[0]) for m in ENTRY.finditer(body)]
    for lesson in lessons:
        lesson.date = today.isoformat() if lesson.title in hits else lesson.date or today.isoformat()
    keep, moved = list(lessons), []

    def size():
        return tokens("".join(item.render() for item in keep))

    for lesson in lessons:
        if (today - datetime.date.fromisoformat(lesson.date)).days > DAYS:
            keep.remove(lesson)
            moved.append(lesson)
    while keep and (size() > MAX_TOKENS or len(keep) > MAX_LESSONS):
        oldest = min(keep, key=lambda item: item.date)  # ties: the earlier entry in the file
        keep.remove(oldest)
        moved.append(oldest)
    rendered = "\n".join(item.render() for item in keep)
    new = source[:span[0]] + (prelude.strip("\n") + "\n\n" if prelude.strip() else "\n") + rendered
    tail = source[span[1]:]
    new += ("\n" + tail) if tail else ""
    if moved:
        archive = archived(archive, [item.render(f"last helped {item.date}; archived {today.isoformat()}")
                                     for item in moved])
    return new, archive, {"helped": [t for t in hits if any(i.title == t for i in lessons)],
                          "archived": [item.title for item in moved], **about_changes}


def maintain_root(root, failures="", report="", today=None):
    """Apply `maintain` to root/AGENTS.md and AGENTS-archive.md. Returns the changes, or None when nothing was written."""
    root = Path(root)
    try:
        source = (root / DOCUMENT).read_text()
        archive = (root / ARCHIVE).read_text() if (root / ARCHIVE).exists() else ""
    except (OSError, UnicodeError):
        return None
    hits = helped(source, failures, report)
    new, new_archive, changes = maintain(source, archive, hits, today)
    if new == source and new_archive == archive:
        return None
    if new_archive != archive:
        (root / ARCHIVE).write_text(new_archive)  # first: a failed write must not drop text from AGENTS.md
    (root / DOCUMENT).write_text(new)
    return changes


def about(root):
    """The `## About this project` lines of the repo's AGENTS.md (at most five short lines), or ''."""
    try:
        source = (Path(root) / DOCUMENT).read_text()
    except (OSError, UnicodeError):
        return ""
    span = section(source, ABOUT_TITLE)
    if not span:
        return ""
    lines = [line.strip() for line in source[span[0]:span[1]].splitlines() if line.strip()]
    return "\n".join(line[:ABOUT_LINE_CHARS] for line in lines[:ABOUT_LINES])
