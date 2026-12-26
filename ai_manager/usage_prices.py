"""Fixed public price inputs and USD estimates for aggregates with no request-level tiers."""

import re
import time
from decimal import Decimal
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .usage_protocol import array, calendar, fields, number, require
from .usage_summary import day, model_id

URLS = {
    "openai": "https://developers.openai.com/api/docs/pricing.md",
    "anthropic": "https://platform.claude.com/docs/en/about-claude/pricing.md",
}
PRICE_BYTES = 256 * 1024
MAX_RATE = 1_000_000_000_000  # microdollars per million tokens
STALE_SECONDS = 2 * 86400
# Each rate vector is input, read, short-write, long-write, output.
OPENAI_FLAT = ["Model", "Input", "Output", "Cached input"]
OPENAI_TIERS = ["Model", *(f"{tier} context {field}" for tier in ("Short", "Long")
                           for field in ("input", "output", "cached input", "30m write", "12h write"))]
CLAUDE = ["Model", "Base input tokens", "5m cache writes", "1h cache writes", "Cache hits and refreshes", "Output tokens"]
CLAUDE_ID = r"claude-(?:opus|sonnet|haiku|fable|mythos)-[0-9]{1,2}(?:-[0-9]{1,2})?(?:-[0-9]{8})?"
OPENAI_ID = r"(?:gpt|o[1-9]|codex)[a-z0-9.-]{0,79}"
MODEL_PATTERNS = {"openai": OPENAI_ID, "anthropic": CLAUDE_ID}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(provider):
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler())
    request = Request(URLS[provider], headers={"Accept": "text/markdown"})
    with opener.open(request, timeout=5) as response:
        require(response.headers.get_content_type() in ("text/markdown", "text/plain"))
        parts, size, deadline = [], 0, time.monotonic() + 7
        while part := response.read1(16384):
            size += len(part)
            require(size <= PRICE_BYTES and time.monotonic() <= deadline)
            parts.append(part)
    return b"".join(parts)


def table_rows(lines, headers):
    current = None
    for line in lines:
        if not line.startswith("|") or not line.endswith("|"):
            current = None
            continue
        cells = [value.strip() for value in line[1:-1].split("|")]
        if cells in headers:
            current = cells
        elif current and len(cells) == len(current) and not all(re.fullmatch(r":?-+:?", c) for c in cells):
            yield current, cells


def rate(cell, provider):
    if cell == "-":
        return None
    unit = r" / MTok(?:<sup>[1-3]</sup>)?" if provider == "anthropic" else ""
    match = re.fullmatch(r"\$(\d{1,6}(?:\.\d{1,6})?)" + unit, cell)
    require(match is not None)
    return number(int(Decimal(match[1]) * 1_000_000), high=MAX_RATE)


def openai_tables(text):
    before, sep, block = text.partition("### Standard pricing data\n")
    require(sep and re.search(r"(?m)^\s*Prices per 1M tokens\.\s*$", before))
    for header, (label, *cells) in table_rows(block.split("\n\n", 1)[0].splitlines(), [OPENAI_FLAT, OPENAI_TIERS]):
        match = re.fullmatch(f"({OPENAI_ID})(?: \\(<272K context length\\))?", label)
        if not match:
            continue
        model = match[1]
        prices = [rate(v, "openai") for v in cells]
        if header == OPENAI_FLAT:
            i, o, r = prices
            yield model, "flat", [i, r, None, None, o]
        else:
            for offset, tier in ((0, "short"), (5, "long")):
                i, o, r, short, long = prices[offset:offset + 5]
                if any(v is not None for v in (i, o, r, short, long)):
                    yield model, tier, [i, r, short, long, o]


