"""Wikilinko commands enter only through the authenticated owner chat endpoint."""
import hashlib
import json
import re
import shlex
import time
from contextlib import contextmanager
from pathlib import Path

from . import admin_api, browser_agent, harness, wiki_source
from .config import CODE_ROOT
from .db import new_id
from .sensitive import MachineActions

TOOL = "wikilinko_change"
PREFIX = re.compile(r"^/wiki(?:\s|$)")
APPROVAL_SECONDS = 900
SEARCH_LIMIT = 40
HISTORY_LIMIT = 20
HELP = """Wikilinko commands for this project

    /wiki search QUERY
    /wiki read PATH [VERSION]
    /wiki create PATH
    /wiki append PATH CURRENT_VERSION
    /wiki update PATH CURRENT_VERSION
    /wiki archive PATH CURRENT_VERSION
    /wiki history PATH [BEFORE_GENERATION]
    /wiki restore PATH CURRENT_VERSION SAVED_VERSION

Put the Markdown on the next line for create, append or update. Quote paths with spaces.
Updates and archives use the existing Approve / No card. Restoring over an active note also needs approval.
"""


def literal(text):
    # Always display seed Markdown as text, including links, HTML and embedded fences.
    fence = '~' * max(3, 1 + max((len(run) for run in re.findall(r'~+', text)), default=0))
    return f'{fence}\n{text}\n{fence}'


def parse(command):
    head, _, body = command.partition("\n")
    try:
        args = shlex.split(head)[1:]
    except ValueError:
        raise ValueError("Invalid Wikilinko command quoting") from None
    if not args:
        return "help", [], ""
    operation, *args = args
    sizes = {"help": (0,), "search": (1,), "read": (1, 2), "history": (1, 2), "create": (1,),
             "append": (2,), "update": (2,), "archive": (2,), "restore": (3,)}
    if operation in {"delete", "purge", "remove"}:
        raise ValueError("Wikilinko keeps all versions. Use /wiki archive for reversible removal")
    if len(args) not in sizes.get(operation, ()) or (body.strip() and operation not in {"create", "append", "update"}):
        raise ValueError("Invalid Wikilinko command. Send /wiki for syntax")
    if operation in {"create", "append", "update"}:
        wiki_source.markdown(body)
    return operation, args, body


