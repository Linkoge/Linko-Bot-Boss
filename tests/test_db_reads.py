"""Database.all keeps its read connection: a new one parses the whole schema again on every query."""
import os
import sqlite3
from contextlib import closing

from ai_manager.db import IDLE_CONNECTIONS, Database

NAMES = "SELECT key FROM settings WHERE key IN ('one','two','old','new') ORDER BY key"


def counted(db, monkeypatch):
    made, connect = [], db.connect
    monkeypatch.setattr(db, 'connect', lambda **options: made.append(connect(**options)) or made[-1])
    return made


def test_reads_reuse_one_connection_and_see_what_others_commit(tmp_path, monkeypatch):
    db = Database(tmp_path / 'a.sqlite3')
    made = counted(db, monkeypatch)
    assert db.all(NAMES) == []
    with closing(sqlite3.connect(db.path)) as other, other:
        other.execute("INSERT INTO settings VALUES('one','1')")
    assert db.all(NAMES) == [{'key': 'one'}]
    with closing(sqlite3.connect(db.path)) as other, other:
        other.execute("ALTER TABLE settings ADD COLUMN extra TEXT")
    assert db.all("SELECT * FROM settings")[0]['extra'] is None
    assert len(made) == 1 and len(db._idle) <= IDLE_CONNECTIONS


def test_an_uncommitted_write_through_all_is_discarded(tmp_path):
    db = Database(tmp_path / 'a.sqlite3')
    db.all("INSERT INTO settings VALUES('one','1')")
    assert db.all(NAMES) == []
    db.set_setting('two', 2)  # the kept connection holds no write lock
    assert db.all(NAMES) == [{'key': 'two'}]


def test_a_failed_read_and_a_replaced_file_get_a_new_connection(tmp_path, monkeypatch):
    db = Database(tmp_path / 'a.sqlite3')
    made = counted(db, monkeypatch)
    db.set_setting('old', 1)
    assert db.all(NAMES) == [{'key': 'old'}]
    try:
        db.all("SELECT missing FROM settings")
    except sqlite3.OperationalError:
        pass
    assert db._idle == []
    assert db.all(NAMES) == [{'key': 'old'}]
    before = len(made)
    replacement = Database(tmp_path / 'b.sqlite3')
    replacement.set_setting('new', 1)
    for suffix in ('-wal', '-shm'):  # as a restore does (scripts/deploy.py)
        db.path.with_name(db.path.name + suffix).unlink(missing_ok=True)
    os.replace(replacement.path, db.path)
    assert db.all(NAMES) == [{'key': 'new'}]
    assert len(made) > before
