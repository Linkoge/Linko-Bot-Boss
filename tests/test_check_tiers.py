"""Check policy: light per turn (smoke + related tests), the project's full suite once before merge, per-project override."""

from ai_manager.core import CHECK_POLICIES, Core, related_tests, run_gate
from test_core import make_checked_repo, git


def commit_all(repo):
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")


def test_light_tier_runs_related_tests_but_not_unrelated_failures(tmp_path):
    repo, base = make_checked_repo(tmp_path)
    (repo / "tests" / "test_other.py").write_text("def test_other():\n    assert False\n")
    commit_all(repo)
    base = git(repo, "rev-parse", "HEAD")
    (repo / "widget.py").write_text("X = 1\n")
    (repo / "tests" / "test_widget.py").write_text("from widget import X\n\ndef test_w():\n    assert X == 2\n")
    commit_all(repo)
    assert related_tests(repo, base) == ["tests/test_widget.py"]
    light = run_gate(repo, base)
    assert light["checks"] == ["targeted"]  # test_other (unrelated, failing) is not run
    assert run_gate(repo, base, tier="full")["checks"] == ["full"]


def test_full_tier_catches_unrelated_breakage_and_light_does_not(tmp_path):
    repo, base = make_checked_repo(tmp_path)
    (repo / "tests" / "test_other.py").write_text("def test_other():\n    assert False\n")
    commit_all(repo)
    base = git(repo, "rev-parse", "HEAD")  # the broken test predates the branch: only the full tier sees it
    assert run_gate(repo, base)["ok"]
    full = run_gate(repo, base, tier="full")
    assert not full["ok"] and any("test_other" in f for f in full["failures"])


def test_policy_default_and_override():
    class Db:
        def __init__(self, v):
            self.v = v

        def setting(self, key, default=None):
            assert key == "check_policy:p"
            return self.v if self.v is not None else default

    for value, expect in ((None, "light"), ("full", "full"), ("light-only", "light-only"), ("bogus", "light")):
        core = Core.__new__(Core)
        core.db = Db(value)
        assert core.check_policy("p") == expect
    assert CHECK_POLICIES == ("light", "full", "light-only")


def test_run_tier_passes_tier_only_to_gates_that_accept_it():
    core = Core.__new__(Core)
    seen = []
    core.gate = lambda root, base: seen.append("old") or {"ok": True}
    core.run_tier("r", "b", "full")
    core.gate = lambda root, base, tier="light": seen.append(tier) or {"ok": True}
    core.run_tier("r", "b", "full")
    assert seen == ["old", "full"]


def test_manager_checkout_skips_pre_merge_full_run(tmp_path):
    # the deploy script marks a self-deploying checkout whose deploy already runs the full suite
    import inspect
    from ai_manager import core
    assert "deploy_runs_full_suite" in inspect.getsource(core.Core.deliver)
    assert 'scripts" / "deploy.py"' in inspect.getsource(core.Core.deploy_runs_full_suite)
