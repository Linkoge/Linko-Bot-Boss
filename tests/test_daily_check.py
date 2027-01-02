"""Main's daily check (scripts/daily_check.py): silent when all is well, one plain message in the chat when it is not."""
import json
import sqlite3
import threading
import time
from contextlib import closing

import pytest
from test_cloud_approver import box, cloud_install, short  # noqa: F401 -- fixtures

from ai_manager.db import Database
from scripts import cloud_approver as approver
from scripts import daily_check

LAUNCHER = '''import sys
provider = sys.argv[sys.argv.index('--provider') + 1]
bad = provider in {bad!r}
print(provider.title() + (': INVALID. the runtime was changed' if bad else ': verified (signed in yes, enabled yes)'))
sys.exit(bad)
'''


@pytest.fixture
def host(tmp_path, box, short):  # noqa: F811
    """A launcher, the approver behind its socket, and a Bot Boss whose notices went to the chat `c1`, since archived."""
    data = tmp_path / 'home/.local/share/linko-bot-manager'
    (data / 'repair').mkdir(parents=True)
    (data / 'repair/installed.json').write_text('{"conversation_id": "c1"}')
    Database(data / 'manager.sqlite3')
    with closing(sqlite3.connect(data / 'manager.sqlite3')) as db, db:
        db.executemany('INSERT INTO conversations(id,context,created_at) VALUES(?,?,?)', [('c1', 'archive:c1', 1), ('c2', 'global', 2), ('c3', 'other', 3)])
    server = approver.Server(box.service, short / 'a', 0, peer=lambda _: 0).bind()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    class Host:
        def run(self, *more, bad=(), **options):
            (tmp_path / 'launcher.py').write_text(LAUNCHER.format(bad=bad))
            return daily_check.main(['--launcher', str(tmp_path / 'launcher.py'), '--socket', str(options.get('socket', short / 'a')),
                                     '--config', str(box.paths.config), *more])

        def told(self):
            with closing(sqlite3.connect(data / 'manager.sqlite3')) as db, db:
                return db.execute("SELECT conversation_id,role,status,content FROM messages").fetchall()
    host = Host()
    host.data, host.box = data, box
    yield host
    server.close()


@pytest.fixture
def delivered(host, monkeypatch):
    monkeypatch.setattr(daily_check, 'tell', lambda text, uid: daily_check.deliver(host.data, text))
    return host


def test_all_well_says_nothing(delivered, capsys):
    assert delivered.run() == 0 and delivered.told() == [] and 'all is well' in capsys.readouterr().out
    assert not delivered.box.cloud.calls  # it looks at Main only


def test_a_failure_is_told_once_a_day_in_the_present_chat(delivered):
    delivered.box.mine.names['vm-one'] = 'u2'
    assert delivered.run(bad=('codex',)) == 1 and delivered.run(bad=('codex',)) == 1
    [(chat, role, status, text)] = delivered.told()
    assert (chat, role, status) == ('c2', 'assistant', 'completed')
    assert 'cannot run on Codex - INVALID. the runtime was changed' in text and 'more than one VM named "vm-one"' in text and 'Claude' not in text
    daily_check.deliver(delivered.data, 'next day', time.time() + 86400)
    assert len(delivered.told()) == 2


def test_whatever_does_not_answer_is_a_problem_too(delivered, short):  # noqa: F811
    assert delivered.run(socket=short / 'none') == 1
    assert 'does not answer (FileNotFoundError)' in delivered.told()[0][3]
    assert daily_check.runtimes('/nonexistent.py') == ['The host agent cannot run on Claude: the runtime check gave no answer',
                                                       'The host agent cannot run on Codex: the runtime check gave no answer']
    delivered.box.service.guests.links = {}
    assert delivered.run('--print') == 1 and len(delivered.told()) == 1


def test_the_message_is_written_by_a_process_of_the_app_user(host, monkeypatch):
    seen = []
    monkeypatch.setattr(daily_check.subprocess, 'run', lambda argv, **options: seen.append((argv, options)))
    monkeypatch.setattr(daily_check.os, 'geteuid', lambda: 0)
    uid = json.loads(host.box.paths.config.read_text())['uid']
    daily_check.tell('text', uid)
    [(argv, options)] = seen
    assert argv[-1] == 'deliver' and options['user'] == uid and options['extra_groups'] == [] and options['input'] == 'text'
    (host.data.parents[2] / '.config').mkdir()
    assert daily_check.data_folder(host.data.parents[2]) == host.data
    (host.data.parents[2] / '.config/linko-bot-manager.env').write_text('X=1\nAI_MANAGER_DATA=/srv/boss\n')
    assert str(daily_check.data_folder(host.data.parents[2])) == '/srv/boss'
