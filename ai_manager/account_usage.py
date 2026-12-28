"""Account quota metadata only; never submits inference. The app server never reads credentials; only the
Claude host reads its stored login, solely for a read-only usage request."""

import asyncio
import json
import logging
import math
import os
import time


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def timestamp(value):
    return value if number(value) and 0 < value <= 253402300799 else None


def reset_credits(raw):
    raw = raw if isinstance(raw, dict) else {}
    count = raw.get("availableCount")
    count = count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None
    details = raw.get("credits")
    credits = None if not isinstance(details, list) else [
        {"expires_at": timestamp(c.get("expiresAt")),
         "expiration_known": "expiresAt" in c and (c["expiresAt"] is None or timestamp(c["expiresAt"]) is not None)}
        for c in details if isinstance(c, dict) and c.get("status") == "available"
    ]
    return {"available_count": count, "credits": credits}


def window_label(minutes, slot):
    if minutes == 300:
        return "Five-hour allowance"
    if minutes == 10080:
        return "Weekly allowance"
    if minutes is None:
        return f"{slot.title()} window (duration unavailable)"
    if minutes % 1440 == 0:
        return f"{minutes / 1440:g}-day allowance"
    if minutes % 60 == 0:
        return f"{minutes / 60:g}-hour allowance"
    return f"{minutes:g}-minute allowance"


