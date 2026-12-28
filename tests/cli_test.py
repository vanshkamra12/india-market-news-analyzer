"""CLI smoke tests: every offline subcommand is invoked as a real subprocess.

    ./.venv/bin/python -m tests.cli_test

newsfeed/cli.py is ~1000 lines of argparse wiring and had no tests; ACCEPTANCE once cited a
"stats" command that never existed. Nothing here needs data or a network: a temp directory gets a
copy of config.yaml pointed at a temp database, and each command runs via `python -m newsfeed`.

Covered:
  * the argparse tree is walked (not hand-listed), and `--help` must exit 0 for every node, so a
    new subcommand is smoke-tested automatically and a broken parser definition goes red;
  * every `newsfeed.sh <cmd>` line in README.md must parse (its --help exits 0);
  * `stats` must NOT exist (the ACCEPTANCE phantom);
  * read-only/offline commands (config check, db init twice, db check, db schema, sources list /
    check, outages, stories, events show) have asserted exit codes and a key output line;
  * dedup --rebuild and events link --rebuild run on a tiny synthetic corpus and must create a
    story from two near-identical articles from different publishers;
  * commands that need the network (run, fetch, entities refresh, sources discover) are never
    invoked beyond --help.

Found by this suite: `stories` selected the dropped column corroboration_count (migration 033
replaced it with corroboration_publishers / corroboration_feeds), so it crashed on every database.
Known gap recorded, not asserted as desired: `outages` on a database that was never initialised dies
with a raw sqlite3 traceback instead of a message.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from newsfeed import cli  # noqa: E402
from tests import _skip, _summary  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' -- ' + detail) if detail and not ok else ''}")


def run(cfg: Path | None, *argv: str, timeout: int = 180) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-m", "newsfeed"]
    if cfg is not None:
        cmd += ["--config", str(cfg)]
    env = dict(os.environ, COLUMNS="200", NO_COLOR="1", TERM="dumb")
    return subprocess.run(cmd + list(argv), cwd=ROOT, capture_output=True, text=True,
                          timeout=timeout, env=env)


def out(p: subprocess.CompletedProcess) -> str:
    return p.stdout + p.stderr


def walk(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()):
    """Yield the argv path of every (sub)command in the tree, including intermediate nodes."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sp in action.choices.items():
                yield path + (name,)
                yield from walk(sp, path + (name,))


def make_config(tmp: Path) -> Path:
    text = (ROOT / "config.yaml").read_text()
    text = re.sub(r"(?m)^(database:\n  path: ).*$", r"\g<1>data/t.db", text, count=1)
    text = re.sub(r"(?m)^(logging:\n(?:  .*\n)*?  path: ).*$", r"\g<1>logs/t.log", text, count=1)
    cfg = tmp / "config.yaml"
    cfg.write_text(text)
    return cfg


def seed(db_file: Path) -> None:
    """Two publishers, two near-identical headlines, one unrelated -- no network involved."""
    conn = sqlite3.connect(db_file)
    now = "2026-08-31T09:05:00.000Z"
    sids = [conn.execute(
        "INSERT INTO sources(key,name,tier,feed_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
        (f"s{i}", f"S{i}", 0, f"https://e{i}.invalid/f", now, now)).lastrowid for i in (1, 2)]
    rawp = [conn.execute(
        "INSERT INTO raw_payloads(source_id,payload_format,payload_zlib,payload_sha256,"
        "payload_bytes,fetched_at,created_at) VALUES (?,?,?,?,?,?,?)",
        (s, "f", b"x", str(s) * 64, 1, now, now)).lastrowid for s in sids]
    titles = [
        (0, "Reserve Bank of India keeps repo rate unchanged at 6.5% in monetary policy review"),
        (1, "RBI keeps repo rate unchanged at 6.5% in monetary policy review, says governor"),
        (1, "Infosys wins large cloud deal from European retailer"),
    ]
    for n, (i, title) in enumerate(titles):
        conn.execute(
            "INSERT INTO articles(source_id,raw_payload_id,url,fetch_identity,title_raw,"
            "published_at,published_at_trust,published_at_flags,fetched_at,ingested_at,"
            "revision_seq) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
            (sids[i], rawp[i], f"https://e{i}.invalid/{n}", f"{n}".ljust(64, "0"), title,
             "2026-08-31T09:00:00.000Z", "trusted", "[]", "2026-08-31T09:02:00.000Z", now))
    conn.commit()
    conn.close()


