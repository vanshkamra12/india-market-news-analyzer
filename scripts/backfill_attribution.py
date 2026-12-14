#!/usr/bin/env python3
"""Attribute stored articles of `attribution: item_source` feeds that lack an attribution row.

    ./.venv/bin/python scripts/backfill_attribution.py            # report only
    ./.venv/bin/python scripts/backfill_attribution.py --apply

Written for the five Google News articles stored on 2026-11-01 before migration 033 existed
(L107). Reads only the stored payloads; idempotent. Light: it touches only those feeds' rows.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from newsfeed import db, ingest  # noqa: E402
from newsfeed.config import load  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    cfg = load(args.config)
    conn = db.connect(cfg)
    keys = [s["key"] for s in cfg["sources"] if s.get("attribution") == "item_source"]
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM sources WHERE key IN ({','.join('?' * len(keys))})", keys)] if keys else []
    conn.execute("SAVEPOINT backfill")
    res = ingest.backfill_attribution(conn, cfg, ids)
    conn.execute("RELEASE backfill" if args.apply else "ROLLBACK TO backfill")
    if not args.apply:
        conn.execute("RELEASE backfill")
    print(f"{'applied' if args.apply else 'dry run'}: {res} over {len(ids)} item_source feeds")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
