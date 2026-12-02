"""Deploy's database safety: the app-owned health session and the self-heal of a damaged `sessions` table.

Every corrupted database here is built inside tmp_path by overwriting a page of a throwaway copy; no real database is
opened. Contract: README.md "Deploys", docs/ARCHITECTURE.md."""
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from test_deploy_instances import Work
from test_deploy_instances import work as work_fixture
from test_deploy_script import ROOT, commit, deploy_script, git
from test_deploy_script import runtime as runtime_fixture

from ai_manager import deploy_health
from ai_manager.db import Database

runtime, work = runtime_fixture, work_fixture
Work  # re-exported fixture helper
NOTE = 'sessions table rebuilt; everyone must log in again'


def live_database(path, sessions=300, settings=0):
    db = Database(path)
    with db.transaction() as conn:
        for i in range(sessions):
            conn.execute('INSERT INTO sessions VALUES(?,?,?)', (f'{i:064x}', 'csrf', 9e9))
        for i in range(settings):
            conn.execute('INSERT INTO settings VALUES(?,?)', (f'k{i:040d}', '1'))
        conn.execute("INSERT INTO settings VALUES('survivor','\"kept\"')")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return path


def corrupt(path, name):
    """Overwrite the cell pointers of the first page of table/index `name` (a rebuilt file would be 'ok' again)."""
    with closing(sqlite3.connect(path)) as conn:
        root = conn.execute('SELECT rootpage FROM sqlite_master WHERE name=?', (name,)).fetchone()[0]
        size = conn.execute('PRAGMA page_size').fetchone()[0]
    with open(path, 'r+b') as stream:
        stream.seek((root - 1) * size + 12)
        stream.write(b'\xff' * 200)


def problems(path):
    with closing(sqlite3.connect(path)) as conn:
        return deploy_script.integrity_problems(conn)


def deploy_for(tmp_path, instances=()):
    config = {'repo': str(tmp_path / 'repo'), 'data': str(tmp_path / 'data'), 'instances': list(instances)}
    (tmp_path / 'data').mkdir(exist_ok=True)
    return deploy_script.Deploy(config)


# ---- classification ---------------------------------------------------------------------------------------------
def test_sessions_index_damage_is_recognised_and_other_damage_is_not(tmp_path):
    ours = live_database(tmp_path / 'a.sqlite3')
    corrupt(ours, 'sqlite_autoindex_sessions_1')
    other = live_database(tmp_path / 'b.sqlite3', settings=400)
    corrupt(other, 'sqlite_autoindex_settings_1')
    both = live_database(tmp_path / 'c.sqlite3', settings=400)
    corrupt(both, 'sqlite_autoindex_sessions_1')
    corrupt(both, 'sqlite_autoindex_settings_1')
    verdict = {}
    for name, path in (('ours', ours), ('other', other), ('both', both)):
        with closing(sqlite3.connect(path)) as conn:
            found = deploy_script.integrity_problems(conn)
            assert found, name
            verdict[name] = deploy_script.sessions_only(conn, found)
    assert verdict == {'ours': True, 'other': False, 'both': False}


def test_unattributed_page_lines_alone_are_not_sessions_damage(tmp_path):
    path = live_database(tmp_path / 'a.sqlite3')
    with closing(sqlite3.connect(path)) as conn:
        assert deploy_script.sessions_only(conn, ['Page 9: never used']) is False
        assert deploy_script.sessions_only(conn, ['row 3 missing from index tasks_x']) is False
        assert deploy_script.sessions_only(conn, ['row 3 missing from index sqlite_autoindex_sessions_1',
                                                  'Page 9: never used']) is True
        assert deploy_script.sessions_only(conn, ['row 3 missing from index sqlite_autoindex_sessions_1',
                                                  'something unknown']) is False
        assert deploy_script.sessions_only(conn, []) is False


