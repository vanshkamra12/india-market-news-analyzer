"""Archive delta tests: the replay that every restore depends on.

    ./.venv/bin/python -m tests.archive_test

`import_deltas` is what `pull_archive.py --verify` (and the 7-day `--auto` cadence) runs to
rebuild the corpus from base + deltas. Neither backup_test nor reparse_test touches it, so a
change to it had never executed when it was shipped. These drive `export` and `import_deltas`
end to end on throwaway databases built by the real migrations.

  1. PER-DELTA WIPE   -- a whole-table export is a complete snapshot, so a later delta must
                         REPLACE an earlier one. A row deleted between two deltas must not
                         survive the restore.
  2. HASH SKIP        -- an unchanged whole table is not re-exported, so a caught-up pull
                         writes zero rows and reports nothing changed.
  3. EMPTIED TABLE    -- a table that becomes empty changes its hash while contributing zero
                         rows; the delta must still say so, and the replay must empty it.
  4. CAUGHT-UP RULE   -- the puller's decision to discard a delta.
"""

from __future__ import annotations

import glob
import gzip
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import archive, db
from newsfeed.config import load
from tests import _summary

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def fresh(tmp: Path, name: str) -> sqlite3.Connection:
    d = tmp / name
    d.mkdir()
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    (d / "config.yaml").write_text(yaml.safe_dump(raw))
    conn = db.connect(load(d / "config.yaml"))
    db.migrate(conn)
    conn.row_factory = sqlite3.Row
    return conn


def add_publisher(conn, key: str) -> None:
    conn.execute("INSERT INTO publishers(key,name,created_at) VALUES (?,?,?)",
                 (key, key.upper(), db.utcnow()))
    conn.commit()


