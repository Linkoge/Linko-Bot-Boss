"""Consolidate legacy Wiki notes into the project-local Markdown store."""
import json
import os
import time
from contextlib import nullcontext
from pathlib import Path

from . import wiki_source
from .wiki_files import install, protect_from_git, set_head

STATE = "wiki_migration:"


def versions(conn, key):
    return [dict(row) for row in conn.execute(
        "SELECT * FROM wiki_versions WHERE project_id=? AND root=? AND path=? ORDER BY generation", key)]


def snapshot(note):
    return {**note, "operation": "source"}


class Migration:
    def __init__(self, files, directories, writable):
        self.files, self.directories, self.writable = files, directories, writable

    def prepare(self, conn, project_id, project, seed, check_directory, *, deadline=None):
        canonical = str(project / wiki_source.DIRECTORY_NAME)
        legacy = str(project / wiki_source.LEGACY_DIRECTORY)
        key = STATE + project_id
        record = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        state = json.loads(record["value"]) if record else {}
        if state.get("root") == legacy:
            # Keep completed imports and protections from the previous canonical store.
            state["root"] = canonical
            state["sources"].pop(legacy, None)
            state.pop("old_file_mode", None)
        elif state.get("root") != canonical:
            state = {"root": canonical, "sources": {}, "protected": []}
        protected = set(state["protected"])
        sources = state["sources"]
        configured = self.directories.get(project_id)
        file_roots = {row["root"] for row in conn.execute(
            "SELECT root FROM wiki_file_roots WHERE project_id=?", (project_id,))}
        old_canonical_file_mode = state.setdefault("old_file_mode", canonical in file_roots)
        roots = {row["root"] for row in conn.execute(
            "SELECT root FROM wiki_versions WHERE project_id=? UNION SELECT root FROM wiki_file_roots WHERE project_id=?",
            (project_id, project_id))}
        if os.path.lexists(legacy):
            roots.add(legacy)
        if configured:
            try:
                roots.add(str(project.joinpath(*wiki_source.parts(configured))))
            except ValueError:
                pass
        conn.execute("INSERT OR IGNORE INTO wiki_file_roots VALUES(?,?)", (project_id, canonical))
        # Adopt the canonical folder first if it was itself the old configured store.
        for root in sorted(roots, key=lambda path: (path != canonical, path != str(project / (configured or "")), path)):
            if sources.get(root) is True:
                continue
            location = Path(root)
            try:
                relative = str(location.relative_to(project))
                if relative != wiki_source.DIRECTORY_NAME:
                    if wiki_source.overlaps(location, Path(canonical)):
                        continue
                    check_directory(relative)
                access = (nullcontext(seed) if root == canonical else
                          wiki_source.seed_directory(project, relative) if os.path.lexists(location) else nullcontext())
                conn.execute("SAVEPOINT adopt_wiki_root")
                try:
                    with access as old_seed:
                        completed = self.adopt(conn, project_id, project, root, canonical, seed, old_seed,
                                               protected, sources.get(root, []),
                                               file_mode=old_canonical_file_mode if root == canonical else root in file_roots,
                                               readonly=((root != legacy or configured == relative)
                                                         and self.writable.get(project_id) != relative),
                                               deadline=deadline)
                except ValueError:
                    conn.execute("ROLLBACK TO adopt_wiki_root")
                    raise
                finally:
                    conn.execute("RELEASE adopt_wiki_root")
                sources[root] = completed
                if completed is True and root != canonical:
                    conn.execute("DELETE FROM wiki_file_heads WHERE project_id=? AND root=?", (project_id, root))
                    conn.execute("DELETE FROM wiki_file_roots WHERE project_id=? AND root=?", (project_id, root))
            except ValueError:
                # Unsafe or temporarily unavailable legacy directories retain their files and history.
                continue
        if canonical not in roots:
            sources.setdefault(canonical, True)
        state["protected"] = sorted(protected)
        encoded = json.dumps(state)
        if not record or record["value"] != encoded:
            conn.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, encoded))
        return protected

    def adopt(self, conn, project_id, project, old_root, canonical, seed, old_seed, protected, done, *,
              file_mode, readonly, deadline):
        prefix = (project_id, old_root)
        paths, limited = old_seed.paths(limit=None, deadline=deadline) if old_seed else (set(), False)
        paths.update(row["path"] for row in conn.execute(
            "SELECT path FROM wiki_versions WHERE project_id=? AND root=? UNION "
            "SELECT path FROM wiki_file_pending WHERE project_id=? AND root=?", (*prefix, *prefix)))
        completed = set(done)
        for path in sorted(paths - completed):
            if deadline is not None and time.monotonic() >= deadline:
                return sorted(completed)
            old_key, new_key = (*prefix, path), (project_id, canonical, path)
            conn.execute("SAVEPOINT adopt_wiki_note")
            try:
                wiki_source.parts(path, note=True)
                if self.files.pending(conn, old_key):
                    if not old_seed:
                        raise ValueError("Wiki has an interrupted edit in a missing legacy folder")
                    self.files.settle(conn, old_key, old_seed)
                disk = old_seed.note(path) if old_seed else None
                if file_mode and old_seed:
                    self.files.current(conn, old_key, old_seed)
                rows = versions(conn, old_key)
                if readonly and (disk or file_mode and rows or any(row["operation"] == "source" for row in rows)):
                    protected.add(path)
                if old_key != new_key or not file_mode:
                    self.adopt_note(conn, project, seed, old_key, new_key, rows, disk, file_mode, deadline)
            except (OSError, ValueError):
                conn.execute("ROLLBACK TO adopt_wiki_note")
            else:
                completed.add(path)
            conn.execute("RELEASE adopt_wiki_note")
        return True if not limited and paths <= completed else sorted(completed)

    def adopt_note(self, conn, project, seed, old_key, new_key, rows, disk, file_mode, deadline):
        path = new_key[-1]
        same = old_key == new_key
        existing = disk if same else seed.note(path)
        existing_history = [] if same else versions(conn, new_key)
        if existing_history:
            self.files.current(conn, new_key, seed)
            existing_history = versions(conn, new_key)
        if disk and not rows:
            rows.append(snapshot(disk))
        elif disk and rows and rows[-1]["content"] != disk["content"]:
            # A seed overlay was current in SQLite. Keep the underlying seed as a preceding revision.
            if not file_mode and not same:
                rows.insert(len(rows) - 1, snapshot(disk))
            elif same:
                rows.append(snapshot(disk))

        if not rows:
            return
        merged = {row["version"]: row for row in rows}
        for row in existing_history:
            merged.pop(row["version"], None)
            merged[row["version"]] = row
        rows = list(merged.values())
        if existing and (rows[-1]["content"] != existing["content"] or rows[-1]["archived"]):
            rows = [row for row in rows if row["version"] != existing["version"]] + [snapshot(existing)]
        elif not existing and not rows[-1]["archived"]:
            protect_from_git(project, seed, path, deadline=deadline)
            with seed.parent(path, create=True) as (parent, name):
                mode = disk["file_state"][2] & 0o777 if disk else 0o600
                install(seed, parent, name, wiki_source.markdown(rows[-1]["content"], allow_empty=True).encode("utf-8"),
                        mode)
            existing = seed.note(path)
            if not existing or existing["content"] != rows[-1]["content"]:
                raise ValueError(wiki_source.CHANGED)
        conn.execute("DELETE FROM wiki_versions WHERE project_id=? AND root=? AND path=?", new_key)
        conn.executemany("INSERT INTO wiki_versions VALUES(?,?,?,?,?,?,?,?,?)", (
            (*new_key, generation, row["version"], row["content"], row["archived"], row["operation"], row["created_at"])
            for generation, row in enumerate(rows)))
        set_head(conn, new_key, existing["version"] if existing else None)
        if not same:
            conn.execute("DELETE FROM wiki_versions WHERE project_id=? AND root=? AND path=?", old_key)
            conn.execute("DELETE FROM wiki_file_heads WHERE project_id=? AND root=? AND path=?", old_key)
