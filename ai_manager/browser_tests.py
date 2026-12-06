"""Which tests drive a real browser, and which of them a change to front-end files can affect. Standard library only
(tests/conftest.py, scripts/full_suite.py and the worker checks in ai_manager/core.py use it).

* `is_browser_test(path)`: a test file named `*_browser.py`, or one that imports Playwright/Selenium. tests/conftest.py
  marks every test in such a file `browser`; the deploy gate (scripts/full_suite.py) leaves them out unless asked for all.
* `is_ui_file(path)`: a front-end file (HTML/CSS/JS/TS/templates/static assets), never a test file.
* `related_browser_tests(root, changed)`: only when `changed` contains a UI file, the browser test files worth running:
  those the branch changed itself, those named for a changed UI file (`static/office-chats.js` -> `test_office_chats*_browser.py`),
  those that mention the file's name, and the ones the project lists for it in `tests/browser_map.json`
  ({"glob of a changed path": ["tests/test_x_browser.py", ...]}). Never every browser test; no UI change, none at all.
"""
import fnmatch
import json
import re
from pathlib import Path

BROWSER_NAME = re.compile(r'(^|/)test_[^/]*_browser\.py$|(^|/)[^/]*_browser_test\.py$')
BROWSER_IMPORT = re.compile(r'^\s*(?:from|import)\s+(?:playwright|selenium)\b', re.M)
TEST_FILE = re.compile(r'(^|/)(test_[^/]*|[^/]*_test)\.py$|(^|/)(tests?|__tests__)/')
UI_SUFFIXES = {'.html', '.htm', '.css', '.scss', '.sass', '.less', '.js', '.mjs', '.jsx', '.ts', '.tsx', '.vue', '.svelte',
               '.webmanifest', '.svg'}
UI_DIRECTORIES = {'static', 'templates', 'frontend', 'public', 'web', 'ui'}
SKIPPED_DIRECTORIES = {'node_modules', 'vendor', '.venv', 'dist', 'build'}
MAP_FILE = 'tests/browser_map.json'
MAX_RELATED = 8  # a safety bound: a changed file that matches this many browser tests is not "related" to them all


def is_browser_test(path, text=None):
    """True for a Python test file that drives a browser. `text` is its source when already read."""
    path = Path(path)
    if path.suffix != '.py':
        return False
    if BROWSER_NAME.search(path.as_posix()):
        return True
    if text is None:
        try:
            text = path.read_text(errors='replace')
        except OSError:
            return False
    return bool(BROWSER_IMPORT.search(text))


def is_ui_file(path):
    """A front-end file changed by a branch (tests and vendored/build folders excluded)."""
    parts = Path(path).parts
    if TEST_FILE.search(Path(path).as_posix()) or SKIPPED_DIRECTORIES & set(parts):
        return False
    return Path(path).suffix.lower() in UI_SUFFIXES and (Path(path).suffix.lower() != '.svg' or bool(UI_DIRECTORIES & set(parts)))


def ui_changed(changed):
    return any(is_ui_file(p) for p in changed)


def browser_test_files(root):
    root = Path(root)
    found = []
    for directory in ('tests', 'test'):
        base = root / directory
        if base.is_dir():
            found += [p for p in sorted(base.rglob('*.py')) if TEST_FILE.search(p.relative_to(root).as_posix()) and is_browser_test(p)]
    return [p.relative_to(root).as_posix() for p in found]


def _words(name):
    return re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')


def mapped(root, changed):
    """Browser tests the project itself lists in tests/browser_map.json for the changed files."""
    try:
        table = json.loads((Path(root) / MAP_FILE).read_text())
    except (OSError, ValueError):
        return set()
    if not isinstance(table, dict):
        return set()
    out = set()
    for pattern, tests in table.items():
        if isinstance(tests, list) and any(fnmatch.fnmatch(p, str(pattern)) for p in changed):
            out |= {t for t in tests if isinstance(t, str) and (Path(root) / t).is_file()}
    return out


def related_browser_tests(root, changed, own=()):
    """Browser test files to run for `changed` (repo-relative paths); [] when no front-end file changed.

    `own` are the test files the branch added or changed: a changed browser test always runs."""
    root = Path(root)
    changed = [p for p in changed]
    own_browser = {p for p in own if is_browser_test(root / p)}
    if not ui_changed(changed):
        return sorted(own_browser)  # a browser test the branch itself edited still runs; nothing else does
    ui = [p for p in changed if is_ui_file(p)]
    stems = {_words(Path(p).stem) for p in ui} - {''}
    names = {Path(p).name for p in ui}
    chosen = set(own_browser) | mapped(root, ui)
    for test in browser_test_files(root):
        label = _words(Path(test).stem.removeprefix('test_').removesuffix('_browser'))
        if any(label == s or label.startswith(s + '_') or s.startswith(label + '_') for s in stems if s):
            chosen.add(test)
            continue
        text = (root / test).read_text(errors='replace')
        if any(name in text for name in names):
            chosen.add(test)
    extra = sorted(chosen - own_browser)
    if len(extra) > MAX_RELATED:
        extra = sorted(mapped(root, ui))[:MAX_RELATED] or extra[:MAX_RELATED]
    return sorted(own_browser | set(extra))
