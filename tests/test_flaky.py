"""Failed-test reporting of the deploy suite: parsing, the rerun decision, the journal, repeat-offender To-Dos, the panel."""
import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest
from test_web import sign_in

from ai_manager import flaky
from ai_manager.todos import Todos

pytest_plugins = ['test_web']
ROOT = Path(__file__).resolve().parents[1]
XML = '''<testsuites><testsuite>
<testcase classname="tests.test_a" name="test_ok" file="tests/test_a.py"/>
<testcase classname="tests.test_a" name="test_bad" file="tests/test_a.py"><failure message="assert 1 == 2&#10;more">trace</failure></testcase>
<testcase classname="tests.test_b.TestC" name="test_err[x]" file="tests/test_b.py"><error message="">RuntimeError: boom
tail</error></testcase>
</testsuite></testsuites>'''


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_junit_failures_become_node_ids_with_one_line_errors():
    assert flaky.failures(XML) == [('tests/test_a.py::test_bad', 'assert 1 == 2'),
                                   ('tests/test_b.py::TestC::test_err[x]', 'RuntimeError: boom')]
    assert flaky.failures('not xml') == [] and flaky.failures('<testsuites/>') == []


def test_node_ids_are_repository_relative_whatever_path_pytest_reported(tmp_path):
    """A junit `file` reaching the repository through another path made the serial rerun find nothing and block deploys."""
    (tmp_path / 'repo' / 'tests').mkdir(parents=True)
    (tmp_path / 'repo' / 'tests' / 'test_a.py').write_text('')
    (tmp_path / 'elsewhere' / 'deep').mkdir(parents=True)
    xml = XML.replace('file="tests/test_a.py"', 'file="../../../codex/projects/X/tests/test_a.py"')
    ids = [node for node, _ in flaky.failures(xml, repo=tmp_path / 'repo', cwd=tmp_path / 'elsewhere' / 'deep')]
    assert ids == ['tests/test_a.py::test_bad', 'tests/test_b.py::TestC::test_err[x]']  # unknown files stay as reported
    inside = XML.replace('file="tests/test_a.py"', 'file="../../repo/tests/test_a.py"')
    assert flaky.failures(inside, repo=tmp_path / 'repo', cwd=tmp_path / 'elsewhere' / 'deep')[0][0] == 'tests/test_a.py::test_bad'


def test_rerun_decision():
    first = [('a', 'e1'), ('b', 'e2')]
    assert flaky.decide(first, []) == (first, [])  # all pass on rerun: flaky
    assert flaky.decide(first, [('b', 'again')]) == ([('a', 'e1')], [('b', 'again')])
    assert flaky.decide(first, None) == ([], first)  # a rerun that reported nothing proves nothing


def test_journal_is_append_only_json_lines_and_fixes_follow(tmp_path):
    path = tmp_path / 'data' / flaky.JOURNAL_NAME
    flaky.append(path, [flaky.record('a', 'e', 'flaky', 'c1', now=1), flaky.record('b', 'e', 'real', 'c1', now=2)])
    flaky.append(path, [flaky.record('c', 'e', 'real', 'c2', now=3)])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r['test'] for r in rows] == ['a', 'b', 'c'] and set(rows[0]) == {'time', 'commit', 'test', 'error', 'kind'}
    flaky.append(None, [rows[0]])  # no journal configured: nothing happens
    flaky.mark_fixed(path, 'fix1', now=4)
    rows = flaky.read(path)
    assert [(r['test'], r['fix_commit']) for r in rows if r['kind'] == 'fixed'] == [('b', 'fix1'), ('c', 'fix1')]
    flaky.mark_fixed(path, 'fix2', now=5)
    assert len(flaky.read(path)) == 5  # nothing open any more
    path.write_text(path.read_text() + 'garbage\n')
    assert len(flaky.read(path)) == 5


def test_top_counts_flaky_only_and_offenders_are_flaky_within_fourteen_days():
    now = time.time()
    day = 86400
    records = [flaky.record('a', 'e', 'flaky', now=now - 20 * day), flaky.record('a', 'e', 'flaky', now=now - day),
               flaky.record('b', 'e', 'flaky', now=now - day), flaky.record('b', 'e', 'flaky', now=now - 2 * day),
               flaky.record('b', 'e', 'flaky', now=now), flaky.record('c', 'e', 'real', now=now)]
    assert [(t['test'], t['count']) for t in flaky.top(records)] == [('b', 3), ('a', 2)]
    assert list(flaky.offenders(records, now)) == ['b']  # a's older record is outside 14 days: one recent one is not enough