def main() -> int:
    parser = cli.build_parser()
    nodes = sorted(set(walk(parser)))

    print("== the argparse tree: --help exits 0 for every node ==")
    check("tree is non-trivial (>= 25 nodes)", len(nodes) >= 25, str(len(nodes)))
    top = {n[0] for n in nodes if len(n) == 1}
    check("`stats` is not a command (ACCEPTANCE phantom)", "stats" not in top, str(sorted(top)))
    bad = []
    for node in nodes:
        p = run(None, *node, "--help")
        if p.returncode != 0 or "usage:" not in p.stdout:
            bad.append((node, p.returncode))
    check(f"--help succeeds for all {len(nodes)} commands", not bad, str(bad))
    p = run(None, "--version")
    check("--version prints newsfeed <ver>", p.returncode == 0 and "newsfeed " in p.stdout, out(p))
    p = run(None, "no-such-command")
    check("unknown command exits 2", p.returncode == 2, str(p.returncode))
    p = run(None, "db")
    check("subcommand group without a subcommand exits 2", p.returncode == 2, str(p.returncode))

    print("\n== every documented README command parses ==")
    # README.md is not deployed to the VM (deploy_vm.sh names its files), so there this section is
    # a stated skip, not a crash -- found by running the suite on the VM, 2026-12-29.
    readme = (ROOT / "README.md").read_text() if _skip.have(ROOT / "README.md") else None
    if readme is None:
        _skip.skip("every documented README command parses", "README.md is not present on this host")
    documented = []
    for line in (readme or "").splitlines():
        m = re.match(r"\s*\./newsfeed\.sh\s+(.*?)(?:\s+#.*)?$", line)
        if m:
            documented.append(shlex.split(m.group(1)))
    if readme is not None:
        check("README documents at least 4 newsfeed.sh commands", len(documented) >= 4,
              str(documented))
    for argv in documented:
        words = [w for w in argv if not w.startswith("-")]
        # --help on the longest prefix that is a real command node
        node = next((tuple(words[:k]) for k in range(len(words), 0, -1)
                     if tuple(words[:k]) in nodes), None)
        p = run(None, *(node or argv), "--help")
        check(f"README `newsfeed.sh {' '.join(argv)}` resolves to a command",
              node is not None and p.returncode == 0, f"{node} rc={p.returncode}")

    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-cli-"))
    cfg = make_config(tmp)

    print("\n== uninitialised database: known gap (raw traceback), pinned so a fix is noticed ==")
    p = run(cfg, "config", "check")
    check("config check exits 0", p.returncode == 0, out(p)[-300:])
    check("config check prints the global config hash and database path",
          "global config hash" in out(p) and "t.db" in out(p), out(p)[-300:])
    p = run(cfg, "outages")
    check("outages on a never-initialised db currently dies with a raw sqlite traceback",
          p.returncode != 0 and "no such table: fetch_log" in out(p), f"rc={p.returncode}")

    print("\n== db init is idempotent ==")
    p1 = run(cfg, "db", "init")
    check("db init (first) exits 0", p1.returncode == 0, out(p1)[-300:])
    p2 = run(cfg, "db", "init")
    check("db init (second) exits 0", p2.returncode == 0, out(p2)[-300:])
    p = run(cfg, "db", "check")
    check("db check exits 0, reports schema_version and integrity ok",
          p.returncode == 0 and "schema_version" in out(p) and "pending migrations" not in out(p),
          out(p)[-400:])
    p = run(cfg, "db", "schema", "--objects", "--type", "table")
    check("db schema --objects --type table lists articles and stories",
          p.returncode == 0 and "articles" in out(p) and "stories" in out(p), out(p)[-300:])

    print("\n== read-only commands on an initialised, empty corpus ==")
    p = run(cfg, "sources", "list")
    check("sources list exits 0 and shows the configured sources",
          p.returncode == 0 and "configured sources" in out(p) and "feed_url" in out(p),
          out(p)[-300:])
    p = run(cfg, "sources", "check")
    check("sources check exits 0", p.returncode == 0, out(p)[-300:])
    p = run(cfg, "outages")
    check("outages exits 0 and reports silences_found", p.returncode == 0
          and "silences_found" in out(p), out(p)[-300:])
    p = run(cfg, "stories")
    check("stories exits 0 on an empty corpus", p.returncode == 0 and "stories" in out(p),
          out(p)[-300:])
    p = run(cfg, "events", "show", "999")
    check("events show <missing id> exits 1 with 'no event 999'",
          p.returncode == 1 and "no event 999" in out(p), f"rc={p.returncode} {out(p)[-200:]}")
    bad_cfg = tmp / "bad.yaml"
    bad_cfg.write_text("database: [unclosed\n")
    p = run(bad_cfg, "config", "check")
    check("a config that cannot parse exits nonzero (not 0)", p.returncode != 0, out(p)[-200:])
    p = run(tmp / "missing.yaml", "sources", "list")
    check("a missing config exits nonzero", p.returncode != 0, out(p)[-200:])

    print("\n== STORY and EVENT rebuild on a tiny synthetic corpus ==")
    seed(tmp / "data" / "t.db")
    p = run(cfg, "reprocess", "--stage", "semantics")
    check("reprocess --stage semantics exits 0", p.returncode == 0, out(p)[-500:])
    p = run(cfg, "dedup", "--rebuild")
    check("dedup --rebuild exits 0", p.returncode == 0, out(p)[-500:])
    conn = sqlite3.connect(tmp / "data" / "t.db")
    n_st = conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]
    multi = conn.execute("SELECT MAX(member_count) FROM stories").fetchone()[0]
    conn.close()
    check("dedup built stories and merged the two RBI headlines into one",
          n_st >= 1 and multi == 2, f"stories={n_st} max_members={multi}")
    p = run(cfg, "stories", "--min-corroboration", "1")
    check("stories now lists the merged story", p.returncode == 0 and "Reserve Bank" in out(p),
          out(p)[-400:])
    p = run(cfg, "events", "link", "--rebuild")
    check("events link --rebuild exits 0 and prints its report",
          p.returncode == 0 and "stories seen" in out(p) and "linker version" in out(p),
          out(p)[-500:])
    p2 = run(cfg, "events", "link", "--rebuild")
    check("events link --rebuild is repeatable", p2.returncode == 0, out(p2)[-300:])

    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed, {len(_skip.SKIPPED)} skipped")
    return _skip.exit_code(FAIL)


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
