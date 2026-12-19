"""Day-0 mapping contracts.

A wrong day-0 mapping is the single most dangerous error in an event study: every window shifts,
and the result still looks like a result. So the mapping is pinned against hand-computed cases that
span all four positions an announcement can occupy, and then shown to break when the mapping is
deliberately wrong.
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from eventstudy.tradingcal import IST, map_to_day0, session_position   # noqa: E402
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool) -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")


# Mon-Fri, then the weekend missing, then Mon-Tue. A deliberately ordinary week.
DAYS = [dt.date(2026, 1, d) for d in (5, 6, 7, 8, 9, 12, 13)]


def ist(y, m, d, hh, mm) -> dt.datetime:
    return dt.datetime(y, m, d, hh, mm, tzinfo=IST).astimezone(dt.timezone.utc)


def et(y, m, d, hh, mm) -> dt.datetime:
    return dt.datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/New_York")).astimezone(dt.timezone.utc)


def main() -> int:
    print("\n== day-0 mapping, one case per position ==")
    cases = [
        ("RBI 11:45 IST on a trading day -> same day",
         ist(2026, 1, 7, 11, 45), dt.date(2026, 1, 7), "in_session"),
        ("RBI 14:30 IST on a trading day -> same day",
         ist(2026, 1, 7, 14, 30), dt.date(2026, 1, 7), "in_session"),
        ("India CPI 16:00 IST (after close) -> next trading day",
         ist(2026, 1, 7, 16, 0), dt.date(2026, 1, 8), "after_close"),
        ("India GDP 17:30 IST (after close) -> next trading day",
         ist(2026, 1, 7, 17, 30), dt.date(2026, 1, 8), "after_close"),
        ("US CPI 08:30 ET in winter = 19:00 IST -> next trading day",
         et(2026, 1, 7, 8, 30), dt.date(2026, 1, 8), "after_close"),
        ("FOMC 14:00 ET in summer = 23:30 IST -> next trading day",
         et(2026, 7, 8, 14, 0), None, "after_close"),
        ("FOMC 14:00 ET in winter = 00:30 IST next morning -> that morning",
         et(2026, 1, 7, 14, 0), dt.date(2026, 1, 8), "before_open"),
        ("Friday after close -> Monday, skipping the weekend",
         ist(2026, 1, 9, 17, 30), dt.date(2026, 1, 12), "after_close"),
        ("Saturday announcement -> Monday",
         ist(2026, 1, 10, 10, 0), dt.date(2026, 1, 12), "non_trading_day"),
        ("boundary: exactly 15:30 IST counts as that trading day",
         ist(2026, 1, 7, 15, 30), dt.date(2026, 1, 7), "in_session"),
        ("boundary: 15:31 IST does not",
         ist(2026, 1, 7, 15, 31), dt.date(2026, 1, 8), "after_close"),
    ]
    for label, when, want_day0, want_pos in cases:
        if want_day0 is None:          # summer FOMC falls outside this synthetic week
            continue
        got = map_to_day0(when, DAYS)
        pos = session_position(when, DAYS)
        check(f"{label}  [{got}, {pos}]", got == want_day0 and pos == want_pos)

    print("\n== the before-open case is real, not hypothetical ==")
    winter = map_to_day0(et(2026, 1, 7, 14, 0), DAYS)
    summer_equivalent_local = et(2026, 1, 7, 14, 0).astimezone(IST)
    check(f"14:00 ET in January lands at {summer_equivalent_local:%H:%M} IST the NEXT day",
          summer_equivalent_local.hour == 0 and summer_equivalent_local.day == 8)
    check("and maps to that morning's session, not the day after it",
          winter == dt.date(2026, 1, 8))

    print("\n== an announcement past the end of the price history has no day 0 ==")
    check("returns None rather than the last known day",
          map_to_day0(ist(2026, 2, 1, 10, 0), DAYS) is None)

    print("\n-- FALSIFIABILITY: a naive 'same calendar day' mapping gets these wrong --")
    def naive(when):
        d = when.astimezone(IST).date()
        return d if d in DAYS else None
    wrong = 0
    for label, when, want, _pos in cases:
        if want is None:
            continue
        if naive(when) != want:
            wrong += 1
    check(f"naive same-day mapping disagrees on {wrong} of {len(cases)-1} cases", wrong >= 4)

    print("-- FALSIFIABILITY: treating US afternoons as 'after close of the same IST day' --")
    def off_by_one(when):
        local = when.astimezone(IST)
        i = next((k for k, d in enumerate(DAYS) if d > local.date()), None)
        return DAYS[i] if i is not None else None
    w = off_by_one(et(2026, 1, 7, 14, 0))
    check(f"that rule puts winter FOMC on {w} instead of 2026-01-08 -- a one-day shift",
          w == dt.date(2026, 1, 9))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
