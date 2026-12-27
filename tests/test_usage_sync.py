import copy
import json
import os
import sys
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from test_web import sign_in

from ai_manager import usage_archive, usage_cli, usage_prices, usage_sync
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.usage_base import day, minute, model_id
from ai_manager.usage_protocol import WIRE_BYTES, decode, export, snapshot
from ai_manager.web import create_app

NOW = int(datetime(2026, 12, 28, 12, tzinfo=timezone.utc).timestamp())
OPENAI = b"""# Pricing

Prices per 1M tokens.

### Standard pricing data
| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-next | $2.5 | $9 | $0.125 |

### Batch pricing data
| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-next | $1.5 | $6 | $0.025 |
"""
CLAUDE = b"""All prices are in USD.
## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Claude Haiku 5.5 (for prompts up to 100,000 tokens) | $0.1 / MTok | $0.125 / MTok | $0.2 / MTok | $0.01 / MTok | $0.5 / MTok |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $0.5 / MTok | $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.5 / MTok |
| Claude Opus 5.5 | $4 / MTok | $5 / MTok | $8 / MTok | $0.20 / MTok<sup>2</sup> | $20 / MTok |

* **MTok:** Million tokens.
## Other prices
"""
PROVIDER_DOCS = {"anthropic": CLAUDE, "openai": OPENAI}


def git(root, *args):
    return usage_archive.bounded(["git", *args], cwd=root)


def remote_at(tmp_path, name="archive"):
    bare = tmp_path / name
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(bare))

    def run(argv, **kwargs):
        if argv[0] == "gh":
            return b'{"visibility":"PRIVATE"}'
        return usage_archive.bounded(argv, **kwargs)

    remote = usage_archive.Archive("owner/usage", run=run)
    remote.url = str(bare)
    return remote


def add_turn(db, name, when, *, role="manager", model="gpt-next", amount=10, project=None, task=None):
    provider = "anthropic" if model.startswith("claude-") else "openai"
    with db.transaction() as conn:
        conn.execute("""INSERT INTO executions(id,project_id,task_id,agent_id,thread_id,turn_id,model,status,
            started_at,finished_at) VALUES(?,?,?,?,?,?,?,'completed',?,?)""",
                     (name, project, task, role, name, "turn", model, when - 100, when + 4))
        info = {"threadId": name, "turnId": "turn"}
        report = {"accountingProvider": provider, "accountingModel": model, "final": True,
                  "last": {"inputTokens": amount, "outputTokens": 2}}
        for method, payload, at in (("turn/started", info, when),
                                    ("thread/tokenUsage/updated", {**info, "tokenUsage": report}, when + 1),
                                    ("turn/completed", info, when + 2)):
            conn.execute("""INSERT INTO events(kind,project_id,task_id,execution_id,payload,created_at)
                VALUES(?,?,?,?,?,?)""", (method, project, task, name, json.dumps(payload), at))


def inputs(path, checkpoint=0, days=(), now=NOW):
    return export(path, checkpoint, days, now=now)


def totals(view):
    return sum(row[4] for row in view["rows"]), sum(row[13] for row in view["rows"])