# ---- self-heal --------------------------------------------------------------------------------------------------
def test_backup_and_heal_rebuild_only_sessions_and_keep_the_damaged_copy(tmp_path, capsys):
    deploy = deploy_for(tmp_path)
    live_database(deploy.db, settings=50)
    corrupt(deploy.db, 'sqlite_autoindex_sessions_1')
    damaged_bytes = deploy.db.read_bytes()
    settings_before = sqlite3.connect(deploy.db).execute('SELECT key, value FROM settings ORDER BY key').fetchall()
    schema_before = sqlite3.connect(deploy.db).execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='sessions' AND sql IS NOT NULL").fetchall()
    backups = tmp_path / 'data' / 'deploy' / 'backups' / 'one'
    deploy.backup(backups / 'before.sqlite3')  # damage confined to sessions does not stop the deploy
    assert deploy.damaged and (backups / 'before.sqlite3').exists()
    deploy.heal_sessions(backups)
    assert NOTE in capsys.readouterr().out
    assert (backups / 'damaged.sqlite3').read_bytes() == damaged_bytes  # the damaged file, kept before any change
    assert problems(deploy.db) == []
    with closing(sqlite3.connect(deploy.db)) as conn:
        assert conn.execute('SELECT count(*) FROM sessions').fetchone()[0] == 0
        assert conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name='sessions' AND sql IS NOT NULL").fetchall() == schema_before
        assert conn.execute('SELECT key, value FROM settings ORDER BY key').fetchall() == settings_before  # rest untouched
        assert conn.execute("SELECT index_list.name FROM pragma_index_list('sessions') AS index_list").fetchall()
    deploy.backup(backups / 'stopped.sqlite3')  # the strict snapshot after the stop passes
    assert not deploy.damaged
    Database(deploy.db)  # the app opens it, and a login can be created again
    with closing(sqlite3.connect(deploy.db)) as conn:
        conn.execute("INSERT INTO sessions VALUES('x','y',1)")


def test_other_damage_stops_the_backup_exactly_as_before(tmp_path):
    deploy = deploy_for(tmp_path)
    live_database(deploy.db, settings=400)
    corrupt(deploy.db, 'sqlite_autoindex_settings_1')
    with pytest.raises(RuntimeError, match='backup failed the integrity check'):
        deploy.backup(tmp_path / 'data' / 'deploy' / 'backups' / 'one' / 'before.sqlite3')
    assert not deploy.damaged
    # sessions AND something else
    for suffix in ('', '-wal', '-shm'):
        Path(str(deploy.db) + suffix).unlink(missing_ok=True)
    both = live_database(deploy.db, settings=400)
    corrupt(both, 'sqlite_autoindex_sessions_1')
    corrupt(both, 'sqlite_autoindex_settings_1')
    with pytest.raises(RuntimeError, match='backup failed the integrity check'):
        deploy.backup(tmp_path / 'data' / 'deploy' / 'backups' / 'two' / 'before.sqlite3')


def test_sessions_damage_found_only_in_the_stopped_snapshot_still_stops(tmp_path):
    deploy = deploy_for(tmp_path)
    live_database(deploy.db)
    corrupt(deploy.db, 'sqlite_autoindex_sessions_1')
    with pytest.raises(RuntimeError, match='backup failed the integrity check'):
        deploy.backup(tmp_path / 'data' / 'deploy' / 'backups' / 'one' / 'stopped.sqlite3')


def test_heal_refuses_when_other_damage_appeared_and_leaves_the_file_alone(tmp_path):
    deploy = deploy_for(tmp_path)
    live_database(deploy.db, settings=400)
    corrupt(deploy.db, 'sqlite_autoindex_sessions_1')
    backups = tmp_path / 'data' / 'deploy' / 'backups' / 'one'
    deploy.backup(backups / 'before.sqlite3')
    corrupt(deploy.db, 'sqlite_autoindex_settings_1')
    before = deploy.db.read_bytes()
    with pytest.raises(RuntimeError, match='failed the integrity check'):
        deploy.heal_sessions(backups)
    assert deploy.db.read_bytes() == before and not (backups / 'damaged.sqlite3').exists()


