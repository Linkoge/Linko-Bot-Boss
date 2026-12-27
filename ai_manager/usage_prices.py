"""Fixed public price inputs, the observed price history with its corrections, and USD estimates."""

import hashlib
import re
import time
from bisect import bisect_right
from collections import namedtuple
from decimal import Decimal
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .usage_base import CONTEXT_EDGES, NATIVE_WORKERS, minute, model_id
from .usage_protocol import array, fields, number, require

URLS = {
    "openai": "https://developers.openai.com/api/docs/pricing.md",
    "anthropic": "https://platform.claude.com/docs/en/about-claude/pricing.md",
}
# Truthful and generic. Without it urllib sends its anonymous default, which Anthropic's site refuses with status 403.
USER_AGENT = "usage-price-check/1.0"
PRICE_BYTES = 256 * 1024
FETCH_SECONDS = 7
MAX_RATE = 1_000_000_000_000  # microdollars per million tokens
STALE_SECONDS = 2 * 86400
# Each rate vector is input, read, short-write, long-write, output. A model has one vector, or two when the price
# depends on the prompt size: `over` is then the largest prompt at the first price (0 when the page does not state it).
RATE_NAMES = ("input", "cache_read", "cache_write_short", "cache_write_long", "output")
Price = namedtuple("Price", "rates over")
# Columns are found by their normalised names, so their order and any further columns do not matter.
OPENAI_FLAT = ("model", "input", "output", "cached input")
OPENAI_TIERS = ("model", *(f"{tier} context {field}" for tier in ("short", "long")
                           for field in ("input", "output", "cached input", "30m write", "12h write")))
CLAUDE = ("model", "base input tokens", "5m cache writes", "1h cache writes", "cache hits and refreshes", "output tokens")
# Remarks about who can use a model. One that mentions a condition of the price is not such a remark.
CLAUDE_NOTE = r"(?: \((?:limited availability|retired|deprecated)\b(?!.*(?:prompt|context|token|batch|price|pricing)).*\))?"
CLAUDE_ID = r"claude-(?:opus|sonnet|haiku|fable|mythos)-[0-9]{1,2}(?:-[0-9]{1,2})?(?:-[0-9]{8})?"
# The one sentence that sets the prompt size for every model with Long rates. "Up to" includes the number itself.
OPENAI_LIMIT = re.compile(
    r"for models and service tiers with long rates, use short for requests with up to ([1-9][0-9]{0,2}(?:,[0-9]{3})+) input "
    r"tokens, including cached input\. above \1 input tokens, long rates apply to all input and output tokens in that request\.")
OPENAI_ID = r"(?:gpt|o[1-9]|codex)[a-z0-9.-]{0,79}"
MODEL_PATTERNS = {"openai": OPENAI_ID, "anthropic": CLAUDE_ID}
DATED = {"openai": re.compile(r"(.+)-([0-9]{4}-[0-9]{2}-[0-9]{2})"), "anthropic": re.compile(r"(.+)-([0-9]{8})")}
DATE_FORMATS = {"openai": "%Y-%m-%d", "anthropic": "%Y%m%d"}
SECTIONS = {"openai": "standard pricing data", "anthropic": "model pricing"}
HEADING = re.compile(r"(?m)^(#{1,6})[ \t]+(.+)$")
# What the text before the section may say about its prices: the currency, the unit and the prompt sizes.
STATEMENT = re.compile(r"\busd\b|\bper (?:1m|1 million|million|1k|1,000)\b|\b(?:short|long)\b.*\btokens?\b")
JUMP = 10  # a price that changes by this factor or more waits for the owner
NOT_UNDERSTOOD = "row not understood"
AI = "ai"
MAX_HISTORY = 4096
LATEST = 253402286399  # the last Tbilisi second of the year 9999


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class PageError(ValueError):
    """A failed price check. The message is one of this module's own fixed reasons and never contains page text."""


def expect(condition, reason):
    if not condition:
        raise PageError(reason)


def recognized(condition, check):
    expect(condition, f"table not recognised: {check}")