def keys(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT key FROM publishers")}


def meta(path: str) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.loads(fh.readline())["_meta"]


def load_puller():
    spec = importlib.util.spec_from_file_location("pull_archive", "scripts/pull_archive.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="archive_test_"))
    out = str(tmp / "deltas")
    try:
        print("\n== 1. a later whole-table snapshot REPLACES an earlier one on replay ==")
        vm = fresh(tmp, "vm")
        base_keys = keys(vm)                 # whatever migrations seed, if anything
        add_publisher(vm, "keep")
        add_publisher(vm, "gone")
        # A non-empty whole table that never changes again, to show a skipped table survives.
        vm.execute("INSERT INTO timestamp_parser_versions(version,is_current,registered_at,note) "
                   "VALUES ('ts-fixture',0,'2026-10-11T00:00:00Z','fixture')")
        vm.commit()
        d1 = archive.export(vm, out)
        vm.execute("DELETE FROM publishers WHERE key='gone'")
        vm.commit()
        d2 = archive.export(vm, out)
        check("the two deltas are distinct files", d1["path"] != d2["path"])
        r = fresh(tmp, "restore1")
        res = archive.import_deltas(r, [d1["path"], d2["path"]])
        got = keys(r)
        check("the row present in delta 1 is in the restore", "keep" in got)
        check("the row deleted before delta 2 does NOT survive the restore",
              "gone" not in got, f"restored {sorted(got)}")
        check("restore equals the source exactly", got == keys(vm),
              f"{sorted(got)} vs {sorted(keys(vm))}")
        check("no fk violations", res["fk_violations"] == 0, str(res["fk_detail"]))
        res2 = archive.import_deltas(r, [d1["path"], d2["path"]])
        check("replaying the same chain again is idempotent", keys(r) == keys(vm))
        check("and re-applies no append-only row", not any(
            t in archive.APPEND_ONLY for t in res2["applied"]), str(res2["applied"]))

        print("\n== 2. an unchanged whole table is not re-exported ==")
        d3 = archive.export(vm, out, since=d2["marks"], since_hashes=d2["hashes"])
        check("a caught-up export carries zero rows", d3["rows"] == 0, str(
            {t: c for t, c in d3["by_table"].items() if c}))
        check("and reports nothing changed", d3["full_changed"] == [], str(d3["full_changed"]))
        check("every whole table was skipped",
              sorted(d3["full_skipped"]) == sorted(archive.WHOLE_TABLES))
        d3b = archive.export(vm, out, since=d2["marks"])
        check("WITHOUT since_hashes the same state re-exports every whole table "
              "(the check is falsifiable)",
              d3b["rows"] > 0 and sorted(d3b["full_changed"]) == sorted(archive.WHOLE_TABLES))
        add_publisher(vm, "new")
        d4 = archive.export(vm, out, since=d3["marks"], since_hashes=d3["hashes"])
        check("a changed table is re-exported", d4["full_changed"] == ["publishers"],
              str(d4["full_changed"]))
        check("and only that table", d4["by_table"]["publishers"] == len(keys(vm))
              and d4["rows"] == len(keys(vm)), str(d4["by_table"]))
        # The skipped tables must still restore: the chain is base + every delta.
        r = fresh(tmp, "restore2")
        archive.import_deltas(r, [d1["path"], d2["path"], d3["path"], d4["path"]])
        check("a chain containing skip-deltas restores publishers exactly",
              keys(r) == keys(vm), f"{sorted(keys(r))} vs {sorted(keys(vm))}")
        check("and a skipped table (timestamp_parser_versions) survives from the earlier delta",
              r.execute("SELECT version FROM timestamp_parser_versions").fetchall()
              == vm.execute("SELECT version FROM timestamp_parser_versions").fetchall()
              and r.execute("SELECT COUNT(*) FROM timestamp_parser_versions").fetchone()[0] == 1)

        print("\n== 3. a table that becomes EMPTY is emptied on replay ==")
        vm.execute("DELETE FROM sources")          # publishers is referenced by sources
        vm.execute("DELETE FROM publishers")
        vm.commit()
        d5 = archive.export(vm, out, since=d4["marks"], since_hashes=d4["hashes"])
        check("the emptied table contributes zero rows", d5["by_table"]["publishers"] == 0)
        check("but is named in full_changed", "publishers" in d5["full_changed"],
              str(d5["full_changed"]))
        check("and the delta's own header records it", "publishers" in meta(d5["path"])
              ["full_changed"])
        chain = [d1["path"], d2["path"], d3["path"], d4["path"], d5["path"]]
        r = fresh(tmp, "restore3")
        archive.import_deltas(r, chain)
        check("the restore of an emptied table is empty", keys(r) == set(),
              f"restored {sorted(keys(r))}")

        print("\n== 5. a restore gets its schema from migrate(), never from an archived ledger ==")
        reference = archive.schema_objects(vm)
        check("schema_migrations is no longer archived", "schema_migrations" not in
              archive.NON_DERIVABLE and d4["by_table"].get("schema_migrations") is None)
        check("interpreted timestamps are archived",
              "article_timestamps" in archive.APPEND_ONLY
              and "timestamp_parser_versions" in archive.WHOLE_TABLES)
        # A base taken before 031/032: their objects absent and their ledger rows absent, which
        # is exactly what the Oct 7 base is.
        stale = fresh(tmp, "stale")
        for stmt in ("DROP VIEW v_latency_exclusions", "DROP VIEW v_latency_sample",
                     "DROP VIEW v_article_published", "DROP TABLE article_timestamps",
                     "DROP TABLE timestamp_parser_versions",
                     "DELETE FROM schema_migrations WHERE version LIKE '031%' OR version LIKE '032%'"):
            stale.execute(stmt)
        stale.commit()
        stale_path = tmp / "stale" / "t.db"
        stale.close()
        base_gz = str(tmp / "base.db.gz")
        with open(stale_path, "rb") as src, gzip.open(base_gz, "wb") as dst:
            shutil.copyfileobj(src, dst)
        # An old-format delta: it carries the VM's ledger, claiming 031/032 are applied.
        old_delta = str(tmp / "delta-20261007T000000Z.ndjson.gz")
        with gzip.open(old_delta, "wt", encoding="utf-8") as fh:
            fh.write(json.dumps({"_meta": {"version": "archive-1"}}) + "\n")
            for row in vm.execute("SELECT * FROM schema_migrations"):
                fh.write(json.dumps({"t": "schema_migrations", "r": dict(row)}) + "\n")
            fh.write(json.dumps({"t": "schema_migrations", "r": {
                "version": "999_bogus", "checksum": "x", "applied_at": "x"}}) + "\n")
        out_db = str(tmp / "rebuilt.db")
        res = archive.rebuild(base_gz, out_db, [old_delta])
        rc = sqlite3.connect(out_db)
        cmp = archive.compare_schemas(archive.schema_objects(rc), reference)
        check("the rebuild applied the base's missing migrations",
              any(m.startswith("031") for m in res["migrations_applied"])
              and any(m.startswith("032") for m in res["migrations_applied"]),
              str(res["migrations_applied"]))
        check("its schema equals a freshly migrated database's", cmp["ok"], str(cmp))
        check("the archived ledger rows were ignored", res["ignored"].get("schema_migrations", 0)
              > 0 and not rc.execute("SELECT 1 FROM schema_migrations "
                                     "WHERE version='999_bogus'").fetchone())
        rc.close()
        res = archive.rebuild(base_gz, out_db, [old_delta], migrate=False)
        rc = sqlite3.connect(out_db)
        cmp = archive.compare_schemas(archive.schema_objects(rc), reference)
        rc.close()
        check("WITHOUT migrate() (the old path) the schema check goes red", not cmp["ok"])
        check("and names the missing view", "view:v_article_published" in cmp["missing"],
              str(cmp["missing"]))

        print("\n== 4. the puller discards a delta only when NOTHING changed ==")
        pa = load_puller()
        check("zero rows, nothing changed -> caught up",
              pa.caught_up({"rows": 0, "full_changed": []}))
        check("zero rows but a table emptied -> NOT caught up (must be kept)",
              not pa.caught_up({"rows": 0, "full_changed": ["publishers"]}))
        check("rows present -> not caught up",
              not pa.caught_up({"rows": 3, "full_changed": []}))
        check("an old-format result with no full_changed key and zero rows -> caught up",
              pa.caught_up({"rows": 0}))

        print("\n== 6. a scheduled retry slot skips only after a SUCCESSFUL pull ==")
        import datetime as _dt
        now = _dt.datetime(2026, 10, 27, 9, 0, tzinfo=_dt.timezone.utc)
        iso = lambda h: (now - _dt.timedelta(hours=h)).isoformat(timespec="seconds")
        check("no success on record -> pull", pa.auto_should_skip({}, now) is None)
        check("succeeded 6h ago (the 02:30 slot) -> later slots skip",
              pa.auto_should_skip({"_last_pull_ok": iso(6)}, now) is not None)
        check("last success 26h ago (02:30 failed today) -> retry",
              pa.auto_should_skip({"_last_pull_ok": iso(26)}, now) is None)
        check("a recent VERIFY does not count as a pull",
              pa.auto_should_skip({"_last_verify": iso(1)}, now) is None)

        print("\n== 7. verify() end to end: whole tables are compared AS OF the pull ==")
        # 2026-12-15: a correct archive read RESTORE FAILED because publishers -- a whole table,
        # no high-water mark -- was counted on the live VM, which had 3 publishers first seen
        # after the last pull. verify() is driven here for real; only ssh is replaced, by running
        # the very script it would send to the VM against a local "VM" database.
        import subprocess
        remote = tmp / "remote"
        (remote / "data").mkdir(parents=True)
        local = tmp / "archive"
        local.mkdir()
        vm7 = fresh(tmp, "vm7")

        def publish() -> None:                       # the "VM" database file the script reads
            vm7.commit()
            dst = sqlite3.connect(str(remote / "data" / "newsfeed.db"))
            vm7.backup(dst)
            dst.close()

        def fake_ssh(script: str, timeout: int = 0) -> str:
            body = script.split("<<'PY'\n", 1)[1].rsplit("PY\n", 1)[0]
            r = subprocess.run([sys.executable, "-"], input=body, cwd=remote, text=True,
                               capture_output=True,
                               env={**os.environ, "PYTHONPATH": str(Path.cwd())})
            if r.returncode:
                raise RuntimeError(r.stderr[-600:])
            return r.stdout

        basegen = fresh(tmp, "base7")
        base_file = basegen.execute("PRAGMA database_list").fetchone()[2]
        basegen.close()
        with open(base_file, "rb") as src, gzip.open(local / "base-20260101T000000Z.db.gz", "wb") as dst:
            shutil.copyfileobj(src, dst)
        add_publisher(vm7, "p1")
        add_publisher(vm7, "p2")
        pulled = archive.export(vm7, str(local))       # "the pull": delta + marks + hashes
        pa.LOCAL, pa.MARKS, pa.ssh = str(local), str(local / "marks.json"), fake_ssh
        pa.save_marks({**pulled["marks"], "_full_hashes": pulled["hashes"]})
        add_publisher(vm7, "after_the_pull")           # ordinary ingestion since the pull
        publish()

        rc = pa.verify()
        check("a correct chain verifies although the VM gained a publisher since the pull "
              "(the old live count read this as RESTORE FAILED)", rc == 0, f"rc={rc}")
        rec = pa.load_marks().get("_verified_chain")
        check("a green verify records the chain it proved",
              bool(rec) and rec["deltas"] == 1 and rec["base"] == "base-20260101T000000Z.db.gz",
              str(rec))

        m = pa.load_marks()
        m["_full_hashes"] = {**m["_full_hashes"], "publishers": "0" * 64}
        pa.save_marks(m)
        rc = pa.verify()
        check("a whole table that does not match the pull's hash -> RESTORE FAILED",
              rc == 2, f"rc={rc}")
        check("and a red verify leaves the recorded chain untouched",
              pa.load_marks().get("_verified_chain") == rec)

        m["_full_hashes"] = pulled["hashes"]
        pa.save_marks(m)
        rc = pa.verify(drop_last_delta=True)
        check("dropping the only delta -> RESTORE FAILED (the fixture can go red)", rc == 2,
              f"rc={rc}")
        check("and --prove-verify-fails never records a chain",
              pa.load_marks().get("_verified_chain") == rec)

        m.pop("_full_hashes")
        pa.save_marks(m)
        rc = pa.verify()
        check("with no hash on record the live count is used, and the post-pull publisher "
              "then reads as a mismatch (the fallback is stated, not hidden)", rc == 2, f"rc={rc}")
        vm7.close()

        print("\n== 8. a scheduled slot skips a dark (background) wake, and only that ==")
        import subprocess as _sp

        def fake_pmset(text, exc=None):
            def run(*a, **k):
                if exc:
                    raise exc
                return _sp.CompletedProcess(a, 0, stdout=text, stderr="")
            return run
        full = "Current System Capabilities are: CPU Graphics Audio Network \nCurrent Power State: 4\n"
        dark = "Current System Capabilities are: CPU Network \nCurrent Power State: 4\n"
        caps_full = pa.wake_capabilities(fake_pmset(full))
        caps_dark = pa.wake_capabilities(fake_pmset(dark))
        check("a full wake parses to CPU Graphics Audio Network",
              caps_full == ["CPU", "Graphics", "Audio", "Network"], str(caps_full))
        check("a full wake pulls", pa.dark_wake_skip(caps_full) is None)
        check("a dark wake (no Graphics) skips the slot", pa.dark_wake_skip(caps_dark) is not None,
              str(caps_dark))
        check("pmset missing (not macOS) -> unknown -> pulls, never a silent stop",
              pa.dark_wake_skip(pa.wake_capabilities(fake_pmset("", FileNotFoundError()))) is None)
        check("unparseable pmset output -> unknown -> pulls",
              pa.dark_wake_skip(pa.wake_capabilities(fake_pmset("garbage\n"))) is None)
        print("\n== 9. a failed transfer never leaves a fragment where the chain is listed ==")
        local9 = tmp / "local9"
        local9.mkdir()
        pa.LOCAL, pa.MARKS = str(local9), str(local9 / "marks.json")
        pa.save_marks({"articles": 1})
        full = local9 / "src.ndjson.gz"
        with gzip.open(full, "wt", encoding="utf-8") as fh:
            fh.write("".join(f'{{"n": {i}}}\n' for i in range(5000)))
        whole = full.read_bytes()
        remote_name = "/remote/exports/delta-20261229T000000000000Z.ndjson.gz"
        res = {"path": remote_name, "bytes": len(whole), "rows": 5000, "marks": {"articles": 2},
               "hashes": {}, "by_table": {"articles": 5000}, "more_available": False}

        def fake_ssh9(script: str, timeout: int = 0) -> str:
            return "RESULT " + json.dumps(res) if "archive.export" in script else ""

        def scp_dies(remote, local, **kw):            # retries exhausted: fragment kept, then raise
            Path(local).write_bytes(whole[: len(whole) // 3])
            raise RuntimeError("rsync failed after 8 attempts")

        real_scp = pa.scp_from
        pa.ssh, pa.scp_from = fake_ssh9, scp_dies
        try:
            pa.pull_deltas()
            raised = False
        except RuntimeError:
            raised = True
        check("an exhausted transfer raises", raised)
        check("the fragment is NOT listed as a delta (deltas() is empty)", pa.deltas() == [],
              str(pa.deltas()))
        check("the fragment is kept, outside the chain, under the .part name",
              (local9 / (Path(remote_name).name + ".part")).exists())
        check("marks did not advance", pa.load_marks().get("articles") == 1)

        def scp_ok(remote, local, **kw):
            Path(local).write_bytes(whole)
        pa.scp_from = scp_ok
        pa.pull_deltas()
        pa.scp_from = real_scp
        check("a whole transfer is renamed into the chain", [Path(p).name for p in pa.deltas()]
              == [Path(remote_name).name], str(pa.deltas()))
        check("...and no .part is left behind", not (local9 / (Path(remote_name).name + ".part")).exists())

        # A fragment an EARLIER run left (it exported under a different name) can never be resumed:
        # the next pull removes it before transferring anything (review of 685a51d).
        stale = local9 / "delta-20261201T000000000000Z.ndjson.gz.part"
        stale.write_bytes(b"x" * 1000)
        res.update(rows=0, by_table={}, marks={"articles": 2})       # caught up: no new transfer
        pa.ssh = lambda script, timeout=0: ("RESULT " + json.dumps({**res, "rows": 0, "full_changed": []})
                                            if "archive.export" in script else "")
        pa.pull_deltas()
        check("a stale .part from an earlier run is removed by the next pull", not stale.exists())
        check("...and the completed delta is untouched",
              [Path(p).name for p in pa.deltas()] == [Path(remote_name).name])
        check("...and the marks advanced", pa.load_marks().get("articles") == 2)
        print("\n== 10. export reads ONE snapshot: a write between hash and stream is not half-seen ==")
        vs = fresh(tmp, "snap")
        add_publisher(vs, "before")
        dbfile = vs.execute("PRAGMA database_list").fetchone()[2]
        check("the fixture is a WAL database",
              vs.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal")
        real_hashes = archive.content_hashes

        def hashes_then_write(conn):
            h = real_hashes(conn)             # hashes computed; now a daemon write lands
            w = sqlite3.connect(dbfile)
            add_publisher(w, "late")
            w.close()
            return h
        archive.content_hashes = hashes_then_write
        try:
            ds = archive.export(vs, str(tmp / "snapdeltas"))
        finally:
            archive.content_hashes = real_hashes
        rs = fresh(tmp, "snaprestore")
        archive.import_deltas(rs, [ds["path"]])
        check("the exported rows hash to the recorded hash (one snapshot)",
              archive.content_hash(rs, "publishers") == ds["hashes"]["publishers"])
        check("the write that landed mid-export is in neither hash nor delta",
              "late" not in keys(rs) and "before" in keys(rs), str(sorted(keys(rs))))
        check("the export released its snapshot", not vs.in_transaction)
        check("the next export sees the late write", "late" in
              {r[0] for r in vs.execute("SELECT key FROM publishers")})
        vs.execute("BEGIN")
        archive.export(vs, str(tmp / "snapdeltas2"))
        check("a caller's own transaction is left open", vs.in_transaction)
        vs.rollback()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
