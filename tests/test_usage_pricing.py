"""Observed price changes, corrections, partial price pages, retries and exact estimates from reported details."""

import asyncio
import io
import json
import re
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

import pytest
from test_usage_minutes import MAIN, MODEL, NOW, add_event, config_for, remote_pull, turn
from test_usage_sync import CLAUDE, OPENAI, PROVIDER_DOCS

from ai_manager import claude_host, emergency_repair, usage_cli, usage_prices, usage_protocol, usage_sync
from ai_manager.db import Database
from ai_manager.usage_base import epoch, model_id
from ai_manager.usage_summary import Turn

KEY = model_id(*MODEL)
MILLION = 1_000_000


def priced(rate):
    return {**PROVIDER_DOCS, "openai": OPENAI.replace(b"$2.5", b"$%s" % str(rate).encode())}


def cost(view, model=KEY):
    return sum(row[-1]["usd"] for row in view["rows"] if row[3] == model and row[-1])


def refresh(path, tables, now, calls=None):
    def fetch(provider):
        if calls is not None:
            calls.append(provider)
        if tables[provider] is None:
            raise OSError("unavailable")
        return tables[provider]
    return usage_sync.refresh(path, fetch=fetch, now=now)


def history(path, now=NOW, model=KEY):
    return usage_sync.local_view(path, MAIN, now=now)["models"][model]["price_history"]


def force_check(path):
    """Prices are read once a day. Forget that, as after midnight, to observe two changes within one day."""
    with usage_sync.writer(path) as state:
        state["pricing"] = {}
        usage_sync.save(path, state)


def three_turns(path):
    db = Database(path / "manager.sqlite3")
    for name, when in (("early", 202612270900), ("middle", 202612271200), ("late", 202612271500)):
        turn(db, name, when, [(when + 5, MILLION)])
    return db


def test_two_changes_in_one_day_are_kept_and_each_minute_has_its_price(tmp_path):
    three_turns(tmp_path)
    ten, two = epoch(202612271000) + 17, epoch(202612271400) + 42
    for rate, now in ((2.5, ten), (4, two)):
        refresh(tmp_path, priced(rate), now)
        force_check(tmp_path)
    found = history(tmp_path)
    assert [(entry["from"], entry["rates"]["input"], entry["source"]) for entry in found] == [
        (ten, 2.5, usage_prices.URLS["openai"]), (two, 4.0, usage_prices.URLS["openai"])]
    refresh(tmp_path, priced(4), two + 60)
    assert history(tmp_path) == found  # an unchanged price is not a new entry
    output = 9 / MILLION
    for chosen, usd, assumed in (
            ({"stop": "2026-12-27T10:00"}, 2.5, True),  # before the first observed price: that price, marked
            ({"begin": "2026-12-27T12:00", "stop": "2026-12-27T13:00"}, 2.5, False),
            ({"begin": "2026-12-27T14:00"}, 4, False)):
        view = usage_sync.local_view(tmp_path, MAIN, now=NOW, **chosen)
        assert cost(view) == pytest.approx(usd + output)
        assert view["api_equivalent"]["assumed"] == assumed
        assert view["api_equivalent"]["usd"] == pytest.approx(usd + output)
    # A whole day is divided at the change as well.
    assert cost(usage_sync.local_view(tmp_path, MAIN, now=NOW)) == pytest.approx(9 + 3 * output)