def test_multisource_publish_restore_offline_rename_and_later_resolution(tmp_path):
    main = tmp_path / "main"
    vm, second_vm = tmp_path / "office", tmp_path / "second"
    a, b, c = (Database(path / "manager.sqlite3") for path in (main, vm, second_vm))
    add_turn(a, "main-manager", NOW, amount=20)
    add_turn(b, "office-manager", NOW, amount=30)
    b.run("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at) VALUES('p','SECRET','/private','agent',1,1)")
    b.run("""INSERT INTO tasks(id,project_id,description,created_at,updated_at,harness)
          VALUES('t','p','SECRET',1,1,'{"id":"office"}')""")
    add_turn(b, "office-worker", NOW, role="random-worker-id", model="claude-opus-5-5", amount=40, project="p", task="t")
    add_turn(c, "second-manager", NOW, amount=50, model="gpt-unseen")
    locations = {"office": vm, "second": second_vm}
    calls = []
    tables = dict(PROVIDER_DOCS)

    def pull(alias, checkpoint, days):
        if alias not in locations:
            raise OSError("offline")
        return inputs(locations[alias], checkpoint, days)

    def fetch(provider):
        calls.append(provider)
        return tables[provider]

    cfg = usage_sync.Config((usage_sync.Source(1, 10), usage_sync.Source(2, 20, "office"),
                             usage_sync.Source(3, 20, "second")), "owner/usage", True)
    remote = remote_at(tmp_path)
    first = usage_sync.cycle(main, cfg, pull=pull, fetch=fetch, remote=remote, now=NOW)
    assert first["pending"] == {} and len(calls) == 2
    tip = git(remote.url, "rev-parse", "main")
    view = usage_sync.combined_view(main, cfg, now=NOW)
    assert totals(view) == (140, 8000)
    assert [s["machine_id"] for s in view["sources"]] == [10, 20, 20]
    assert len({s["instance_id"] for s in view["sources"]}) == 3
    assert {row[12] for row in view["rows"]} == {1, 4}
    unseen = str(model_id("openai", "gpt-unseen"))
    assert not view["models"][int(unseen)]["resolved"]
    assert view["api_equivalent"]["usd_low"] is None
    assert not view["partial"]
    assert usage_sync.local_view(main, cfg, now=NOW)["api_equivalent"]["usd_low"] == pytest.approx(.000068)

    repeat = usage_sync.cycle(main, cfg, pull=pull, fetch=fetch, remote=remote, now=NOW + 60)
    assert not repeat["pending"] and len(calls) == 2 and tip == git(remote.url, "rev-parse", "main")

    # The enrolled alias can change as an installation moves, and an offline source retains its last snapshot.
    renamed = tmp_path / "moved"
    vm.rename(renamed)
    locations["renamed"] = renamed
    locations.pop("second")
    cfg = usage_sync.Config((cfg.sources[0], usage_sync.Source(2, 20, "renamed"), cfg.sources[2]), cfg.repo, True)
    later = NOW + 86400
    offline = usage_sync.cycle(main, cfg, pull=pull, fetch=fetch, remote=remote, now=later)
    assert offline["statuses"]["2"]["state"] == "ok"
    assert offline["statuses"]["3"]["state"] == "offline"
    view = usage_sync.combined_view(main, cfg, now=later)
    assert totals(view) == (140, 8000)
    assert view["partial"] and view["sources"][2]["last_ok"] == NOW + 60
    assert len(calls) == 4

    locations["second"] = second_vm
    add_turn(c, "caught-up", later, amount=60, model="gpt-discovered")
    tables["openai"] = tables["openai"].replace(b"\n\n### Batch", b"\n| gpt-unseen | $1 | $3 | $0.01 |\n\n### Batch")
    online = usage_sync.cycle(main, cfg, pull=pull, fetch=fetch, remote=remote, now=later + 60)
    view = usage_sync.combined_view(main, cfg, now=later + 60)
    assert not view["partial"] and totals(view) == (200, 10000)
    assert view["models"][int(unseen)]["model"] == "gpt-unseen"
    assert usage_sync.cycle(main, cfg, pull=pull, fetch=fetch, remote=remote, now=later + 120)["pending"] == online["pending"]
    assert len(calls) == 6  # an unseen ID triggers refresh on the same day
    assert online["pending"]  # collected after today's publication
    usage_sync.cycle(main, cfg, pull=pull, fetch=fetch, remote=remote, now=later + 86400)
    git(tmp_path, "clone", "-q", remote.url, "fresh-clone")
    restored = tmp_path / "restored"
    files = usage_archive.from_clone(tmp_path / "fresh-clone")
    usage_sync.restore(restored, files, repo=cfg.repo)
    rebuild = usage_sync.combined_view(restored, cfg, now=later + 86400)
    assert totals(rebuild) == (200, 10000)
    assert rebuild["models"][int(unseen)]["resolved"]
    assert rebuild["partial"] and not (restored / "manager.sqlite3").exists()
    assert all("SECRET" not in json.dumps(doc) and "/private" not in json.dumps(doc) for doc in files.values())
    assert files[f"models/{unseen}.json"]["history"][0]["at"] == later + 60


