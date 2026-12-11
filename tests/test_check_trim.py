"""Check-gate trimming: docs-only branches run no suites, and a deploy that runs the full suite replaces the pre-merge run."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_manager import core as core_module
from ai_manager.core import Core, docs_only, git, run_gate

pytestmark = pytest.mark.smoke


def make_repo(tmp_path):
    repo = tmp_path / "r"
    (repo / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "tests" / "conftest.py").write_text("def pytest_configure(config):\n    config.addinivalue_line('markers', 'smoke: s')\n")
    (repo / "tests" / "test_smoke.py").write_text("import pytest\n\n@pytest.mark.smoke\ndef test_ok():\n    assert False\n")  # fails if run
    (repo / "mod.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def test_docs_only_branch_skips_suites(tmp_path):
    repo, base = make_repo(tmp_path)
    (repo / "README.md").write_text("hi\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.png.txt").write_text("x\n")
    assert docs_only(repo, base)
    assert run_gate(repo, base)["ok"] and run_gate(repo, base, "full")["ok"]  # the failing smoke test never ran


def test_docs_only_branch_still_fails_on_key_shaped_literal(tmp_path):
    repo, base = make_repo(tmp_path)
    (repo / "README.md").write_text("token " + "ghp_" + "a1B2" * 9 + "\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "doc")
    result = run_gate(repo, base)
    assert not result["ok"] and result["checks"] == ["secrets"]


def test_one_code_file_restores_the_normal_path(tmp_path):
    repo, base = make_repo(tmp_path)
    (repo / "README.md").write_text("hi\n")
    (repo / "mod.py").write_text("x = 2\n")
    assert not docs_only(repo, base)
    assert run_gate(repo, base)["checks"] == ["smoke"]
    (repo / "mod.py").write_text("x = 1\n")
    (repo / "tests" / "test_new.py").write_text("def test_n():\n    assert False\n")  # a test file is not documentation
    assert not docs_only(repo, base) and "targeted" in run_gate(repo, base)["checks"]


def deploy_core(setup, shared):
    pipeline = SimpleNamespace(setup=lambda project_id: setup)
    return Core.deploy_runs_full_suite(SimpleNamespace(pipeline=pipeline), "p", shared)


def test_deploy_declaring_the_full_suite_skips_the_pre_merge_run(tmp_path):
    base = {"deploy_command": ["d"], "backup_command": ["b"], "health_command": ["h"], "rollback_command": ["r"]}
    assert deploy_core({**base, "runs_full_suite": True}, tmp_path)
    assert not deploy_core(base, tmp_path)  # no declaration: the pre-merge full suite still runs
    assert not deploy_core(None, tmp_path)  # no saved deploy setup
    assert not deploy_core({**base, "runs_full_suite": "yes"}, tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "deploy.py").write_text("")
    assert deploy_core({"runtime": {}}, tmp_path)  # the manager's own installation
    assert not deploy_core({"runtime": {}}, tmp_path / "other")


def test_setup_schema_accepts_only_a_boolean_declaration():
    from ai_manager.deploy_setup import validate_setup
    base = {"deploy_command": ["d"], "backup_command": ["b"], "health_command": ["h"], "rollback_command": ["r"]}
    assert validate_setup({**base, "runs_full_suite": True})["runs_full_suite"] is True
    with pytest.raises(ValueError):
        validate_setup({**base, "runs_full_suite": 1})
