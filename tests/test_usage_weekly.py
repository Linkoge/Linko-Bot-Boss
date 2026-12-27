"""The weekly allowance of both providers beside the usage recorded in the same window."""

import json

import pytest
from test_usage_minutes import MAIN, config_for, no_prices, remote_pull, turn
from test_usage_sync import PROVIDER_DOCS

from ai_manager import usage_sync, usage_weekly
from ai_manager.account_usage import AccountUsage
from ai_manager.db import Database
from ai_manager.usage_base import epoch

NOW = epoch(202612311200)
RESET = epoch(202701051200)  # the window began on 29 December at 12:00
START = epoch(202612291200)


class Backend:
    pass


def account(provider, percent, observed=NOW - 120, reset=RESET, now=NOW):
    """The account view the web app reads, including details that must never leave it."""
    reader = AccountUsage(Backend(), clock=lambda: now, provider=provider)
    reader.update({"observedAt": observed, "rateLimitsByLimitId": {provider: {
        "limitName": "PRIVATE LIMIT", "planType": "PRIVATE PLAN", "credits": {"balance": "PRIVATE BALANCE"},
        "primary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": now + 60},
        "secondary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": reset}}}})
    return reader.view()


def records(path, *, scale=1):
    db = Database(path / "manager.sqlite3")
    turn(db, "earlier", 202612291100, [(202612291159, 9_000_000)])  # the last minute before the window
    turn(db, "codex", 202612291155, [(202612291200, 400_000 * scale), (202612301200, 1_000_000 * scale)])
    turn(db, "claude", 202612301300, [(202612301305, 50_000 * scale)], model="claude-haiku-5-5")
    turn(db, "after", 202612311159, [(202612311159, 7_000_000)], 202612311200)  # later than the reading
    return db


def codes(provider):
    return [reason["code"] for reason in provider["estimate"]["reasons"]]


def read(path, views, now=NOW, config=MAIN, combined=False):
    return usage_sync.weekly(path, config, views, combined=combined, now=now)["providers"]