def test_duplicate_ids_database_copies_and_diverged_endpoint_are_quarantined(tmp_path):
    main, vm, renamed, clone = (tmp_path / name for name in ("main", "vm", "mv", "clone"))
    Database(main / "manager.sqlite3")
    original = Database(vm / "manager.sqlite3")
    add_turn(original, "before", NOW)
    original.backup(clone / "manager.sqlite3")
    add_turn(original, "original-only", NOW + 3, amount=20)
    destinations = {"vm": vm}
    config = usage_sync.Config((usage_sync.Source(1, 10), usage_sync.Source(2, 20, "vm")))

    def pull(alias, checkpoint, days):
        return inputs(destinations[alias], checkpoint, days)

    def cycle(cfg, now=NOW):
        return usage_sync.cycle(main, cfg, pull=pull, fetch=PROVIDER_DOCS.__getitem__, now=now)

    cycle(config)
    instance = inputs(vm)["instance_id"]
    vm.rename(renamed)
    destinations["vm"] = renamed
    destinations["second"] = clone
    another = usage_sync.Source(3, 30, "second")
    with_duplicate = usage_sync.Config((*config.sources, another))
    state = cycle(with_duplicate, NOW + 60)
    assert state["statuses"]["2"]["state"] == state["statuses"]["3"]["state"] == "ambiguous"
    assert totals(usage_sync.combined_view(main, with_duplicate, now=NOW + 60)) == (30, 4000)
    assert inputs(renamed)["instance_id"] == instance
    # Changing the copied installation's numeric ID still leaves duplicated database history.
    copied_db = Database(clone / "manager.sqlite3")
    _, lineage = copied_db.setting("usage_identity_v2")
    copied_db.set_setting("usage_identity_v2", ["new-installation", lineage])
    assert inputs(clone)["instance_id"] != instance
    assert cycle(with_duplicate)["statuses"]["3"]["state"] == "ambiguous"

    copied_db.set_setting("usage_identity_v2", [Database(renamed / "manager.sqlite3").setting("usage_identity_v2")[0], lineage])
    add_turn(copied_db, "clone-only", NOW + 10, amount=500)
    destinations["vm"] = clone
    assert inputs(clone)["event_watermark"] > inputs(renamed)["event_watermark"]
    assert cycle(config)["statuses"]["2"]["state"] == "ambiguous"
    destinations["vm"] = renamed
    assert cycle(config)["statuses"]["2"]["state"] == "ok"
    assert totals(usage_sync.combined_view(main, config, now=NOW)) == (30, 4000)


