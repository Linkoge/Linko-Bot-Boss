"""Failed-test bookkeeping for the deploy's full suite. Standard library only (scripts/full_suite.py and scripts/deploy.py use it).

* `failures(xml)` reads pytest's junitxml (`-o junit_family=xunit1`) into [(node id, one-line error)].
* `decide(first, rerun)` is the rerun decision: tests that fail again on the serial rerun are real, the others flaky.
* The journal (<data dir>/flaky-journal.jsonl, never in the repository) is append-only JSON lines: one record per
  failure {time, commit, run, test, error, kind: flaky|real} (`run`: one id per suite run), and later {time, test, kind: 'fixed', fix_commit} lines.
* `sync_todos` turns a test flaky with the same error signature in REPEAT suite runs within DAYS days into one ready To-Do "Fix flaky test <id>";
  GROUP+ such tests sharing an error signature become one grouped To-Do; a later 'fixed' record archives them.
  An open automatic To-Do below that threshold that nobody used is removed (`remove_unrepeated`).
"""
import json
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

JOURNAL_NAME = 'flaky-journal.jsonl'
JOURNAL_ENV = 'AI_MANAGER_FLAKY_JOURNAL'  # set by the deploy for the suite it runs; unset = no journal (plain dev runs)
COMMIT_ENV = 'AI_MANAGER_FLAKY_COMMIT'
REPEAT, DAYS, GROUP = 2, 14, 3  # a one-off pass-on-rerun is only journaled: a To-Do for each one filled the owner's list
TITLE = 'Fix flaky test '
ERROR_LENGTH = 200
RUN_GAP = 60  # seconds; a run writes all its records at once, and a full suite takes minutes


def one_line(text):
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    return (lines[0] if lines else 'failed')[:ERROR_LENGTH]


def repo_path(path, root, cwd=None):
    """pytest's junit `file` is relative to the invocation directory, not the rootdir, and may reach the repository
    through another path (`../../../codex/projects/X/tests/t.py` when it is a bind mount or symlink): a node id built
    from it is not found by the serial rerun ("the rerun reported nothing"). Returns the path relative to `root`:
    the file where the invocation directory says, else its longest suffix that exists under `root`; else unchanged."""
    if not root or not path:
        return path
    root = Path(root).resolve()
    candidate = Path(path)
    full = candidate if candidate.is_absolute() else Path(os.path.normpath(Path(cwd or os.getcwd()) / candidate))
    try:
        if full.is_file():
            return full.resolve().relative_to(root).as_posix()
    except (ValueError, OSError):
        pass
    parts = [p for p in candidate.parts if p not in ('..', '.', '/')]
    for start in range(len(parts)):
        if (root.joinpath(*parts[start:])).is_file():
            return '/'.join(parts[start:])
    return path


