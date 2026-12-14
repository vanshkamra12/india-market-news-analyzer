"""Per-host request budgeting.

A global concurrency semaphore is not politeness. Twenty slots still permit several
simultaneous requests to rbi.org.in, and PIB sits behind a WAF that already blocks us
over a User-Agent string. Being rate-limited out of the two most important sources in
the system is the worst available outcome, so concurrency and spacing are enforced per
host as well as globally.

The key is the host from the URL, not the source key: rbi_press and rbi_notifications
are two feeds on one server and share one budget.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from urllib.parse import urlsplit


def host_of(url: str) -> str:
    """Politeness key for a URL. Bare host, lowercased, port and userinfo dropped.

    A leading "www." is stripped so one server gets one budget. PIB's feed lives on
    www.pib.gov.in while the release pages it links to are on pib.gov.in; treating those
    as two hosts would hand a single Akamai-fronted origin a double allowance and give
    the Tier 0 document fetches the laxer default tier limits. Merging is the
    conservative direction: the worst case is being politer than necessary.
    """
    netloc = urlsplit(url).netloc.lower()
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    host = netloc.rsplit(":", 1)[0] if ":" in netloc else netloc
    return host[4:] if host.startswith("www.") else host


class HostPolicy:
    """Bounds in-flight requests per host and enforces a minimum gap between them."""

    def __init__(self, cfg) -> None:
        per_host = cfg.get("http.per_host")
        self._default_concurrency = int(per_host["default_concurrency"])
        self._tier0_concurrency = int(per_host["tier0_concurrency"])
        self._default_interval = float(per_host["min_interval_sec"])
        self._tier0_interval = float(per_host["tier0_min_interval_sec"])

        self._global = asyncio.Semaphore(int(cfg.get("http.max_concurrency")))
        self._sema: dict[str, asyncio.Semaphore] = {}
        self._gate: dict[str, asyncio.Lock] = {}
        self._next_allowed: dict[str, float] = defaultdict(float)
        self._tier: dict[str, int] = {}

        # Observed spacing, for reporting what politeness was ACTUALLY achieved rather
        # than what was configured.
        self.observed: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=512))
        self._last_start: dict[str, float] = {}

    def register(self, url: str, tier: int) -> str:
        """Bind a host to the strictest tier that uses it."""
        host = host_of(url)
        self._tier[host] = min(self._tier.get(host, 9), tier)
        return host

    def _limits(self, host: str) -> tuple[int, float]:
        tier = self._tier.get(host, 3)
        if tier == 0:
            return self._tier0_concurrency, self._tier0_interval
        return self._default_concurrency, self._default_interval

    @asynccontextmanager
    async def slot(self, url: str):
        """Acquire a global slot, a per-host slot, and the minimum inter-request gap."""
        host = host_of(url)
        concurrency, min_interval = self._limits(host)
        sema = self._sema.setdefault(host, asyncio.Semaphore(concurrency))
        gate = self._gate.setdefault(host, asyncio.Lock())

        async with self._global:
            async with sema:
                # Spacing is claimed under a per-host lock so two coroutines cannot both
                # observe the same "next allowed" instant and fire together.
                async with gate:
                    now = time.monotonic()
                    wait = self._next_allowed[host] - now
                    if wait > 0:
                        await asyncio.sleep(wait)
                        now = time.monotonic()
                    self._next_allowed[host] = now + min_interval
                    previous = self._last_start.get(host)
                    if previous is not None:
                        self.observed[host].append(now - previous)
                    self._last_start[host] = now
                yield host

    def spacing_report(self) -> list[dict]:
        """Actual achieved gaps per host: what we did, not what we intended."""
        rows = []
        for host, gaps in sorted(self.observed.items()):
            if not gaps:
                continue
            ordered = sorted(gaps)
            concurrency, min_interval = self._limits(host)
            rows.append({
                "host": host,
                "tier": self._tier.get(host, 3),
                "requests": len(gaps) + 1,
                "configured_min_sec": min_interval,
                "concurrency": concurrency,
                "min_gap_sec": ordered[0],
                "p50_gap_sec": ordered[len(ordered) // 2],
                "violations": sum(1 for g in gaps if g < min_interval - 0.05),
            })
        return rows


def jitter(interval: float, pct: float, rng: random.Random) -> float:
    """Spread scheduled polls so feeds never fire in lockstep."""
    if pct <= 0:
        return interval
    factor = 1.0 + rng.uniform(-pct / 100.0, pct / 100.0)
    return max(0.0, interval * factor)