def test_whole_days_without_minutes_use_the_last_price_of_their_day(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    three_turns(vm)
    config = config_for(vm)
    for rate, now in ((2.5, epoch(202612271000)), (4, epoch(202612271400))):
        usage_sync.cycle(main, config, pull=remote_pull(vm, daily_only=("vm",)), fetch=priced(rate).__getitem__, now=now)
        force_check(main)
    view = usage_sync.combined_view(main, config, now=NOW)
    assert cost(view) == pytest.approx(12 + 27 / MILLION)


def correct(monkeypatch, capsys, path, *args):
    monkeypatch.setattr("sys.argv", ["usage_sync.py", "--data", str(path), "correct-price", *args])
    usage_cli.main()
    return json.loads(capsys.readouterr().out)


def test_a_correction_recalculates_its_period_and_survives_the_next_check(tmp_path, monkeypatch, capsys):
    three_turns(tmp_path)
    refresh(tmp_path, priced(2.5), epoch(202612270800))
    before = usage_sync.local_view(tmp_path, MAIN, now=NOW)
    assert cost(before) == pytest.approx(7.5 + 27 / MILLION)
    monkeypatch.setattr(usage_sync.time, "time", lambda: NOW)
    shown = correct(monkeypatch, capsys, tmp_path, "openai", "gpt-next", "--rates", "3", "0.3", "-", "-", "9",
                    "--from", "2026-12-27T11:00", "--until", "2026-12-27T14:00", "--reason", "The page was  wrong")
    assert [entry["kind"] for entry in shown] == ["observed", "correction"]
    assert shown[0]["rates"]["input"] == 2.5 and shown[1]["reason"] == "The page was wrong"
    assert (shown[1]["from"], shown[1]["until"]) == (epoch(202612271100), epoch(202612271400))
    after = usage_sync.local_view(tmp_path, MAIN, now=NOW)
    assert cost(after) == pytest.approx(8 + 27 / MILLION)
    assert [row[:12] for row in after["rows"]] == [row[:12] for row in before["rows"]]  # tokens are untouched
    assert after["models"][KEY]["price_history"] == shown
    # The automatic check reads the same page price again. The corrected period stays corrected.
    refresh(tmp_path, priced(2.5), NOW + 86400)
    later = usage_sync.local_view(tmp_path, MAIN, now=NOW + 86400)
    assert cost(later) == pytest.approx(8 + 27 / MILLION) and later["models"][KEY]["price_history"] == shown
    # A second correction of the same minutes wins; the first one stays visible.
    shown = correct(monkeypatch, capsys, tmp_path, "openai", "gpt-next", "--rates", "5", "0.3", "-", "-", "9",
                    "--from", "2026-12-27T11:30", "--reason", "Second look")
    assert [entry["rates"]["input"] for entry in shown] == [2.5, 3.0, 5.0]
    assert cost(usage_sync.local_view(tmp_path, MAIN, now=NOW)) == pytest.approx(12.5 + 27 / MILLION)


def test_an_open_correction_ends_when_the_page_changes(tmp_path):
    db = three_turns(tmp_path)
    turn(db, "tomorrow", 202612290900, [(202612290905, MILLION)])
    refresh(tmp_path, priced(2.5), epoch(202612270800))
    usage_sync.correct_price(tmp_path, *MODEL, usage_prices.Price([[3 * MILLION, None, None, None, 0]], 0),
                             epoch(202612270800), 0, "wrong", now=epoch(202612270900))
    refresh(tmp_path, priced(2.5), epoch(202612280900))
    now = epoch(202612291200)
    assert cost(usage_sync.local_view(tmp_path, MAIN, now=now)) == pytest.approx(12)
    refresh(tmp_path, priced(6), epoch(202612290800))
    assert cost(usage_sync.local_view(tmp_path, MAIN, now=now)) == pytest.approx(3 * 3 + 6 + 9 / MILLION)
    assert history(tmp_path, now)[1]["until"] == epoch(202612290800)


@pytest.mark.parametrize("args", [
    ("openai", "gpt-next", "--rates", "3", "x", "-", "-", "9", "--from", "2026-12-27T11:00", "--reason", "r"),
    ("openai", "gpt-next", "--rates", "-", "1", "-", "-", "9", "--from", "2026-12-27T11:00", "--reason", "r"),
    ("openai", "gpt-next", "--rates", "3", "1", "-", "-", "9", "--from", "27.12.2026", "--reason", "r"),
    ("openai", "gpt-next", "--rates", "3", "1", "-", "-", "9", "--from", "2026-12-27T11:00", "--reason", " "),
    ("openai", "gpt-next", "--rates", "3", "1", "-", "-", "9", "--from", "2026-12-27T11:00", "--long-over", "9", "--reason", "r"),
    ("openai", "gpt-next", "--rates", "3", "1", "-", "-", "9", "--from", "2026-12-27T11:00", "--until", "2026-12-27T10:00",
     "--reason", "r"),
    ("openai", "../escape", "--rates", "3", "1", "-", "-", "9", "--from", "2026-12-27T11:00", "--reason", "r"),
])
def test_unusable_corrections_change_nothing(tmp_path, monkeypatch, capsys, args):
    three_turns(tmp_path)
    refresh(tmp_path, priced(2.5), NOW)
    before = usage_sync.state_path(tmp_path).read_bytes()
    with pytest.raises(SystemExit) as stopped:
        correct(monkeypatch, capsys, tmp_path, *args)
    assert stopped.value.code == 1 and usage_sync.state_path(tmp_path).read_bytes() == before


def test_one_unreadable_row_costs_only_its_own_model():
    bad = OPENAI.replace(b"\n\n### Batch", b"\n| gpt-odd | call us | $3 | $0.01 |\n| gpt-short | $1 |"
                                            b"\n| gpt-next-mini (preview) | $1 | $2 | $0.1 |\n\n### Batch")
    bad = bad.replace(b"| gpt-next | $2.5", b"| gpt-other | $1 | $2 | $0.1 |\n| gpt-next | $2.5", 1)
    prices, skipped = usage_prices.parse("openai", bad)
    assert prices.keys() == {"gpt-next", "gpt-other"}
    assert skipped == dict.fromkeys(("gpt-odd", "gpt-short", "gpt-next-mini"), "row not understood")
    # A model listed twice is not guessed either.
    prices, skipped = usage_prices.parse("openai", bad.replace(b"gpt-odd | call us", b"gpt-next | $7"))
    assert prices.keys() == {"gpt-other"} and "gpt-next" in skipped
    prices, skipped = usage_prices.parse("anthropic", CLAUDE.replace(b"$4 / MTok", b"from $4 / MTok"))
    assert prices.keys() == {"claude-haiku-5-5"} and skipped == {"claude-opus-5-5": "row not understood"}
    # One tier alone is not a price: the other half is missing.
    lines = CLAUDE.split(b"\n")
    half = b"\n".join(line for line in lines if b"over 100,000" not in line)
    assert usage_prices.parse("anthropic", half)[1] == {"claude-haiku-5-5": "row not understood"}


@pytest.mark.parametrize("provider, change", [
    ("openai", lambda page: page.replace(b"per 1M", b"per 1K")),
    ("openai", lambda page: page.replace(b"Cached input |", b"Cached |")),
    ("openai", lambda page: re.sub(rb"\$", b"EUR ", page)),
    ("anthropic", lambda page: page.replace(b"in USD", b"in EUR")),
    ("anthropic", lambda page: page.replace(b"/ MTok", b"/ KTok")),
    ("anthropic", lambda page: page.replace(b"## Model pricing", b"## Prices")),
])
def test_an_unrecognised_page_is_rejected_as_a_whole(provider, change):
    with pytest.raises(ValueError):
        usage_prices.parse(provider, change(PROVIDER_DOCS[provider]))


def test_a_failed_provider_alone_is_retried_within_the_hour(tmp_path):
    three_turns(tmp_path)
    calls = []
    broken = {**PROVIDER_DOCS, "openai": None}
    refresh(tmp_path, broken, NOW, calls)
    assert sorted(calls) == ["anthropic", "openai"]
    view = usage_sync.local_view(tmp_path, MAIN, now=NOW)
    assert view["pricing"]["openai"]["last_success_at"] is None and view["pricing"]["openai"]["error"]
    assert view["pricing"]["anthropic"]["last_success_at"] == NOW
    assert view["unpriced_models"] == [{"model_id": KEY, "provider": "openai", "model": "gpt-next", "reason": "fetch failed"}]
    calls.clear()
    refresh(tmp_path, broken, NOW + 900, calls)
    assert calls == []  # bounded: not on every run
    refresh(tmp_path, broken, NOW + 1800, calls)
    refresh(tmp_path, broken, NOW + 2700, calls)
    refresh(tmp_path, PROVIDER_DOCS, NOW + 3600, calls)
    refresh(tmp_path, PROVIDER_DOCS, NOW + 4500, calls)
    assert calls == ["openai", "openai"]
    view = usage_sync.local_view(tmp_path, MAIN, now=NOW + 4500)
    assert view["unpriced_models"] == [] and cost(view) > 0
    assert view["pricing"]["openai"] == {"source": usage_prices.URLS["openai"], "last_success_at": NOW + 3600,
                                         "last_attempt_at": NOW + 3600, "error": None, "skipped_models": []}


def test_every_missing_price_has_a_plain_reason(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    db, other = Database(main / "manager.sqlite3"), Database(vm / "manager.sqlite3")
    for name in ("gpt-next", "gpt-odd", "gpt-absent"):
        turn(db, name, 202612270900, [(202612270905, 10)], model=name)
    turn(other, "remote", 202612270900, [(202612270905, 10)], model="gpt-private-name")
    page = {**PROVIDER_DOCS, "openai": OPENAI.replace(b"\n\n### Batch", b"\n| gpt-odd | ask | $3 | $0.01 |\n\n### Batch")}
    config = config_for(vm)
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=page.__getitem__, now=NOW)
    view = usage_sync.combined_view(main, config, now=NOW)
    reasons = {entry["model"]: entry["reason"] for entry in view["unpriced_models"]}
    assert reasons == {"gpt-odd": "row not understood", "gpt-absent": "not on the price page", None: "unknown name"}
    assert view["pricing"]["openai"]["skipped_models"] == [{"model": "gpt-odd", "reason": "row not understood"}]
    assert view["api_equivalent"]["usd"] is None and view["api_equivalent"]["known_usd_low"] > 0


def test_a_dated_release_takes_only_its_exact_undated_price(tmp_path):
    main, vm = tmp_path / "main", tmp_path / "vm"
    Database(main / "manager.sqlite3")
    db = Database(vm / "manager.sqlite3")
    names = ("gpt-next-2026-11-05", "gpt-next-mini-2026-11-05", "gpt-next-2026-13-45", "claude-haiku-5-5-20261101")
    for name in names:
        turn(db, name, 202612270900, [(202612270905, 10)], model=name)
    config = config_for(vm)
    # Main receives numbers only, and still recognizes the dated names of models on the price page.
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    models = usage_sync.combined_view(main, config, now=NOW)["models"]
    found = {info["model"]: info["priced_as"] for info in models.values() if info["resolved"]}
    assert found == {"gpt-next-2026-11-05": "gpt-next", "claude-haiku-5-5-20261101": "claude-haiku-5-5"}
    # A price of its own takes over from the undated one.
    own = {**PROVIDER_DOCS, "openai": OPENAI.replace(b"\n\n### Batch", b"\n| gpt-next-2026-11-05 | $7 | $9 | $1 |\n\n### Batch")}
    force_check(main)
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=own.__getitem__, now=NOW + 900)
    info = usage_sync.combined_view(main, config, now=NOW + 900)["models"][model_id("openai", "gpt-next-2026-11-05")]
    assert info["priced_as"] is None and info["price_history"][-1]["rates"]["input"] == 7


