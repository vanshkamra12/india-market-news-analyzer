"""Google News 3-day report, method fixed in NOTES L107 s3. Read-only on the rebuilt Mac copy."""
import collections
import random
import re
import sqlite3
import statistics
import sys
from datetime import datetime

DB = sys.argv[1]
A, B = "2026-11-01T05:26:09", "2026-11-04T05:26:09"
c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
c.row_factory = sqlite3.Row
GN = {r[0] for r in c.execute("SELECT id FROM sources WHERE key LIKE 'gnews_%'")}
NOT_GN = ",".join(map(str, GN))
direct_pubs = {r[0] for r in c.execute(f"SELECT DISTINCT publisher_id FROM sources WHERE id NOT IN ({NOT_GN})")}
ts = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))

stories = collections.defaultdict(list)
for r in c.execute("""SELECT m.story_id, a.id, a.source_id, a.fetched_at, a.title_raw, a.url,
                             vp.publisher_id, vp.source_title
                      FROM story_members m JOIN articles a ON a.id=m.article_id
                      JOIN v_article_publisher vp ON vp.article_id=a.id"""):
    if r["fetched_at"] < B:                # the window closes here for every member
        stories[r["story_id"]].append(r)
meta = {r["id"]: r for r in c.execute("SELECT id, first_seen_at, first_seen_source_id, first_seen_trust, "
                                      "corroboration_publishers FROM stories")}

touched = {s: ms for s, ms in stories.items()
           if any(m["source_id"] in GN and A <= m["fetched_at"] for m in ms)}
print("stories with a Google member fetched in the window:", len(touched))
only, mixed = {}, {}
for sid, ms in touched.items():
    (mixed if any(m["source_id"] not in GN for m in ms) else only)[sid] = ms
live = lambda sid: meta[sid]["first_seen_at"] >= A
print(f"Google-only {len(only)} (t0 in window {sum(live(s) for s in only)}, "
      f"backlog t0 before window {sum(not live(s) for s in only)})")
print(f"mixed       {len(mixed)} (t0 in window {sum(live(s) for s in mixed)}, "
      f"backlog {sum(not live(s) for s in mixed)})")

polled = {s for s in only if any(m["publisher_id"] in direct_pubs for m in only[s])}
print(f"Google-only whose outlet we also poll directly: {len(polled)} "
      f"(t0 in window {sum(live(s) for s in polled)})")
print("Google-only by outlet (top 15):", collections.Counter(
    only[s][0]["source_title"] for s in only).most_common(15))

after = {r["s"] for r in c.execute(f"""SELECT DISTINCT m.story_id s FROM story_members m JOIN articles a
         ON a.id=m.article_id WHERE a.fetched_at>=? AND a.source_id NOT IN ({NOT_GN})""", (B,))}
print("Google-only that gained a direct member after the window closed:", len(after & set(only)))


def norm(t):
    t = re.sub(r"\s+-\s+[^-]{2,60}$", "", t or "").lower()
    return re.sub(r"[^a-z0-9 ]+", "", t).strip()


# Second method for dedup misses: the same headline from a direct feed, no similarity model.
direct = set()
for r in c.execute(f"SELECT title_raw FROM articles WHERE revision_of IS NULL AND source_id NOT IN ({NOT_GN}) "
                   "AND fetched_at >= '2026-10-20'"):
    direct.add(norm(r[0]))
miss = [s for s, ms in only.items() if any(norm(m["title_raw"]) in direct for m in ms)]
print("Google-only with an exact-headline twin in a direct feed (dedup misses, second method):", len(miss),
      "live:", sum(live(s) for s in miss))

print("\n-- first seen, mixed stories --")
for label, ids in (("all mixed", list(mixed)), ("t0 in window only", [s for s in mixed if live(s)])):
    by_t0 = sum(meta[s]["first_seen_source_id"] in GN for s in ids)
    leads, g_first = [], 0
    for s in ids:
        gs = min(m["fetched_at"] for m in mixed[s] if m["source_id"] in GN)
        ds = min(m["fetched_at"] for m in mixed[s] if m["source_id"] not in GN)
        if gs < ds:
            g_first += 1
            leads.append((ts(ds) - ts(gs)).total_seconds() / 60)
    n = len(ids) or 1
    med = round(statistics.median(leads), 1) if leads else None
    print(f"{label}: n={len(ids)}  Google first by t0 source {by_t0} ({by_t0/n:.1%})  "
          f"by our detection {g_first} ({g_first/n:.1%}), median lead {med} min")

print("\nt0 trust of live Google-only:", dict(collections.Counter(meta[s]["first_seen_trust"] for s in only if live(s))))
print("publishers (3=3+) of live Google-only:",
      dict(collections.Counter(min(meta[s]["corroboration_publishers"], 3) for s in only if live(s))))
print("all stories touched in window:", c.execute(
    "SELECT COUNT(DISTINCT m.story_id) FROM story_members m JOIN articles a ON a.id=m.article_id "
    "WHERE a.fetched_at>=? AND a.fetched_at<?", (A, B)).fetchone()[0])

rng = random.Random(20261104)
pool = sorted(s for s in polled if live(s))
print("\n-- hand sample: live Google-only from an outlet we poll --")
for s in rng.sample(pool, min(25, len(pool))):
    m = only[s][0]
    print(f"  {s} {meta[s]['first_seen_at'][:16]} [{m['source_title']}] {m['title_raw'][:95]}")
pool = sorted(s for s in only if live(s) and s not in polled)
print("\n-- hand sample: live Google-only, outlet not polled --")
for s in rng.sample(pool, min(15, len(pool))):
    m = only[s][0]
    print(f"  {s} {meta[s]['first_seen_at'][:16]} [{m['source_title']}] {m['title_raw'][:95]}")
