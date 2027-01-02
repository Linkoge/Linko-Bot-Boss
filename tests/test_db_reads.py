"""Database.all keeps its read connection: a new one parses the whole schema again on every query."""
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from test_minimal_flow import FakeServer

from ai_manager.config import Settings
from ai_manager.db import IDLE_CONNECTIONS, Database
from ai_manager.instance_models import ExistingDatabase
from ai_manager.web import create_app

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


def descriptors(folder):
    """The open files of this process below `folder` (a deleted one still counts)."""
    found = []
    for fd in os.listdir('/proc/self/fd'):
        try:
            found.append(os.readlink(f'/proc/self/fd/{fd}'))
        except OSError:  # the listing's own
            continue
    return sorted(f for f in found if f.startswith(str(folder) + '/'))


def test_a_stopped_application_leaves_no_descriptors(tmp_path):
    """Kept connections must not wait for the garbage collector: the full suite ran out of descriptors (Errno 24)."""
    alive = []  # as an uncollected reference cycle would keep them
    for name in 'abc':
        settings = Settings(data_dir=tmp_path / name, project_roots=(tmp_path,), secure_cookie=False)
        app = create_app(settings, FakeServer(settings))
        alive.append(app)
        with TestClient(app, base_url='http://localhost') as browser:
            assert browser.get('/api/auth-status').status_code == 200
        deadline = time.monotonic() + 20
        while descriptors(tmp_path) and time.monotonic() < deadline:  # a thread may still be in its last read
            time.sleep(.05)
        assert descriptors(tmp_path) == []


def test_a_read_that_ends_after_the_close_keeps_nothing(tmp_path):
    db = Database(tmp_path / 'a.sqlite3')
    with db.reading() as conn:
        db.close()
        assert conn.execute(NAMES).fetchall() == []
    assert descriptors(tmp_path) == []
    assert db.all(NAMES) == [] and descriptors(tmp_path) == []


discarded = []


@pytest.mark.parametrize('turn', range(3))
def test_each_test_ends_without_kept_connections(tmp_path, turn):
    """tests/conftest.py closes them, also for a database nothing ever shut down."""
    assert [descriptors(folder) for _, folder in discarded] == [[]] * turn
    db = Database(tmp_path / 'a.sqlite3')
    assert db.all(NAMES) == [] and descriptors(tmp_path)
    discarded.append((db, tmp_path))


def test_many_threads_leave_a_bounded_number_of_connections(tmp_path):
    db, together = Database(tmp_path / 'a.sqlite3'), Barrier(8)

    def read(_):
        with db.reading() as conn:
            together.wait(20)  # eight connections are in use at once
            return conn.execute(NAMES).fetchall()
    with ThreadPoolExecutor(8) as pool:
        for _ in range(3):
            assert list(pool.map(read, range(8))) == [[]] * 8
    assert len(db._idle) <= IDLE_CONNECTIONS
    db.close()
    assert descriptors(tmp_path) == []


@pytest.mark.parametrize('kind', [Database, ExistingDatabase])
def test_a_refused_connection_leaves_no_descriptors(tmp_path, kind):
    """A locked or damaged instance database is asked again and again."""
    db = kind.__new__(kind)
    db.path = tmp_path / 'manager.sqlite3'
    db.path.write_text('not a database' * 500)
    for _ in range(3):
        with pytest.raises(sqlite3.DatabaseError):
            db.all(NAMES)
    assert descriptors(tmp_path) == []
