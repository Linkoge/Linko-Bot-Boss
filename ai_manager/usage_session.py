"""What one run added to a resumed Claude session.

Claude Code restores a session's counter when it resumes it, so the `modelUsage` of a result covers the whole session so
far. The counter is saved when a run ends, but not when the run is killed. An older version may count each run alone.

Usage is {model: [fresh input, cache read, cache write, output]}. claude_host.py loads this file by its path, because it
runs alone. Standard library only."""

KEPT = 20  # earlier totals of a session worth remembering: a counter can only fall back to one of the last few


def size(usage):
    """The four measures over all models."""
    return tuple(map(sum, zip((0, 0, 0, 0), *usage.values())))


def since(total, base):
    """What `total` holds beyond `base`, or None when it does not continue it."""
    if not base.keys() <= total.keys():
        return None
    rest = {name: [a - b for a, b in zip(counts, base.get(name, (0, 0, 0, 0)))] for name, counts in total.items()}
    if any(value < 0 for counts in rest.values() for value in counts):
        return None
    return {name: counts for name, counts in rest.items() if any(counts)}


def request_totals(requests):
    """The sum of a run's own requests, reported as {model: {band: [fresh, read, three kinds of writes, output]}}."""
    return {name: [sum(part[index] for part in bands.values() for index in measure) for measure in ((0,), (1,), (2, 3, 4), (5,))]
            for name, bands in requests.items()}


def run_usage(total, own, earlier, known=True):
    """The usage of the run that reported the session total, or None when only its `own` messages can tell.

    `earlier` are the session's previous totals, oldest first. `known` is false when the counter's value at the start of
    this run is uncertain: an earlier total is missing, or a run in between ended without one. A result can hold more
    than the messages do, such as Claude Code's own compaction, so the difference is preferred wherever it is certain."""
    if known and not earlier:
        return total
    shares = [share for base in (*reversed(earlier), {}) if (share := since(total, base)) is not None]
    seen = size(own)
    for share in shares:
        if size(share)[:3] == seen[:3]:
            return share  # exactly the prompts of its messages
    if not known:
        return None
    # The newest total comes first, and the last share is the whole result: the counter restarted, or covers one run.
    share = min(shares, key=lambda share: sum(abs(a - b) for a, b in zip(size(share), seen)))
    return share if all(a >= b for a, b in zip(size(share), seen)) else None
