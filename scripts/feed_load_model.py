#!/usr/bin/env python3
"""Project the VM cost of candidate feeds. Reads the discovery NDJSON files; enables nothing.

The three costs that matter on a 1 GB / 1-8 OCPU box:

**Bandwidth** is dominated by whether the server supports conditional GET. A feed that answers 304
costs a few hundred bytes a poll; one that does not costs its full body every single poll. At a 60s
cadence that is the difference between ~0.6 MB/day and ~37 MB/day for the same feed.

**Disk** is driven by items stored, not by polling. Measured at 9.3 KB per article in the live
corpus, and retention holds about 12x the database, so each stored article costs roughly 112 KB of
disk once backups are counted. That multiplier is what makes a high-volume feed expensive.

**Memory and CPU** scale with concurrency rather than source count: one more SourceState is
negligible, but more sources polled in the same window means more in-flight response buffers and
more parse work. The daemon's peak is already 631 MB against a 600 MB MemoryHigh, so headroom is
the binding constraint, not disk.
"""
from __future__ import annotations

import glob
import json
import os
import sys

BYTES_PER_ARTICLE = 9_300          # measured: 468 MB / 50,223 articles
RETENTION_MULTIPLIER = 12          # live db + 1 raw + onstop + 18 gzipped copies
COND_GET_POLL_BYTES = 450          # request + 304 response headers


def polls_per_day(interval_sec: int) -> float:
    return 86400.0 / interval_sec


def model(rec: dict, interval_sec: int) -> dict:
    body = rec.get("bytes") or 0
    cond = str(rec.get("conditional_get_304", "")).lower()
    has_cond = cond.startswith("yes") or cond in ("true", "1") or "304" in cond
    ppd = polls_per_day(interval_sec)
    # No validator means the whole body comes down on every poll.
    bw = ppd * (COND_GET_POLL_BYTES if has_cond else body)
    ipd = rec.get("items_per_day") or 0.0
    disk_day = ipd * BYTES_PER_ARTICLE * RETENTION_MULTIPLIER
    return {"interval_sec": interval_sec, "polls_day": ppd, "cond_get": has_cond,
            "bandwidth_mb_day": bw / 1e6, "items_day": ipd,
            "disk_mb_day": disk_day / 1e6, "disk_gb_year": disk_day * 365 / 1e9}


def load(pattern: str) -> list[dict]:
    out = []
    for path in sorted(glob.glob(pattern)):
        for line in open(path):
            line = line.strip()
            if line:
                try:
                    r = json.loads(line)
                    r["_file"] = os.path.basename(path)
                    out.append(r)
                except ValueError:
                    pass
    return out


def main() -> int:
    d = sys.argv[1] if len(sys.argv) > 1 else "."
    recs = load(os.path.join(d, "*.ndjson"))
    if not recs:
        print("no discovery NDJSON found"); return 1
    print(f"{'feed':40s} {'items/d':>8s} {'KB':>7s} {'304':>4s} {'interval':>9s} "
          f"{'BW MB/d':>8s} {'disk MB/d':>10s} {'disk GB/y':>10s}")
    tot_bw = tot_disk = tot_items = 0.0
    for r in sorted(recs, key=lambda x: -(x.get("items_per_day") or 0)):
        name = (r.get("name") or r.get("institution") or "?")[:40]
        ipd = r.get("items_per_day") or 0.0
        # Cadence by likely market impact and volume: fast for policy decisions, slow for the rest.
        iv = 60 if ipd < 5 else (300 if ipd < 50 else 900)
        m = model(r, iv)
        tot_bw += m["bandwidth_mb_day"]; tot_disk += m["disk_mb_day"]; tot_items += ipd
        print(f"{name:40s} {ipd:8.2f} {(r.get('bytes') or 0)/1024:7.1f} "
              f"{'yes' if m['cond_get'] else 'NO':>4s} {iv:8d}s {m['bandwidth_mb_day']:8.2f} "
              f"{m['disk_mb_day']:10.2f} {m['disk_gb_year']:10.2f}")
    print(f"\n{'TOTAL':40s} {tot_items:8.2f} {'':7s} {'':4s} {'':9s} {tot_bw:8.2f} {tot_disk:10.2f} "
          f"{tot_disk*365/1000:10.2f}")
    print(f"\n  current corpus: ~2,620 articles/day, 24.4 MB/day of database growth")
    print(f"  these candidates would add {tot_items:.0f} items/day = "
          f"{100*tot_items/2620:.1f}% more articles")
    return 0


if __name__ == "__main__":
    sys.exit(main())
