"""Adaptive poll scheduling.

Scheduling runs on time.monotonic(). Wall-clock is used only for values written to the
database. An NTP correction mid-run must not be able to skew the poll loop, stall a feed
for hours, or produce a negative interval.

Cadence adapts to what a feed actually does, with one exception that is not negotiable:
a Tier 0 source is never polled less often than the Tier 0 ceiling, however quiet it is.
RBI's notifications feed is low-volume and high-value, and a scheduler that starves it
because nothing happened for six hours has failed at the one job that matters.
"""

from __future__ import annotations

import random
import statistics
import time
from collections import deque
from dataclasses import dataclass, field

from .hostpolicy import jitter


DRIFT_WINDOW = 4096

# The longest Retry-After honoured. It bounds only a pathological value (Retry-After: 99999999 used
# to park a source, Tier 0 included, indefinitely). It is deliberately ABOVE polling.backoff.max_sec:
# each throttled retry counts toward the sticky circuit breaker (health.disabled_after_failures), so
# capping a polite 2 h Retry-After at 30 min would disable a feed after ~5 h instead of ~20 h.
# Measured: none of the 409 throttle events on record (Sep-Dec 2026, nearly all Google News 429s)
# carried a Retry-After at all, so no observed value is affected.
RETRY_AFTER_CAP_SEC = 6 * 3600.0


@dataclass
class SourceState:
    source_id: int
    key: str
    name: str
    tier: int
    feed_url: str
    host: str
    enabled: bool = True
    status: str = "active"

    interval: float = 300.0
    next_due: float = 0.0                 # monotonic
    consecutive_failures: int = 0
    backoff_until: float = 0.0            # monotonic

    etag: str | None = None
    last_modified: str | None = None
    last_body_sha256: str | None = None
    last_success_monotonic: float | None = None
    last_success_wall: str | None = None
    # When a poll was last ATTEMPTED, successful or not. sources.last_attempt_at existed as a
    # column with no writer at all, so it was NULL for every source forever; a health view that
    # reads it could never tell a stalled poller from a healthy one.
    last_attempt_wall: str | None = None
    # Optional per-source item filter: only items whose URL matches are ingested. Needed because
    # some official feeds mix categories -- the ECB publishes press releases, speeches and
    # interviews in one feed, and only /press/pr/ items are press releases.
    url_include: str | None = None
    item_attribution: bool = False      # aggregator: credit each item to its <source>
    identity_rule: str | None = None    # item_identity rule for feeds whose items have no identity

    # Monotonic instants at which previously unseen items appeared. This is the observed
    # publish cadence -- not the feed's own claimed timestamps, which we do not trust.
    item_events: deque[float] = field(default_factory=lambda: deque(maxlen=64))

    # Counters for the run report.
    polls: int = 0
    status_200: int = 0
    status_304: int = 0
    status_other: int = 0
    errors: int = 0
    unchanged_200: int = 0
    bytes_downloaded: int = 0
    bytes_avoided: int = 0
    new_articles: int = 0
    # Bounded: one float per poll for the daemon's life is an unbounded leak on a 1 GB host
    # (~17k polls/day fleet-wide). The only reader is the end-of-run drift report, which
    # wants percentiles; the most recent DRIFT_WINDOW polls per source are plenty for those.
    drifts: deque[float] = field(default_factory=lambda: deque(maxlen=DRIFT_WINDOW))

    def note_drift(self, now: float) -> None:
        """How late this poll fired against its scheduled instant."""
        if self.next_due:
            self.drifts.append(now - self.next_due)


