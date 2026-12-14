"""Google article volume and daemon memory over a 72h window. Read-only; light enough for the VM.

    .venv/bin/python scripts/gnews_volume_mem.py --end 2026-11-12T07:50:26 --pid 231388 --start 2026-11-04T07:19:12
    .venv/bin/python scripts/gnews_volume_mem.py --end 2026-11-15T07:51:16 --pid 290475 --start 2026-11-12T07:51:16

Volume is articles fetched from gnews_* sources in [end-72h, end). Memory is RssAnon + VmSwap from
logs/procmem.csv for one daemon pid, binned by its age since --start, as in NOTES L111. Memory grows
with age, so compare runs bin by bin, not one run's plateau against another run's start.
"""
import argparse
import csv
import datetime as D
import sqlite3
import statistics as S

ap = argparse.ArgumentParser()
ap.add_argument("--end", required=True, help="window end, UTC, no Z")
ap.add_argument("--pid", required=True)
ap.add_argument("--start", required=True, help="that pid's start, UTC, no Z")
ap.add_argument("--db", default="data/newsfeed.db")
ap.add_argument("--procmem", default="logs/procmem.csv")
a = ap.parse_args()

utc = D.timezone.utc

def P(s):
    d = D.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=utc)


iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S")
end, start = P(a.end), P(a.start)
lo = end - D.timedelta(hours=72)

c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
print(f"volume window {iso(lo)}Z -> {iso(end)}Z")
q = ("SELECT s.key, s.enabled, COUNT(a.id), COALESCE(SUM(a.revision_of IS NULL), 0) FROM sources s "
     "LEFT JOIN articles a ON a.source_id = s.id AND a.fetched_at >= ? AND a.fetched_at < ? "
     "WHERE s.key LIKE 'gnews_%' GROUP BY 1 ORDER BY 3 DESC")
g = 0
for key, en, n, orig in c.execute(q, (iso(lo), iso(end) + "Z")):
    g += n
    print(f"  {key:22} enabled={en}  {n:5} articles ({orig} originals)")
allsrc = c.execute("SELECT COUNT(*) FROM articles WHERE fetched_at >= ? AND fetched_at < ?",
                   (iso(lo), iso(end) + "Z")).fetchone()[0]
polls = c.execute("SELECT COUNT(*), COALESCE(SUM(f.error_class IS NOT NULL), 0) FROM fetch_log f "
                  "JOIN sources s ON s.id = f.source_id WHERE s.key LIKE 'gnews_%' "
                  "AND f.started_at >= ? AND f.started_at < ?", (iso(lo), iso(end) + "Z")).fetchone()
print(f"  google total {g}, all sources {allsrc}, google polls {polls[0]} ({polls[1]} errors)")

rows = [r for r in csv.DictReader(open(a.procmem)) if r["pid"] == a.pid]
m = [((P(r["ts"]) - start).total_seconds() / 3600,
      (int(r["RssAnon_kb"]) + int(r["VmSwap_kb"])) / 1024) for r in rows]
if not m:
    raise SystemExit(f"no procmem samples for pid {a.pid}")
print(f"memory, pid {a.pid}, RssAnon+VmSwap MiB, {len(m)} samples, age {m[0][0]:.1f}-{m[-1][0]:.1f}h")
for b0, b1 in ((12, 24), (24, 36), (36, 48), (48, 60), (60, 72)):
    v = [x for h, x in m if b0 <= h < b1]
    print(f"  age {b0}-{b1}h  " + (f"median {S.median(v):.0f}  max {max(v):.0f}  n={len(v)}" if v else "no samples"))
v = [x for h, x in m if h < 72]
print(f"  peak in first 72h {max(v):.0f}")
