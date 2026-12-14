"""Generate tests/fixtures/nse_corporate_action_synthetic.json -- a synthetic NSE corporate-actions feed.

    ./.venv/bin/python tests/fixtures/make_nse_ca_synthetic.py

Deterministic: no randomness, no clock, no network. Running it twice gives byte-identical output.

What it reproduces. NSE's corporate-actions RSS gives every item one shared <link>, no <guid>,
and rewrites every <pubDate> on each regeneration. With fetch identity alone, production stored
475 rows for 55 real items (L107). Only the SHAPE of that capture is reused here: when each item
appeared and disappeared, measured as the first and last regeneration batch it was present in,
and the batch at which three stock splits had their FACE VALUE rewritten by the exchange. Every
company, purpose, date and URL below is invented.

The shape is what the test depends on:
  * 61 regeneration batches, and in each one every live item carries a new pubDate;
  * 55 items whose lifetimes are contiguous runs of batches, summing to 475 rows;
  * 3 items whose FACE VALUE changes partway through their life (10 -> 2): one item updated,
    not a new item. These are the only revisions the rule should produce.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).with_name("nse_corporate_action_synthetic.json")
LINK = "https://example.invalid/corporate-filings-actions"   # one shared link, as the real feed has
BATCHES = 61

# (first batch, last batch) per item, inclusive -- the lifetime schedule of the production capture.
LIFETIMES = (
    [(0, 0)] * 5 + [(0, 16)] * 2 + [(0, 28), (3, 3), (9, 22), (9, 22), (9, 28), (10, 22), (11, 28),
    (11, 28), (20, 41), (20, 46), (20, 48), (21, 41), (21, 41)] + [(33, 46)] * 3 + [(39, 48)]
    + [(41, 48)] * 5 + [(44, 48)] * 5 + [(49, 50)] * 2 + [(49, 55)] + [(49, 60)] * 3
    + [(58, 60)] * 5 + [(60, 60)] * 10
)
# item index -> batch from which its FACE VALUE reads 2 instead of 10 (a split taking effect).
SPLIT_UPDATES = {7: 23, 16: 42, 17: 47}

PURPOSES = [
    "INTERIM DIVIDEND - RS {n} PER SHARE",
    "SPECIAL DIVIDEND - RS {n} PER SHARE",
    "BUY BACK",
    "BONUS 1:{n}",
    "RIGHTS {n}:20 @ PREMIUM RS 150/-",
]
SPLIT = "FACE VALUE SPLIT (SUB-DIVISION) - FROM RS 10/- PER SHARE TO RS 2/- PER SHARE"

START = datetime(2030, 1, 7, 3, 0, tzinfo=timezone.utc)     # a deliberately fictional period
IST = timedelta(hours=5, minutes=30)


def batch_time(b: int) -> datetime:
    # Irregular but deterministic spacing, as regenerations are: 5 to 11 hours apart.
    return START + sum((timedelta(hours=5 + (i * 3) % 7) for i in range(b)), timedelta())


def nse_date(t: datetime) -> str:
    return t.strftime("%d-%b-%Y")


def build() -> list[dict]:
    assert len(LIFETIMES) == 55, len(LIFETIMES)
    assert sum(last - first + 1 for first, last in LIFETIMES) == 475
    assert all(0 <= f <= l < BATCHES for f, l in LIFETIMES)
    assert {f for f, _ in LIFETIMES} | {l for _, l in LIFETIMES} >= {0, BATCHES - 1}
    assert all(LIFETIMES[i][0] < b <= LIFETIMES[i][1] for i, b in SPLIT_UPDATES.items())

    items = []
    for i, (first, last) in enumerate(LIFETIMES):
        ex = (batch_time(last) + timedelta(days=2)).astimezone(timezone(IST))
        purpose = SPLIT if i in SPLIT_UPDATES else PURPOSES[i % len(PURPOSES)].format(n=1 + i % 9)
        items.append({"company": f"Synthetica {i + 1:02d} Industries Limited", "first": first,
                      "last": last, "ex": nse_date(ex), "purpose": purpose})

    rows, article_id = [], 1
    for b in range(BATCHES):
        fetched = batch_time(b) + timedelta(minutes=20)
        # A regeneration rewrites every pubDate in the feed to (about) the regeneration time.
        published = (batch_time(b) + IST).strftime("%d-%b-%Y %H:%M:%S")
        for i, it in enumerate(items):
            if not it["first"] <= b <= it["last"]:
                continue
            face = 2 if i in SPLIT_UPDATES and b >= SPLIT_UPDATES[i] else 10
            rows.append({
                "article_id": article_id,
                "fetched_at": fetched.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "title": f"{it['company']} - Ex-Date: {it['ex']}",
                "link": LINK,
                "summary": (f"SERIES:EQ |PURPOSE:{it['purpose']} |FACE VALUE:{face} "
                            f"|RECORD DATE:{it['ex']} |BOOK CLOSURE START DATE:- "
                            f"|BOOK CLOSURE END DATE:-"),
                "published": published,
            })
            article_id += 1
    return rows


if __name__ == "__main__":
    data = build()
    OUT.write_text(json.dumps(data, indent=0, ensure_ascii=True) + "\n")
    print(f"wrote {OUT.name}: {len(data)} rows")