class Scheduler:
    """Owns interval policy. Holds no I/O and no clock other than monotonic."""

    def __init__(self, cfg, rng: random.Random | None = None) -> None:
        p = cfg["polling"]
        self.min_interval = float(p["min_interval_sec"])
        self.max_interval = float(p["max_interval_sec"])
        self.tier0_max = float(p["tier0_max_interval_sec"])
        self.tier3_interval = float(p["tier3_interval_sec"])
        self.default_interval = float(p["default_interval_sec"])
        self.cadence_divisor = float(p["cadence_divisor"])
        self.idle_multiplier = float(p["idle_backoff_multiplier"])
        self.jitter_pct = float(p["jitter_pct"])
        self.window_sec = float(p["cadence_window_hours"]) * 3600.0

        b = p["backoff"]
        self.backoff_initial = float(b["initial_sec"])
        self.backoff_multiplier = float(b["multiplier"])
        self.backoff_max = float(b["max_sec"])
        self.honour_retry_after = bool(b["honour_retry_after"])
        self.retry_statuses = set(b["retry_statuses"])

        h = cfg["health"]
        self.degraded_after = int(h["degraded_after_failures"])
        self.disabled_after = int(h["disabled_after_failures"])

        self.rng = rng or random.Random(cfg.get("dedup.minhash_seed"))

    def ceiling_for(self, tier: int) -> float:
        """The longest interval this tier may ever be scheduled at."""
        return self.tier0_max if tier == 0 else self.max_interval

    def observed_cadence(self, state: SourceState, now: float) -> float | None:
        """Median gap between observed new-item arrivals, within the rolling window."""
        recent = [t for t in state.item_events if now - t <= self.window_sec]
        if len(recent) < 2:
            return None
        gaps = [b - a for a, b in zip(recent, recent[1:]) if b > a]
        return statistics.median(gaps) if gaps else None

    def next_interval(self, state: SourceState, now: float, *, found_new: bool) -> float:
        """Interval for the next poll, before jitter.

        Tier 3 is FIXED, not adaptive. Its Google News query feeds send no ETag, no Last-Modified and
        Cache-Control: no-store, so every poll is a full 112-158 KB download, and the query's when:7d
        window keeps an item for a week -- speeding up on a burst buys nothing and costs bandwidth.
        """
        if state.tier == 3:
            return self.tier3_interval
        ceiling = self.ceiling_for(state.tier)
        cadence = self.observed_cadence(state, now)

        if cadence is not None:
            target = cadence / self.cadence_divisor
        elif found_new:
            target = self.min_interval
        else:
            # Nothing new and no cadence to go on: drift toward the ceiling.
            target = state.interval * self.idle_multiplier

        return max(self.min_interval, min(target, ceiling))

    def schedule_next(self, state: SourceState, now: float, *, found_new: bool) -> None:
        state.interval = self.next_interval(state, now, found_new=found_new)
        state.next_due = now + jitter(state.interval, self.jitter_pct, self.rng)

    def apply_backoff(self, state: SourceState, now: float, retry_after: str | None) -> float:
        """Exponential backoff on a throttling or server failure. Honours Retry-After."""
        delay = min(
            self.backoff_initial * (self.backoff_multiplier ** max(0, state.consecutive_failures - 1)),
            self.backoff_max,
        )
        if self.honour_retry_after and retry_after:
            try:
                # Capped at RETRY_AFTER_CAP_SEC (see its comment): a server or proxy sending
                # Retry-After: 99999999 must not park a source indefinitely, while any
                # plausible polite throttle is still honoured in full.
                delay = max(delay, min(float(int(retry_after.strip())), RETRY_AFTER_CAP_SEC))
            except (TypeError, ValueError):
                pass                       # HTTP-date form: fall back to exponential
        state.backoff_until = now + delay
        state.next_due = state.backoff_until
        return delay

    def update_health(self, state: SourceState) -> str | None:
        """Circuit breaker. Returns a message when the status changes."""
        previous = state.status
        if state.consecutive_failures >= self.disabled_after:
            state.status = "disabled"
            state.enabled = False
        elif state.consecutive_failures >= self.degraded_after:
            state.status = "degraded"
        elif state.consecutive_failures == 0 and state.status != "active":
            state.status = "active"
            state.enabled = True
        return None if state.status == previous else f"{state.key}: {previous} -> {state.status}"