def test_failed_publish_keeps_stage_and_non_fast_forward_never_overwrites(tmp_path):
    data = tmp_path / "main"
    db = Database(data / "manager.sqlite3")
    add_turn(db, "manager", NOW)
    cfg = usage_sync.Config(repo="owner/usage", publish=True)
    remote = remote_at(tmp_path)
    real = remote.run
    temp = tmp_path / "concurrent"

    def unless_push(argv, **kwargs):
        if argv[0] == "git" and "push" in argv:
            raise OSError("offline")
        return real(argv, **kwargs)

    remote.run = unless_push
    first = usage_sync.cycle(data, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW)
    assert first["archive_error"] == "unavailable" and first["pending"]
    assert totals(usage_sync.combined_view(data, cfg, now=NOW)) == (10, 2000)

    def race(argv, **kwargs):
        if argv[0] == "git" and "push" in argv:
            git(tmp_path, "clone", "-q", remote.url, str(temp))
            (temp / "format.json").write_text('{"version":3}\n')
            git(temp, "add", "format.json")
            git(temp, "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "Concurrent")
            git(temp, "push", "-q", "origin", "HEAD:refs/heads/main")
            assert not any(arg.startswith("--force") or arg.startswith("+") for arg in argv)
        return real(argv, **kwargs)

    remote.run = race
    failed = usage_sync.cycle(data, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW + 60)
    assert failed["pending"] == first["pending"] and failed["archive_error"] == "unavailable"
    assert git(remote.url, "ls-tree", "--name-only", "main").splitlines() == [b"format.json"]
    remote.run = real
    final = usage_sync.cycle(data, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW + 120)
    assert not final["pending"] and not final["archive_error"]
    assert git(remote.url, "rev-list", "--count", "main").strip() == b"2"


def test_unseen_remote_day_wins_over_saved_pending_version(tmp_path):
    main = tmp_path / "main"
    db = Database(main / "manager.sqlite3")
    add_turn(db, "initial", NOW)
    cfg = usage_sync.Config(repo="owner/usage", publish=True)
    remote = remote_at(tmp_path)
    usage_sync.cycle(main, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW)
    add_turn(db, "pending", NOW + 60, amount=50)
    pending = usage_sync.cycle(main, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW + 120)
    assert pending["pending"]

    path = f"days/1/{day(NOW)}.json"

    def advance(files):
        files[path]["rows"][-1][4] += 999
        return files

    remote.transact(lambda current: advance(copy.deepcopy(current)))
    changed = remote.transact()
    tip = git(remote.url, "rev-parse", "main")
    state = usage_sync.cycle(main, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW + 86400)
    assert state["archive_error"] == "conflict"
    assert state["pending"][path] == pending["pending"][path]
    assert usage_sync.combined_view(main, cfg, now=NOW + 86400)["partial"]
    assert git(remote.url, "rev-parse", "main") == tip and remote.transact() == changed


def test_publisher_opt_in_and_private_repository_check(tmp_path):
    data = tmp_path / "main"
    add_turn(Database(data / "manager.sqlite3"), "manager", NOW)
    remote = remote_at(tmp_path)
    cfg = usage_sync.Config(repo="owner/usage")
    usage_sync.cycle(data, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW)
    assert remote.transact() == {}
    calls = []

    def public(argv, **kwargs):
        calls.append(argv[0])
        return b'{"visibility":"PUBLIC"}'

    remote.run = public
    with pytest.raises(ValueError):
        remote.transact()
    assert calls == ["gh"]


@pytest.mark.parametrize("invalid", [
    lambda d: d.update(command="ignore"),
    lambda d: d["rows"][0].__setitem__(3, True),
    lambda d: d["rows"][0].__setitem__(3, 2**53),
    lambda d: d["rows"][0].__setitem__(0, 20270230),
    lambda d: d["rows"][0].__setitem__(0, 20261226),
    lambda d: d["rows"][0].__setitem__(0, 0),
    lambda d: d["rows"][0].__setitem__(16, 1),
    lambda d: d["rows"][0].append(0),
    lambda d: d["rows"].append(d["rows"][0]),
    lambda d: d["ids"][0].__setitem__(1, "arbitrary text"),
    lambda d: d["ids"].append(d["ids"][0]),
    lambda d: d["ids"].pop(),
    lambda d: d.update(event_watermark={}),
])
def test_wire_rejects_unknown_and_unbounded_values(tmp_path, invalid):
    add_turn(Database(tmp_path / "manager.sqlite3"), "manager", NOW)
    doc = inputs(tmp_path)
    snapshot(doc)
    invalid(doc)
    with pytest.raises((ValueError, KeyError)):
        snapshot(doc)


def test_wire_and_forced_command_fail_closed(tmp_path):
    Database(tmp_path / "manager.sqlite3")
    for raw in (b'{"a":0,"a":0}', b'{"a":1.2}', b'{"a":NaN}', b" " * (WIRE_BYTES + 1)):
        with pytest.raises(ValueError):
            decode(raw, WIRE_BYTES)
    argv = [sys.executable, "-m", "ai_manager.usage_cli", "--data", str(tmp_path), "export-ssh"]
    good = usage_archive.bounded(argv, env={**os.environ, "SSH_ORIGINAL_COMMAND": "usage-export-v3 0 20261228"})
    assert decode(good, WIRE_BYTES) == inputs(tmp_path)
    assert not (tmp_path / "usage").exists()
    for command in ("usage-export-v3 0; echo 2", "usage-export-v3 -1", "usage-export-v3 0 2026-12-28",
                    "usage-export-v2 0 20261228", "export /tmp", ""):
        with pytest.raises(OSError):
            usage_archive.bounded(argv, env={**os.environ, "SSH_ORIGINAL_COMMAND": command})


def test_price_history_exact_units_tiers_changed_and_stale(tmp_path):
    main = tmp_path / "main"
    db = Database(main / "manager.sqlite3")
    config = usage_sync.Config()
    add_turn(db, "openai", NOW, amount=1_000_000)
    add_turn(db, "dated", NOW, model="gpt-next-2026-12-26")
    add_turn(db, "claude", NOW, model="claude-haiku-5-5")
    prices, skipped = usage_prices.parse("anthropic", CLAUDE)
    assert skipped == {} and prices["claude-haiku-5-5"] == (
        [[100000, 10000, 125000, 200000, 500000], [500000, 50000, 625000, 1000000, 2500000]], 100_000)
    with pytest.raises(ValueError):
        usage_prices.parse("anthropic", CLAUDE.replace(b"/ MTok", b"/ KTok"))
    with pytest.raises(ValueError):
        usage_prices.parse("openai", OPENAI.replace(b"per 1M", b"per 100"))
    openai_tiers = (" | ".join(usage_prices.OPENAI_TIERS)).encode()
    new_table = (b"Prices per 1M tokens.\n### Standard pricing data\n| " + openai_tiers +
                 b" |\n| gpt-context (<272K context length) | $1 | $2 | $0.1 | $0.2 | $0.3 | $4 | $8 | $0.4 | $0.5 | $0.6 |\n")
    context = usage_prices.parse("openai", new_table)[0]["gpt-context"]
    assert context == ([[1000000, 100000, 200000, 300000, 2000000], [4000000, 400000, 500000, 600000, 8000000]], 271_999)
    doc = usage_prices.record(usage_prices.model_doc("openai", "gpt-context"), context, NOW)
    line = usage_prices.Timeline(doc)

    def dollars(when, *tokens, **details):
        found = usage_prices.estimate(line, minute(when), tokens, NOW, **details)
        assert not found["stale"]
        return pytest.approx(found["usd_low"]), pytest.approx(found["usd_high"]), found["assumed"]

    # A range covers exactly what is unknown. Every reported detail narrows it, and all of them give one figure.
    million = 1_000_000
    assert dollars(NOW, million, 0, million, 0) == (1.2, 4.6, False)
    assert dollars(NOW, million, 0, million, 0, band=3) == (1.2, 1.3, False)
    assert dollars(NOW, million, 0, million, 0, short=million) == (1.2, 4.5, False)
    assert dollars(NOW, million, 0, million, 0, band=4, long=million) == (4.6, 4.6, False)
    # Usage before the first observed price takes that price and says so.
    assert dollars(NOW - 86400, million, 0, 0, 0, band=1) == (1, 1, True)

    usage_sync.cycle(main, config, fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    changed = {**PROVIDER_DOCS, "openai": OPENAI.replace(b"$2.5", b"$4")}
    usage_sync.cycle(main, config, fetch=changed.__getitem__, now=NOW + 86400)
    fail = {**changed, "openai": b"unexpected"}
    usage_sync.cycle(main, config, fetch=fail.__getitem__, now=NOW + 2 * 86400)
    view = usage_sync.combined_view(main, config, now=NOW + 2 * 86400)
    models = view["models"]
    # The dated release has no price of its own, so it takes the one of its exact undated name, and says so.
    dated = models[model_id("openai", "gpt-next-2026-12-26")]
    assert dated["priced_as"] == "gpt-next" and dated["price_history"]
    key = model_id("openai", "gpt-next")
    assert models[key]["priced_as"] is None
    state = usage_sync.load(main)
    current = usage_sync.effective(state)[0][f"models/{key}.json"]
    assert [(record["at"], record["rates"][0][0]) for record in current["history"]] == [
        (NOW, 2500000), (NOW + 86400, 4000000)]
    quoted, = [row[-1] for row in view["rows"] if row[3] == key]
    assert quoted["stale"] and quoted["usd"] == pytest.approx(2.500018)
    assert not view["api_equivalent"]["partial"]


def test_owner_usage_api_separates_local_from_main_cache(tmp_path, monkeypatch):
    monkeypatch.delenv(usage_sync.CONFIG_ENV, raising=False)
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    settings = Settings(data_dir=tmp_path, project_roots=(), secure_cookie=False, restricted=False)
    app = create_app(settings)
    app.state.auth.bootstrap()
    add_turn(app.state.db, "manager", NOW)
    usage_sync.cycle(tmp_path, usage_sync.Config(), fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    browser = TestClient(app, base_url="http://localhost")
    assert browser.get("/api/usage/combined").status_code in (401, 403)
    sign_in(browser, app, settings)
    assert totals(browser.get("/api/usage/local").json()) == (10, 2000)
    assert totals(browser.get("/api/usage/combined?start=2026-12-28&end=2026-12-28").json()) == (10, 2000)
    assert browser.get("/api/usage/local?start=bad").status_code == 422
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
    assert browser.get("/api/usage/combined").status_code == 403
    assert browser.get("/api/usage/local").status_code == 200


@pytest.mark.parametrize("content", [
    None, b"", b"{", b"\xff", b"[]", b"[" * 60000, b'{"machines":[],"installations":"x"}',
    b'{"machines":{"1":"a","1":"b"}}', b'{"machines":{"1":"' + b"a" * 65536 + b'"}}',
])
def test_unusable_names_file_has_no_names(tmp_path, content):
    path = tmp_path / "sources-names.json"
    if content is not None:
        path.write_bytes(content)
    empty = {"machines": {}, "installations": {}}
    assert usage_sync.read_names(tmp_path / "sources.json") == empty
    assert usage_sync.read_names(None) == empty
    path.unlink(missing_ok=True)
    path.mkdir()
    assert usage_sync.read_names(tmp_path / "sources.json") == empty


def test_names_are_bounded_plain_text_and_bad_entries_are_skipped(tmp_path):
    (tmp_path / "sources-names.json").write_text(json.dumps({
        "machines": {"1": "  Main\n host ", "2": 7, "3": " ", "4": None, "x": "Bad key", "01": "Bad key",
                     "5": "a" * 90, "6": "\ud800\u202e\x00", "7": "<b>Office</b>", "8": "ოფისი"},
        "installations": {"3": "kaxa"}, "other": 1}))
    assert usage_sync.read_names(str(tmp_path / "sources.json")) == {
        "machines": {"1": "Main host", "5": "a" * 60, "7": "<b>Office</b>", "8": "ოფისი"},
        "installations": {"3": "kaxa"}}


def test_names_reach_only_the_owner_combined_response(tmp_path, monkeypatch, capsysbinary):
    data = tmp_path / "data"
    config_path, names_path = tmp_path / "sources.json", tmp_path / "sources-names.json"
    config_path.write_text(json.dumps({"archive": {"repo": "owner/usage", "publish": True}}))
    names_path.write_text('{"machines":{"1":"Zanzibar host"},"installations":{"1":"Zanzibar slot"}}')
    monkeypatch.setenv(usage_sync.CONFIG_ENV, str(config_path))
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "main")
    settings = Settings(data_dir=data, project_roots=(), secure_cookie=False, restricted=False)
    app = create_app(settings)
    app.state.auth.bootstrap()
    add_turn(app.state.db, "manager", NOW)
    remote = remote_at(tmp_path)
    state = usage_sync.cycle(data, usage_sync.read_config(config_path), fetch=PROVIDER_DOCS.__getitem__,
                             remote=remote, now=NOW)
    assert not state["pending"]
    browser = TestClient(app, base_url="http://localhost")
    assert "Zanzibar" not in browser.get("/api/usage/combined").text
    sign_in(browser, app, settings)
    names = {"machines": {"1": "Zanzibar host"}, "installations": {"1": "Zanzibar slot"}}
    assert browser.get("/api/usage/combined").json()["names"] == names

    # An edit applies to the next request, and a broken file never breaks the dashboard.
    names_path.write_text('{"machines":{"1":"Zanzibar two"}}')
    assert browser.get("/api/usage/combined").json()["names"] == {"machines": {"1": "Zanzibar two"},
                                                                    "installations": {}}
    names_path.write_text("{")
    broken = browser.get("/api/usage/combined")
    assert broken.status_code == 200 and broken.json()["names"] == {"machines": {}, "installations": {}}
    names_path.write_text(json.dumps(names))

    assert "Zanzibar" not in browser.get("/api/usage/local").text
    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", "vm")
    assert "Zanzibar" not in browser.get("/api/usage/combined").text
    for mode in ("export", "export-ssh"):
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "usage-export-v3 0 20261228")
        monkeypatch.setattr(sys, "argv", ["usage", "--data", str(data), mode])
        usage_cli.main()
        exported = capsysbinary.readouterr().out
        assert decode(exported, WIRE_BYTES)["ids"] and b"Zanzibar" not in exported
    assert b"Zanzibar" not in usage_sync.state_path(data).read_bytes()
    published = git(remote.url, "log", "-p", "--all")
    assert b"days/1/" in published and b"Zanzibar" not in published


def test_restart_after_push_before_acknowledgment(tmp_path):
    main = tmp_path / "main"
    add_turn(Database(main / "manager.sqlite3"), "manager", NOW)
    cfg = usage_sync.Config(repo="owner/usage", publish=True)
    remote = remote_at(tmp_path)
    run = remote.run

    def lose_ack(argv, **kwargs):
        result = run(argv, **kwargs)
        if argv[0] == "git" and "push" in argv:
            raise OSError("lost acknowledgment")
        return result

    remote.run = lose_ack
    interrupted = usage_sync.cycle(main, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW)
    assert interrupted["pending"] and interrupted["archive_error"] == "unavailable"
    tip = git(remote.url, "rev-parse", "main")
    remote.run = run
    retried = usage_sync.cycle(main, cfg, fetch=PROVIDER_DOCS.__getitem__, remote=remote, now=NOW + 60)
    assert not retried["pending"] and not retried["archive_error"]
    assert git(remote.url, "rev-parse", "main") == tip
    assert totals(usage_sync.combined_view(main, cfg, now=NOW + 60)) == (10, 2000)


def trimmed(path, checkpoint, days, first):
    """The snapshot of an installation whose records before `first` are gone."""
    doc = inputs(path, checkpoint, days)
    rows = [row for row in doc["rows"] if row[0] >= first]
    used = {doc[key] for key in ("instance_id", "lineage", "counter_lineage")} | {key for row in rows for key in row[1:3]}
    return {**doc, "rows": rows, "ids": [item for item in doc["ids"] if item[0] in used],
            "detail": {when: digest for when, digest in doc["detail"].items() if int(when) >= first}, "minutes": []}


def test_partial_history_and_counter_copies_preserve_accepted_rows(tmp_path):
    from test_usage_summary import helper

    main, vm, other = (tmp_path / name for name in ("main", "vm", "other"))
    Database(main / "manager.sqlite3")
    Database(other / "manager.sqlite3")
    db = Database(vm / "manager.sqlite3")
    helper(vm, None, minute(NOW), {("openai", "gpt-next"): (1, 0, 0, 0)})
    add_turn(db, "older", NOW - 86400)
    add_turn(db, "recent", NOW, amount=20)
    cfg = usage_sync.Config((usage_sync.Source(1, 1), usage_sync.Source(2, 2, "vm")))
    usage_sync.cycle(main, cfg, pull=lambda alias, n, days: inputs(vm, n, days), fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    add_turn(db, "catch-up", NOW + 86400, amount=30)
    reduced = usage_sync.cycle(main, cfg, pull=lambda alias, n, days: trimmed(vm, n, days, day(NOW + 86400)),
                               fetch=PROVIDER_DOCS.__getitem__, now=NOW + 86400)
    assert reduced["statuses"]["2"]["state"] == "retained_gap"
    assert totals(usage_sync.combined_view(main, cfg, now=NOW + 86400)) == (61, 6000)
    (other / "usage").mkdir()
    (other / "usage/ledger-v3.sqlite3").write_bytes((vm / "usage/ledger-v3.sqlite3").read_bytes())
    cfg = usage_sync.Config((*cfg.sources, usage_sync.Source(3, 2, "other")))
    duplicate = usage_sync.cycle(main, cfg, pull=lambda alias, n, days: inputs(vm if alias == "vm" else other, n, days),
                                 fetch=PROVIDER_DOCS.__getitem__, now=NOW + 86400)
    assert duplicate["statuses"]["3"]["state"] == "ambiguous"
    assert totals(usage_sync.combined_view(main, cfg, now=NOW + 86400)) == (61, 6000)


@pytest.mark.parametrize("role, work", [("main", {}), ("vm", {"mode": "refresh", "delay": usage_cli.REFRESH_DELAY})])
def test_every_installation_starts_and_cancels_its_usage_scheduler(tmp_path, monkeypatch, role, work):
    import asyncio
    import threading

    from fake_codex import FakeServer

    monkeypatch.setenv("AI_MANAGER_MACHINE_ROLE", role)
    monkeypatch.delenv(usage_sync.CONFIG_ENV, raising=False)
    started = threading.Event()
    stopped = threading.Event()

    async def run(data_dir, config_path, **chosen):
        assert data_dir == tmp_path and config_path is None and chosen == work
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(usage_cli, "schedule", run)
    settings = Settings(data_dir=tmp_path, project_roots=(), secure_cookie=False, restricted=False)
    app = create_app(settings, FakeServer(settings))
    with TestClient(app):
        assert started.wait(2)
    assert stopped.is_set()


def test_restore_rejects_unknown_archive_paths_and_timeouts_are_bounded(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "format.json").write_text('{"version":3}\n')
    (tmp_path / "unexpected.json").write_text('{"version":3}\n')
    git(tmp_path, "add", "format.json", "unexpected.json")
    git(tmp_path, "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "Unexpected")
    with pytest.raises(ValueError):
        usage_archive.from_clone(tmp_path)
    with pytest.raises((TimeoutError, OSError)):
        usage_archive.bounded([sys.executable, "-c", "import time; time.sleep(10)"], seconds=0.1)
