#!/usr/bin/env python3
"""Brain v2: count clean observations toward the registered trigger of 100. Mac only.

    scripts/v2_progress.py                         # weekly: rebuild a snapshot, count, record, push
    scripts/v2_progress.py --status                # recorded history only
    scripts/v2_progress.py --db PATH               # count an already-rebuilt snapshot
    scripts/v2_progress.py --db PATH --export-ungraded DIR   # blind packets for the two graders
    scripts/v2_progress.py --import-labels DIR --grader g1   # store one grader's labels (write-once)

Registered in HYPOTHESES.md ("Brain v2", 2026-11-03). An observation is a distinct usable (index,
day 0) from the main test; it is CLEAN when at least one event on it was labelled real_event with the
rule's family by BOTH graders under the frozen prompt (eventstudy/v2_grader_prompt.md). Only clean
observations count toward 100.

Grading needs an agent, which launchd cannot run, so the weekly job counts and reports how many
main-test events await grading; grading them is the weekly session check in HANDOFF.md.

The count needs a current EVENT layer, and the VM's is frozen (heavy work never runs there), so a
plain run rebuilds one on the Mac: pull deltas (best-effort), restore a VERIFIED archive (see
choose_snapshot: verified now, or the last verified chain if the VM is unreachable; never one that
failed verification), copy, recompute every derived stage, dedup --rebuild, events link --rebuild.
About 45 minutes. The copy is deleted afterwards unless --keep-snapshot.

This script COUNTS and GRADES. It never computes an event return.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import yaml                                        # noqa: E402

from eventstudy import db as esdb, v2_funnel as F  # noqa: E402

TRIGGER = 100                                      # registered in HYPOTHESES.md; do not change
PROMPT_VERSION = "grader-prompt-1"                 # eventstudy/v2_grader_prompt.md
LAUNCHD_LABEL = "com.vanshk.newsfeed-v2-progress"
ARM = "primary"                                    # the main test
PY = os.path.join(ROOT, ".venv", "bin", "python")
WORK = os.path.join(ROOT, "eventstudy", "data", "v2_work")
REBUILT = os.path.join(ROOT, "archive", "verify-rebuild.db")


def _run(*args: str) -> None:
    print("  $", " ".join(args), flush=True)
    subprocess.run(args, cwd=ROOT, check=True)


VERIFY_FAILED = 2                                  # pull_archive.verify(): the rebuild != the VM


class ArchiveRejected(SystemExit):
    """The archive was compared with the VM and did NOT match. Nothing is counted from it."""


def choose_snapshot(pull, verify_now, rebuild_verified) -> str:
    """Leave a rebuilt archive at REBUILT and say where it came from.

    The count used to need a successful pull: one `Connection reset by peer` aborted the whole weekly
    run, and the count went three weeks without a row (Nov 30, Dec 7, Dec 14). The pull is now
    best-effort. What the count needs is a VERIFIED archive, in this order:

      1. verify the current chain against the VM now (exit 0) -> count from it;
      2. verify ran and found a MISMATCH (exit 2) -> refuse; a wrong archive must not make a number;
      3. verify could not complete (VM unreachable, exit 1 or a crash) -> rebuild the chain as it
         stood at the last green verify, which needs no VM.
    """
    rc = pull()
    if rc != 0:
        print(f"  !! archive pull failed (exit {rc}); counting from the archive already held")
    rc = verify_now()
    if rc == 0:
        return "archive verified against the VM in this run"
    if rc == VERIFY_FAILED:
        raise ArchiveRejected("the archive FAILED verification against the VM; refusing to count "
                              "from it. Investigate with scripts/pull_archive.py --verify.")
    print(f"  !! verify could not complete (exit {rc}); falling back to the last verified archive")
    info = rebuild_verified()
    return (f"VM unreachable; last verified archive ({info['at'][:16]}Z, base + "
            f"{info['deltas']} deltas)")


def week_key(when: dt.datetime) -> tuple[int, int]:
    iso = when.astimezone(dt.timezone.utc).isocalendar()
    return iso[0], iso[1]


def week_already_counted(conn: sqlite3.Connection, now: dt.datetime) -> str | None:
    """counted_at of a v2_progress row in `now`'s ISO week (UTC), or None.

    Only 5 weekly rows were recorded in 8 weeks, and a kickstart or a launchd catch-up on wake can
    start a second ~45 minute run in a week that already has its count.
    """
    for (at,) in conn.execute("SELECT counted_at FROM v2_progress ORDER BY id DESC"):
        if week_key(dt.datetime.fromisoformat(at)) == week_key(now):
            return at
    return None


def is_scheduled(argv_flag: bool, env=os.environ) -> bool:
    """--scheduled, or launched by this job's own launchd label. The installed plist passes no
    flag and is not ours to change; launchd sets XPC_SERVICE_NAME to the job label."""
    return argv_flag or env.get("XPC_SERVICE_NAME") == LAUNCHD_LABEL


def snapshot_info(news_db: str, now: dt.datetime) -> dict:
    """Max article id and the age of the newest article in the snapshot counted from.

    The v2_progress schema is write-once and has no column for these, and adding one needs a
    migration, so they live in the log/push line only."""
    c = sqlite3.connect(f"file:{news_db}?mode=ro", uri=True)
    try:
        max_id, newest = c.execute("SELECT MAX(id), MAX(fetched_at) FROM articles").fetchone()
    finally:
        c.close()
    age = None
    if newest:
        t = dt.datetime.fromisoformat(newest.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        age = round((now - t).total_seconds() / 86400, 2)
    return {"max_article_id": max_id, "newest_fetched_at": newest, "archive_age_days": age}


def _load_puller():
    spec = importlib.util.spec_from_file_location("pull_archive",
                                                  os.path.join(HERE, "pull_archive.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rebuild() -> tuple[str, str]:
    script = os.path.join(ROOT, "scripts", "pull_archive.py")
    call = lambda *a: subprocess.run([PY, script, *a], cwd=ROOT).returncode
    provenance = choose_snapshot(lambda: call(), lambda: call("--verify", "--keep"),
                                 lambda: _load_puller().rebuild_verified(REBUILT))
    print(f"  snapshot: {provenance}")
    if os.path.exists(WORK):
        shutil.rmtree(WORK)
    os.makedirs(WORK)
    work_db = os.path.join(WORK, "work.db")
    src = sqlite3.connect(f"file:{REBUILT}?mode=ro", uri=True)
    dst = sqlite3.connect(work_db)
    src.backup(dst)
    dst.close()
    src.close()
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(REBUILT + suffix):
            os.remove(REBUILT + suffix)
    raw = yaml.safe_load(open(os.path.join(ROOT, "config.yaml")))
    raw["database"]["path"] = work_db
    raw["logging"]["path"] = os.path.join(WORK, "rebuild.log")
    cfg_path = os.path.join(WORK, "config.yaml")
    with open(cfg_path, "w") as fh:
        yaml.safe_dump(raw, fh, sort_keys=False)
    cli = [os.path.join(ROOT, "newsfeed.sh"), "--config", cfg_path]
    for stage in ("semantics", "entity", "subjects", "tag"):
        _run(*cli, "reprocess", "--stage", stage)
    _run(PY, "-c", "from newsfeed import anchors, db; from newsfeed.config import load; "
         f"cfg=load({cfg_path!r}); c=db.connect(cfg); print(anchors.reprocess(c, cfg)); c.commit()")
    _run(*cli, "dedup", "--rebuild")
    _run(*cli, "events", "link", "--rebuild")
    return work_db, provenance


def _packet_body(c: dict) -> list[dict]:
    return [{"source": a["source"], "title": a["title"], "summary": a["summary"]}
            for a in c["articles"]]


def _sha(body: list[dict]) -> str:
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def candidates(news_db: str) -> tuple[list[dict], dict]:
    news = sqlite3.connect(f"file:{news_db}?mode=ro", uri=True)
    cal = F.Calendar(esdb.connect(readonly=True))
    _, cands = F.qualify(news, cal)
    span = news.execute("SELECT COUNT(*), MAX(first_seen_at) FROM events").fetchone()
    meta = {"snapshot_articles": news.execute("SELECT COUNT(*) FROM articles").fetchone()[0],
            "events_total": span[0], "events_last_t0": span[1], "prices_to": cal.days[-1]}
    return cands, meta


def _grades(conn: sqlite3.Connection) -> dict:
    out: dict = defaultdict(dict)
    for r in conn.execute("SELECT * FROM v2_grades WHERE prompt_version=?", (PROMPT_VERSION,)):
        out[r["seed_article_id"]][r["grader"]] = r
    return out


def is_clean(c: dict, g: dict) -> bool | None:
    """True/False once both graders have labelled this event, None while either is missing."""
    if "g1" not in g or "g2" not in g:
        return None
    return all(g[k]["type"] == "real_event" and g[k]["family"] == c["family"] for k in ("g1", "g2"))


def count(cands: list[dict], meta: dict, conn: sqlite3.Connection) -> dict:
    grades = _grades(conn)
    main = [c for c in cands if ARM in c["arms"]]
    clean = [c for c in main if is_clean(c, grades.get(c["seed_article_id"], {}))]
    obs = {(c["index"], c["day0"]) for c in clean}
    fam = {(c["family"], c["index"], c["day0"]) for c in clean}
    return {**meta,
            "main_events": len(main),
            "main_observations": len(F.observations(cands, ARM)),
            "main_ungraded_events": sum(is_clean(c, grades.get(c["seed_article_id"], {})) is None
                                        for c in main),
            "clean_observations": len(obs), "clean_days": len({d for _, d in obs}),
            "clean_by_family": json.dumps(dict(Counter(f for f, _, _ in fam)), sort_keys=True),
            "clean_by_index": json.dumps(dict(Counter(i for i, _ in obs)), sort_keys=True),
            "loosest_observations": len(F.observations(cands, "inferred_1pub"))}


def record(res: dict, conn: sqlite3.Connection) -> bool:
    """Append the row; True if this is the first count at or past the trigger."""
    before = conn.execute("SELECT COUNT(*) FROM v2_progress WHERE trigger_reached=1").fetchone()[0]
    reached = int(res["clean_observations"] >= TRIGGER)
    conn.execute(
        f"INSERT INTO v2_progress (counted_at, rules_version, prompt_version, {', '.join(res)}, "
        f"trigger_reached) VALUES (?, ?, ?, {', '.join('?' * len(res))}, ?)",
        (dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), F.RULES_VERSION,
         PROMPT_VERSION, *res.values(), reached))
    conn.commit()
    return bool(reached and not before)


def export_ungraded(cands: list[dict], conn: sqlite3.Connection, outdir: str) -> int:
    """Blind packets for every main-test event either grader has not labelled. The packets carry
    article text only; the key (opaque id -> seed article, rule output, packet hash) stays here."""
    grades = _grades(conn)
    todo = [c for c in cands if ARM in c["arms"]
            and is_clean(c, grades.get(c["seed_article_id"], {})) is None]
    todo = list({c["seed_article_id"]: c for c in todo}.values())
    rng = random.Random()
    rng.shuffle(todo)
    os.makedirs(os.path.join(outdir, "grader_view"), exist_ok=True)
    packets, key = [], {}
    for n, c in enumerate(todo, 1):
        oid = f"item-{n:04d}-{rng.randrange(16**6):06x}"
        body = _packet_body(c)
        packets.append({"id": oid, "articles": body})
        key[oid] = {"seed_article_id": c["seed_article_id"], "rule_family": c["family"],
                    "rule_index": c["index"], "packet_sha256": _sha(body)}
    with open(os.path.join(outdir, "grader_view", "packets.json"), "w") as fh:
        json.dump(packets, fh, ensure_ascii=False, indent=1)
    with open(os.path.join(outdir, "KEY_do_not_show_grader.json"), "w") as fh:
        json.dump(key, fh, indent=1)
    print(f"  {len(packets)} ungraded main-test events -> {outdir}/grader_view/packets.json")
    print("  Run TWO fresh graders on that file with eventstudy/v2_grader_prompt.md, then "
          "--import-labels DIR --grader g1 / g2.")
    return len(packets)


def import_labels(indir: str, grader: str, labels: str, conn: sqlite3.Connection) -> int:
    key = json.load(open(os.path.join(indir, "KEY_do_not_show_grader.json")))
    rows = {r["id"]: r for r in json.load(open(labels))}
    missing = sorted(set(key) - set(rows))
    if missing:
        raise SystemExit(f"{len(missing)} items unlabelled (e.g. {missing[0]}); nothing stored")
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    with conn:
        for oid, k in key.items():
            r = rows[oid]
            conn.execute(
                "INSERT INTO v2_grades (seed_article_id, rule_family, rule_index, packet_sha256, "
                "grader, prompt_version, type, family, sector, note, graded_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (k["seed_article_id"], k["rule_family"], k["rule_index"], k["packet_sha256"], grader,
                 PROMPT_VERSION, r["type"], r["family"], r["sector"], r.get("note"), now))
    print(f"  stored {len(key)} grades from {grader}")
    return len(key)


def status(conn: sqlite3.Connection) -> None:
    print(f"  Brain v2 trigger: {TRIGGER} clean independent observations (main test, "
          f"both graders: real event in the rule's family)")
    for r in conn.execute("SELECT * FROM v2_progress ORDER BY id"):
        print(f"  {r['counted_at'][:10]}  CLEAN {r['clean_observations']:3d}/{TRIGGER} on "
              f"{r['clean_days']} days | mechanical {r['main_observations']} obs, "
              f"{r['main_events']} events, {r['main_ungraded_events']} ungraded | "
              f"last event {(r['events_last_t0'] or '')[:10]} | {r['clean_by_family']}")


def push(title: str, text: str) -> None:
    spec = importlib.util.spec_from_file_location("alerts", os.path.join(HERE, "alerts.py"))
    alerts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(alerts)
    alerts.push(title, text, "default", "bar_chart")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--db", help="count this rebuilt snapshot instead of rebuilding one")
    ap.add_argument("--export-ungraded", metavar="DIR")
    ap.add_argument("--import-labels", metavar="DIR")
    ap.add_argument("--grader", choices=["g1", "g2"])
    ap.add_argument("--labels", help="labels file (default DIR/grader_view/labels_<grader>.json)")
    ap.add_argument("--keep-snapshot", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--scheduled", action="store_true",
                    help="unattended run: exit 0 if this ISO week already has a row (launchd is "
                         "detected without it)")
    args = ap.parse_args()

    conn = esdb.connect()
    esdb.migrate(conn)
    if args.status:
        status(conn)
        return 0
    if args.import_labels:
        if not args.grader:
            ap.error("--import-labels needs --grader")
        labels = args.labels or os.path.join(args.import_labels, "grader_view",
                                             f"labels_{args.grader}.json")
        import_labels(args.import_labels, args.grader, labels, conn)
        return 0

    now = dt.datetime.now(dt.timezone.utc)
    if is_scheduled(args.scheduled) and not (args.db or args.export_ungraded):
        done = week_already_counted(conn, now)
        if done:
            print(f"  this ISO week already has a v2_progress row ({done}); scheduled run "
                  f"skipped. Run by hand to count again.")
            return 0
    # Hold the Mac awake for the whole run (released by caffeinate -w when we exit).
    _load_puller().hold_awake()

    try:
        news_db, provenance = (args.db, f"given snapshot {args.db}") if args.db else rebuild()
    except ArchiveRejected as exc:
        if not args.no_push:
            push("newsfeed v2 count REFUSED", str(exc))
        raise
    cands, meta = candidates(news_db)
    if args.export_ungraded:
        export_ungraded(cands, conn, args.export_ungraded)
        return 0
    res = count(cands, meta, conn)
    snap = snapshot_info(news_db, dt.datetime.now(dt.timezone.utc))
    provenance += (f"; snapshot max article id {snap['max_article_id']}, newest article "
                   f"{snap['newest_fetched_at']} ({snap['archive_age_days']} d old)")
    first = record(res, conn)
    if not args.db and not args.keep_snapshot:
        shutil.rmtree(WORK, ignore_errors=True)
    status(conn)
    line = (f"v2: {res['clean_observations']}/{TRIGGER} clean observations on {res['clean_days']} days; "
            f"{res['main_ungraded_events']} main-test events await grading "
            f"(mechanical {res['main_observations']} obs; {provenance})")
    if first:
        line = f"TRIGGER REACHED. {line}. Run the registered v2 study ONCE (HYPOTHESES.md)."
    print(" ", line)
    if not args.no_push:
        push("newsfeed v2 progress", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
