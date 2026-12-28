"""Scheduler and per-host politeness tests.

These cover the rules that are easy to break silently later: the Tier 0 ceiling that
cadence backoff must never override, the circuit breaker thresholds, Retry-After
handling, and the per-host spacing that a global semaphore does not provide.

    ./.venv/bin/python -m tests.scheduler_test
"""

from __future__ import annotations

import asyncio
import random
import sys
import time

from newsfeed.config import load
from newsfeed.hostpolicy import HostPolicy, host_of, jitter
from newsfeed.scheduler import DRIFT_WINDOW, RETRY_AFTER_CAP_SEC, Scheduler, SourceState
from tests import _summary

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def state(tier: int, interval: float = 300.0) -> SourceState:
    return SourceState(source_id=1, key="k", name="n", tier=tier,
                       feed_url="https://example.invalid/f", host="example.invalid",
                       interval=interval)


def main() -> int:
    cfg = load("config.yaml")
    sched = Scheduler(cfg, rng=random.Random(1))
    now = 1000.0

    print("== the Tier 0 ceiling is not negotiable ==")
    s = state(0, interval=60.0)
    for _ in range(50):                       # 50 consecutive polls finding nothing
        s.interval = sched.next_interval(s, now, found_new=False)
    check("a quiet Tier 0 feed never backs off past the Tier 0 ceiling",
          s.interval <= sched.tier0_max, f"reached {s.interval}s")
    check("the Tier 0 ceiling is the configured 60s", sched.tier0_max == 60.0)

    s2 = state(2, interval=30.0)
    for _ in range(50):
        s2.interval = sched.next_interval(s2, now, found_new=False)
    check("a quiet Tier 2 feed does back off toward the global maximum",
          abs(s2.interval - sched.max_interval) < 1e-6, f"reached {s2.interval}s")

    print("\n== cadence adapts to observed publishing, within bounds ==")
    busy = state(2)
    busy.item_events.extend([now - 300, now - 240, now - 180, now - 120, now - 60])
    check("a feed publishing every 60s is polled at half that",
          abs(sched.next_interval(busy, now, found_new=True) - 30.0) < 1e-6,
          f"{sched.next_interval(busy, now, found_new=True)}s")

    slow = state(2)
    slow.item_events.extend([now - 7200, now - 3600])
    check("a feed publishing hourly is clamped to the global maximum",
          sched.next_interval(slow, now, found_new=True) == sched.max_interval)

    quiet_t0 = state(0)
    quiet_t0.item_events.extend([now - 7200, now - 3600])
    check("the same hourly cadence on Tier 0 still gets the 60s ceiling",
          sched.next_interval(quiet_t0, now, found_new=True) == 60.0)

    never = state(2, interval=30.0)
    check("interval never drops below the configured minimum",
          sched.next_interval(never, now, found_new=True) >= sched.min_interval)

    print("\n== backoff and the circuit breaker ==")
    b = state(0)
    delays = []
    for i in range(1, 5):
        b.consecutive_failures = i
        delays.append(sched.apply_backoff(b, now, None))
    check("backoff grows exponentially", delays == sorted(delays) and delays[1] > delays[0],
          str(delays))
    check("backoff is capped", all(d <= sched.backoff_max for d in delays), str(delays))

    b.consecutive_failures = 1
    check("Retry-After overrides a shorter exponential delay",
          sched.apply_backoff(b, now, "120") >= 120.0)
    b.consecutive_failures = 1
    check("an HTTP-date Retry-After falls back to exponential rather than crashing",
          sched.apply_backoff(b, now, "Wed, 21 Oct 2026 07:28:00 GMT") > 0)

    b.consecutive_failures = 1
    d_huge = sched.apply_backoff(b, now, "99999999")
    check("a huge Retry-After is capped", d_huge == RETRY_AFTER_CAP_SEC, str(d_huge))
    check("the capped delay is what next_due reflects", b.next_due == now + RETRY_AFTER_CAP_SEC)
    b.consecutive_failures = 1
    check("a polite 2 h Retry-After above backoff max_sec is honoured in full (not cut to 30 min, "
          "which would trip the sticky breaker ~4x sooner)",
          sched.apply_backoff(b, now, "7200") == 7200.0 and RETRY_AFTER_CAP_SEC > sched.backoff_max)
    b.consecutive_failures = 1
    check("a Retry-After under the cap is still honoured exactly",
          sched.apply_backoff(b, now, "300") == 300.0)

    print("\n== drift history is bounded ==")
    dr = state(2)
    dr.next_due = 10.0
    for i in range(DRIFT_WINDOW * 3):
        dr.note_drift(10.5 + i)
    check("drifts never exceeds DRIFT_WINDOW", len(dr.drifts) == DRIFT_WINDOW, str(len(dr.drifts)))
    check("drifts keeps the most recent polls", dr.drifts[-1] == 0.5 + DRIFT_WINDOW * 3 - 1)
    sh = state(2)
    sh.next_due = 10.0
    for i in range(10):
        sh.note_drift(10.0 + i)
    check("a short run keeps every sample, in order", list(sh.drifts) == [float(i) for i in range(10)])

    c = state(0)
    c.consecutive_failures = int(cfg.get("health.degraded_after_failures"))
    sched.update_health(c)
    check("N consecutive failures marks the source degraded", c.status == "degraded")
    c.consecutive_failures = int(cfg.get("health.disabled_after_failures"))
    sched.update_health(c)
    check("more failures mark it disabled and stop scheduling",
          c.status == "disabled" and not c.enabled)
    c.consecutive_failures = 0
    sched.update_health(c)
    check("a success restores it to active", c.status == "active" and c.enabled)

    print("\n== jitter ==")
    rng = random.Random(7)
    values = [jitter(100.0, 10.0, rng) for _ in range(500)]
    check("jitter stays within the configured band",
          all(90.0 <= v <= 110.0 for v in values), f"{min(values)}..{max(values)}")
    check("jitter actually varies", len(set(values)) > 400)

    print("\n== per-host politeness (item 3) ==")
    check("www is stripped so one server has one budget",
          host_of("https://www.pib.gov.in/a") == host_of("https://pib.gov.in/b") == "pib.gov.in")
    check("two RBI feeds share one host key",
          host_of("https://www.rbi.org.in/pressreleases_rss.xml")
          == host_of("https://www.rbi.org.in/notifications_rss.xml"))

    async def spacing() -> tuple[float, int]:
        policy = HostPolicy(cfg)
        policy.register("https://www.rbi.org.in/a", 0)
        starts: list[float] = []

        async def one(path: str) -> None:
            async with policy.slot(f"https://www.rbi.org.in/{path}"):
                starts.append(time.monotonic())
                await asyncio.sleep(0.01)

        await asyncio.gather(*(one(str(i)) for i in range(4)))
        starts.sort()
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        return min(gaps), sum(1 for g in gaps if g < 2.5 - 0.05)

    min_gap, violations = asyncio.run(spacing())
    check("four concurrent Tier 0 requests to one host are spaced by the configured minimum",
          violations == 0, f"min gap {min_gap:.2f}s, {violations} violations")

    print("\n== monotonic-only scheduling ==")
    import re
    from pathlib import Path
    wall = re.compile(r"time\.time\(\)|datetime\.now|utcnow")
    for module in ("scheduler.py", "hostpolicy.py"):
        text = Path("newsfeed", module).read_text()
        hits = [ln for ln in text.splitlines()
                if wall.search(ln) and not ln.strip().startswith("#")
                and '"""' not in ln and "Wall-clock" not in ln]
        check(f"{module} contains no wall-clock read", not hits, "; ".join(hits))

    daemon_src = Path("newsfeed/daemon.py").read_text()
    sched_lines = [ln.strip() for ln in daemon_src.splitlines()
                   if ("next_due" in ln or "backoff_until" in ln) and "=" in ln
                   and not ln.strip().startswith("#")]
    check("no scheduling deadline in daemon.py is computed from wall-clock",
          not any(wall.search(ln) for ln in sched_lines), "; ".join(sched_lines))

    print("\n== Tier 3 is a fixed 900s, whatever the feed does ==")
    s3 = state(3, interval=300.0)
    seen = set()
    for i in range(30):
        seen.add(sched.next_interval(s3, now + i, found_new=(i % 2 == 0)))
    check("tier 3 is always the configured interval, busy or quiet", seen == {900.0}, str(seen))
    s3.item_events = [now - 60 * k for k in range(20)]          # a burst: one item a minute
    check("a burst of new items does not speed tier 3 up",
          sched.next_interval(s3, now, found_new=True) == 900.0)
    s2b = state(2, interval=300.0); s2b.item_events = list(s3.item_events)
    check("the same burst DOES speed tier 2 up (the tier-3 rule is the only difference)",
          sched.next_interval(s2b, now, found_new=True) < 300.0)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