def test_heal_covers_an_instance_database_and_keeps_its_copy_in_its_own_folder(tmp_path, capsys):
    instance_data = tmp_path / 'inst'
    instance_data.mkdir()
    deploy = deploy_for(tmp_path, [{'name': 'kaxa', 'data': str(instance_data), 'url': 'http://127.0.0.1:1',
                                    'service': 'x'}])
    live_database(deploy.db)
    live_database(instance_data / 'manager.sqlite3')
    corrupt(instance_data / 'manager.sqlite3', 'sqlite_autoindex_sessions_1')
    inode = (instance_data / 'manager.sqlite3').stat().st_ino
    backups = tmp_path / 'data' / 'deploy' / 'backups' / 'one'
    deploy.backup(backups / 'before.sqlite3')
    deploy.heal_sessions(backups)
    assert (backups / 'kaxa' / 'damaged.sqlite3').exists() and not (backups / 'damaged.sqlite3').exists()
    assert problems(instance_data / 'manager.sqlite3') == [] and (instance_data / 'manager.sqlite3').stat().st_ino == inode
    assert NOTE in capsys.readouterr().out


def test_failed_rebuild_puts_the_damaged_file_back(tmp_path, monkeypatch):
    deploy = deploy_for(tmp_path)
    live_database(deploy.db)
    corrupt(deploy.db, 'sqlite_autoindex_sessions_1')
    damaged = deploy.db.read_bytes()
    backups = tmp_path / 'data' / 'deploy' / 'backups' / 'one'
    deploy.backup(backups / 'before.sqlite3')

    def broken(path):
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE half_done(x)')
        raise RuntimeError('boom')
    monkeypatch.setattr(deploy_script, 'rebuild_sessions', broken)
    with pytest.raises(RuntimeError, match='boom'):
        deploy.heal_sessions(backups)
    with closing(sqlite3.connect(deploy.db)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone() is None
    assert (backups / 'damaged.sqlite3').read_bytes() == damaged


def test_whole_deploy_heals_a_damaged_sessions_index_and_continues(runtime, capsys):
    runtime.start()
    live = runtime.data / 'manager.sqlite3'
    with closing(sqlite3.connect(live)) as conn:
        for i in range(300):
            conn.execute('INSERT INTO sessions VALUES(?,?,?)', (f'{i:064x}', 'csrf', 9e9))
        conn.execute("INSERT INTO settings VALUES('survivor','1')")
        conn.commit()
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    corrupt(live, 'sqlite_autoindex_sessions_1')  # the running app now answers 500 where it reads sessions
    deploy_script.atomic(runtime.deploy.last_good, {'commit': runtime.base, 'at': 1})  # so the previous release is known
    new = commit(runtime.repo, 'docs change', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss (healed)')})
    runtime.request()
    result = runtime.run()
    assert result['status'] == 'success' and result['commit'] == new, result
    assert NOTE in capsys.readouterr().out
    assert (Path(result['backup']) / 'damaged.sqlite3').exists()
    assert runtime.sql('SELECT count(*) FROM sessions') == [(0,)]
    assert runtime.sql("SELECT value FROM settings WHERE key='survivor'") == [('1',)]
    assert problems(live) == [] and runtime.running() == new


# ---- the health check -------------------------------------------------------------------------------------------
def test_health_check_reads_the_database_but_never_writes_it(runtime, monkeypatch):
    runtime.start()
    seen = []
    real = sqlite3.connect

    def watched(target, *args, **kwargs):
        seen.append(str(target))
        return real(target, *args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', watched)
    runtime.deploy.check(runtime.deploy.url, runtime.deploy.db, runtime.base)
    assert seen and all('mode=ro' in item for item in seen), seen
    assert runtime.sql('SELECT count(*) FROM sessions') == [(0,)]  # the app removed its own health session


def test_health_session_boundary(runtime):
    runtime.start()
    deploy, route = runtime.deploy, deploy_health.PATH
    secret = deploy_health.read_secret(runtime.data / 'manager.sqlite3')
    assert secret and len(secret) >= 32
    assert deploy.http(route, method='POST')[0] == 404  # no secret
    assert deploy.http(route, method='POST', headers={deploy_health.SECRET_HEADER: 'x' * len(secret)})[0] == 404
    assert deploy.http(route, method='POST', headers={deploy_health.SECRET_HEADER: secret,
                                                      'X-Forwarded-For': '100.64.0.9'})[0] == 404  # went through a proxy
    assert deploy.http(route, method='POST', headers={deploy_health.SECRET_HEADER: secret,
                                                      'Tailscale-User-Login': 'a@b'})[0] == 404
    status, body = deploy.http(route, method='POST', headers={deploy_health.SECRET_HEADER: secret})
    assert status == 200
    token = json.loads(body)['token']
    assert deploy.http('/api/portfolio', token)[0] == 200 and deploy.http('/api/portfolio')[0] == 401
    assert runtime.sql('SELECT count(*) FROM sessions') == [(1,)]
    # closing needs the secret too, and ends exactly that session
    assert deploy.http(route + '/close', method='POST', headers={deploy_health.TOKEN_HEADER: token})[0] == 404
    assert deploy.http('/api/portfolio', token)[0] == 200
    assert deploy.http(route + '/close', method='POST', headers={deploy_health.SECRET_HEADER: secret,
                                                                 deploy_health.TOKEN_HEADER: token})[0] == 200
    assert deploy.http('/api/portfolio', token)[0] == 401 and runtime.sql('SELECT count(*) FROM sessions') == [(0,)]


def test_every_start_replaces_the_secret_and_close_never_deletes_a_login(tmp_path):
    db = Database(tmp_path / 'm.sqlite3')
    first = deploy_health.issue(db)
    assert deploy_health.read_secret(tmp_path / 'm.sqlite3') == first and deploy_health.issue(db) != first
    with db.transaction() as conn:
        conn.execute("INSERT INTO sessions VALUES(?,?,?)", (deploy_health.digest('login'), 'real-csrf', 9e9))
    deploy_health.close_session(db, 'login')
    assert db.one('SELECT count(*) AS n FROM sessions')['n'] == 1
    token = deploy_health.open_session(db)
    assert db.one('SELECT count(*) AS n FROM sessions')['n'] == 2
    deploy_health.close_session(db, token)
    assert db.one('SELECT count(*) AS n FROM sessions')['n'] == 1


def test_health_check_stays_strict_without_the_secret_and_for_the_new_release(runtime):
    runtime.start()
    deploy = runtime.deploy
    with closing(sqlite3.connect(runtime.data / 'manager.sqlite3')) as conn:
        conn.execute('DELETE FROM settings WHERE key=?', (deploy_health.KEY,))
        conn.commit()
    deploy.previous, deploy.target = 'old', runtime.base
    with pytest.raises(RuntimeError, match='health session unavailable'):
        deploy.check(deploy.url, deploy.db, runtime.base)
    # only the rollback to an older release, which cannot have the route, is excused
    deploy.previous, deploy.target = runtime.base, 'new'
    deploy.check(deploy.url, deploy.db, runtime.base)


def test_instance_health_check_uses_the_instances_own_secret(runtime, work):
    work.start()
    runtime.deploy.health(runtime.base)
    assert work.sql('SELECT count(*) FROM sessions') == [(0,)] and runtime.sql('SELECT count(*) FROM sessions') == [(0,)]
    assert deploy_health.read_secret(work.data / 'manager.sqlite3') != deploy_health.read_secret(runtime.data / 'manager.sqlite3')


# ---- durability -------------------------------------------------------------------------------------------------
def test_deploy_runs_the_suite_with_a_disposable_data_directory(runtime):
    seen = runtime.root / 'seen.txt'
    runtime.config['test_cmd'] = ['python3', '-c', f"import os;open({str(seen)!r},'w').write(os.environ['AI_MANAGER_DATA'])"]
    runtime.start()
    commit(runtime.repo, 'docs change', **{'README.md': ('# Linko Bot Boss', '# Linko Bot Boss (suite)')})
    runtime.request()
    result = runtime.run()
    used = Path(seen.read_text()) if seen.exists() else None
    assert used and used != runtime.data and not used.exists() and str(used).startswith(tempfile.gettempdir()), (used, result)