def test_todo_for_a_repeat_offender_is_created_once(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    journal = settings.db_path.parent / flaky.JOURNAL_NAME
    now = time.time()
    flaky.append(journal, [flaky.record('tests/t.py::x', 'boom', 'flaky', 'abc1234567', now=now - 60)])
    assert flaky.sync_todos(app.state.db, Todos(app.state.db), project) == []  # a one-off is only journaled
    flaky.append(journal, [flaky.record('tests/t.py::x', 'boom', 'flaky', 'def1234567', now=now)])
    assert flaky.sync_todos(app.state.db, Todos(app.state.db), project) == ['Fix flaky test tests/t.py::x']
    assert flaky.sync_todos(app.state.db, Todos(app.state.db), project) == []
    [todo] = Todos(app.state.db).list(project)
    assert todo['kind'] == 'ready' and 'abc1234567' in todo['details']
    Todos(app.state.db).archive([todo['id']])
    assert flaky.sync_todos(app.state.db, Todos(app.state.db), project) == []  # archived is not recreated
    top = browser.get('/api/flaky').json()['top']
    assert top == [{'test': 'tests/t.py::x', 'count': 2, 'last_seen': pytest.approx(now, abs=1)}]


def flaky_project(client):
    browser, app, settings = client
    sign_in(browser, app, settings)
    project = app.state.registry.add(settings.project_roots[0] / 'one')['id']
    return app.state.db, Todos(app.state.db), project, settings.db_path.parent / flaky.JOURNAL_NAME


def seen(journal, test, *days_ago):
    flaky.append(journal, [flaky.record(test, 'boom', 'flaky', now=time.time() - d * 86400) for d in days_ago])


def test_two_flakes_further_apart_than_fourteen_days_make_no_todo(client):
    db, todos, project, journal = flaky_project(client)
    seen(journal, 't.py::x', 15, 0)
    assert flaky.sync_todos(db, todos, project) == [] and todos.list(project) == []


def old_todo(db, todos, project, test, age_days=0):
    """An automatic To-Do as the once-is-enough rule left it."""
    entry = todos.save(project, flaky.TITLE + test, f'reran `{test}`')
    at = time.time() - age_days * 86400
    db.run('UPDATE todos SET auto=2,created_at=?,updated_at=? WHERE id=?', (at, at, entry['id']))
    return entry['id']


def test_unused_one_off_todos_are_removed_and_come_back_on_a_repeat(client):
    db, todos, project, journal = flaky_project(client)
    one = old_todo(db, todos, project, 't.py::one')
    seen(journal, 't.py::one', 1)
    edited, tried, started, archived = (old_todo(db, todos, project, f't.py::{n}') for n in ('e', 't', 's', 'a'))
    for name in 'etsa':
        seen(journal, f't.py::{name}', 1)
    todos.save(project, flaky.TITLE + 't.py::e', 'reran `t.py::e`, owner note', edited)
    db.run("UPDATE todos SET last_task_id='gone' WHERE id=?", (tried,))
    db.run("UPDATE todos SET task_id='running' WHERE id=?", (started,))
    todos.archive([archived])
    manual = todos.save(project, 'Fix flaky test by hand', '')['id']
    # Justified when created (two within 14 days): it does not expire just because the records have aged.
    aged = old_todo(db, todos, project, 't.py::aged', age_days=30)
    seen(journal, 't.py::aged', 32, 31)
    assert flaky.sync_todos(db, todos, project) == []
    assert {r['id'] for r in db.all('SELECT id FROM todos')} == {edited, tried, started, archived, manual, aged}
    assert db.one("SELECT 1 FROM events WHERE kind='todo.removed'") and not db.one('SELECT 1 FROM todos WHERE id=?', (one,))
    for name in ('one', 'a'):
        seen(journal, f't.py::{name}', 0)
    assert flaky.sync_todos(db, todos, project) == ['Fix flaky test t.py::one']  # the archived one stays suppressed


def test_an_unreadable_journal_removes_nothing(client):
    db, todos, project, journal = flaky_project(client)
    kept = old_todo(db, todos, project, 't.py::x')
    flaky.sync_todos(db, todos, project)
    assert [t['id'] for t in todos.list(project)] == [kept]


def test_a_grouped_todo_stays_while_one_of_its_tests_repeats_and_goes_when_none_does(client):
    db, todos, project, journal = flaky_project(client)
    kept = todos.save(project, 'Fix flaky tests (2) failing with: a', '- `t.py::p[a b]`\n- `t.py::q`')['id']
    gone = todos.save(project, 'Fix flaky tests (2) failing with: b', '- `t.py::r`\n- `t.py::s`')['id']
    db.run('UPDATE todos SET auto=1')
    seen(journal, 't.py::p[a b]', 2, 1)
    for name in 'qrs':
        seen(journal, f't.py::{name}', 1)
    assert flaky.sync_todos(db, todos, project) == []
    assert [t['id'] for t in todos.list(project)] == [kept] and not db.one('SELECT 1 FROM todos WHERE id=?', (gone,))


CLOUD_TMP = '/home/o/.cache/linko-tmp/linko-deploy-suite-g4sm55bb/linko-cloud-test-{}/{}'
NO_FILES = "OSError: [Errno 24] Too many open files: '{}'"
SHARE = 'tests/test_share_inbox.py::test_docx_and_photo_previews'
STALE = 'tests/test_deploy_instances.py::test_stale_instance_restarts_even_when_main_already_runs_target'


def descriptor_incident(journal, db, todos, project, now):
    """The records (without run ids) and the To-Dos that one deploy whose tests ran out of descriptors left behind."""
    names = 'eok9qnic qwertyui a1b2c3d4 zz_8kq0p 0m3x_r7t k2k2k2k2 pl9okm8i _7hgf6ds n4n4bvcx 5tgb6yhn u8u8ijmk x1y2z3w4'.split()
    cloud = [f'tests/test_linko_cloud.py::Case::test_{i}' for i in range(12)]
    rows = [flaky.record(SHARE, "AttributeError: 'NoneType' object has no attribute 'size'", 'flaky', '199ed28132', now=now - 90000),
            flaky.record(STALE, 'urllib.error.URLError: <urlopen error [Errno 111] Connection refused>', 'flaky', '97a1ae317f', now=now - 50000)]
    for i, (test, name) in enumerate(zip(cloud, names)):  # the body, then the teardown of the same run
        rows += [flaky.record(test, NO_FILES.format(CLOUD_TMP.format(name, 'keys')), 'flaky', '2a721d8bb7', now=now - 100 + i / 1000),
                 flaky.record(test, NO_FILES.format(CLOUD_TMP.format(name, 'keys')), 'flaky', '2a721d8bb7', now=now - 100 + i / 1000 + .0001)]
    rows += [flaky.record(test, NO_FILES.format('/tmp/x'), 'flaky', '2a721d8bb7', now=now - 99.9) for test in (SHARE, STALE)]
    flaky.append(journal, rows)
    return cloud, [old_todo(db, todos, project, test) for test in [*cloud, SHARE, STALE]]


def test_the_todos_of_one_descriptor_incident_are_removed_and_a_real_repeat_comes_back(client):
    db, todos, project, journal = flaky_project(client)
    now = time.time()
    cloud, made = descriptor_incident(journal, db, todos, project, now)
    idea = todos.save(project, flaky.TITLE + cloud[0], 'an idea', kind='idea')['id']
    db.run('UPDATE todos SET auto=2 WHERE id=?', (idea,))
    own = todos.save(project, flaky.TITLE + cloud[1], 'written by the owner')['id']
    assert len(made) == 14
    assert flaky.sync_todos(db, todos, project, now) == []
    assert {r['id'] for r in db.all('SELECT id FROM todos')} == {idea, own}  # deleted, not archived
    assert flaky.sync_todos(db, todos, project, now) == []
    assert db.one("SELECT COUNT(*) n FROM events WHERE kind='todo.removed'")['n'] == 14
    assert len(flaky.read(journal)) == 28  # the journal keeps everything
    # A later retry of the same commit is another run. The same error again: one To-Do, or one for 3 or more tests.
    flaky.append(journal, [flaky.record(SHARE, "AttributeError: 'NoneType' object has no attribute 'size'", 'flaky', '2a721d8bb7', now=now, run='r2')])
    assert flaky.sync_todos(db, todos, project, now) == [flaky.TITLE + SHARE]
    flaky.append(journal, [flaky.record(test, NO_FILES.format(CLOUD_TMP.format(name, 'keys')), 'flaky', '2a721d8bb7', now=now + 400, run='r3')
                           for test, name in zip(cloud[2:5], ('abcdefgh', 'r4nd0m_x', '11112222'))])
    [title] = flaky.sync_todos(db, todos, project, now + 400)
    assert title.startswith('Fix flaky tests (3) failing with: oserror: [errno #] too many open files')
    assert flaky.sync_todos(db, todos, project, now + 400) == []
    assert [flaky.TITLE + SHARE, title] == [r['title'] for r in db.all("SELECT title FROM todos WHERE auto>0 AND id!=? ORDER BY created_at", (idea,))]


def test_a_repeat_is_the_same_error_in_two_distinct_runs():
    now = time.time()

    def found(*rows):
        return list(flaky.offenders([flaky.record('t', e, 'flaky', c, now=now - ago, run=run) for e, c, ago, run in rows], now))
    assert found(('boom', 'c', 9, 'r1'), ('boom', 'c', 9, 'r1')) == []  # body and teardown
    assert found(('boom', 'c', 9, 'r1'), ('boom', 'c', 8, 'r2')) == ['t']  # a deploy retry of the same commit
    assert found(('boom', 'c', 30, None), ('boom', 'c', 1, None)) == []  # no run id: same commit, same minute
    assert found(('boom', 'c', 300, None), ('boom', 'c', 1, None)) == ['t']
    assert found(('boom', 'c', 30, None), ('boom', 'd', 1, None)) == ['t']
    assert found(('boom', 'c', 300, None), ('boom', 'c', 1, 'r1')) == ['t']
    assert found(('boom', 'c', 300, 'r1'), ('bang', 'c', 1, 'r2')) == []  # two one-offs


def test_signature_blanks_temporary_names_only():
    def same(*errors):
        return len({flaky.signature(e) for e in errors}) == 1
    assert same(*(NO_FILES.format(CLOUD_TMP.format(name, 'keys')) for name in ('eok9qnic', 'qwertyui', '_7hgf6ds')),
                NO_FILES.format('/tmp/linko-deploy-suite-aaaaaaa1/linko-cloud-test-g4sm55bb/keys'))
    assert same('gone: linko-cloud-test-eok9qnic', 'gone: linko-cloud-test-g4sm55bb')
    assert same(*(f"FileNotFoundError: '/{root}/pytest-of-{user}/pytest-{n}/{test}/data/log'" for root, user, n, test in (
        ('tmp', 'a', 1, 'test_one0'), ('var/tmp/x', 'b', 22, 'popen-gw5/test_other_thing0'))))
    assert same("missing '/tmp/tmpab1_xyzq/a'", "missing '/tmp/tmpqwertyui/a'")
    assert same('expected 2a721d8bb7', 'expected 97a1ae317f')
    long = 'OSError: ' + 'x' * 120 + " '/tmp/linko-deploy-suite-{}/" + 'd' * 30 + '/linko-cloud-test-{}'
    assert same(*(flaky.one_line(long.format(a, b)) for a, b in (('g4sm55bb', 'eok9qnic'), ('qwertyui', 'a1b2c3d4'))))
    for one, other in (("No such file: '/tmp/a/keys'", "No such file: '/tmp/a/log'"), ('KeyError: settings', 'KeyError: previews'),
                       ('no such table: user-sessions', 'no such table: user-settings'), ('Connection refused', 'Connection reset'),
                       ("No such file: '/srv/app-settings/x'", "No such file: '/srv/app-previews/x'")):
        assert not same(one, other), (one, other)


@pytest.mark.asyncio
async def test_a_failing_sync_logs_a_warning_and_the_tick_continues(client, monkeypatch, caplog):
    db, todos, project, journal = flaky_project(client)
    scheduler = client[1].state.scheduler
    db.run('UPDATE projects SET path=? WHERE id=?', (str(ROOT), project))
    seen(journal, 't.py::x', 1)

    def broken(*args):
        raise ValueError('bad To-Do')

    class Continued(Exception):
        pass

    def after(self):
        raise Continued
    monkeypatch.setattr(flaky, 'sync_todos', broken)
    monkeypatch.setattr(scheduler, 'flaky_stamp', None, raising=False)
    assert scheduler.flaky_todos() == []
    assert 'flaky To-Do sync failed: bad To-Do' in caplog.text
    caplog.clear()
    scheduler.flaky_stamp = None
    monkeypatch.setattr(Todos, 'reconcile', after)  # what the tick does next
    monkeypatch.setattr(scheduler, 'lock', asyncio.Lock())
    with pytest.raises(Continued):
        await scheduler.tick()


def run_suite(tmp_path, monkeypatch, capsys, parallel_code, rerun_code, journal=True):
    """full_suite.main with fake phases: a script that writes junit XML and exits with the given code."""
    suite = load('full_suite')
    script = ('import sys\nargs=sys.argv\nxml=args[args.index("--junitxml")+1]\n'
              f'rerun="tests/test_a.py::test_bad" in args\ncode={rerun_code} if rerun else {parallel_code}\n'
              f'open(xml,"w").write({XML!r} if code else "<testsuites/>")\n'
              'print("1 failed, 3 passed" if code else "3 passed"); raise SystemExit(code)\n')
    fake = tmp_path / 'fake.py'
    fake.write_text(script)
    empty = [sys.executable, '-c', 'raise SystemExit(5)']
    monkeypatch.setattr(suite, 'phases', lambda args: [('parallel', [sys.executable, str(fake)]), ('serial', empty)])
    monkeypatch.setattr(suite, 'PYTEST', [str(fake)])  # the rerun command: python <fake> -p no:xdist <ids>
    if journal:
        monkeypatch.setenv(flaky.JOURNAL_ENV, str(tmp_path / 'journal.jsonl'))
        monkeypatch.setenv(flaky.COMMIT_ENV, 'abc123')
    code = suite.main([])
    return code, capsys.readouterr().out.splitlines(), flaky.read(tmp_path / 'journal.jsonl')


def test_a_failure_that_passes_on_the_serial_rerun_is_flaky_recorded_and_not_a_failure(tmp_path, monkeypatch, capsys):
    code, out, rows = run_suite(tmp_path, monkeypatch, capsys, parallel_code=1, rerun_code=0)
    assert code == 0 and any(line.startswith('Flaky tests') for line in out)
    assert out[-1].startswith('Full suite passed with 2 flaky test(s) recorded')
    assert len({r['run'] for r in rows}) == 1 and rows[0]['run']  # one id per suite run
    assert sorted((r['test'], r['kind'], r['commit']) for r in rows) == [
        ('tests/test_a.py::test_bad', 'flaky', 'abc123'), ('tests/test_b.py::TestC::test_err[x]', 'flaky', 'abc123')]


def test_a_failure_that_fails_again_on_rerun_is_real_listed_and_fails(tmp_path, monkeypatch, capsys):
    code, out, rows = run_suite(tmp_path, monkeypatch, capsys, parallel_code=1, rerun_code=1)
    assert code == 1 and out[-1].startswith('Full suite failed: parallel phase: 1 failed, 3 passed')
    assert 'Failed tests:' in out and '  tests/test_a.py::test_bad - assert 1 == 2' in out
    assert {r['kind'] for r in rows} == {'real'}


def test_a_green_run_marks_open_real_failures_fixed_and_no_journal_means_no_file(tmp_path, monkeypatch, capsys):
    flaky.append(tmp_path / 'journal.jsonl', [flaky.record('tests/x.py::t', 'e', 'real', 'old', now=1)])
    code, out, rows = run_suite(tmp_path, monkeypatch, capsys, parallel_code=0, rerun_code=0)
    assert code == 0 and [(r['test'], r['kind'], r.get('fix_commit')) for r in rows] == [
        ('tests/x.py::t', 'real', None), ('tests/x.py::t', 'fixed', 'abc123')]
    fresh = tmp_path / 'fresh'
    fresh.mkdir()
    monkeypatch.delenv(flaky.JOURNAL_ENV)
    run_suite(fresh, monkeypatch, capsys, parallel_code=1, rerun_code=1, journal=False)
    assert not (fresh / 'journal.jsonl').exists()


def test_the_deploy_receipt_names_failed_and_flaky_tests():
    deploy = load('deploy')
    noisy = 'lots\nof\noutput\nFailed tests:\n  tests/a.py::t - boom\nFull suite failed: parallel phase: 1 failed, 9 passed'
    assert deploy.suite_report(noisy) == 'Failed tests:\n  tests/a.py::t - boom\nFull suite failed: parallel phase: 1 failed, 9 passed'
    ok = 'x\nFlaky tests (a):\n  tests/a.py::t - boom\nFull suite passed with 1 flaky test(s) recorded'
    assert deploy.suite_report(ok).splitlines()[0].startswith('Flaky tests')
    assert deploy.suite_report('no summary here') == 'no summary here'


def test_instances_have_no_flaky_api(tmp_path):
    source = (ROOT / 'ai_manager' / 'web.py').read_text()
    assert '"/api/flaky", dependencies=[Depends(require_owner), Depends(unrestricted)]' in source
