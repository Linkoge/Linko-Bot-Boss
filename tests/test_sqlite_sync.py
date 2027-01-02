"""SQLite durability: every commit is fsynced; only disposable test data opts out (tests/conftest.py)."""
import tempfile
from contextlib import closing
from pathlib import Path


def test_sqlite_fsync_is_full_unless_disposable_test_data_opts_out(tmp_path, monkeypatch):
    from ai_manager.db import SYNCHRONOUS_ENV, Database, synchronous

    db = Database(tmp_path / "manager.sqlite3")

    def opened_with():
        with closing(db.connect()) as conn:
            return conn.execute("PRAGMA synchronous").fetchone()[0]
    monkeypatch.delenv(SYNCHRONOUS_ENV, raising=False)
    assert synchronous(db.path) == "FULL" and opened_with() == 2  # FULL
    monkeypatch.setenv(SYNCHRONOUS_ENV, "normal")  # anything but OFF keeps every commit durable
    assert synchronous(db.path) == "FULL"
    monkeypatch.setenv(SYNCHRONOUS_ENV, "off")
    assert opened_with() == 0  # OFF, for a database in the temp directory


def test_a_live_service_never_runs_with_synchronous_off_even_if_the_environment_says_so(monkeypatch):
    """A variable inherited from systemd's user environment, a shell or a test run must not reach a live database."""
    from ai_manager.db import SYNCHRONOUS_ENV, disposable, synchronous

    monkeypatch.setenv(SYNCHRONOUS_ENV, "OFF")
    live = [Path("/srv/linko/manager.sqlite3"), Path("/opt/linko/data/manager.sqlite3"),
            Path("/home/kaxa/.local/share/linko-bot-manager-kaxa/manager.sqlite3")]
    for path in live:
        assert not disposable(path) and synchronous(path) == "FULL", path
    assert synchronous() == "FULL"  # no path, no opt-out
    scratch = Path(tempfile.gettempdir()) / "x" / "manager.sqlite3"
    assert disposable(scratch) and synchronous(scratch) == "OFF"
    # a path that only looks like the temp directory is not inside it
    assert not disposable(Path(tempfile.gettempdir() + "-live") / "manager.sqlite3")
