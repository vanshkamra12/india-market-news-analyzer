#!/usr/bin/env python3
"""Pull the VM's corpus to the Mac: one full base plus append-only deltas.

The Mac is no longer the ingestion host; it is the archive, so the corpus never lives in one
place. Three properties matter.

ONE BASE, MANY DELTAS. A rolling set of daily full copies cost ~200 MB each and was O(corpus x
copies) against a 20 GB budget. The Mac instead keeps ONE latest full gzipped snapshot plus an
append-only chain of deltas over the 21 non-derivable tables, which is O(corpus). Deltas are
never rewritten: each is written once and kept, so the chain is itself the history.

CATCH-UP, NOT SKIP. The Mac is a laptop and is usually asleep when a pull is due. A schedule alone
silently misses those days, which is precisely how a backup goes missing without anyone noticing.
So this does not ask "is it my turn?" -- it asks the VM "what has happened since my high-water
marks?" and fetches that. A Mac asleep for a week catches up in one run, because the marks, not
the calendar, decide what is owed.

VERIFIED, NOT ASSUMED. A copy nobody has restored is a hope. `--verify` rebuilds a database from
the base plus every delta and compares fetch_identity SETS and per-table row counts against the
VM, because equal counts over different rows is exactly what a dropped delta looks like.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import importlib.util                                          # noqa: E402

_spec = importlib.util.spec_from_file_location("vm_target", os.path.join(HERE, "vm_target.py"))
vm_target = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vm_target)

# Host and key come from .vm_host / .vm_key (or the environment), never from code; see
# vm_target.py. They are resolved at import but only REQUIRED when something actually connects,
# so the export/import functions stay importable by tests on a machine with no VM.
# Recovery writes .vm_root beside .vm_host: without it, recovering onto a host whose home is not
# /home/ubuntu leaves the watcher running `cd /home/ubuntu/news-analyzer`, which fails and is
# reported as "the VM did not answer" -- a false alarm that looks exactly like a dead host.
HOST = vm_target.host()
KEY = vm_target.key()
REMOTE = vm_target.remote_root()
LOCAL = os.path.join(ROOT, "archive")
MARKS = os.path.join(LOCAL, "marks.json")
# NOT /tmp: systemd-tmpfiles-clean runs daily on the VM and would delete a delta that was waiting
# for a retry. Two stranded exports were already sitting in /tmp when this was found.
EXPORT_DIR = os.environ.get("NEWSFEED_EXPORT_DIR", "/home/ubuntu/news-analyzer/run/exports")
VENV = f"{REMOTE}/.venv/bin/python"


def ssh(script: str, timeout: int = 1800) -> str:
    vm_target.require(HOST, KEY)
    r = subprocess.run(
        ["ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=25",
         "-o", "ServerAliveInterval=30", HOST, "bash -s"],
        input=script, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"ssh failed ({r.returncode}): {r.stderr.strip()[:400]}")
    return r.stdout


def scp_from(remote_path: str, local_path: str, timeout: int = 7200,
             attempts: int = 8, compress: bool = False) -> None:
    """Fetch a file, resuming and retrying.

    A plain scp of the 200 MB base died at 22 MB with status 255 and left the partial file in
    place, where the next run would have treated it as a complete base. rsync --partial
    --append-verify resumes from what arrived and re-checksums the joined result, so an
    interrupted transfer costs the remainder rather than the whole file.

    The partial is KEPT when the retries are exhausted. Deleting it meant every run restarted from
    zero: two consecutive nightly runs each got to ~4.3 MB of a growing delta and threw it away, so
    the archive fell two days behind while the work was being redone and discarded. A fragment is
    only dangerous if something can mistake it for a complete file. The callers therefore transfer to
    partial_name(), which neither base_path() nor deltas() lists, and rename only a proved file: a
    fragment kept at the FINAL name was listed by deltas() on every later run (the next run exports
    under a new name, so nothing resumed or removed it) and broke every rebuild and verify.

    The caller still checks the transferred size against the remote size, then gunzips it, then
    runs integrity_check, so a bad resume cannot pass as a base.
    """
    vm_target.require(HOST, KEY)
    last = None
    for attempt in range(1, attempts + 1):
        try:
            subprocess.run(
                # --partial, not --append-verify: macOS ships openrsync, which has no
                # --append-verify, and bare --append would trust the existing prefix without
                # checking it. --partial resumes through the delta algorithm, which checksums.
                ["rsync", "--partial", "--timeout=180"] +
                (["-z"] if compress else []) + [
                 "-e", f"ssh -i {KEY} -o BatchMode=yes -o ServerAliveInterval=20 "
                       f"-o ServerAliveCountMax=6 -o StrictHostKeyChecking=no",
                 f"{HOST}:{remote_path}", local_path],
                check=True, timeout=timeout, capture_output=True, text=True)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            last = exc
            have = os.path.getsize(local_path) if os.path.exists(local_path) else 0
            print(f"    transfer attempt {attempt}/{attempts} failed "
                  f"({type(exc).__name__}); {have/1e6:.1f} MB on disk, resuming")
    have = os.path.getsize(local_path) if os.path.exists(local_path) else 0
    raise RuntimeError(
        f"could not fetch {remote_path} after {attempts} attempts ({have/1e6:.1f} MB kept for the "
        f"next run to resume from): {last}")


def load_marks() -> dict:
    try:
        with open(MARKS) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_marks(marks: dict) -> None:
    """Persist high-water marks. Keys starting with "_" are bookkeeping, not table marks, and every
    consumer filters them out before sending marks to the VM."""
    tmp = MARKS + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(marks, fh, indent=1, sort_keys=True)
    os.replace(tmp, MARKS)


def base_path() -> str | None:
    found = sorted(glob.glob(os.path.join(LOCAL, "base-*.db.gz")))
    return found[-1] if found else None


def partial_name(final: str) -> str:
    """Where a transfer lands until it is proved whole: never matched by base_path() or deltas()."""
    return final + ".part"


def clear_stale_parts(pattern: str) -> int:
    """Delete fragments an EARLIER run left behind; return how many.

    A fragment is resumable only within the scp_from call that made it (its retries share the
    .part). The next run exports under a NEW name (delta stamps and base stamps are fresh each run),
    so a leftover .part can never be resumed -- it would only sit there and count against the archive
    budget in disk_report. Called before any transfer starts, so it cannot touch an in-flight file.
    """
    gone = 0
    for path in glob.glob(os.path.join(LOCAL, pattern)):
        size = os.path.getsize(path)
        os.remove(path)
        print(f"  removed a stale fragment from an earlier run: {os.path.basename(path)} "
              f"({size/1e6:.1f} MB)")
        gone += 1
    return gone


def deltas() -> list[str]:
    return sorted(glob.glob(os.path.join(LOCAL, "delta-*.ndjson.gz")))


# ------------------------------------------------------------------------- the verified chain
#
# A verify proves one specific thing: THIS base plus EXACTLY THIS delta chain reproduces the VM.
# Deltas pulled afterwards are transferred and decompressed but not yet proved, so "the latest
# verified archive" is the chain as it stood at the last green verify, a prefix of today's chain.
# Recording it lets a consumer (the weekly v2 count) rebuild from a proved archive when the VM
# cannot be reached, instead of either failing outright or silently counting an unproved chain.

def _chain_digest(names: list[str]) -> str:
    import hashlib
    return hashlib.sha256("\n".join(names).encode()).hexdigest()


def verified_record(base: str, chain: list[str], at: str) -> dict:
    names = [os.path.basename(p) for p in chain]
    return {"base": os.path.basename(base), "deltas": len(names),
            "last_delta": names[-1] if names else None,
            "chain_sha256": _chain_digest(names), "at": at}


def verified_chain(record: dict | None, base: str | None, chain: list[str]) -> list[str]:
    """The prefix of `chain` that the recorded verify proved. Raises LookupError, never guesses."""
    if not record:
        raise LookupError("no verified chain on record; run scripts/pull_archive.py --verify once "
                          "with the VM reachable")
    if not base or os.path.basename(base) != record["base"]:
        raise LookupError(f"the base was replaced since the last verify (verified "
                          f"{record['base']}, now {os.path.basename(base) if base else 'none'})")
    n = int(record["deltas"])
    names = [os.path.basename(p) for p in chain]
    if n > len(names) or _chain_digest(names[:n]) != record["chain_sha256"]:
        raise LookupError(f"the delta chain no longer starts with the {n} verified deltas "
                          f"(last {record['last_delta']}): one is missing, renamed or inserted")
    return chain[:n]


def rebuild_verified(out_path: str) -> dict:
    """Rebuild `out_path` from the latest VERIFIED chain only. Needs no VM."""
    from newsfeed import archive
    record = load_marks().get("_verified_chain")
    base = base_path()
    chain = verified_chain(record, base, deltas())
    print(f"  rebuilding the last VERIFIED archive ({record['at']}): base {record['base']} + "
          f"{len(chain)} delta(s); {len(deltas()) - len(chain)} newer delta(s) not yet verified, "
          f"left out")
    res = archive.rebuild(base, out_path, chain)
    print(f"    {res['total']} rows applied, {res['fk_violations']} fk violations")
    return {**record, "rows": res["total"]}


# --------------------------------------------------------------------------------- pull the base

def pull_base() -> str:
    """Replace the single full snapshot. Needed once, or after a corruption.

    Reuses the newest hourly backup the VM has ALREADY taken and verified rather than asking for a
    fresh one. Making a new 410 MB copy and gzipping it costs ~10 minutes of 1/8 OCPU beside the
    live daemon, and the hourly snapshot is the same bytes with its integrity_check already
    recorded. Heavy work does not run on the ingestion host.

    The high-water marks are computed FROM THE DOWNLOADED BASE, not from the VM's live database.
    Taking them from the live database would set them past rows the base does not contain -- every
    article written between the snapshot and the pull -- and the first delta would skip exactly
    those rows. The gap would be invisible: both sides would agree on their marks and the corpus
    would simply be missing a window.
    """
    os.makedirs(LOCAL, exist_ok=True)
    # Newest timestamped snapshot, compressed or not. Taking only *.db.gz once picked an 11:18
    # snapshot that predated an 11:40 migration, so the base lacked candidate_decisions while the
    # deltas carried rows for it -- a chain that cannot replay. Newest-by-mtime avoids that class.
    # Ordered by the FILENAME stamp, never by mtime. gzip rewrites mtime, so `ls -t` ranked an
    # 11:42-compressed 11:18 snapshot above an 11:41 raw one and handed back the pre-migration
    # base -- the same mtime trap that already cost four passes in the retention code.
    listing = ssh(f"ls {REMOTE}/backups/newsfeed-2*.db {REMOTE}/backups/newsfeed-2*.db.gz "
                  f"2>/dev/null || true")
    cands = [l.strip() for l in listing.splitlines() if l.strip()]
    stamp_re = __import__("re").compile(r"newsfeed-(\d{8}T\d{6})")
    def _stamp(path: str) -> str:
        m = stamp_re.search(os.path.basename(path))
        return m.group(1) if m else ""
    cands = [c for c in cands if _stamp(c)]
    if not cands:
        raise RuntimeError(f"no timestamped snapshot on the VM under {REMOTE}/backups")
    # Prefer raw at the same stamp: no decompression step, and nothing to re-verify.
    cands.sort(key=lambda c: (_stamp(c), c.endswith(".db")))
    name = cands[-1]
    remote_size = int(ssh(f"stat -c %s {name}").strip())
    print(f"  reusing the VM's newest verified snapshot: {os.path.basename(name)} "
          f"({remote_size/1e6:.0f} MB)")

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = os.path.join(LOCAL, f"base-{stamp}.db.gz")

    # Built under a name outside the base-*.db.gz glob and renamed only after integrity_check.
    # base_path() takes the NEWEST base-*, so a fragment left at dest by exhausted retries would
    # have become the base of every later rebuild.
    clear_stale_parts("base-*.db.gz.part")
    part = partial_name(dest)
    if name.endswith(".gz"):
        print("  checking its gzip integrity on the VM before transferring ...")
        ssh(f"gzip -t {name} && echo GZOK")
        scp_from(name, part)
        got = os.path.getsize(part)
        if got != remote_size:
            os.remove(part)
            raise RuntimeError(f"base transfer truncated: {got} vs {remote_size} bytes")
        work = os.path.join(LOCAL, "base-marks-scratch.db")
        print("  decompressing locally to read its high-water marks and prove it opens ...")
        with gzip.open(part, "rb") as src, open(work, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
    else:
        # Transfer raw and compress HERE. gzipping 410 MB on 1/8 OCPU takes ~10 minutes beside the
        # live daemon; rsync -z compresses in flight instead, so the VM does no extra disk work.
        work = os.path.join(LOCAL, "base-marks-scratch.db")
        print("  transferring raw and compressing on the Mac (no gzip load on the VM) ...")
        scp_from(name, work, compress=True)
        got_raw = os.path.getsize(work)
        if got_raw != remote_size:
            os.remove(work)
            raise RuntimeError(f"base transfer truncated: {got_raw} vs {remote_size} bytes")
        with open(work, "rb") as src, gzip.open(part, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        got = os.path.getsize(part)
        print(f"  compressed {got_raw/1e6:.0f} MB -> {got/1e6:.0f} MB ({got_raw/got:.2f}x)")

    # Marks from the base itself, decompressed locally -- zero extra VM work, correct by
    # construction. This is also a real restore test: a base that will not open is not a base.
    from newsfeed import archive
    conn = sqlite3.connect(work)
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    articles = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    marks = archive.high_water(conn)
    conn.close()
    os.remove(work)
    if integrity != "ok":
        os.remove(part)
        raise RuntimeError(f"the transferred base fails integrity_check: {integrity}")
    os.replace(part, dest)
    print(f"  base verified: integrity ok, {articles} articles, {len(marks)} marks")

    # One base only. Anything called base-* that is not this one is superseded; a snapshot from the
    # earlier rolling scheme is left alone rather than deleted, because it is captured data.
    for old in sorted(glob.glob(os.path.join(LOCAL, "base-*.db.gz"))):
        if old != dest:
            print(f"  superseding older base {os.path.basename(old)}")
            os.remove(old)
    # A new base contains every row the old deltas carried, so the chain is redundant -- but
    # "strictly redundant" is exactly what was assumed last time, and the dedupe pass then deleted
    # both copies of a stamp. These are captured data, so they are moved aside, not deleted.
    old_chain = deltas()
    if old_chain:
        sup = os.path.join(LOCAL, "superseded")
        os.makedirs(sup, exist_ok=True)
        for d in old_chain:
            shutil.move(d, os.path.join(sup, os.path.basename(d)))
        print(f"  {len(old_chain)} delta(s) moved to archive/superseded/ (redundant against the "
              f"new base; delete by hand once you are satisfied)")
    save_marks(marks)
    print(f"  base: {os.path.basename(dest)} ({got/1e6:.0f} MB)")
    return dest


# -------------------------------------------------------------------------------- pull the deltas

# Per TABLE, not per delta. raw_payloads carries the stored feed bytes and dominates the size:
# a 20,000-row cap measured 20.0 MB on the first real backlog pull. 10,000 keeps a chunk near 10 MB,
# which is the point -- not to make transfers small, but to make the worst case BOUNDED. Before the
# cap a delta grew without limit every time a transfer failed.
MAX_ROWS_PER_DELTA = 10_000
MAX_CHUNKS_PER_RUN = 40         # a guard, not a limit: 40 x 20k rows is far more than a day


# The agent fires at several slots a day (launchd/com.vanshk.newsfeed-archive-pull.plist). The 02:30
# slot usually finds the Mac in dark-wake with no network -- 6 of 7 scheduled pulls failed between
# Oct 20 and Oct 27 on "Network is unreachable" while the VM was polling throughout -- and with one
# slot a failure cost a full day. The later slots are retries: each skips if a pull has already
# succeeded within this window, so a good 02:30 makes them no-ops and a failed one is retried
# within hours.
AUTO_SKIP_HOURS = 20


CAFFEINATE = "/usr/bin/caffeinate"


def hold_awake(pid: int | None = None, popen=subprocess.Popen, exists=os.path.exists):
    """Hold a power assertion for the life of process `pid` (default: this one), or None.

    `caffeinate -i -s -w PID`: -i stops idle sleep, -s stops system sleep on AC (a no-op on
    battery), -w ties the assertion to the PID so it is released even if we crash. A Monday-10:00
    job and a 02:30 pull were both interrupted by the Mac sleeping mid-run. No /usr/bin/caffeinate
    (the VM, Linux) means no-op. Never raises: failing to hold the Mac awake must not stop the work.
    """
    if not exists(CAFFEINATE):
        return None
    try:
        return popen([CAFFEINATE, "-i", "-s", "-w", str(os.getpid() if pid is None else pid)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    except OSError as exc:
        print(f"  (could not hold the Mac awake: {exc})")
        return None


def release_awake(proc) -> None:
    if proc is not None:
        try:
            proc.terminate()
        except OSError:
            pass


def wake_capabilities(run=subprocess.run) -> list[str] | None:
    """The Mac's current system capabilities from `pmset -g systemstate`, or None if unreadable."""
    try:
        out = run(["pmset", "-g", "systemstate"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if "Capabilities are:" in line:
            return line.split("Capabilities are:", 1)[1].split()
    return None


def dark_wake_skip(caps: list[str] | None) -> str | None:
    """Why a scheduled slot should not run now, or None.

    launchd runs a missed slot on the next wake -- including a DarkWake (Power Nap / maintenance),
    after which the Mac sleeps again within 2-6 s with the ssh session still open. That is what every
    `Connection reset by peer` in archive-pull.err.log was (L113): the VM finished the export, the Mac
    was asleep, and the session died 16-17 min later, stranding one orphan export per failure.

    A dark wake has no Graphics capability (pmset's own log tags DarkWake [CDNP] and full wake
    [CDNVA]: V is video). Skipping is safe because the pull catches up from marks, not from the
    calendar: the next slot in a full wake fetches everything owed. Capabilities that cannot be read
    (not macOS, pmset failed) never skip -- an unknown state must not silently stop the pulls.
    """
    if caps is None or "Graphics" in caps:
        return None
    return (f"the Mac is in a dark (background) wake ({' '.join(caps) or 'no capabilities'}); "
            "it will sleep again within seconds, so this slot is left to a later one")


def auto_should_skip(marks: dict, now: dt.datetime) -> str | None:
    """Why a scheduled run should do nothing, or None if it should pull."""
    last = marks.get("_last_pull_ok")
    if not last:
        return None
    age_h = (now - dt.datetime.fromisoformat(last)).total_seconds() / 3600
    if age_h < AUTO_SKIP_HOURS:
        return f"a pull already succeeded at {last} ({age_h:.1f}h ago, window {AUTO_SKIP_HOURS}h)"
    return None


def caught_up(res: dict) -> bool:
    """True when a delta can be discarded: no rows AND no whole table changed.

    Rows alone are not enough. A whole table that became EMPTY changes its content hash while
    contributing zero rows, and the delta's header is then the only record that it must be emptied
    on replay -- discarding that delta would leave the old rows alive in every restore.
    """
    return res["rows"] == 0 and not res.get("full_changed")


def pull_deltas() -> dict:
    """Pull deltas in capped chunks until the Mac is caught up.

    Chunked because an uncapped delta grew every time a transfer failed, and the growth made the
    next transfer likelier to fail. Each chunk advances the marks on success, so progress is never
    lost and a failure costs one chunk rather than the whole backlog.
    """
    os.makedirs(LOCAL, exist_ok=True)
    clear_stale_parts("delta-*.ndjson.gz.part")
    totals = {"chunks": 0, "rows": 0, "bytes": 0, "files": []}
    for rnd in range(1, MAX_CHUNKS_PER_RUN + 1):
        stored = load_marks()
        marks = {k: v for k, v in stored.items() if not k.startswith("_")}
        payload = json.dumps(marks)
        # Whole-table content hashes the Mac already holds. Absent after a new base, which is the
        # safe direction: every whole table is then re-exported once.
        hashes = json.dumps(stored.get("_full_hashes") or {})
        out = ssh(
            "cd %s && mkdir -p %s && %s - <<'PY'\n"
            "import json, sys, os\n"
            "sys.path.insert(0, '.')\n"
            "from newsfeed import archive, db\n"
            "from newsfeed.config import load\n"
            "since = json.loads(%r)\n"
            "since_hashes = json.loads(%r)\n"
            "conn = db.connect(load('config.yaml'), readonly=True)\n"
            "res = archive.export(conn, %r, since=since, max_rows_per_table=%d,\n"
            "                     since_hashes=since_hashes)\n"
            "print('RESULT ' + json.dumps(res))\n"
            "PY\n" % (REMOTE, EXPORT_DIR, VENV, payload, hashes, EXPORT_DIR,
                       MAX_ROWS_PER_DELTA))
        line = [l for l in out.splitlines() if l.startswith("RESULT ")]
        if not line:
            raise RuntimeError("the VM produced no delta result:\n" + out[-800:])
        res = json.loads(line[0][len("RESULT "):])

        if caught_up(res):
            ssh(f"rm -f {res['path']}")
            if rnd == 1:
                print("  nothing new since the last pull")
            break

        remote_path = res["path"]
        local = os.path.join(LOCAL, os.path.basename(remote_path))
        # Transferred under a name OUTSIDE the delta-*.ndjson.gz glob, and renamed only once it is
        # proved whole. scp_from keeps a fragment when its retries run out, and the next run exports
        # under a new name, so a fragment at the final name was never resumed or removed: deltas()
        # listed it and every later rebuild and verify died on a truncated gzip.
        part = partial_name(local)
        scp_from(remote_path, part)
        got = os.path.getsize(part)
        if got != res["bytes"]:
            raise RuntimeError(
                f"delta transfer size mismatch: {got} local vs {res['bytes']} remote "
                f"(partial kept at {part}, outside the chain)")
        with gzip.open(part, "rt", encoding="utf-8") as fh:    # proves it decompresses end to end
            n = sum(1 for _ in fh)
        os.replace(part, local)
        ssh(f"rm -f {remote_path}")
        # Only after a verified transfer. MERGED into what is stored: replacing the file with the
        # table marks alone erased _last_verify on every pull, so the 7-day verify ran every day
        # and HANDOFF could find no record of the last verified restore.
        merged = load_marks()
        merged.update(res["marks"])
        merged["_full_hashes"] = res["hashes"]
        save_marks(merged)
        totals["chunks"] += 1
        totals["rows"] += res["rows"]
        totals["bytes"] += got
        totals["files"].append(os.path.basename(local))
        nonzero = {t: c for t, c in res["by_table"].items() if c}
        print(f"  chunk {rnd}: {os.path.basename(local)} ({got/1e6:.2f} MB, {n} lines, "
              f"{res['rows']} rows, {len(nonzero)} tables)"
              + ("  more to come" if res.get("more_available") else "  caught up"))
        if not res.get("more_available"):
            break
    else:
        print(f"  !! stopped after {MAX_CHUNKS_PER_RUN} chunks; re-run to continue")
    if totals["chunks"]:
        print(f"  pulled {totals['chunks']} chunk(s), {totals['rows']} rows, "
              f"{totals['bytes']/1e6:.2f} MB")
    return totals


# ------------------------------------------------------------------------------------- verify

def verify(keep: bool = False, drop_last_delta: bool = False, migrate: bool = True) -> int:
    """Rebuild from base + deltas and compare against the VM. Returns a shell exit code.

    Compared AS OF the delta chain's own high-water marks, not against the VM's current state. The
    VM is live: articles arrive while the check runs, so a straight comparison would always show
    the rebuild "missing" rows and could never distinguish a real gap from ordinary ingestion. Each
    count is therefore bounded by the mark the chain claims to have reached.

    Two comparisons, because counts alone are weak -- equal counts over different rows is exactly
    what a dropped-then-partially-refilled chain looks like:

      1. the SHA-256 of every article's fetch_identity, sorted, computed independently on both
         sides. fetch_identity is a raw-bytes hash with no normalisation, so equal digests mean the
         same articles, not merely the same number of them.
      2. per-table row counts for all 21 non-derivable tables.

    Nothing is copied from the VM for this: the digests are computed there and only the digest
    crosses the wire, so a 400 MB reference transfer and the VM disk work it needs are both avoided.
    """
    from newsfeed import archive

    base = base_path()
    if not base:
        print("  no base snapshot: nothing to verify")
        return 1
    chain = deltas()
    if drop_last_delta:
        if not chain:
            print("  no delta to drop; pull one first")
            return 1
        dropped = chain.pop()
        print(f"  !! deliberately DROPPING {os.path.basename(dropped)} so the check MUST fail")
    stored = load_marks()
    marks = {k: v for k, v in stored.items() if not k.startswith("_")}
    pulled_hashes = stored.get("_full_hashes") or {}

    work = os.path.join(LOCAL, "verify-rebuild.db")
    if not migrate:
        print("  !! rebuilding WITHOUT migrate() (the pre-2026-10-11 path) so the schema check MUST fail")
    print(f"  rebuilding from base {os.path.basename(base)} + {len(chain)} delta(s) ...")
    res = archive.rebuild(base, work, chain, migrate=migrate)
    print(f"    migrations applied over the base: {res['migrations_applied'] or 'none'}")
    print(f"    {res['total']} rows applied, {res['total_skipped']} skipped, "
          f"ignored {res['ignored'] or 'nothing'}, {res['fk_violations']} fk violations")

    conn = sqlite3.connect(work)
    conn.row_factory = sqlite3.Row

    # ---- the VM's own view, bounded by the same marks
    payload = json.dumps({"marks": marks, "tables": list(archive.NON_DERIVABLE),
                          "append_only": archive.APPEND_ONLY})
    remote_out = ssh(
        "cd %s && %s - <<'PY'\n"
        "import hashlib, json, sqlite3, sys\n"
        "sys.path.insert(0, '.')\n"
        "from newsfeed import archive\n"
        "spec = json.loads(%r)\n"
        "marks, tables, ao = spec['marks'], spec['tables'], spec['append_only']\n"
        "c = sqlite3.connect('file:data/newsfeed.db?mode=ro', uri=True, timeout=60)\n"
        "counts = {}\n"
        "for t in tables:\n"
        "    k = ao.get(t)\n"
        "    if k and t in marks:\n"
        "        counts[t] = c.execute('select count(*) from %%s where %%s <= ?' %% (t, k),\n"
        "                              (marks[t],)).fetchone()[0]\n"
        "    else:\n"
        "        counts[t] = c.execute('select count(*) from %%s' %% t).fetchone()[0]\n"
        "h = hashlib.sha256()\n"
        "for (fi,) in c.execute('select fetch_identity from articles where id <= ? "
        "order by fetch_identity', (marks.get('articles', 0),)):\n"
        "    h.update((fi or '').encode())\n"
        "print('RESULT ' + json.dumps({'counts': counts, 'identity_digest': h.hexdigest(),\n"
        "                              'schema': archive.schema_objects(c)}))\n"
        "PY\n" % (REMOTE, VENV, payload))
    hit = [l for l in remote_out.splitlines() if l.startswith("RESULT ")]
    if not hit:
        raise RuntimeError("the VM returned no comparison result:\n" + remote_out[-900:])
    remote = json.loads(hit[0][len("RESULT "):])

    # ---- the same two numbers, computed locally
    import hashlib
    h = hashlib.sha256()
    for (fi,) in conn.execute("select fetch_identity from articles where id <= ? "
                              "order by fetch_identity", (marks.get("articles", 0),)):
        h.update((fi or "").encode())
    local_digest = h.hexdigest()
    local_counts = {}
    for t in archive.NON_DERIVABLE:
        k = archive.APPEND_ONLY.get(t)
        try:
            if k and t in marks:
                local_counts[t] = conn.execute(
                    f"select count(*) from {t} where {k} <= ?", (marks[t],)).fetchone()[0]
            else:
                local_counts[t] = conn.execute(f"select count(*) from {t}").fetchone()[0]
        except sqlite3.OperationalError as exc:
            local_counts[t] = f"ERROR: {exc}"
    # Schema objects, because row counts cannot see a missing view: the 2026-10-11 rebuild lacked
    # v_article_published and two tables and still verified green on counts alone.
    schema = archive.compare_schemas(archive.schema_objects(conn), remote["schema"])
    conn.close()

    same_digest = local_digest == remote["identity_digest"]
    # Whole tables (publishers, sources, ...) have no high-water mark, so counting them on the VM
    # compares the chain with the VM as it is NOW: one publisher first seen after the last pull made
    # a correct archive read RESTORE FAILED (2026-12-15: 530 rebuilt vs 533, ids 531-533 all created
    # after the pull). They are compared instead with the content hash the VM itself reported when
    # the chain was pulled -- the same "as of the chain" rule the append-only marks follow, and
    # content rather than a count. Only with no hash on record (just after a new base) is the live
    # count used, and then a table changed since the pull still reads as a mismatch.
    as_of = {t for t in archive.WHOLE_TABLES if t in pulled_hashes}
    conn = sqlite3.connect(work)
    conn.row_factory = sqlite3.Row
    hash_bad = {t: ("content differs", "hash at pull") for t in sorted(as_of)
                if archive.content_hash(conn, t) != pulled_hashes[t]}
    conn.close()
    bad = {t: (local_counts.get(t), remote["counts"].get(t))
           for t in archive.NON_DERIVABLE
           if t not in as_of and local_counts.get(t) != remote["counts"].get(t)}
    bad.update(hash_bad)

    print(f"\n  fetch_identity digest  rebuilt {local_digest[:16]}")
    print(f"                         VM      {remote['identity_digest'][:16]}")
    print(f"  digests equal        : {same_digest}")
    print(f"  articles compared    : {local_counts.get('articles')} (bounded at mark "
          f"{marks.get('articles')})")
    print(f"  tables unequal       : {len(bad)} of {len(archive.NON_DERIVABLE)} "
          f"({len(as_of)} whole tables by content hash as of the pull, the rest by count)")
    for t, (lo, ro) in sorted(bad.items()):
        print(f"      {t:30s} rebuilt {str(lo):>9}  VM {str(ro):>9}")

    print(f"  schema objects       : {schema['objects']} on the VM; missing {len(schema['missing'])}, "
          f"extra {len(schema['extra'])}, different {len(schema['differ'])}")
    for kind in ("missing", "extra", "differ"):
        for name in schema[kind][:12]:
            print(f"      {kind:8s} {name}")

    ok = same_digest and not bad and schema["ok"]
    print(f"\n  VERDICT: {'RESTORE VERIFIED' if ok else 'RESTORE FAILED'}")
    # Record exactly what was proved -- only for a real verify of the whole chain. The two prove-*
    # modes break the rebuild on purpose; a record from them would name a chain nobody verified.
    if ok and not drop_last_delta and migrate:
        marks_now = load_marks()
        marks_now["_verified_chain"] = verified_record(
            base, chain, dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
        save_marks(marks_now)
        print(f"  recorded as the latest verified archive: base + {len(chain)} delta(s)")
    if not keep:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(work + suffix):
                os.remove(work + suffix)
    return 0 if ok else 2


# ------------------------------------------------------------------------------------- disk

def disk_report() -> None:
    du = shutil.disk_usage(ROOT)
    live = sum(os.path.getsize(f) for f in glob.glob(os.path.join(LOCAL, "*"))
               if os.path.isfile(f))
    sup = sum(os.path.getsize(f) for f in glob.glob(os.path.join(LOCAL, "superseded", "*")))
    print(f"  archive: {live/1e9:.2f} GB active ({len(deltas())} deltas + base)"
          + (f" + {sup/1e9:.2f} GB superseded" if sup else "")
          + f"   Mac free: {du.free/2**30:.0f} GiB of {du.total/2**30:.0f} GiB")
    if live > 20e9:
        print("  !! the active archive exceeds the 20 GB budget -- re-base to collapse the chain")
    elif live > 16e9:
        print("  .. approaching the 20 GB budget")


def main() -> int:
    held: list = []
    try:
        return _main(held)
    finally:
        for proc in held:
            release_awake(proc)


def _main(held: list) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", action="store_true", help="replace the single full snapshot")
    ap.add_argument("--verify", action="store_true", help="rebuild from base+deltas and compare")
    ap.add_argument("--keep", action="store_true", help="keep the rebuilt database for inspection")
    ap.add_argument("--prove-verify-fails", action="store_true",
                    help="drop the newest delta first, so the check must fail")
    ap.add_argument("--prove-schema-check-fails", action="store_true",
                    help="rebuild without migrate(), the old path, so the schema check must fail")
    ap.add_argument("--auto", action="store_true",
                    help="scheduled mode: pull deltas, and verify if 7 days have passed")
    args = ap.parse_args()

    os.makedirs(LOCAL, exist_ok=True)
    print(f"== {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} "
          f"{'auto' if args.auto else 'manual'} ==")
    rc = 0
    if args.base or not base_path():
        print("== base ==")
        held.append(hold_awake())
        pull_base()

    if args.verify or args.prove_verify_fails or args.prove_schema_check_fails:
        print("== verify ==")
        rc = verify(keep=args.keep, drop_last_delta=args.prove_verify_fails,
                    migrate=not args.prove_schema_check_fails)
    else:
        if args.auto:
            why = auto_should_skip(load_marks(), dt.datetime.now(dt.timezone.utc))
            if why:
                print(f"== nothing to retry: {why} ==")
                return 0
            dark = dark_wake_skip(wake_capabilities())
            if dark:
                print(f"== skipped: {dark} ==")
                return 0
        print("== deltas ==")
        if not held:
            held.append(hold_awake())
        pull_deltas()
        # Reached only if every chunk transferred and verified; a failure raises before this, so
        # the next scheduled slot retries.
        marks = load_marks()
        marks["_last_pull_ok"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        save_marks(marks)
        if args.auto:
            # A copy nobody has restored is a hope, so the restore is re-proved on a cadence rather
            # than once at setup. Driven by elapsed days, not by a weekday: the Mac is asleep on
            # plenty of Sundays and a weekday test would simply never run.
            last = load_marks().get("_last_verify")
            due = True
            if last:
                age_days = (dt.datetime.now(dt.timezone.utc)
                            - dt.datetime.fromisoformat(last)).days
                due = age_days >= 7
                print(f"== verify due in {max(0, 7 - age_days)} day(s) ==")
            if due:
                print("== verify (7-day cadence) ==")
                rc = verify(keep=False)
                marks = load_marks()
                marks["_last_verify"] = dt.datetime.now(dt.timezone.utc).isoformat(
                    timespec="seconds")
                marks["_last_verify_ok"] = (rc == 0)
                save_marks(marks)
                if rc != 0:
                    try:
                        sys.path.insert(0, HERE)
                        import importlib.util as ilu
                        sp = ilu.spec_from_file_location("alerts", os.path.join(HERE, "alerts.py"))
                        al = ilu.module_from_spec(sp); sp.loader.exec_module(al)
                        al.push("newsfeed ARCHIVE RESTORE FAILED",
                                "Rebuilding the Mac archive from base+deltas did not reproduce the "
                                "VM. The off-host copy cannot be trusted until this is resolved.",
                                "urgent", "rotating_light")
                    except Exception as exc:
                        print(f"  (could not push the failure: {exc})")
    print("== disk ==")
    disk_report()
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # archive-pull.err.log had tracebacks with no time on them, so in L113 failures could only
        # be paired with runs by order. Stamp every failure.
        print(f"== FAILED at {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} ==",
              file=sys.stderr)
        raise