def anthropic_tables(text):
    before, sep, block = text.partition("## Model pricing\n")
    require(sep and "All prices are in USD." in before and "MTok:** Million tokens." in block)
    for _, (label, *cells) in table_rows(block.split("\n## ", 1)[0].splitlines(), [CLAUDE]):
        match = re.fullmatch(r"Claude (Opus|Sonnet|Haiku|Fable|Mythos) ([0-9]{1,2}(?:\.[0-9]{1,2})?)"
                             r"(?: \(for prompts (up to|over) 100,000 tokens\))?", label)
        if not match:
            continue
        # The first-party ID naming convention for these table labels is exact. No family,
        # date-suffix or tier fallback is applied to an observed model ID.
        model = f"claude-{match[1].lower()}-{match[2].replace('.', '-')}"
        i, short, long, r, o = (rate(v, "anthropic") for v in cells)
        yield model, {"up to": "short", "over": "long", None: "flat"}[match[3]], [i, r, short, long, o]


def parse(provider, raw):
    require(len(raw) <= PRICE_BYTES)
    parser = {"openai": openai_tables, "anthropic": anthropic_tables}[provider]
    found = {}
    for model, tier, vector in parser(raw.decode("utf-8")):
        tiers = found.setdefault(model, {})
        require(tier not in tiers and vector[0] is not None and vector[4] is not None)
        tiers[tier] = vector
    require(0 < len(found) <= 512)
    for tiers in found.values():
        require(set(tiers) in ({"flat"}, {"short", "long"}))
    return {model: [tiers[t] for t in ("flat", "short", "long") if t in tiers] for model, tiers in found.items()}


def validate_model(doc, key):
    fields(doc, {"provider", "model", "history", "verified_at", "verified"})
    provider, model = doc["provider"], doc["model"]
    require(type(provider) is str and provider in URLS and type(model) is str
            and re.fullmatch(MODEL_PATTERNS[provider], model) and model_id(provider, model) == key)
    verified = number(doc["verified_at"], high=253402286399)  # latest Tbilisi timestamp in year 9999
    require(type(doc["verified"]) is bool)
    previous = 0
    for entry in array(doc["history"], 4096):
        fields(entry, {"effective_day", "rates"})
        effective = calendar(entry["effective_day"])
        require(effective > previous)
        previous = effective
        rates = array(entry["rates"], 2)
        require(rates)
        for vector in rates:
            require(len(array(vector, 5)) == 5 and vector[0] is not None and vector[4] is not None)
            for value in vector:
                if value is not None:
                    number(value, high=MAX_RATE)
    require(bool(previous) == bool(verified) and previous <= day(verified) and (not doc["verified"] or verified))


def model_doc(provider, name):
    return {"provider": provider, "model": name, "history": [], "verified_at": 0, "verified": False}


def record(doc, rates, today, now):
    history = list(doc["history"])
    if history and (today < history[-1]["effective_day"] or now < doc["verified_at"]):
        return doc
    if not history or history[-1]["rates"] != rates:
        entry = {"effective_day": today, "rates": rates}
        if history and today == history[-1]["effective_day"]:
            history[-1] = entry
        else:
            history.append(entry)
    return {**doc, "history": history, "verified_at": now, "verified": True}


def estimate(doc, when, tokens, now):
    if not any(tokens):
        return None
    rates = next((p["rates"] for p in reversed(doc["history"]) if p["effective_day"] <= when), None) if doc else None
    stale = bool(doc and doc["history"] and (not doc["verified"] or now - doc["verified_at"] >= STALE_SECONDS))
    if not rates:
        return {"usd_low": None, "usd_high": None, "stale": stale}
    # Aggregation discarded the cache write TTL and per-request context sizes. Bound the
    # equivalent standard API estimate across all applicable published rates.
    columns = [[v[0] for v in rates], [v[1] for v in rates],
               [value for v in rates for value in v[2:4]], [v[4] for v in rates]]
    if any(n and None in options for n, options in zip(tokens, columns)):
        return {"usd_low": None, "usd_high": None, "stale": stale}
    low = sum(n * min(options) for n, options in zip(tokens, columns) if n)
    high = sum(n * max(options) for n, options in zip(tokens, columns) if n)
    return {"usd_low": low / 10**12, "usd_high": high / 10**12, "stale": stale}
