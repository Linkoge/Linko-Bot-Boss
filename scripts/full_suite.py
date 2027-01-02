#!/usr/bin/env python3
"""The full backend suite: the one definition the deploy runs (scripts/deploy.py). Contract: README.md "Run and develop".

    python scripts/full_suite.py [pytest selection args...]

Phase 1 runs every test not marked `serial` in parallel (pytest-xdist, WORKERS processes). Each test file stays on one
worker in file order (`--dist loadfile`), because browser modules share one page across their tests. Phase 2 then runs the
`serial` tests one at a time with the host to themselves (tests/conftest.py says why each is serial). Both phases always
run; the exit status is non-zero when either fails, and the last line names the failed phase for the deploy receipt.
A failed phase (parallel or serial) is followed by one serial rerun of only its failed tests: tests that pass then are flaky (recorded,
not failures); any that still fail fail the suite. The failed tests (node id and one-line error) are listed before the last
line. With AI_MANAGER_FLAKY_JOURNAL set (the deploy sets it) each failure is appended to that journal (ai_manager/flaky.py).
Tests that drive a real browser (marked `browser` by tests/conftest.py, ai_manager/browser_tests.py) are NOT part of this
gate: they flake under load and only UI changes can break them, so a worker's checks run the related ones
(ai_manager/core.py). `--all` (or AI_MANAGER_FULL_SUITE=all) runs the complete suite, browser tests included, on demand.
A failure in either phase is rerun once serially; only a test that fails twice blocks (flaky ones are journaled).
Plain `python -m pytest -q` still runs the whole suite in one process, for debugging.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai_manager import flaky, scratch  # noqa: E402

# Tests wait on browsers, services and git about half the time, so 1.5 workers per core keeps the CPUs busy; the cap
# bounds memory (each worker may hold a Chromium and a uvicorn). Measured on the 4-core, 8 GB host: 4 -> 220 s, 6 -> 191 s.
MAX_WORKERS = 6
WORKERS = max(1, min((os.cpu_count() or 1) * 3 // 2, MAX_WORKERS))
PYTEST = ['-m', 'pytest', '-q', '-p', 'no:cacheprovider']
NO_TESTS = 5  # pytest's exit status when a selection collects nothing
# The deploy tests the new commit before it syncs dependencies (only once the service is stopped), so the first deploy
# that adds pytest-xdist runs with a venv without it: phase 1 then runs in one process instead of failing on `-n`.
XDIST = importlib.util.find_spec('xdist') is not None


ALL_FLAG, ALL_ENV = '--all', 'AI_MANAGER_FULL_SUITE'
ROOT = Path(__file__).resolve().parents[1]


def phases(args=(), workers=WORKERS, xdist=XDIST, everything=False):
    """The two pytest invocations; browser tests only with everything=True (the --all flag)."""
    spread = ['-n', str(workers), '--dist', 'loadfile'] if xdist else []
    gate = '' if everything else ' and not browser'
    return [('parallel', [sys.executable, *PYTEST, *spread, '-m', 'not serial' + gate, *args]),
            ('serial', [sys.executable, *PYTEST, '-p', 'no:xdist', '-m', 'serial' + gate, *args])]


def run(name, argv, cwd=None):
    """Stream the phase's output and return (exit status, its last non-empty line)."""
    last = ''
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=cwd) as process:
        for line in process.stdout:
            sys.stdout.write(line)
            last = line.strip() or last
    sys.stdout.flush()
    return (0 if process.returncode == NO_TESTS else process.returncode), last


JUNIT = ['-o', 'junit_family=xunit1']
FAILED, FLAKY = 'Failed tests:', 'Flaky tests (failed in the parallel phase, passed on the serial rerun; recorded):'


def junit(argv, xml):
    return [*argv, '--junitxml', str(xml), *JUNIT]


def read_failures(xml):
    try:
        return flaky.failures(Path(xml).read_text(), repo=ROOT, cwd=os.getcwd())
    except OSError:
        return []


def rerun(items, directory):
    """Run only these failed tests once more, serially. Returns the ones that still fail, or None if that run reported nothing."""
    xml = Path(directory) / 'rerun.xml'
    argv = [sys.executable, *PYTEST, '-p', 'no:xdist', *[node for node, _ in items]]
    print('Rerunning ' + str(len(items)) + ' failed test(s) serially, once', flush=True)
    code, _ = run('rerun', junit(argv, xml), cwd=ROOT)  # node ids are relative to the repository, whatever the caller's cwd
    if not code:
        return []
    return read_failures(xml) or None


def main(args):
    args = list(args)
    everything = ALL_FLAG in args or os.environ.get(ALL_ENV, '').lower() in ('1', 'all', 'true')
    args = [a for a in args if a != ALL_FLAG]
    scratch.apply()  # pytest and its children keep temp files on the normal disk, not /tmp
    failed, real, flaked = [], [], []
    journal, commit = flaky.path_of(), os.environ.get(flaky.COMMIT_ENV, '')
    if not XDIST:
        print('pytest-xdist is not installed in this environment; the parallel phase runs in one process', flush=True)
    if not everything:
        print('Browser tests are not part of this gate (run with --all for the complete suite)', flush=True)
    with tempfile.TemporaryDirectory(prefix='full-suite-') as directory:
        for name, argv in (phases(args, everything=True) if everything else phases(args)):
            xml = Path(directory) / (name + '.xml')
            code, last = run(name, junit(argv, xml))
            if not code:
                continue
            items = read_failures(xml)
            if items:  # either phase: only a test that fails twice blocks
                still = rerun(items, directory)
                maybe, hard = flaky.decide(items, still)
                flaked += maybe
                if not hard and still is not None:
                    continue  # every failure passed on the serial rerun: recorded as flaky, not a failure
                items = hard
                last += f' ({len(hard)} still failing on the serial rerun)' if still is not None else ' (the rerun reported nothing)'
            real += items
            failed.append(f'{name} phase: {last}')
        this = flaky.new_run()
        flaky.append(journal, [flaky.record(n, e, 'flaky', commit, run=this) for n, e in flaked]
                     + [flaky.record(n, e, 'real', commit, run=this) for n, e in real])
    if flaked:
        print('\n'.join([FLAKY, *flaky.failure_lines(flaked)]))
    if real:
        print('\n'.join([FAILED, *flaky.failure_lines(real)]))
    if failed:
        print('Full suite failed: ' + '; '.join(failed))
    elif flaked:
        print(f'Full suite passed with {len(flaked)} flaky test(s) recorded (they passed on the serial rerun)')
    if not failed and not args:
        flaky.mark_fixed(journal, commit)  # a complete green run: earlier real failures are fixed by this commit
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