def test_both_providers_pair_the_window_usage_with_the_percentage_of_all_installations(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    records(main)
    records(vm, scale=3)
    config = config_for(vm)
    usage_sync.cycle(main, config, pull=remote_pull(vm, now=NOW), fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    views = {"codex": account("codex", 20), "claude": account("claude", 50)}
    answer = usage_sync.weekly(main, config, views, combined=True, now=NOW)
    assert answer["scope"] == "combined"
    assert "outside Bot Boss" in answer["notice"] and "different account" in answer["notice"]
    openai, claude = answer["providers"]["openai"], answer["providers"]["anthropic"]
    assert {key: openai[key] for key in ("state", "used_percent", "resets_at", "window_start", "window_minutes",
                                         "observed_at", "age_seconds")} == {
        "state": "available", "used_percent": 20, "resets_at": RESET, "window_start": START, "window_minutes": 10080,
        "observed_at": NOW - 120, "age_seconds": 120}
    assert openai["recorded"]["tokens"] == 4_000_000 + 4
    assert openai["recorded"]["fresh_input"] == 4_000_000
    assert (openai["recorded"]["from"], openai["recorded"]["to"]) == (START, NOW - 120)
    assert openai["estimate"]["status"] == "ok" and openai["estimate"]["reasons"] == []
    assert openai["estimate"]["tokens"] == 5 * 4_000_004
    assert openai["recorded"]["usd"] == pytest.approx(10 + 4 * 9e-6)
    assert openai["estimate"]["usd"] == pytest.approx(5 * openai["recorded"]["usd"])
    assert (openai["estimate"]["reading_at"], openai["estimate"]["reading_percent"]) == (NOW - 120, 20)
    # Each Claude turn was one request, so 50,000 tokens take the first price tier and 150,000 the second.
    assert claude["recorded"]["tokens"] == 200_002 and claude["estimate"]["tokens"] == 400_004
    assert claude["estimate"]["usd"] == pytest.approx(2 * (.05 * .1 + .15 * .5 + (.5 + 2.5) / 1e6))
    # One installation alone counts its own usage and says so.
    alone = read(main, views)
    assert alone["openai"]["recorded"]["tokens"] == 1_000_002
    assert codes(alone["openai"]) == ["this_installation_only"] and alone["openai"]["estimate"]["status"] == "rough"


def test_nothing_about_the_account_is_kept_or_returned(tmp_path):
    records(tmp_path)
    views = {"codex": account("codex", 20), "claude": account("claude", 50)}
    answer = usage_sync.weekly(tmp_path, MAIN, views, combined=False, now=NOW)
    saved = (tmp_path / "usage" / usage_weekly.NAME).read_text()
    assert "PRIVATE" not in json.dumps(answer) + saved
    assert json.loads(saved) == {provider: [{"used_percent": percent, "resets_at": RESET, "observed_at": NOW - 120}]
                                 for provider, percent in (("openai", 20), ("anthropic", 50))}


def test_an_inactive_provider_keeps_its_last_known_reading_with_its_age(tmp_path):
    records(tmp_path)
    read(tmp_path, {"codex": account("codex", 20), "claude": account("claude", 50)})
    later = NOW + 7200
    providers = read(tmp_path, {"codex": account("codex", 21, later - 60, now=later)}, later)
    claude = providers["anthropic"]
    assert (claude["state"], claude["used_percent"], claude["age_seconds"]) == ("last_known", 50, 7320)
    assert claude["estimate"]["status"] == "rough" and "stale_reading" in codes(claude)
    assert providers["openai"]["state"] == "available" and providers["openai"]["used_percent"] == 21
    # After its reset the old percentage belongs to a finished window.
    ended = read(tmp_path, {}, RESET + 60)["anthropic"]
    assert "window_ended" in codes(ended) and ended["estimate"]["status"] == "rough"
    # A damaged file forgets the readings and nothing else.
    (tmp_path / "usage" / usage_weekly.NAME).write_text("[1")
    empty = read(tmp_path, {})["anthropic"]
    assert (empty["state"], empty["used_percent"], empty["recorded"]) == ("unavailable", None, None)
    assert codes(empty) == ["no_reading"] and empty["estimate"]["status"] == "unavailable"


@pytest.mark.parametrize("percent, reset, now, status, code", [
    (0, RESET, NOW, "unavailable", "percent_too_low"),
    (0.4, RESET, NOW, "unavailable", "percent_too_low"),
    (3, RESET, NOW, "rough", "percent_low"),
    (20, epoch(202701030000) - 60, NOW, "unavailable", "before_statistics"),
    (20, None, NOW, "unavailable", "no_reset_time"),
    (20, epoch(202701071150), NOW, "unavailable", "nothing_recorded"),
    (20, RESET, NOW + 3600, "rough", "stale_reading"),
])
def test_unusable_and_rough_readings_say_why(tmp_path, percent, reset, now, status, code):
    records(tmp_path)
    view = account("codex", percent, NOW - 120, reset, now)
    found = read(tmp_path, {"codex": view}, now)["openai"]
    assert found["estimate"]["status"] == status and code in codes(found)
    assert found["used_percent"] == percent
    assert (found["estimate"]["tokens"] is None) == (status == "unavailable")
    assert all(reason["text"] for reason in found["estimate"]["reasons"])


def test_a_window_from_the_first_statistics_minute_is_usable(tmp_path):
    turn(Database(tmp_path / "manager.sqlite3"), "first", 202612270000, [(202612270000, 100)], 202612270001)
    now = epoch(202612281200)
    found = read(tmp_path, {"codex": account("codex", 10, now - 60, epoch(202701030000), now)}, now)["openai"]
    assert found["window_start"] == epoch(202612270000) and found["recorded"]["tokens"] == 101
    assert found["estimate"]["tokens"] == 1010


def test_the_estimate_uses_a_reading_that_collection_has_reached(tmp_path):
    """Main collects others every 15 minutes, so a newer percentage would be paired with missing usage."""
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    db = records(vm)
    config = config_for(vm)
    first = {"codex": account("codex", 20, NOW - 60)}
    read(main, first, config=config, combined=True)
    usage_sync.cycle(main, config, pull=remote_pull(vm, now=NOW), fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    turn(db, "newer", 202612311201, [(202612311202, 5_000_000)])
    second = {"codex": account("codex", 60, NOW + 600, now=NOW + 660)}
    found = read(main, second, NOW + 660, config, combined=True)["openai"]
    assert found["used_percent"] == 60 and found["observed_at"] == NOW + 600
    assert (found["estimate"]["reading_percent"], found["estimate"]["reading_at"]) == (20, NOW - 60)
    assert found["estimate"]["tokens"] == 5 * found["recorded"]["tokens"] == 5 * 1_000_002
    # Once the source is an hour behind, or only sends days, the estimate says so.
    def offline(alias, checkpoint, days=()):
        raise OSError("offline")

    late = NOW + 4000
    usage_sync.cycle(main, config, pull=offline, fetch=no_prices, now=late)
    found = read(main, {"codex": account("codex", 61, late, now=late)}, late, config, combined=True)["openai"]
    assert "sources_behind" in codes(found) and found["estimate"]["status"] == "rough"
    usage_sync.cycle(main, config, pull=remote_pull(vm, now=late, daily_only=("vm",)), fetch=no_prices, now=late)
    found = read(main, {"codex": account("codex", 61, late, now=late)}, late, config, combined=True)["openai"]
    assert "whole_days" in codes(found)


def test_owner_api_reads_both_providers_without_inference_or_switching(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_model_settings import CatalogServer
    from test_web import sign_in

    from ai_manager.config import Settings
    from ai_manager.model_settings import active
    from ai_manager.providers import ProviderServer
    from ai_manager.web import create_app

    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    monkeypatch.delenv(usage_sync.CONFIG_ENV, raising=False)
    settings = Settings(data_dir=tmp_path, project_roots=(), secure_cookie=False)
    calls = []

    class LimitServer(CatalogServer):
        def __init__(self, provider):
            super().__init__(settings)
            self.provider = provider

        async def request(self, method, params, timeout=30):
            if not method.startswith("account/"):
                return await super().request(method, params, timeout)
            calls.append((self.provider, method))
            if self.provider == "claude":
                raise RuntimeError("not signed in: PRIVATE DIAGNOSTIC")
            return {"rateLimits": {"limitId": "codex", "secondary": {
                "usedPercent": 12, "windowDurationMins": 10080, "resetsAt": RESET}}}

    server = ProviderServer(settings, active=lambda: active(app.state.db),
                            backends={name: LimitServer(name) for name in ("codex", "claude")})
    app = create_app(settings, server, CatalogServer)
    with TestClient(app, base_url="http://localhost") as browser:
        assert browser.get("/api/usage/weekly").status_code in (401, 403)
        sign_in(browser, app, settings)
        before = active(app.state.db)
        for _ in range(3):
            reply = browser.get("/api/usage/weekly")
            assert reply.status_code == 200 and "PRIVATE" not in reply.text
        found = reply.json()["providers"]
        assert found["openai"]["used_percent"] == 12 and found["anthropic"]["state"] == "unavailable"
        # The reader's own refresh limit holds: one metadata read per provider for all requests.
        assert sorted(call for call in calls if call[1] == "account/rateLimits/read") == [
            ("claude", "account/rateLimits/read"), ("codex", "account/rateLimits/read")]
        assert active(app.state.db) == before
