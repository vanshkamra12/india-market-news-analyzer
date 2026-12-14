#!/usr/bin/env python3
"""Download the NSE index-close history into eventstudy. Resumable: re-run to continue."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eventstudy import db, prices        # noqa: E402

start = dt.date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else dt.date(2015, 1, 1)
end = dt.date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else dt.date.today() - dt.timedelta(days=1)
print(f"range {start} .. {end}  (every calendar date: NSE runs Saturday budget sessions)", flush=True)
conn = db.connect()
stats = prices.download_range(conn, start, end)
print("STATS", stats, flush=True)
conn.close()