def failures(xml_text, repo=None, cwd=None):
    """[(node id, one-line error)] of every failed or errored test case; [] for unreadable or empty XML.
    With `repo` (the repository) the node ids are made relative to it (see repo_path)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    found = []
    for case in root.iter('testcase'):
        bad = case.find('failure')
        bad = case.find('error') if bad is None else bad
        if bad is None:
            continue
        path, name, classname = case.get('file') or '', case.get('name') or '', case.get('classname') or ''
        path = repo_path(path, repo, cwd)
        if path:
            module = path[:-3].replace('/', '.') if path.endswith('.py') else path
            rest = classname[len(module):].strip('.') if classname.startswith(module) else ''
            node = path + '::' + (rest.replace('.', '::') + '::' if rest else '') + name
        else:
            node = classname + '::' + name
        found.append((node, one_line(bad.get('message') or bad.text)))
    return found


def failure_lines(items, indent='  '):
    return [f'{indent}{node} - {error}' for node, error in items]


def decide(first, rerun):
    """first: the failed [(id, error)] of the parallel phase; rerun: the ones still failing after the serial rerun
    (None when the rerun itself crashed without a report: then nothing is proven flaky). -> (flaky, real) lists."""
    still = dict(rerun) if rerun is not None else dict(first)
    real = [(node, still[node]) for node, _ in first if node in still]
    flaky = [(node, error) for node, error in first if node not in still]
    return flaky, real


def path_of(environ=None):
    value = (os.environ if environ is None else environ).get(JOURNAL_ENV)
    return Path(value) if value else None


def append(path, records):
    if not path or not records:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('a') as stream:
        for record in records:
            stream.write(json.dumps(record, sort_keys=True) + '\n')
    os.chmod(path, 0o600)


def new_run():
    return uuid.uuid4().hex


def record(test, error, kind, commit='', now=None, run=None):
    """`run` identifies the suite run: a test can fail more than once in one (its body and its teardown)."""
    return {'time': now if now is not None else time.time(), 'commit': commit, 'test': test, 'error': error, 'kind': kind,
            **({'run': run} if run else {})}


def read(path):
    out = []
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, TypeError):
        return out
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get('test') and value.get('kind'):
            out.append(value)
    return out


def unfixed_real(records):
    """Tests whose latest record is a real failure with no later fix."""
    state = {}
    for item in sorted(records, key=lambda r: r.get('time', 0)):
        state[item['test']] = item['kind']
    return sorted(test for test, kind in state.items() if kind == 'real')


def mark_fixed(path, commit, now=None):
    """A complete green run at `commit`: every real failure still open was fixed by it."""
    now = now if now is not None else time.time()
    append(path, [{'time': now, 'test': test, 'kind': 'fixed', 'fix_commit': commit} for test in unfixed_real(read(path))])


def top(records, limit=5):
    """The most often flaky tests: [{test, count, last_seen}], most first, ties by latest."""
    seen = {}
    for item in records:
        if item['kind'] == 'flaky':
            entry = seen.setdefault(item['test'], {'test': item['test'], 'count': 0, 'last_seen': 0})
            entry['count'] += 1
            entry['last_seen'] = max(entry['last_seen'], item.get('time', 0))
    return sorted(seen.values(), key=lambda e: (-e['count'], -e['last_seen'], e['test']))[:limit]


def runs(items):
    """These records grouped by the suite run that wrote them, oldest first. A record without a `run` id (written before
    there was one) belongs to the same run as the previous one of its commit at most RUN_GAP seconds earlier."""
    found, latest = {}, {}
    for item in sorted(items, key=lambda r: r.get('time', 0)):
        key, at = item.get('run'), item.get('time', 0)
        if not key:
            commit = item.get('commit', '')
            key, before = latest.get(commit, (None, 0))
            if key is None or at - before > RUN_GAP:
                key = (commit, at)
            latest[commit] = key, at
        found.setdefault(key, []).append(item)
    return list(found.values())


def repeats(items):
    """The flaky records of one test that repeat: those sharing one error signature in REPEAT suite runs within DAYS days
    of each other (the latest such signature), else []. Different errors are different problems and never add up."""
    alike, best = {}, []
    for item in items:
        if item['kind'] == 'flaky':
            alike.setdefault(signature(item.get('error')), []).append(item)
    for same in alike.values():
        times = [run[0].get('time', 0) for run in runs(same)]
        if any(last - first <= DAYS * 86400 for first, last in zip(times, times[REPEAT - 1:])):
            best = max(best, same, key=lambda found: max((i.get('time', 0) for i in found), default=0))
    return best


def by_test(records, since):
    grouped = {}
    for item in records:
        if item.get('time', 0) >= since:
            grouped.setdefault(item['test'], []).append(item)
    return grouped


def offenders(records, now=None):
    """{test: its repeating flaky records (see repeats)} over the last DAYS days."""
    recent = by_test(records, (now if now is not None else time.time()) - DAYS * 86400)
    return {test: found for test, items in recent.items() if (found := repeats(items))}


def details(test, items):
    found = runs(items)
    rows = '\n'.join(time.strftime('- %Y-%m-%d %H:%M UTC', time.gmtime(i['time'])) + f" commit {i.get('commit', '')[:10] or '?'}: {i.get('error', '')}"
                     for i in (run[0] for run in found))
    return (f'The deploy suite reran `{test}` serially after it failed in the parallel phase and it passed, '
            f'with the same error in {len(found)} suite runs in {DAYS} days. Find why it is order- or load-dependent and '
            f'make it deterministic (see AGENTS.md "Known pitfalls"). Do not weaken or skip it.\n\nRecords:\n{rows}')


# Parts of an error that differ between runs or tests although the failure is the same (matched in lower case).
PATH = r"""[^\s'":,()]"""
PYTEST_DIR = re.compile(rf"/(?:{PATH}*/)?pytest-of-[^/\s]+/pytest-\d+(?:/popen-gw\d+)?(?:/[\w.-]*\d(?=/|(?!{PATH})))?")
TEMP_ROOT = re.compile(rf"/(?:{PATH}*/)?(?:linko-tmp|tmp|temp)/")
# tempfile's names: a prefix and 8 random characters. Without a digit (1 in 16) they look like a word, so those count only
# as a directory inside a temporary one.
RANDOM_NAME = re.compile(r'(?<=-)(?=[a-z_]*\d)[a-z0-9_]{8}(?![\w-])|\btmp[a-z0-9_]{8}\b')
RANDOM_DIR = re.compile(r'(?<=-)[a-z_]{8}(?=/)')
NUMBER = re.compile(r'0x[0-9a-f]+|\b(?=[a-f]*\d)[0-9a-f]{7,}\b|\d+')


def signature(error):
    """The error with temporary paths, random names, numbers and hex ids blanked, so that failing the same way gives one
    signature in every run and every test."""
    text = (error or '').lower()
    if len(text) >= ERROR_LENGTH:
        text = re.sub(r'(?<=/)[^/\s]*$', '', text)  # a name cut in half by one_line
    text = TEMP_ROOT.sub('<tmp>/', PYTEST_DIR.sub('<tmp>', text))
    text = re.sub(rf'<tmp>{PATH}*', lambda path: RANDOM_DIR.sub('#', path[0]), RANDOM_NAME.sub('#', text))
    return NUMBER.sub('#', text).strip()[:120]


def group_details(sig, tests, offending):
    rows = '\n'.join(f'- `{test}`' for test in tests)
    last = max((i for test in tests for i in offending[test]), key=lambda r: r['time'])
    return (f'{len(tests)} tests were flaky (failed in the parallel phase, passed on the serial rerun) with the same '
            f'error signature, which points at one shared cause (a fixture, helper or the load) rather than {len(tests)} '
            f'separate bugs. Find it and fix it once; do not weaken or skip the tests (see AGENTS.md "Known pitfalls").\n\n'
            f'Signature: {sig}\nLatest error: {last.get("error", "")}\n\nTests:\n{rows}')


def named_tests(row):
    """The tests a "Fix flaky test(s)" To-Do is about."""
    tests = set(re.findall(r'`([^`\n]+::[^`\n]+)`', row['details']))
    if row['title'].startswith(TITLE):
        tests.add(row['title'][len(TITLE):])
    return tests


def covered_tests(db, project_id):
    """Every test already named by a "Fix flaky test(s)" To-Do of the project, archived ones included."""
    seen = set()
    for row in db.all("SELECT title,details FROM todos WHERE project_id=? AND title LIKE 'Fix flaky test%'", (project_id,)):
        seen |= named_tests(row)
    return seen


def archive_fixed(db, project_id, records):
    """Auto-archive open flaky To-Dos whose every test has a 'fixed' record newer than the To-Do."""
    fixed = {}
    for item in records:
        if item['kind'] == 'fixed':
            fixed[item['test']] = max(fixed.get(item['test'], 0), item.get('time', 0))
    done = []
    for row in db.all("SELECT id,title,details,created_at FROM todos WHERE project_id=? AND archived_at IS NULL "
                      "AND title LIKE 'Fix flaky test%'", (project_id,)):
        tests = named_tests(row)
        if tests and all(fixed.get(test, 0) > row['created_at'] for test in tests):
            now = time.time()
            db.run('UPDATE todos SET archived_at=?,updated_at=?,task_id=NULL WHERE id=?', (now, now, row['id']))
            done.append(row['title'])
    return done


def remove_unrepeated(db, project_id, records):
    """Delete open automatic flaky To-Dos none of whose tests ever met the threshold (see repeats), if nobody used them.

    Judged from DAYS days before the To-Do was created, so a justified one does not expire as time passes. Used means
    edited (updated_at moved; starting one does that too) or ever linked to a task. The row is deleted, not archived:
    archived To-Dos cover their tests for good, and a removed one must come back if its test is flaky again."""
    if not records:
        return  # a missing or unreadable journal proves nothing
    unused = ("archived_at IS NULL AND task_id IS NULL AND last_task_id IS NULL AND source_task_id IS NULL "
              "AND auto>0 AND kind='ready' AND updated_at=created_at")
    for row in db.all(f"SELECT id,title,details,created_at FROM todos WHERE project_id=? AND {unused} "
                      "AND title LIKE 'Fix flaky test%'", (project_id,)):
        judged = by_test(records, row['created_at'] - DAYS * 86400)
        if any(repeats(judged.get(test, [])) for test in named_tests(row)):
            continue
        with db.transaction() as conn:
            if conn.execute(f"DELETE FROM todos WHERE id=? AND {unused}", (row['id'],)).rowcount:
                db.event(conn, 'todo.removed', {'todo_id': row['id'], 'title': row['title']}, project_id)


def sync_todos(db, todos, project_id, now=None):
    """Create the missing flaky-test To-Dos, archive fixed ones, remove unused one-off ones; returns the new titles.

    A test is covered once (archived ones count). GROUP+ uncovered tests sharing an error signature become ONE
    grouped To-Do; the others get "Fix flaky test <id>" each. New ones are marked auto=1 for the manager's context."""
    records = read(Path(db.path).parent / JOURNAL_NAME)
    archive_fixed(db, project_id, records)
    remove_unrepeated(db, project_id, records)
    covered = covered_tests(db, project_id)
    offending = {test: items for test, items in offenders(records, now).items() if test not in covered}
    groups = {}
    for test, items in offending.items():
        groups.setdefault(signature(max(items, key=lambda r: r['time']).get('error')), []).append(test)
    made, singles = [], []
    for sig, tests in sorted(groups.items()):
        if len(tests) >= GROUP:
            tests.sort()
            title = f'Fix flaky tests ({len(tests)}) failing with: {sig}'[:200]
            entry = todos.save(project_id, title, group_details(sig, tests, offending)[:24000], kind='ready')
            db.run('UPDATE todos SET auto=1 WHERE id=?', (entry['id'],))
            made.append(title)
        else:
            singles += tests
    for test in sorted(singles):
        title = (TITLE + test)[:200]
        if db.one('SELECT 1 FROM todos WHERE project_id=? AND title=?', (project_id, title)):
            continue
        entry = todos.save(project_id, title, details(test, offending[test])[:24000], kind='ready')
        db.run('UPDATE todos SET auto=1 WHERE id=?', (entry['id'],))
        made.append(title)
    return made