def claude_run(db, name, requests, total, *, details=True):
    """One finished Claude run. `requests` are (fresh, read, 5-minute write, 1-hour write, output)."""
    messages = []
    for fresh, read, short, long, output in requests:
        raw = {"input_tokens": fresh, "cache_read_input_tokens": read, "cache_creation_input_tokens": short + long,
               "output_tokens": output, "cache_creation": {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": long}}
        messages.append(("claude-haiku-5-5", claude_host.usage_counts(raw), claude_host.cache_lifetimes(raw)))
    fresh, read, write, output = total
    usage = {"inputTokens": fresh + read + write, "cachedInputTokens": read, "cacheCreationInputTokens": write,
             "outputTokens": output}
    report = {"total": usage, "last": usage, "final": True, "usageAttempt": 1, "accountingProvider": "anthropic",
              "accountingModel": "claude-haiku-5-5", "modelUsage": {"claude-haiku-5-5": usage}}
    if details:
        report["requests"] = claude_host.request_details(messages)
    ids = {"threadId": name, "turnId": "turn"}
    at = epoch(202612271000)
    with db.transaction() as conn:
        conn.execute("""INSERT INTO executions(id,agent_id,thread_id,turn_id,model,status,started_at,finished_at)
            VALUES(?,'manager',?,'turn','claude-haiku-5-5','completed',?,?)""", (name, name, at, at + 60))
        add_event(conn, "thread/tokenUsage/updated", at + 30, {**ids, "tokenUsage": report}, execution=name)


def test_known_request_details_give_a_single_figure(tmp_path):
    requests = [(1000, 50_000, 2000, 0, 300), (500, 150_000, 0, 4000, 700)]
    total = (1500, 200_000, 6000, 1000)
    exact = (1000 * .1 + 50_000 * .01 + 2000 * .125 + 300 * .5 + 500 * .5 + 150_000 * .05 + 4000 * 1 + 700 * 2.5) / MILLION
    for name, details in (("known", True), ("unknown", False)):
        path = tmp_path / name
        claude_run(Database(path / "manager.sqlite3"), "run", requests, total, details=details)
        refresh(path, PROVIDER_DOCS, NOW)
        view = usage_sync.local_view(path, MAIN, now=NOW)
        figure = view["api_equivalent"]
        assert sum(sum(row[4:8]) for row in view["rows"]) == sum(total)
        if details:
            assert figure["usd"] == figure["usd_low"] == pytest.approx(exact)
        else:
            assert figure["usd"] is None and figure["usd_low"] < exact < figure["usd_high"]


def test_one_openai_request_or_a_small_turn_needs_no_range():
    turn_ = Turn()
    turn_.update({"total": {"inputTokens": 150_000, "outputTokens": 5}, "last": {"inputTokens": 150_000, "outputTokens": 5}},
                 MODEL, 202612271000)
    assert turn_.state.keys() == {(*MODEL, 2)}
    # Two requests at once: only their sum was reported, so their sizes stay unknown.
    turn_.update({"total": {"inputTokens": 450_000, "outputTokens": 9}, "last": {"inputTokens": 200_001, "outputTokens": 2}},
                 MODEL, 202612271001)
    assert turn_.state.keys() == {(*MODEL, 0), (*MODEL, 2)}
    small = Turn()
    small.update({"last": {"inputTokens": 90_000, "outputTokens": 5}, "final": True}, MODEL, 202612271000)
    assert small.state.keys() == {(*MODEL, 1)}  # no single request in it can be larger


def test_emergency_repair_keeps_the_same_details():
    raw = {"input_tokens": 5, "cache_read_input_tokens": 250_000, "cache_creation_input_tokens": 30, "output_tokens": 7,
           "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20}}
    ours = emergency_repair.request_details([("m", emergency_repair.claude_usage(raw), emergency_repair.cache_lifetimes(raw))])
    host = claude_host.request_details([("m", claude_host.usage_counts(raw), claude_host.cache_lifetimes(raw))])
    assert ours == host == {"m": {"3": [5, 250_000, 0, 10, 20, 7]}}


def test_an_installation_that_collects_from_nobody_has_prices_too(tmp_path):
    db = three_turns(tmp_path)
    calls = []
    refresh(tmp_path, PROVIDER_DOCS, NOW, calls)
    view = usage_sync.local_view(tmp_path, MAIN, now=NOW)
    assert sorted(calls) == ["anthropic", "openai"] and view["api_equivalent"]["usd"] > 7
    state = usage_sync.load(tmp_path)
    assert state["statuses"] == {} and not any(path.startswith(("days/", "sources/")) for path in state["pending"])
    # A model first seen later the same day is looked up at once, and an idle day costs one check.
    turn(db, "opus", 202612271600, [(202612271605, 10)], model="claude-opus-5-5")
    refresh(tmp_path, PROVIDER_DOCS, NOW + 900, calls)
    refresh(tmp_path, PROVIDER_DOCS, NOW + 1800, calls)
    assert len(calls) == 4


def test_prices_never_leave_their_bounds(tmp_path):
    key = model_id(*MODEL)
    doc = usage_prices.record(usage_prices.model_doc(*MODEL), usage_prices.Price([[1, None, None, None, 2]], 0), NOW)
    usage_prices.validate_model(doc, key)
    for change in ({"verified": 1}, {"priced_as": "gpt-other"}, {"history": doc["history"] * 2},
                   {"history": [{**doc["history"][0], "source": "https://example.com"}]},
                   {"corrections": [{"at": NOW, "from": NOW, "until": NOW - 1, "reason": "r", "rates": [[1, 1, 1, 1, 1]], "over": 0}]},
                   {"corrections": [{"at": NOW, "from": NOW, "until": 0, "reason": "a\nb", "rates": [[1, 1, 1, 1, 1]], "over": 0}]}):
        with pytest.raises(ValueError):
            usage_prices.validate_model({**doc, **change}, key)
    assert usage_protocol.model_witness(*MODEL)[0] == key


PAGES = {provider: (Path(__file__).parent / "price_pages" / f"{provider}.md").read_bytes() for provider in usage_prices.URLS}


def test_the_published_pages_of_27_december_are_read_completely():
    prices, skipped = usage_prices.parse("anthropic", PAGES["anthropic"])
    assert skipped == {} and len(prices) == 23
    assert prices["claude-opus-5-6"] == ([[4 * MILLION, 200_000, 5 * MILLION, 8 * MILLION, 20 * MILLION]], 0)
    assert prices["claude-sonnet-5-6"].rates[0][0] == 2 * MILLION
    assert prices["claude-opus-4-1"].rates[0][4] == 75 * MILLION  # its label carries a linked remark
    assert prices["claude-haiku-5-5"].over == 100_000 and len(prices["claude-haiku-5-5"].rates) == 2
    prices, skipped = usage_prices.parse("openai", PAGES["openai"])
    assert skipped == {} and len(prices) == 24
    assert prices["gpt-6.2-sol"].rates[0] == [2 * MILLION, 100_000, 2_500_000, 5 * MILLION, 10 * MILLION]
    assert prices["gpt-5.4-mini"].rates == [[750_000, 75_000, None, None, 4_500_000]]  # the second table of the section


def reshape(page, header, order, extra):
    """Reorder the columns of the table under this header and add one."""
    lines, inside = page.decode().split("\n"), False
    for index, line in enumerate(lines):
        inside = line.startswith("|") and (inside or line == header)
        if inside:
            cells = line[1:-1].split("|")
            lines[index] = "|" + "|".join([extra if set(cells[0]) - set(" :-") else " --- ", *(cells[i] for i in order)]) + "|"
    return "\n".join(lines).encode()


CLAUDE_HEADER = CLAUDE.decode().split("\n")[3]


@pytest.mark.parametrize("provider, change", [
    ("anthropic", lambda page: page.replace(b"Cache hits and refreshes |", b"  Cache Hits  &  Refreshes<sup>1</sup> |")),
    ("anthropic", lambda page: page.replace(b"Base input tokens", b"**[Base Input Tokens](https://example.com/a)**")),
    ("anthropic", lambda page: page.replace(b"## Model pricing", b"##  Model  Pricing ")),
    ("anthropic", lambda page: page.replace(b"Claude Opus 5.5 |", b"[Claude  Opus 5.5](https://example.com/b)<sup>4</sup> |")),
    ("anthropic", lambda page: page.replace(b"Claude Opus 5.5 |", b"Claude Opus 5.5 ([retired (soon)](https://example.com/b)) |")),
    ("anthropic", lambda page: page.replace(b"$20 / MTok", b"$20 USD/MTok")),
    ("anthropic", lambda page: reshape(page, CLAUDE_HEADER, (5, 0, 3, 1, 2, 4), " Notes ")),
    ("openai", lambda page: page.replace(b"| Model | Input | Output |", b"| MODEL |  input | `Output` |")),
    ("openai", lambda page: page.replace(b"### Standard pricing data\n", b"###  Standard Pricing Data\n\nText.\n\n")),
    ("openai", lambda page: reshape(page, "| Model | Input | Output | Cached input |", (3, 2, 0, 1), " Context ")),
])
def test_harmless_presentation_changes_keep_the_same_prices(provider, change):
    page = PROVIDER_DOCS[provider]
    assert change(page) != page
    assert usage_prices.parse(provider, change(page)) == usage_prices.parse(provider, page)


@pytest.mark.parametrize("label", [b"Claude Opus 5.5 (batch)", b"Claude Opus 5.5 (retired for prompts over 200,000 tokens)"])
def test_a_remark_that_may_change_the_price_is_not_ignored(label):
    prices, skipped = usage_prices.parse("anthropic", CLAUDE.replace(b"Claude Opus 5.5", label))
    assert prices.keys() == {"claude-haiku-5-5"} and "claude-opus-5-5" in skipped


@pytest.mark.parametrize("provider, page, reason", [
    ("anthropic", CLAUDE.replace(b"## Model pricing", b"## Prices"), "no model pricing section"),
    ("anthropic", CLAUDE.replace(b"in USD", b"in EUR"), "unit is not USD per million tokens"),
    ("anthropic", CLAUDE.replace(b"5m cache writes", b"Cache writes"), "expected columns not found"),
    ("anthropic", CLAUDE.replace(b"1h cache writes", b"1h cache writes | 1H cache writes"), "expected columns not found"),
    ("anthropic", CLAUDE.replace(b"/ MTok", b"/ KTok"), "no readable price rows"),
    ("openai", OPENAI.replace(b"\n\n### Batch", b"\n| gpt-a | ask | - | - |\n| gpt-b | ask | - | - |\n\n### Batch"),
     "too many unreadable rows"),
    ("openai", b"\xff", "not UTF-8 text"),
])
def test_a_rejected_page_names_the_failing_check(provider, page, reason):
    with pytest.raises(usage_prices.PageError, match=f"^table not recognised: {reason}$"):
        usage_prices.parse(provider, page)


def serve(monkeypatch, status=200, kind="text/markdown; charset=utf-8", body=b"", error=None):
    """Answer the fixed URL without a network, through urllib's own status and redirect handling."""
    sent = []

    class Https(HTTPSHandler):
        def https_open(self, request):
            sent.append(request)
            if error:
                raise error
            headers = Message()
            headers["Content-Type"], headers["Location"] = kind, "https://example.com/"
            response = addinfourl(io.BytesIO(body), headers, request.full_url, status)
            response.msg, response.read1 = "secret page text", response.fp.read1
            return response

    monkeypatch.setattr(usage_prices, "HTTPSHandler", Https)
    return sent


BANNED = b"---\nerror_code: 1010\nerror_name: browser_signature_banned\n---\n# Error 1010: Access denied\n"


@pytest.mark.parametrize("answer, reason", [
    ({"status": 403, "body": BANNED}, "HTTP status 403"),
    ({"status": 302}, "HTTP status 302"),
    ({"kind": "text/html"}, "wrong content type"),
    ({"body": b"x" * (usage_prices.PRICE_BYTES + 1)}, "page too large"),
    ({"error": OSError("secret")}, "could not connect"),
    ({"error": IncompleteRead(b"secret")}, "could not connect"),
    ({"body": BANNED}, "table not recognised: no {} section"),
])
def test_a_failed_check_reports_its_safe_reason(tmp_path, monkeypatch, caplog, answer, reason):
    three_turns(tmp_path)
    sent = serve(monkeypatch, **answer)
    usage_sync.refresh(tmp_path, now=NOW)
    assert sorted(request.full_url for request in sent) == sorted(usage_prices.URLS.values())  # nothing was followed
    pricing = usage_sync.local_view(tmp_path, MAIN, now=NOW)["pricing"]
    for provider, title in (("openai", "standard pricing data"), ("anthropic", "model pricing")):
        assert pricing[provider]["error"] == reason.format(title)
        assert caplog.messages.count(f"Usage price check failed for {provider}: {reason.format(title)}") == 1
    assert "secret" not in caplog.text and "1010" not in caplog.text


def test_the_request_names_a_client_that_is_not_the_refused_default(monkeypatch):
    sent = serve(monkeypatch, body=PAGES["anthropic"])
    assert usage_prices.fetch("anthropic") == PAGES["anthropic"]
    assert sent[0].get_header("User-agent") == "usage-price-check/1.0"


def test_an_update_retries_at_once_and_prices_earlier_usage_of_the_day(tmp_path, monkeypatch):
    main, vm = tmp_path / "main", tmp_path / "vm"
    turn(Database(main / "manager.sqlite3"), "opus", 202612270900, [(202612270905, MILLION)], model="claude-opus-5-6")
    # A model used only on another installation arrives as a number and is named from the page.
    turn(Database(vm / "manager.sqlite3"), "sonnet", 202612270900, [(202612270905, MILLION)], model="claude-sonnet-5-6")
    config, opus, sonnet = config_for(vm), model_id("anthropic", "claude-opus-5-6"), model_id("anthropic", "claude-sonnet-5-6")
    assert sonnet == 3710211625087775

    def refused(provider):
        raise usage_prices.PageError("HTTP status 403")

    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=refused, now=NOW)
    with usage_sync.writer(main) as state:
        for check in state["pricing"].values():
            del check["app"]  # as recorded by the version before this one
        usage_sync.save(main, state)
    view = usage_sync.combined_view(main, config, now=NOW)
    assert view["api_equivalent"]["unpriced_rows"] == 2 and view["api_equivalent"]["known_usd_low"] == 0
    calls = []
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=lambda p: calls.append(p) or PAGES[p], now=NOW + 60)
    assert sorted(calls) == ["anthropic", "openai"]
    view = usage_sync.combined_view(main, config, now=NOW + 60)
    assert cost(view, opus) == pytest.approx(4, abs=1e-3) and cost(view, sonnet) == pytest.approx(2, abs=1e-3)
    assert view["models"][sonnet]["model"] == "claude-sonnet-5-6" and view["unpriced_models"] == []
    assert view["api_equivalent"]["assumed"] and view["api_equivalent"]["unpriced_rows"] == 0
    assert view["pricing"]["anthropic"]["error"] is None
    calls.clear()
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=calls.append, now=NOW + 120)
    assert calls == []
    monkeypatch.setattr(usage_sync, "app_version", lambda: "next")
    usage_sync.cycle(main, config, pull=remote_pull(vm), fetch=lambda p: calls.append(p) or PAGES[p], now=NOW + 180)
    assert sorted(calls) == ["anthropic", "openai"]


def test_the_collector_process_writes_its_warnings_to_the_service_log(tmp_path, monkeypatch, capfd):
    child = tmp_path / "python"
    child.write_text("#!/bin/sh\necho hidden\necho 'Usage price check failed for anthropic: HTTP status 403' >&2\n")
    child.chmod(0o700)
    monkeypatch.setattr(usage_cli.sys, "executable", str(child))

    async def once():
        running = asyncio.create_task(usage_cli.schedule(tmp_path, None))
        seen = ""
        for _ in range(500):
            seen += capfd.readouterr().err
            if "HTTP status 403" in seen:
                break
            await asyncio.sleep(0.02)
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        return seen

    assert "Usage price check failed for anthropic: HTTP status 403" in asyncio.run(once())
    assert "hidden" not in capfd.readouterr().out