class AccountUsage:
    refresh_seconds = 60
    stale_seconds = 180
    kept_accounts = 5

    def __init__(self, server, clock=time.time, monotonic=time.monotonic, provider=None, path=None):
        self.server, self.clock, self.monotonic = server, clock, monotonic
        self.provider = provider
        # Last known limit values per account digest, for display only (never part of `buckets`).
        self.path = path
        self.kept = self.load()
        self.account = None  # The digest of the signed-in account; None until confirmed.
        self.reading = False
        self.keeping = None
        self.lock = asyncio.Lock()
        self.buckets = {}
        self.resets = reset_credits(None)
        self.observed_at = None
        self.last_attempt = None
        self.last_successful_refresh = None
        self.attempt_mono = None
        self.error = None
        self.generation = 0
        server.usage_listener = self.update
        server.usage_invalidate = self.invalidate

    def invalidate(self):
        self.generation += 1
        self.account = None
        self.clear()
        self.attempt_mono = None
        self.last_attempt = None
        self.error = None

    def clear(self):
        self.buckets.clear()
        self.resets = reset_credits(None)
        self.observed_at = None
        self.last_successful_refresh = None

    def load(self):
        try:
            kept = json.loads(self.path.read_text()) if self.path else {}
        except (OSError, ValueError):
            kept = {}
        if not isinstance(kept, dict) or not isinstance(kept.get("accounts"), dict):
            kept = {"account": None, "since": 0, "switched": False, "accounts": {}}
        return kept

    def save(self):
        if not self.path:
            return
        temporary = self.path.with_suffix(".tmp")
        try:
            with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
                json.dump(self.kept, handle)
            temporary.replace(self.path)
        except OSError:
            logging.getLogger(__name__).warning("The last known account usage could not be saved")

    async def confirm(self):
        """Ask whose readings these are. A different account (or a sign-out) drops the live readings."""
        identify = getattr(self.server, "account_identity", None)
        try:
            found = await asyncio.wait_for(identify(), 10) if identify else None
        except Exception:
            found = None
        self.account = found or None
        previous = self.kept.get("account")
        if found is not None and found != previous:
            # Readings observed before now cannot be attributed to this account.
            self.kept.update(account=found, since=self.clock())
            if previous is not None:
                self.kept["switched"] = True
                self.clear()
                self.attempt_mono = None
            self.save()
        return found

    def remember(self):
        """Keep the newest five-hour and weekly values of the confirmed account: percentage and times only."""
        if not self.account:
            return
        accounts = self.kept["accounts"]
        kept = dict(accounts.get(self.account) or {})
        names = (self.provider,) if self.provider else ("codex", "claude")
        for bucket in self.view()["buckets"]:
            for window in bucket["windows"] if bucket["id"] in names else []:
                key = f"{window['duration_minutes']:g}" if window["duration_minutes"] else None
                if (key in ("300", "10080") and window["remaining_percent"] is not None
                        and window["observed_at"] >= self.kept["since"]
                        and window["observed_at"] >= kept.get(key, {}).get("observed_at", 0)):
                    kept[key] = {k: window[k] for k in ("remaining_percent", "resets_at", "observed_at")}
        if kept and kept != accounts.get(self.account):
            accounts.pop(self.account, None)
            accounts[self.account] = kept
            for old in list(accounts)[:-self.kept_accounts]:
                del accounts[old]
            self.save()

    async def keep(self):
        """A reading that arrived as a notification: confirm its account again before saving it."""
        async with self.lock:
            await self.confirm()
            self.remember()

    def update(self, payload, replace=False):
        if replace:
            self.buckets.clear()
            self.resets = reset_credits(None)
        if not isinstance(payload, dict):
            return
        self.observed_at = timestamp(payload.get("observedAt")) or self.clock()
        self.resets = reset_credits(payload.get("rateLimitResetCredits"))
        if self.resets["available_count"] is not None:
            self.last_successful_refresh = self.observed_at
        mapping = payload.get("rateLimitsByLimitId")
        if isinstance(mapping, dict):
            candidates = mapping.items()
        else:
            snapshot = payload.get("rateLimits")
            candidates = [(snapshot.get("limitId") or "codex", snapshot)] if isinstance(snapshot, dict) else []
        for key, value in candidates:
            if isinstance(key, str) and isinstance(value, dict):
                observed = self.observed_at
                self.buckets[key] = (value, observed)
                credits = self.credit_view(value.get("credits"))
                if key in ("codex", "claude") and any(v is not None for v in credits.values()):
                    self.last_successful_refresh = observed
                # Only usable account metadata establishes successful freshness.
                if key in ("codex", "claude") and any(
                    isinstance(value.get(slot), dict)
                    and value[slot].get("windowDurationMins") in (300, 10080)
                    and number(value[slot].get("usedPercent"))
                    and value[slot]["usedPercent"] >= 0
                    for slot in ("primary", "secondary")
                ):
                    self.last_successful_refresh = observed
        if self.account and not self.reading and (self.keeping is None or self.keeping.done()):
            self.keeping = asyncio.get_running_loop().create_task(self.keep())

    async def read(self):
        async with self.lock:
            if self.attempt_mono is None or self.monotonic() - self.attempt_mono >= self.refresh_seconds:
                generation = self.generation
                self.attempt_mono, self.last_attempt = self.monotonic(), self.clock()
                self.reading = True
                try:
                    try:
                        await asyncio.wait_for(self.server.start(), 15)
                        # Initializing/reconnecting emits account/updated; it invalidates
                        # old-account readings before this authenticated metadata read.
                        generation = self.generation
                        self.attempt_mono, self.last_attempt = self.monotonic(), self.clock()
                        await self.confirm()
                        payload = await self.server.request(
                            "account/rateLimits/read", {}, timeout=10
                        )
                        if generation == self.generation:
                            self.update(payload, replace=True)
                            self.error = None
                    except Exception:
                        # Arbitrary transport error text can contain private diagnostics.
                        if generation == self.generation:
                            self.error = "Account usage refresh failed. Last available readings may be stale."
                    # Again afterwards, also after a failure: an account change during the read discards its result.
                    await self.confirm()
                    self.remember()
                finally:
                    self.reading = False
        return self.view()

    def view(self):
        now = self.clock()
        buckets = []
        for key, (raw, observed) in sorted(self.buckets.items()):
            windows = []
            for slot in ("primary", "secondary"):
                source = raw.get(slot)
                if not isinstance(source, dict):
                    continue
                used = source.get("usedPercent")
                used = used if number(used) and used >= 0 else None
                minutes = source.get("windowDurationMins")
                minutes = minutes if number(minutes) and minutes > 0 else None
                reset = timestamp(source.get("resetsAt"))
                expired = reset is not None and reset <= now
                window_observed = timestamp(source.get("observedAt")) or observed
                if self.kept.get("switched") and window_observed < self.kept["since"]:
                    continue  # A saved reading of the previous account (the Claude host keeps one on disk).
                windows.append({
                    "observed_at": window_observed, "slot": slot, "label": window_label(minutes, slot), "duration_minutes": minutes,
                    "used_percent": used, "remaining_percent": max(0, 100 - used) if used is not None else None,
                    "resets_at": reset, "reset_in_seconds": max(0, reset - now) if reset is not None else None,
                    "reset_passed": expired, "stale": bool(self.error) or now - window_observed >= self.stale_seconds or expired,
                })
            buckets.append({
                "id": key, "name": raw.get("limitName") or key, "plan": raw.get("planType"),
                "observed_at": observed, "windows": windows,
                "credits": self.credit_view(raw.get("credits")),
            })
        metadata_known = self.resets["available_count"] is not None or any(
            b["credits"]["balance"] is not None or b["credits"]["has_credits"] is not None
            or b["credits"]["unlimited"] is not None for b in buckets
        )
        metadata_stale = (bool(self.error) or self.observed_at is None
                          or now - self.observed_at >= self.stale_seconds
                          or any(c["expires_at"] is not None and c["expires_at"] <= now
                                 for c in self.resets["credits"] or []))
        return {
            "scope": "account", "provider": self.provider or (self.server.active() if callable(getattr(self.server, "active", None)) else
            ("claude" if any(b["id"] == "claude" for b in buckets) else "codex")),
            "reset_credits": self.resets, "observed_at": self.observed_at,
            "metadata_stale": metadata_stale,
            "buckets": buckets, "last_attempt_at": self.last_attempt,
            # Display only: readiness, limit detection and the weekly comparison read `buckets`.
            "last_known": [{"duration_minutes": int(minutes), **reading} for minutes, reading in
                           (self.kept["accounts"].get(self.account) or {}).items()] if self.account else [],
            "last_successful_refresh_at": self.last_successful_refresh, "server_time": now,
            "refresh_seconds": self.refresh_seconds, "error": self.error,
            "status": "unavailable" if not metadata_known and not any(
                w["used_percent"] is not None for b in buckets for w in b["windows"]) else
            "stale" if any(w["stale"] for b in buckets for w in b["windows"]) or metadata_stale else "available",
        }

    @staticmethod
    def credit_view(raw):
        raw = raw if isinstance(raw, dict) else {}
        return {"balance": raw.get("balance") if isinstance(raw.get("balance"), str) else None,
                "has_credits": raw.get("hasCredits") if isinstance(raw.get("hasCredits"), bool) else None,
                "unlimited": raw.get("unlimited") if isinstance(raw.get("unlimited"), bool) else None}