class Wikilinko:
    def __init__(self, db, chat, settings):
        self.db, self.chat, self.settings = db, chat, settings
        self.actions = MachineActions(db)
        try:
            directories = json.loads(settings.wiki_directories or "{}")
            if not isinstance(directories, dict) or any(not isinstance(path, str) for path in directories.values()):
                raise ValueError
        except ValueError:
            directories = {}
        self.directories = directories if not settings.restricted else {}

    @contextmanager
    def scope(self, conn, project_id, conversation_id):
        if project_id not in self.directories:
            raise ValueError("Wikilinko is disabled for this project")
        record = conn.execute(
            """SELECT p.path FROM projects p JOIN conversations c ON c.project_id=p.id
               WHERE p.id=? AND p.status IN ('active','paused') AND c.id=? AND c.context=p.id""",
            (project_id, conversation_id),
        ).fetchone()
        if not record:
            raise ValueError("Wikilinko needs the current chat of an active or paused project")
        if harness.manager_turn(self.db, project_id)[0].id in {admin_api.HARNESS, browser_agent.HARNESS}:
            raise ValueError("Wikilinko is available in the regular project chat")
        project = Path(record["path"])
        relative = self.directories[project_id]
        root = project.joinpath(*wiki_source.parts(relative))
        others = (Path(row["path"]) for row in conn.execute("SELECT path FROM projects WHERE id!=?", (project_id,)))
        protected = (CODE_ROOT, self.settings.data_dir, self.settings.env_file, self.settings.onboarding_config,
                     self.settings.github_token_file, self.settings.github_company_token_file)
        if (not any(project.is_relative_to(base) for base in self.chat.registry.roots)
                or any(location and wiki_source.overlaps(root, location.resolve()) for location in protected)
                or any(wiki_source.overlaps(root, other) for other in others)):
            raise ValueError(wiki_source.UNSAFE)
        with wiki_source.seed_directory(project, relative) as seed:
            yield str(root), seed

    def submit(self, project_id, conversation_id, request_id, command):
        """Apply the exact command and record a completed, owner-visible chat reply in one transaction."""
        if project_id not in self.directories:
            raise ValueError("Wikilinko is disabled for this project")
        active = self.chat.conversation(project_id)
        if conversation_id and conversation_id != active["id"]:
            raise ValueError("Chat changed. Refresh before sending")
        conversation_id = active["id"]
        payload_hash = hashlib.sha256(json.dumps(["wikilinko", project_id, conversation_id, command]).encode()).hexdigest()
        with self.chat.deploy_fence(), self.db.transaction() as conn:
            if request_id and (receipt := self.chat.request_receipt(conn, request_id, payload_hash)):
                return receipt
            with self.scope(conn, project_id, conversation_id) as (root, seed):
                result = self.perform(conn, (project_id, root), seed, conversation_id, *parse(command))
            now = time.time()
            user_id, reply_id = new_id(), new_id()
            for mid, role, public, private, at in (
                (user_id, "user", "Used a Wikilinko command.", command, now),
                (reply_id, "assistant", "Wikilinko replied to the owner.", result, now + 0.0001),
            ):
                # Provider transcripts, compaction, result notices and manager tools see only these placeholders.
                conn.execute("INSERT INTO messages VALUES(?,?,?,?,'completed',NULL,?)",
                             (mid, conversation_id, role, public, at))
                conn.execute("INSERT INTO wiki_chat VALUES(?,?)", (mid, private))
            receipt = {"result": "accepted", "status": "completed", "execution_id": None, "message_id": reply_id}
            if request_id:
                conn.execute("INSERT INTO chat_requests VALUES(1,?,?,?,?)",
                             (request_id, payload_hash, json.dumps(receipt), now))
            return receipt

    def owner_display(self, data):
        """Only called by the authenticated HTTP history handlers."""
        for collection in ("messages", "updates"):
            rows = [row for row in data.get(collection, []) if row["execution_id"] is None]
            if not rows:
                continue
            slots = ",".join("?" for _ in rows)
            rendered = {row["message_id"]: row["content"] for row in self.db.all(
                f"SELECT * FROM wiki_chat WHERE message_id IN ({slots})", [row["id"] for row in rows]
            )}
            for row in rows:
                if row["id"] in rendered:
                    row["content"] = rendered[row["id"]]
        return data

    @staticmethod
    def current(conn, key, seed):
        row = conn.execute(
            """SELECT * FROM wiki_versions WHERE project_id=? AND root=? AND path=?
               ORDER BY generation DESC LIMIT 1""", key,
        ).fetchone()
        source = seed.note(key[-1], metadata_only=row is not None)
        return row if row is not None else source

    @staticmethod
    def saved(conn, key, version, current):
        if version == current["version"]:
            return current
        row = conn.execute(
            "SELECT * FROM wiki_versions WHERE project_id=? AND root=? AND path=? AND version=?", (*key, version),
        ).fetchone()
        if not row:
            raise ValueError("Wikilinko version was not found for this note")
        return row

    @staticmethod
    def expect(current, version):
        if not current or current["version"] != version:
            raise ValueError("Wikilinko version changed. Read the current version first")

    def write(self, conn, key, current, operation, content, approval=None):
        archived, version, now = operation == "archive", new_id(), time.time()
        generation = 1
        if current:
            if "generation" in current.keys():
                generation = current["generation"] + 1
            else:  # Capture the exact seed version before its first edit.
                conn.execute("INSERT INTO wiki_versions VALUES(?,?,?,0,?,?,0,'source',?)",
                             (*key, current["version"], current["content"], current["created_at"]))
        conn.execute("INSERT INTO wiki_versions VALUES(?,?,?,?,?,?,?,?,?)",
                     (*key, generation, version, content, archived, operation, now))
        self.db.event(conn, "wikilinko." + operation,
                      {"path": key[-1], "version": version, "previous": current["version"] if current else None,
                       "approval": approval}, key[0])
        return {"path": key[-1], "version": version, "archived": archived}

    def search(self, conn, scope, seed, query):
        if not query.strip() or len(query) > 200:
            raise ValueError("Wikilinko search needs a query of 1–200 characters")
        wiki_source.markdown(query)
        paths, limited = seed.paths()
        managed = conn.execute(
            "SELECT DISTINCT path FROM wiki_versions WHERE project_id=? AND root=? ORDER BY path LIMIT ?",
            (*scope, wiki_source.MAX_SCAN + 1),
        ).fetchall()
        paths.update(row["path"] for row in managed[:wiki_source.MAX_SCAN])
        limited |= len(managed) > wiki_source.MAX_SCAN
        matches, folded = [], query.casefold()
        for path in sorted(paths):
            try:
                note = self.current(conn, (*scope, path), seed)
            except ValueError:
                continue
            if note and not note["archived"] and (
                folded in path.casefold() or folded in note["content"].casefold()
            ):
                matches.append(f"{path}  {note['version']}")
                if len(matches) == SEARCH_LIMIT:
                    limited = True
                    break
        result = literal("\n".join(matches)) if matches else "No Wikilinko notes matched."
        return result + ("\n\nSearch limit reached. Results may be incomplete." if limited else "")

    def history(self, conn, key, current, before):
        if current is None:
            raise ValueError("Wikilinko note was not found")
        if "generation" not in current.keys():
            return literal(f"0  source  {current['version']}")
        limit = 2**63 - 1
        if before:
            if not re.fullmatch(r"[0-9]{1,18}", before):
                raise ValueError("Wikilinko history needs a generation number")
            limit = int(before)
        rows = conn.execute(
            """SELECT generation,version,operation FROM wiki_versions WHERE project_id=? AND root=? AND path=?
               AND generation<? ORDER BY generation DESC LIMIT ?""",
            (*key, limit, HISTORY_LIMIT + 1),
        ).fetchall()
        if not rows:
            return "No earlier Wikilinko versions."
        result = literal("\n".join(f"{r['generation']}  {r['operation']}  {r['version']}" for r in rows[:HISTORY_LIMIT]))
        if len(rows) > HISTORY_LIMIT:
            result += f"\n\nUse generation {rows[HISTORY_LIMIT - 1]['generation']} to continue."
        return result

    def perform(self, conn, scope, seed, conversation_id, operation, args, body):
        if operation == "help":
            return HELP
        if operation == "search":
            self.db.event(conn, "wikilinko.search", {}, scope[0])
            return self.search(conn, scope, seed, args[0])
        path, *versions = args
        key = (*scope, path)
        current = self.current(conn, key, seed)
        if operation == "read":
            if current is None:
                raise ValueError("Wikilinko note was not found")
            note = self.saved(conn, key, versions[0], current) if versions else current
            self.db.event(conn, "wikilinko.read", {"path": path, "version": note["version"]}, scope[0])
            label = " (archived)" if note["archived"] else ""
            return f"Wikilinko version `{note['version']}`{label}\n\n" + literal(note["content"])
        if operation == "history":
            self.db.event(conn, "wikilinko.history", {"path": path}, scope[0])
            return self.history(conn, key, current, versions[0] if versions else None)
        if operation == "create":
            if current:
                raise ValueError("Wikilinko note already exists. Read its version first")
        else:
            self.expect(current, versions[0])
            if current["archived"] and operation != "restore":
                raise ValueError("Wikilinko note is archived. Restore it first")
        if operation == "append":
            separator = "\n" if current["content"] and not current["content"].endswith("\n") else ""
            body = wiki_source.markdown(current["content"] + separator + body)
        if operation == "archive":
            body = current["content"]
        if operation == "restore":
            saved = self.saved(conn, key, versions[1], current)
            body = saved["content"]
        if operation == "update" and body == current["content"]:
            return f"Wikilinko version `{current['version']}` already has this content."
        if operation in {"update", "archive"} or (operation == "restore" and not current["archived"]):
            args = {"project_id": scope[0], "root": scope[1], "identity": list(seed.identity), "path": path,
                    "expected": current["version"], "operation": operation}
            if operation == "restore":
                args["target"] = versions[1]
            card_id = new_id()
            desc = f"Wikilinko {operation} · {path} · current version {current['version']} · request {card_id[:8]}"
            if operation == "restore":
                desc += f" · restore {versions[1]}"
            card = self.actions.record(conn, TOOL, args, [], conversation_id, "owner", desc, card_id=card_id)
            conn.execute("INSERT INTO wiki_pending VALUES(?,?)", (card["id"], body))
            self.db.event(conn, "wikilinko.requested", {"card": card["id"], "path": path,
                          "version": current["version"], "operation": operation}, scope[0])
            return f"Wikilinko request `{card_id[:8]}` is waiting for your approval in this chat for 15 minutes."
        result = self.write(conn, key, current, operation, body)
        return f"Wikilinko saved version `{result['version']}`."

    def decide(self, card_id, approve):
        with self.chat.deploy_fence(), self.db.transaction() as conn:
            card = self.actions.claim_in(conn, card_id, approve)
            if card["tool"] != TOOL or card["source"] != "owner":
                raise ValueError("Unknown Wikilinko approval")
            pending = conn.execute("SELECT content FROM wiki_pending WHERE card_id=?", (card["id"],)).fetchone()
            conn.execute("DELETE FROM wiki_pending WHERE card_id=?", (card["id"],))
            args = card["args"]
            project_id = args["project_id"]
            result, error = None, ""
            if approve:
                try:
                    if not pending or time.time() - card["created_at"] > APPROVAL_SECONDS:
                        raise ValueError("Wikilinko approval expired. Send a new request")
                    with self.scope(conn, project_id, card["conversation_id"]) as (root, seed):
                        if root != args["root"] or list(seed.identity) != args["identity"]:
                            raise ValueError("Wikilinko directory changed. Send a new request")
                        key = (project_id, root, args["path"])
                        current = self.current(conn, key, seed)
                        self.expect(current, args["expected"])
                    result = self.write(conn, key, current, args["operation"], pending["content"], card["id"])
                except ValueError as failure:
                    error = str(failure)
                self.actions.finish_in(conn, card, not error, result, error)
            self.db.event(conn, "wikilinko.decision",
                          {"card": card["id"], "path": args["path"], "version": args["expected"],
                           "status": card["status"], "error": error}, project_id)
            return card
