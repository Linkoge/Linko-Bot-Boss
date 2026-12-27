"""Main's minute detail for every installation. It is never published and can always be collected again."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .usage_base import VALUES
from .usage_ledger import KEYS, grouped
from .usage_protocol import day_sums

NAME = "main-minutes-v3.sqlite3"
ROW = f"""(slot INTEGER NOT NULL,{','.join(f'{name} INTEGER NOT NULL' for name in (*KEYS, *VALUES))},
 PRIMARY KEY(slot,{','.join(KEYS)})) WITHOUT ROWID"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS days(slot INTEGER, day INTEGER, digest TEXT NOT NULL, PRIMARY KEY(slot,day));
CREATE TABLE IF NOT EXISTS detail{ROW};
CREATE TABLE IF NOT EXISTS sums{ROW};
"""
MARKS = ",".join("?" * (1 + len(KEYS) + len(VALUES)))


def path_of(data_dir):
    return Path(data_dir) / "usage" / NAME


@contextmanager
def writing(data_dir):
    """An open store. A damaged file is replaced: the sources still hold the detail window."""
    from .db import synchronous

    path = path_of(data_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def connect():
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        try:
            conn.execute(f"PRAGMA synchronous={synchronous(path)}")
            conn.executescript(SCHEMA)
            conn.execute("SELECT COUNT(*) FROM days").fetchone()
        except BaseException:
            conn.close()
            raise
        return conn

    try:
        conn = connect()
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:
        path.unlink(missing_ok=True)
        conn = connect()
    path.chmod(0o600)
    with closing(conn):
        yield conn


def digests(conn, slot):
    return dict(conn.execute("SELECT day,digest FROM days WHERE slot=?", (slot,)))


def replace(conn, slot, day, digest, entries):
    """One source day at a time, together with the digest its installation announced for it."""
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        drop(conn, slot, day)
        conn.execute("INSERT INTO days VALUES(?,?,?)", (slot, day, digest))
        for table, rows in (("detail", entries), ("sums", day_sums(entries).items())):
            conn.executemany(f"INSERT INTO {table} VALUES({MARKS})", ((slot, *key, *values) for key, values in rows))


def drop(conn, slot, day):
    conn.execute("DELETE FROM days WHERE slot=? AND day=?", (slot, day))
    conn.execute("DELETE FROM sums WHERE slot=? AND at=?", (slot, day))
    conn.execute("DELETE FROM detail WHERE slot=? AND at BETWEEN ? AND ?", (slot, day * 10000, day * 10000 + 9999))


def prune(conn, floor):
    for slot, day in conn.execute("SELECT slot,day FROM days WHERE day<?", (floor,)).fetchall():
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            drop(conn, slot, day)


class Reader:
    """The stored minutes that still match what Main accepted for a source day."""

    def __init__(self, data_dir, expected):
        self.expected, self.conn, self.held = expected, None, {}
        path = path_of(data_dir)
        if expected and path.exists():
            try:
                self.conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
                self.conn.execute("BEGIN")
                self.held = {(slot, day): digest for slot, day, digest in
                             self.conn.execute("SELECT slot,day,digest FROM days")}
            except sqlite3.Error:
                self.close()

    def close(self):
        if self.conn:
            self.conn.close()
        self.conn, self.held = None, {}

    def query(self, read):
        try:
            return read(self.conn)
        except sqlite3.Error:
            self.close()  # damaged: whole days are shown and marked until the next collection
            return None

    def sums(self, slot, day):
        """{(project, model, worker, band): values} of a day's minutes, or None without current minute detail."""
        digest = self.expected.get((slot, day))
        if digest == "":
            return {}  # everything on this day is of unknown time
        if not digest or self.held.get((slot, day)) != digest:
            return None
        return self.query(lambda conn: {row[2:6]: row[6:] for row in conn.execute(
            "SELECT * FROM sums WHERE slot=? AND at=?", (slot, day))})

    def minutes(self, slot, low, high, size):
        return self.query(lambda conn: grouped(conn, low, high, size, slot))
