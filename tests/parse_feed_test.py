"""One malformed item must cost one item, never the whole feed (and never the feed itself).

    ./.venv/bin/python -m tests.parse_feed_test

normalize.canonical_url() runs urlsplit, which raises ValueError on a link such as
"http://[bad/x" ("Invalid IPv6 URL"). Unguarded in parse_feed, that one item aborted the poll's
whole batch. Worse, the poll then counted as a failure and the body hash was never recorded, so
every later poll re-parsed the same body and failed again until the item aged out of the feed --
enough consecutive failures for the circuit breaker to disable the source, which persists.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

from newsfeed import ingest
from newsfeed.config import load
from tests import _summary

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def rss(links: list[str]) -> bytes:
    items = "".join(
        f"<item><title>Item {i} about markets</title><link>{link}</link>"
        f"<guid>g{i}</guid><pubDate>Mon, 28 Dec 2026 10:0{i}:00 +0530</pubDate></item>"
        for i, link in enumerate(links))
    return (f"<?xml version='1.0'?><rss version='2.0'><channel><title>T</title>{items}"
            f"</channel></rss>").encode()


def main() -> int:
    cfg = load(Path("config.yaml"))
    when = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)

    print("\n== a malformed link between two good items ==")
    body = rss(["https://example.com/a", "http://[bad/x", "https://example.com/b"])
    try:
        report, items = ingest.parse_feed(body, when, cfg)
        raised = None
    except Exception as exc:                       # the old behaviour
        report, items, raised = None, [], exc
    check("parse_feed does not raise", raised is None, repr(raised))
    check(f"both good items are kept ({len(items)})", len(items) == 2)
    check("the bad item is counted as rejected", report is not None and report.items_rejected == 1)
    check("and the rejection names the link",
          report is not None and any("[bad/x" in r for r in report.rejections),
          str(report.rejections if report else None))

    print("\n== the guard is narrow: a good feed is untouched ==")
    report, items = ingest.parse_feed(rss(["https://example.com/a", "https://example.com/b"]),
                                      when, cfg)
    check("two good items -> two items, nothing rejected",
          len(items) == 2 and report.items_rejected == 0)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