def fetch(provider):
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler())
    request = Request(URLS[provider], headers={"Accept": "text/markdown", "User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=5) as response:
            expect(response.headers.get_content_type() in ("text/markdown", "text/plain"), "wrong content type")
            parts, size, deadline = [], 0, time.monotonic() + FETCH_SECONDS
            while part := response.read1(16384):
                size += len(part)
                expect(size <= PRICE_BYTES, "page too large")
                expect(time.monotonic() <= deadline, "could not connect: time limit reached")
                parts.append(part)
    except HTTPError as error:
        error.close()
        raise PageError(f"HTTP status {int(error.code)}") from None
    except (OSError, HTTPException):
        raise PageError("could not connect") from None
    return b"".join(parts)


def plain(text):
    """Text without its presentation: links, footnote marks, emphasis, letter case, "&" and spacing."""
    text = re.sub(r"\[([^\[\]]*)\]\([^()\s]*\)", r"\1", text)
    text = re.sub(r"<sup>[0-9*, ]{1,8}</sup>|[*`]", "", text).replace("&amp;", "&").replace("&", " and ")
    return " ".join(re.sub("[\u2010\u2011]", "-", text).split()).casefold()


def named(provider, text):
    """The API names of the models that a piece of page text mentions, also where it writes them as display names."""
    if provider == "openai":
        found = re.findall(r"(?<![a-z0-9.-])(?:gpt-|o[1-9]|codex-)[a-z0-9.-]{0,79}(?: (?:astra|sol|terra|luna|mini|nano|pro)\b)*",
                           plain(text))
        return {name.replace(" ", "-").strip(".-") for name in found}
    found = re.findall(r"claude[ -](opus|sonnet|haiku|fable|mythos)[ -]([0-9]{1,2}(?:[.-][0-9]{1,2})?)(?![0-9]|\.[0-9])"
                       r"(-[0-9]{8})?", plain(text))
    return {f"claude-{family}-{version.replace('.', '-')}{date}" for family, version, date in found}


def excerpt(provider, text):
    """The pricing section with the statements before it that apply to it: all that parse() uses, and all an AI may see.

    Without the known heading it is the first section that prices one of the provider's models, or nothing."""
    headings = list(HEADING.finditer(text))
    ends = [found.start() for found in headings[1:]] + [len(text)]
    chosen = next((found for found in headings if plain(found[2]) == SECTIONS[provider]), None) or next(
        (found for found, end in zip(headings, ends) if any(
            "$" in line and named(provider, line) for line in text[found.end():end].splitlines())), None)
    if not chosen:
        return ""
    end = next((found.start() for found in headings if found.start() > chosen.start() and len(found[1]) <= len(chosen[1])),
               len(text))
    statements = [part.strip() for part in re.split(r"\n\s*\n", text[:chosen.start()])
                  if not part.lstrip().startswith("|") and STATEMENT.search(plain(part))]
    return "\n\n".join([*statements, text[chosen.start():end].strip()])


Page = namedtuple("Page", "table error text digest")


def read_page(provider, raw):
    """What one downloaded page says: parse()'s table or its error, the pricing section and the section's hash."""
    try:
        table, error = parse(provider, raw), ""
    except PageError as failure:
        table, error = None, str(failure)
    except (ValueError, RecursionError):
        table, error = None, "table not recognised: unexpected values"
    text = excerpt(provider, raw.decode("utf-8", "replace")) if len(raw) <= PRICE_BYTES else ""
    return Page(table, error, text, hashlib.sha256(text.encode()).hexdigest() if text else "")


def section(text, title):
    """(the text before a heading, its section up to the next heading of the same or a higher level)."""
    found = next((match for match in re.finditer(r"(?m)^(#{1,6})[ \t]+(.+)$", text) if plain(match[2]) == title), None)
    recognized(found, f"no {title} section")
    rest = text[found.end():]
    end = re.search(r"(?m)^#{1,%d}[ \t]" % len(found[1]), rest)
    return text[:found.start()], rest[:end.start()] if end else rest


def table_rows(text, layouts):
    """(layout, model label, its cells in the layout's order or None) from every table with all columns of a layout."""
    places = width = None
    known = inside = False
    for line in map(str.strip, text.splitlines()):
        if len(line) < 2 or not line.startswith("|") or not line.endswith("|"):
            inside = False
            continue
        cells = [plain(value) for value in line[1:-1].split("|")]
        if not inside:
            inside, places, width = True, None, len(cells)
            for layout in layouts:
                if all(cells.count(name) == 1 for name in layout):
                    known, places = True, (layout, [cells.index(name) for name in layout])
                    break
        elif places and not all(re.fullmatch(r":?-+:?", c) for c in cells):
            layout, (label, *columns) = places
            if len(cells) == width:
                yield layout, cells[label], [cells[column] for column in columns]
            elif label < len(cells):
                yield layout, cells[label], None
    recognized(known, "expected columns not found")


def rate(cell, provider):
    if cell in ("-", "\u2013", "\u2014"):
        return None
    unit = r"(?: usd)? ?/ ?mtok" if provider == "anthropic" else ""
    match = re.fullmatch(r"\$(\d{1,6}(?:\.\d{1,6})?)" + unit, cell)
    require(match is not None)
    return number(int(Decimal(match[1]) * 1_000_000), high=MAX_RATE)


def openai_limit(text):
    """The largest prompt at Short rates that the page states for all models with Long rates, or 0 when it is not certain:
    the known sentence is missing or worded differently, or another one also speaks of token counts of Short or Long."""
    told = [words for part in re.split(r"\n\s*\n", text) if not part.lstrip().startswith("|")
            and re.search(r"\b(?:short|long)\b", words := plain(part)) and re.search(r"[0-9]k?\b[^.]*\btokens?\b", words)]
    match = OPENAI_LIMIT.fullmatch(told[0]) if len(told) == 1 else None
    return int(match[1].replace(",", "")) if match else 0


def openai_row(layout, label, cells, limit):
    """(model, tiers): no tiers for a label with unknown wording, None for unreadable cells. A size in the label itself
    goes before the page's general `limit`."""
    if not (found := re.match(OPENAI_ID, label)):
        return None, None
    match = re.fullmatch(f"({OPENAI_ID})(?: \\(<([1-9][0-9]{{0,4}})k context length\\))?", label)
    if not match:
        return found[0], []
    if cells is None:
        return match[1], None
    try:
        prices = [rate(v, "openai") for v in cells]
    except ValueError:
        return match[1], None
    if layout == OPENAI_FLAT:
        i, o, r = prices
        return match[1], [("flat", 0, [i, r, None, None, o])]
    # "<272K" is a strict bound, so the largest prompt at the first price is one token less.
    over = int(match[2]) * 1000 - 1 if match[2] else limit
    tiers = []
    for offset, tier in ((0, "short"), (5, "long")):
        i, o, r, short, long = prices[offset:offset + 5]
        if any(v is not None for v in (i, o, r, short, long)):
            tiers.append((tier, over, [i, r, short, long, o]))
    return match[1], tiers


def openai_tables(text):
    before, block = section(text, SECTIONS["openai"])
    recognized(any(re.fullmatch(r"prices (?:are )?per (?:1m|1 million|million) tokens\.?", plain(line))
                   for line in before.splitlines()), "unit is not USD per million tokens")
    limit = openai_limit(before + "\n\n" + block)
    for row in table_rows(block, (OPENAI_FLAT, OPENAI_TIERS)):
        yield openai_row(*row, limit)


def anthropic_row(layout, label, cells):
    # The first-party ID naming convention for these table labels is exact. No family fallback is applied.
    found = re.match(r"claude (opus|sonnet|haiku|fable|mythos) ([0-9]{1,2}(?:\.[0-9]{1,2})?)(?![0-9.])", label)
    if not found:
        return None, None
    model = f"claude-{found[1]}-{found[2].replace('.', '-')}"
    tier = re.fullmatch(r"(?: \(for prompts (up to|over) ([1-9][0-9]{0,2}(?:,[0-9]{3})+) tokens\))?" + CLAUDE_NOTE, label[found.end():])
    if not tier:
        return model, []
    if cells is None:
        return model, None
    try:
        i, short, long, r, o = (rate(v, "anthropic") for v in cells)
    except ValueError:
        return model, None
    over = int(tier[2].replace(",", "")) if tier[2] else 0
    return model, [({"up to": "short", "over": "long", None: "flat"}[tier[1]], over, [i, r, short, long, o])]


def anthropic_tables(text):
    before, block = section(text, SECTIONS["anthropic"])
    recognized("all prices are in usd" in plain(before) and "mtok: million tokens" in plain(block),
               "unit is not USD per million tokens")
    for row in table_rows(block, (CLAUDE,)):
        yield anthropic_row(*row)


def parse(provider, raw):
    """({model: Price}, {model: why its row was skipped}). One bad row costs only its own model.

    A page without the known structure and units, or with more unreadable rows than good ones, is rejected as a whole."""
    expect(len(raw) <= PRICE_BYTES, "page too large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PageError("table not recognised: not UTF-8 text") from None
    parser = {"openai": openai_tables, "anthropic": anthropic_tables}[provider]
    found, skipped, unreadable = {}, {}, 0
    for model, tiers in parser(text):
        if model is None:
            continue  # another product, not one of the models this page prices per token
        kept = found.setdefault(model, {})
        unreadable += tiers is None
        if not re.fullmatch(MODEL_PATTERNS[provider], model) or not tiers:
            skipped[model] = NOT_UNDERSTOOD
        for tier, over, vector in tiers or ():
            if tier in kept or vector[0] is None or vector[4] is None:
                skipped[model] = NOT_UNDERSTOOD
            kept[tier] = over, vector
    prices = {}
    for model, tiers in found.items():
        if model in skipped:
            continue
        if set(tiers) not in ({"flat"}, {"short", "long"}) or len({over for over, _ in tiers.values()}) > 1:
            skipped[model] = NOT_UNDERSTOOD
            continue
        prices[model] = Price([tiers[t][1] for t in ("flat", "short", "long") if t in tiers],
                              next(iter(tiers.values()))[0])
    recognized(prices, "no readable price rows")
    recognized(len(prices) >= unreadable, "too many unreadable rows")
    recognized(len(found) <= 512, "too many models")
    return prices, skipped


def undated(provider, name):
    """The official undated name that a dated model ID extends, or nothing."""
    match = DATED[provider].fullmatch(name)
    if match:
        try:
            time.strptime(match[2], DATE_FORMATS[provider])
            return match[1]
        except ValueError:
            pass
    return ""


def check_price(rates, over):
    number(over, high=10**9)
    require(array(rates, 2) and (len(rates) == 2 or not over))
    for vector in rates:
        require(len(array(vector, 5)) == 5 and vector[0] is not None and vector[4] is not None)
        for value in vector:
            if value is not None:
                number(value, high=MAX_RATE)


def validate_model(doc, key):
    fields(doc, {"provider", "model", "priced_as", "history", "corrections", "verified_at", "verified"})
    provider, model = doc["provider"], doc["model"]
    require(type(provider) is str and provider in URLS and type(model) is str
            and re.fullmatch(MODEL_PATTERNS[provider], model) and model_id(provider, model) == key)
    require(doc["priced_as"] in ("", undated(provider, model)))
    verified = number(doc["verified_at"], high=LATEST)
    require(type(doc["verified"]) is bool)
    previous = 0
    for entry in array(doc["history"], MAX_HISTORY):
        fields(entry, {"at", "source", "rates", "over"} | ({"origin"} & entry.keys()))
        require(entry.get("origin", AI) == AI)  # absent: read by the script
        require(number(entry["at"], 1, LATEST) > previous and entry["source"] == URLS[provider])
        previous = entry["at"]
        check_price(entry["rates"], entry["over"])
    require(bool(previous) == bool(verified) and previous <= verified and (not doc["verified"] or verified))
    recorded = 0
    for entry in array(doc["corrections"], MAX_HISTORY):
        fields(entry, {"at", "from", "until", "reason", "rates", "over"})
        require(number(entry["at"], 1, LATEST) >= recorded)
        recorded = entry["at"]
        start, until = number(entry["from"], 1, LATEST), number(entry["until"], high=LATEST)
        require(not until or start < until)
        require(type(entry["reason"]) is str and entry["reason"] == clean_reason(entry["reason"]) != "")
        check_price(entry["rates"], entry["over"])


def clean_reason(text):
    return "".join(char for char in " ".join(text.split()) if char.isprintable())[:200].strip()


def model_doc(provider, name):
    return {"provider": provider, "model": name, "priced_as": "", "history": [], "corrections": [],
            "verified_at": 0, "verified": False}


def jumps(doc, price, now):
    """Whether a page price is so far from the last one that it is rather an error, of the page or of its reading.

    A price near the owner's correction in force is not: that is also how the owner accepts a held price."""
    if not doc["history"] and not doc["corrections"]:
        return False
    applied = Timeline(doc).at(minute(now))
    known = [*doc["history"][-1:], *([applied.entry] if applied and applied.corrected else [])]
    return bool(known) and all(far(entry["rates"], price.rates) for entry in known)


def far(old, new):
    for index, vector in enumerate(new):
        for before, after in zip(old[min(index, len(old) - 1)], vector):
            if before is not None and after is not None and before != after \
                    and max(before, after) >= JUMP * min(before, after):
                return True
    return False


def record(doc, price, now, priced_as="", by_ai=False):
    """Note a verified page price. Every change is a new entry with its own time, also within one day."""
    history = list(doc["history"])
    if now < doc["verified_at"]:
        return doc
    rates, over = price
    if not history or history[-1]["rates"] != rates or over and history[-1]["over"] and over != history[-1]["over"]:
        if history and now <= history[-1]["at"]:
            return doc
        require(len(history) < MAX_HISTORY)
        history.append({"at": now, "source": URLS[doc["provider"]], "rates": rates, "over": over,
                        **({"origin": AI} if by_ai else {})})
    elif over:
        history[-1] = {**history[-1], "over": over}  # the same price; at most the size of its first tier was unknown
    return {**doc, "history": history, "priced_as": priced_as, "verified_at": now, "verified": True}


def correct(doc, price, start, until, reason, now):
    """Append a correction. Nothing already recorded is changed."""
    reason = clean_reason(reason)
    require(reason and start < (until or LATEST) and len(doc["corrections"]) < MAX_HISTORY)
    check_price(*price)
    entry = {"at": max(now, *(old["at"] for old in doc["corrections"]), 1), "from": start, "until": until,
             "reason": reason, "rates": price.rates, "over": price.over}
    return {**doc, "corrections": [*doc["corrections"], entry]}


def correction_end(doc, entry):
    """An open correction holds until the script reads a different price than the page showed when the correction was made.
    A price that AI read never ends it."""
    return entry["until"] or next((seen["at"] for seen in doc["history"]
                                   if seen["at"] > max(entry["at"], entry["from"]) and seen.get("origin") != AI), 0)


Applied = namedtuple("Applied", "entry assumed corrected")


class Timeline:
    """Which price applies at a minute: the newest correction covering it, else the last price observed by then.

    Usage before the first known price takes that price and is marked as assumed."""

    def __init__(self, doc):
        self.stale_after = doc["verified_at"] + STALE_SECONDS if doc["verified"] else 0
        history, corrections = doc["history"], doc["corrections"]
        changes = {0, *(minute(entry["at"]) for entry in history)}
        spans = []
        for entry in reversed(corrections):
            start, end = minute(entry["from"]), correction_end(doc, entry)
            end = minute(end) if end else 10**12
            spans.append((start, end, entry))
            changes |= {start, end}
        self.starts, self.applied = sorted(changes), []
        first = history[0] if history else min(corrections, key=lambda entry: entry["from"], default=None)
        for at in self.starts:
            entry = next((entry for start, end, entry in spans if start <= at < end), None)
            if entry:
                applied = Applied(entry, False, True)
            else:
                seen = next((entry for entry in reversed(history) if minute(entry["at"]) <= at), None)
                applied = Applied(seen or first, seen is None, False)
            self.applied.append(applied if applied.entry else None)

    def at(self, when):
        return self.applied[bisect_right(self.starts, when) - 1]


def tier(entry, band):
    """The rate vectors that can apply to a request of this context band."""
    rates, over = entry["rates"], entry["over"]
    if len(rates) == 2 and band and over:
        low = 0 if band == 1 else CONTEXT_EDGES[band - 2]
        high = CONTEXT_EDGES[band - 1] if band <= len(CONTEXT_EDGES) else None
        # Band edges themselves are recorded as unknown, so one token around a limit decides nothing here.
        if high is not None and high - 1 <= over:
            return rates[:1]
        if low >= over:
            return rates[1:]
    return rates


class Evidence:
    """What recorded details show about usage that lacks them, over everything the reader holds, not just a chosen range."""

    # Without any evidence: the providers' standard short cache lifetime, and the price of a prompt below the size limit.
    LONG_WRITES = LARGE_PROMPTS = 0

    def __init__(self, providers):
        self.providers = providers  # model ID -> provider
        self.writes, self.bands = {}, {}

    def add(self, model, worker, band, values):
        short, long = values[10], values[11]
        if short or long:
            seen = self.writes.setdefault((model, worker), [0, 0])
            seen[0] += short
            seen[1] += long
        if band:
            for measure, amount in enumerate(values[:4]):
                if amount:
                    seen = self.bands.setdefault((model, measure), {})
                    seen[band] = seen.get(band, 0) + amount

    def long_writes(self, model, worker):
        """The share of cache writes of unknown lifetime that take the 1-hour price."""
        if worker in NATIVE_WORKERS and self.providers.get(model) == "anthropic":
            return 1  # how these runs are configured
        short, long = self.writes.get((model, worker), (0, 0))
        return long / (short + long) if short + long else self.LONG_WRITES

    def large_prompts(self, model, measure, entry):
        """The share of tokens of unknown prompt size that take the price of large prompts."""
        sizes = [0, 0]
        for band, amount in self.bands.get((model, measure), {}).items():
            if len(vectors := tier(entry, band)) == 1:
                sizes[vectors[0] is entry["rates"][1]] += amount
        return sizes[1] / sum(sizes) if any(sizes) else self.LARGE_PROMPTS


UNPRICED = {"usd_low": None, "usd_high": None, "usd_best": None}


def estimate(timeline, when, tokens, now, *, band=0, short=0, long=0, model=0, worker=0, evidence=None):
    """USD for one group of tokens at its minute, or None without tokens. A single figure unless details are unknown.

    `usd_best` is that figure, or the most likely one between the lowest and the highest by `evidence`."""
    if not any(tokens):
        return None
    applied = timeline.at(when) if timeline else None
    if not applied:
        return {**UNPRICED, "stale": False, "assumed": False}
    evidence = evidence or Evidence({})
    entry, assumed, _ = applied
    flags = {"stale": now >= timeline.stale_after, "assumed": assumed}
    fresh, read, write, output = tokens
    low = high = best = 0
    vectors = tier(entry, band)
    for measure, amount, columns in ((0, fresh, (0,)), (1, read, (1,)), (2, short, (2,)), (2, long, (3,)),
                                     (2, write - short - long, (2, 3)), (3, output, (4,))):
        if amount:
            options = [[vector[column] for column in columns] for vector in vectors]
            flat = [value for option in options for value in option]
            if None in flat:
                return {**UNPRICED, **flags}
            low += amount * min(flat)
            high += amount * max(flat)
            prices = options[0]
            if len(options) == 2:  # a known size that the page's limit still divides says nothing about its own share
                share = Evidence.LARGE_PROMPTS if band else evidence.large_prompts(model, measure, entry)
                prices = [a + (b - a) * share for a, b in zip(*options)]
            if len(prices) == 2:
                prices = [prices[0] + (prices[1] - prices[0]) * evidence.long_writes(model, worker)]
            best += amount * prices[0]
    return {"usd_low": low / 10**12, "usd_high": high / 10**12, "usd_best": min(max(best, low), high) / 10**12, **flags}


def dollars(vector):
    return {name: None if value is None else value / 10**6 for name, value in zip(RATE_NAMES, vector)}


def described(doc):
    """The whole history for the owner's API, oldest first. Corrected entries stay visible."""
    entries = [{"kind": "observed", "from": entry["at"], "until": None, "recorded_at": entry["at"],
                "origin": entry.get("origin", "script"), "source": entry["source"], "reason": None, **shown(entry)} for entry in doc["history"]]
    entries += [{"kind": "correction", "from": entry["from"], "until": correction_end(doc, entry) or None,
                 "recorded_at": entry["at"], "origin": "owner", "source": None, "reason": entry["reason"], **shown(entry)}
                for entry in doc["corrections"]]
    return sorted(entries, key=lambda entry: entry["recorded_at"])


def shown(entry):
    return {"rates": dollars(entry["rates"][0]), "long_context_rates": dollars(entry["rates"][1]) if entry["rates"][1:] else None,
            "long_context_over": entry["over"] or None}
