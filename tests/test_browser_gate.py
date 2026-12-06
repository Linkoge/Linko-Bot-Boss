"""Browser tests are gated by UI changes: none without a front-end change, only the related files with one."""
import json

from test_check_tiers import commit_all
from test_core import git, make_checked_repo

from ai_manager import browser_tests
from ai_manager.core import related_browser_tests, related_tests, run_gate

FAIL = "def test_page():\n    assert False\n"


def test_browser_test_files_are_found_by_name_or_import(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "test_x_browser.py").write_text("x = 1\n")
    (tmp_path / "test_y.py").write_text("def f():\n    from playwright.sync_api import sync_playwright\n")
    (tmp_path / "test_z.py").write_text("# about playwright\n")
    found = [n for n in ("a.py", "test_x_browser.py", "test_y.py", "test_z.py") if browser_tests.is_browser_test(tmp_path / n)]
    assert found == ["test_x_browser.py", "test_y.py"]


def test_front_end_files_are_recognised_and_tests_and_vendored_code_are_not():
    ui = ["ai_manager/static/app.js", "web/index.html", "src/App.tsx", "static/style.css", "templates/page.html"]
    other = ["core.py", "tests/helper.js", "static/vendor/lib.js", "node_modules/x/y.js", "README.md", "data/logo.svg"]
    assert all(browser_tests.is_ui_file(p) for p in ui) and not any(browser_tests.is_ui_file(p) for p in other)


def make_project(tmp_path):
    repo, base = make_checked_repo(tmp_path)
    (repo / "static").mkdir()
    for name in ("test_office_chats_browser.py", "test_other_browser.py", "test_menu_browser.py"):
        (repo / "tests" / name).write_text(FAIL)
    (repo / "static" / "office-chats.js").write_text("a\n")
    (repo / "static" / "style.css").write_text("a\n")
    (repo / "tests" / "browser_map.json").write_text(json.dumps({"static/style.css": ["tests/test_menu_browser.py"]}))
    commit_all(repo)
    return repo, git(repo, "rev-parse", "HEAD")


def test_no_ui_change_means_no_browser_tests(tmp_path):
    repo, base = make_project(tmp_path)
    (repo / "logic.py").write_text("X = 1\n")
    commit_all(repo)
    assert related_browser_tests(repo, base) == []
    assert run_gate(repo, base)["ok"] and run_gate(repo, base, tier="full")["ok"]  # failing browser tests never ran


def test_a_ui_change_runs_only_the_related_browser_files(tmp_path):
    repo, base = make_project(tmp_path)
    (repo / "static" / "office-chats.js").write_text("b\n")
    commit_all(repo)
    assert related_browser_tests(repo, base) == ["tests/test_office_chats_browser.py"]  # named for the file, not all three
    result = run_gate(repo, base)
    assert result["checks"] == ["browser"] and result["count"] == 1 and "test_office_chats_browser" in result["failures"][0]
    assert run_gate(repo, base, tier="full")["checks"] == ["browser"]  # the full tier skips browser files, this still runs
    (repo / "static" / "style.css").write_text("b\n")
    commit_all(repo)
    assert related_browser_tests(repo, base) == ["tests/test_menu_browser.py", "tests/test_office_chats_browser.py"]  # the map


def test_a_changed_browser_test_runs_even_without_a_ui_change_and_is_not_a_targeted_test(tmp_path):
    repo, base = make_project(tmp_path)
    (repo / "tests" / "test_other_browser.py").write_text(FAIL + "\n")
    commit_all(repo)
    assert related_tests(repo, base) == [] and related_browser_tests(repo, base) == ["tests/test_other_browser.py"]
