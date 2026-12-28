"""Command-line interface.

Step 1 surface only: config validation, schema migration, and schema inspection.
Fetching, dedup, tagging and the live tail arrive at their own build checkpoints.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

import aiohttp
from rich.console import Console
from rich.table import Table

from . import __version__, db, fetch as fetch_mod, ingest
from .config import ConfigError, load, supergroup_of


def _console() -> Console:
    # Degrades to plain text when piped to a file or a non-TTY.
    return Console(soft_wrap=False)


def cmd_config_check(args: argparse.Namespace) -> int:
    console = _console()
    try:
        cfg = load(args.config)
    except ConfigError as exc:
        console.print(f"[red]config invalid[/red]: {exc}")
        return 1

    table = Table(title=f"config {cfg.path}", show_lines=False)
    table.add_column("section")
    table.add_column("hash", style="dim")
    table.add_column("stage version")
    for name in sorted(cfg.raw):
        try:
            version = cfg.version_of(name)
        except ConfigError:
            version = "-"
        table.add_row(name, cfg.section_hashes[name][:12], version)
    console.print(table)

    groups = supergroup_of(cfg)
    console.print(f"global config hash: [cyan]{cfg.global_hash[:16]}[/cyan]")
    console.print(f"event families mapped to supergroups: {len(groups)}")
    console.print(f"database: {cfg.db_path}")
    return 0


def cmd_db_init(args: argparse.Namespace) -> int:
    console = _console()
    cfg = load(args.config)
    conn = db.connect(cfg)
    try:
        todo = [p.stem for p in db.pending(conn)]
        applied = db.migrate(conn)
    finally:
        conn.close()

    if not todo:
        console.print("[green]schema up to date[/green]; nothing to apply")
    else:
        for version in applied:
            console.print(f"[green]applied[/green] {version}")
    return 0


def cmd_db_check(args: argparse.Namespace) -> int:
    console = _console()
    cfg = load(args.config)
    conn = db.connect(cfg)
    try:
        table = Table(title=f"database {cfg.db_path}")
        table.add_column("property")
        table.add_column("value")
        table.add_row("schema_version", str(db.schema_version(conn)))
        for key, value in db.integrity_report(conn):
            table.add_row(key, value)
        console.print(table)

        outstanding = [p.stem for p in db.pending(conn)]
        if outstanding:
            console.print(f"[yellow]pending migrations[/yellow]: {', '.join(outstanding)}")
    finally:
        conn.close()
    return 0


def cmd_db_schema(args: argparse.Namespace) -> int:
    console = _console()
    cfg = load(args.config)
    conn = db.connect(cfg, readonly=True)
    try:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY "
            "CASE type WHEN 'table' THEN 0 WHEN 'view' THEN 1 "
            "WHEN 'trigger' THEN 2 ELSE 3 END, name"
        ).fetchall()
        if args.objects:
            table = Table()
            table.add_column("type")
            table.add_column("name")
            for row in rows:
                if args.type and row["type"] != args.type:
                    continue
                table.add_row(row["type"], row["name"])
            console.print(table)
        else:
            for row in rows:
                if args.type and row["type"] != args.type:
                    continue
                if row["sql"]:
                    print(row["sql"].strip() + ";\n")
    finally:
        conn.close()
    return 0


TRUST_STYLE = {"trusted": "green", "inferred": "yellow", "untrusted": "red"}


def _fmt_ist(iso_utc, tz_name: str) -> str:
    from datetime import timezone, timedelta
    ist = timezone(timedelta(hours=5, minutes=30))
    return iso_utc.astimezone(ist).strftime("%Y-%m-%d %H:%M:%S")


async def _run_fetch(args: argparse.Namespace, cfg) -> int:
    console = _console()
    ua = cfg.get("http.user_agent")
    url = args.url

    connector = fetch_mod.make_connector(limit=1)
    async with aiohttp.ClientSession(connector=connector, headers={"User-Agent": ua}) as session:
        robots_note = "not checked (respect_robots_txt=false)"
        if cfg.get("http.respect_robots_txt"):
            allowed, robots_note = await fetch_mod.robots_allows(session, url, ua)
            if not allowed:
                console.print(f"[red]refusing to fetch[/red]: {robots_note}")
                return 4
        result = await fetch_mod.fetch_feed(
            session, url,
            etag=args.etag, last_modified=args.last_modified,
            timeout_sec=float(cfg.get("http.timeout_sec")),
        )

    console.rule(f"[bold]fetch[/bold] {url}")
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("k", style="dim", width=22)
    table.add_column("v")
    table.add_row("HTTP status", str(result.status) if result.status else f"[red]{result.error_class}[/red]")
    table.add_row("response time", f"{result.elapsed_ms:.0f} ms")
    table.add_row("bytes", str(len(result.body) if result.body else 0))
    if result.etag and not result.etag_usable:
        table.add_row("ETag", f"[red]{result.etag}[/red]  ({result.etag_reject_reason})")
    else:
        table.add_row("ETag", result.etag or "[dim]absent[/dim]")
    table.add_row("Last-Modified", result.last_modified or "[dim]absent[/dim]")
    table.add_row("304 Not Modified", "yes" if result.not_modified else "no")
    table.add_row("robots.txt", robots_note)
    table.add_row("fetched_at (UTC)", result.fetched_at.isoformat())
    console.print(table)

    if result.error_class:
        console.print(f"[red]{result.error_class}[/red]: {result.error_msg}")
        return 5
    if result.status is not None and result.status >= 400:
        # An error page is not a feed. Parsing it produces a plausible-looking empty
        # result, which is the silent-failure mode this system exists to avoid.
        console.print(
            f"[red]HTTP {result.status}[/red]: not parsing the body as a feed. "
            f"First 200 bytes:\n  [dim]{(result.body or b'')[:200]!r}[/dim]"
        )
        return 5
    if result.not_modified or not result.body:
        console.print("[yellow]no body to parse[/yellow]")
        return 0

    report, items = ingest.parse_feed(result.body, result.fetched_at, cfg)

    console.rule("[bold]feed metadata[/bold]")
    meta = Table(show_header=False, box=None, pad_edge=False)
    meta.add_column("k", style="dim", width=22)
    meta.add_column("v")
    meta.add_row("feed title", str(report.feed_title))
    meta.add_row("feed version", str(report.feed_version))
    meta.add_row("feed build stamp", str(report.feed_build_raw))
    meta.add_row("bozo (malformed XML)", f"[yellow]{report.bozo_reason}[/yellow]" if report.bozo else "no")
    meta.add_row("items returned", str(report.items_returned))
    meta.add_row("items parsed", str(report.items_parsed))
    meta.add_row("items rejected", str(report.items_rejected))
    console.print(meta)

    a = report.assessment
    console.rule("[bold]build-timestamp detector[/bold]")
    verdict_style = {"trusted": "green", "suspect": "yellow", "untrusted": "red"}.get(a.verdict, "white")
    det = Table(show_header=False, box=None, pad_edge=False)
    det.add_column("k", style="dim", width=28)
    det.add_column("v")
    det.add_row("ts_sample_count", str(a.sample_count))
    det.add_row("ts_distinct_count", str(a.distinct_count))
    det.add_row("distinct / sample ratio", f"[bold]{a.distinct_ratio:.2f}[/bold]  ({a.distinct_count}/{a.sample_count})")
    det.add_row("modal stamp share", f"{a.modal_share:.0%}  on {a.modal_stamp}")
    det.add_row("items == feed build time", f"{a.equals_feed_build_count}/{a.sample_count}")
    det.add_row("missing timestamps", str(a.missing_count))
    det.add_row("unparseable timestamps", str(a.parse_failed_count))
    det.add_row("timezone-naive", str(a.naive_count))
    det.add_row("future-dated", str(a.future_count))
    det.add_row("verdict", f"[{verdict_style}]{a.verdict.upper()}[/{verdict_style}]")
    console.print(det)
    for reason in a.reasons:
        console.print(f"  [dim]->[/dim] {reason}")

    if report.rejections:
        console.rule("[bold]rejected by validation[/bold]")
        for line in report.rejections[: args.limit]:
            console.print(f"  [red]x[/red] {line}")
    if report.malformed:
        console.rule("[bold]parsed but missing fields[/bold]")
        for line in report.malformed[: args.limit]:
            console.print(f"  [yellow]![/yellow] {line}")

    console.rule(f"[bold]items[/bold] (showing {min(args.limit, len(items))} of {len(items)})")
    for item in items[: args.limit]:
        trust = item.stamp.trust
        style = TRUST_STYLE[trust]
        flags = ",".join(item.stamp.flags) or "-"
        console.print(f"[bold]{item.title[: int(cfg.get('display.max_title_width'))]}[/bold]")
        console.print(
            f"  source={args.key}  raw={item.stamp.published_at_raw!r}"
        )
        console.print(
            f"  published_at={item.stamp.published_at.isoformat()}  "
            f"trust=[{style}]{trust}[/{style}]  flags={flags}"
        )
        console.print(
            f"  fetched_at={item.fetched_at.isoformat()}  "
            f"latency={item.detection_latency_sec:.1f}s  "
            f"IST={_fmt_ist(item.stamp.published_at, cfg.get('display.timezone'))}"
        )
        console.print(f"  [dim]{item.url}[/dim]\n")

    if not args.store:
        console.print("[dim]not stored (pass --store to write to the database)[/dim]")
        return 0

    conn = db.connect(cfg)
    try:
        now = db.utcnow()
        row = conn.execute("SELECT id FROM sources WHERE feed_url=?", (url,)).fetchone()
        if row:
            source_id = row["id"]
        else:
            source_id = conn.execute(
                "INSERT INTO sources(key,name,tier,feed_url,discovered_via,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (args.key, args.key, args.tier, url, "manual:step2", now, now),
            ).lastrowid
        conn.execute(
            "UPDATE sources SET timestamp_trust=?, ts_sample_count=?, ts_distinct_count=?, "
            "ts_missing_count=?, ts_future_count=?, updated_at=? WHERE id=?",
            (
                a.verdict if a.verdict != "unknown" else "unknown",
                a.sample_count, a.distinct_count, a.missing_count, a.future_count, now, source_id,
            ),
        )
        log_id = conn.execute(
            "INSERT INTO fetch_log(source_id,started_at,finished_at,http_status,not_modified,"
            "response_ms,bytes,items_seen,items_new) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                source_id, now, db.utcnow(), result.status, 0, result.elapsed_ms,
                len(result.body), report.items_returned, 0,
            ),
        ).lastrowid

        stored = ingest.store(conn, source_id, items, cfg, log_id)
        conn.execute("UPDATE fetch_log SET items_new=? WHERE id=?", (stored.articles_written, log_id))

        console.rule("[bold]database write[/bold]")
        out = Table(show_header=False, box=None, pad_edge=False)
        out.add_column("k", style="dim", width=30)
        out.add_column("v")
        out.add_row("source_id", str(source_id))
        out.add_row("raw_payloads written", str(stored.raw_payloads_written))
        out.add_row("raw_payloads reused (same bytes)", str(stored.raw_payloads_reused))
        out.add_row("articles written", str(stored.articles_written))
        out.add_row("idempotent skips (re-fetch)", str(stored.idempotent_skips))
        out.add_row("suppressions logged", str(len(stored.suppressions)))
        out.add_row(
            "trigger aborts",
            f"[red]{len(stored.trigger_aborts)}[/red]" if stored.trigger_aborts else "[green]0[/green]",
        )
        console.print(out)
        for line in stored.suppressions[:20]:
            console.print(f"  [yellow]suppressed[/yellow] {line}")
        for line in stored.trigger_aborts[:20]:
            console.print(f"  [red]ABORT[/red] {line}")
        if not stored.trigger_aborts:
            console.print(
                "  [green]no trigger fired[/green]: every parsed item satisfied the "
                "published_at<=fetched_at and trust-flag constraints"
            )
        by_trust = conn.execute(
            "SELECT published_at_trust AS t, COUNT(*) AS n FROM articles WHERE source_id=? "
            "GROUP BY t ORDER BY n DESC", (source_id,)
        ).fetchall()
        console.print("  stored trust distribution: " + ", ".join(f"{r['t']}={r['n']}" for r in by_trust))
    finally:
        conn.close()
    return 0


def _setup_logging(cfg) -> None:
    """Structured logs to file, kept entirely separate from terminal output."""
    import logging
    from logging.handlers import RotatingFileHandler

    path = cfg.log_path
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        path, maxBytes=int(cfg.get("logging.rotate_bytes")),
        backupCount=int(cfg.get("logging.backup_count")), encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        '{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":%(message)r}'
    ))
    root = logging.getLogger("newsfeed")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, str(cfg.get("logging.level")).upper(), logging.INFO))
    root.propagate = False


def _parse_duration(text: str) -> float:
    units = {"s": 1, "m": 60, "h": 3600}
    text = text.strip().lower()
    if text[-1] in units:
        return float(text[:-1]) * units[text[-1]]
    return float(text)


def cmd_run(args: argparse.Namespace) -> int:
    from .daemon import Daemon
    from .report import print_run_report

    cfg = load(args.config)
    _setup_logging(cfg)
    console = _console()
    duration = _parse_duration(args.duration) if args.duration else None

    console.rule("[bold]newsfeed run[/bold]")
    console.print(
        f"sources={len(cfg['sources'])}  global_concurrency={cfg.get('http.max_concurrency')}  "
        f"per_host(tier0)={cfg.get('http.per_host.tier0_concurrency')}@"
        f"{cfg.get('http.per_host.tier0_min_interval_sec')}s  "
        f"tier0_ceiling={cfg.get('polling.tier0_max_interval_sec')}s  "
        + (f"duration={duration:.0f}s" if duration else "duration=until signal")
    )

    from .tail import TailFilter
    tail_filter = TailFilter(
        sectors={s.strip() for s in args.sectors.split(",")} if args.sectors else None,
        tiers={int(x) for x in args.tier.split(",")} if args.tier else None,
        publishers={p.strip().lower() for p in args.publisher.split(",")} if args.publisher else None,
        min_importance=float(args.min_importance or 0.0))
    if tail_filter.active:
        console.print(f"[dim]tail filter: {tail_filter.describe()}[/dim]")

    daemon = Daemon(cfg, console=console, tail_filter=tail_filter)
    asyncio.run(daemon.run(duration))
    # Under systemd the end-of-run report is the last thing standing between SIGTERM and exit, and it
    # reads the whole corpus: on the VM it was still printing when TimeoutStopSec=90 SIGKILLed the
    # process -- every stop on record, after run() itself had finished cleanly in 0.04s (L106).
    # Nobody reads it there, so a signalled stop with no terminal skips it. Interactive and
    # --duration runs keep it.
    if daemon.stopped_by_signal and not sys.stdout.isatty():
        console.print(f"[dim]run report skipped: stopped by {daemon.stopped_by_signal} with no "
                      "terminal attached (it reads the whole corpus and would outlive the stop "
                      "timeout)[/dim]")
        sys.stdout.flush()
        return 0
    print_run_report(cfg, daemon, console)
    if tail_filter.active:
        console.print(f"[dim]tail: {daemon.shown} shown, {daemon.suppressed} "
                      f"suppressed by filter[/dim]")
    return 0


async def _run_discover(args, cfg, console) -> int:
    from . import discover as disc
    from .hostpolicy import HostPolicy

    hosts = HostPolicy(cfg)
    results = []
    async with aiohttp.ClientSession(
        connector=fetch_mod.make_connector(limit=int(cfg.get("http.max_concurrency"))),
        headers={"User-Agent": cfg.get("http.user_agent")},
    ) as session:
        for homepage in args.urls:
            hosts.register(homepage, args.tier)
            console.rule(f"[bold]discover[/bold] {homepage}")
            result = await disc.discover(session, homepage, cfg, hosts)
            results.append(result)

            table = Table(box=None, pad_edge=False)
            table.add_column("feed", no_wrap=False, max_width=60)
            table.add_column("st", justify="right", width=3)
            table.add_column("items", justify="right", width=5)
            table.add_column("newest", justify="right", width=9)
            table.add_column("cadence", justify="right", width=8)
            table.add_column("cGET", width=6)
            table.add_column("ts", width=9)
            table.add_column("verdict", no_wrap=False, max_width=34)
            shown = [c for c in result.candidates
                     if c.accepted or not (args.quiet and (c.http_status is None
                     or c.rejection in ("parsed but contains no items",)))]
            for c in shown:
                age = (f"{c.newest_age_hours:.1f}h" if c.newest_age_hours is not None
                       and c.newest_age_hours < 72 else
                       (f"{c.newest_age_hours/24:.0f}d" if c.newest_age_hours is not None else "-"))
                cget = ("etag+lm" if c.etag_usable and c.last_modified
                        else "etag" if c.etag_usable
                        else "lm" if c.last_modified
                        else ("[red]bad[/red]" if c.etag else "none"))
                verdict = ("[green]ACCEPT[/green]" if c.accepted
                           else f"[red]{c.rejection or 'rejected'}[/red]")
                table.add_row(
                    c.url.replace("https://", "").replace("http://", ""),
                    str(c.http_status or "-"), str(c.items), age,
                    f"{c.cadence_min:.0f}m" if c.cadence_min else "-",
                    cget, c.ts_verdict[:9], verdict)
            console.print(table)
            console.print(f"  {len(result.accepted)} accepted, "
                          f"{len(result.rejected)} rejected of {len(result.candidates)} tried")

    total_ok = sum(len(r.accepted) for r in results)
    console.rule("[bold]summary[/bold]")
    console.print(f"{total_ok} verified live feeds across {len(results)} publication(s)")
    for r in results:
        if not r.accepted:
            console.print(f"  [red]NO WORKING FEED FOUND[/red] for {r.homepage}")

    if args.write:
        import yaml as _yaml
        path = Path(cfg.path)
        raw = _yaml.safe_load(path.read_text())
        existing = {s["feed_url"] for s in (raw.get("sources") or [])}
        added = 0
        for r in results:
            for c in r.accepted:
                if c.url in existing:
                    continue
                key = args.key_prefix + "_" + re.sub(r"[^a-z0-9]+", "_",
                        (c.feed_title or c.host).lower()).strip("_")[:36]
                raw.setdefault("sources", []).append({
                    "key": key, "name": c.feed_title or c.url,
                    "tier": args.tier, "feed_url": c.url})
                existing.add(c.url)
                added += 1
        path.write_text(_yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
        console.print(f"[green]wrote {added} verified feed(s) to {path}[/green]")
    return 0


def cmd_sources_discover(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    _setup_logging(cfg)
    return asyncio.run(_run_discover(args, cfg, _console()))


def cmd_entities_refresh(args: argparse.Namespace) -> int:
    """Rebuild the listed-company entity table from NSE's published equity list."""
    from . import entities as ent

    cfg = load(args.config)
    _setup_logging(cfg)
    console = _console()
    url = cfg.get("entities.nse_equity_list_url")
    console.print(f"fetching {url}")

    async def _fetch() -> str | None:
        # Uses the project's own connector: it pins the certifi CA bundle, which the
        # stock interpreter lacks.
        async with aiohttp.ClientSession(
            connector=fetch_mod.make_connector(limit=1),
            headers={"User-Agent": cfg.get("http.user_agent")},
        ) as session:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=60)) as response:
                if response.status >= 400:
                    console.print(f"[red]HTTP {response.status}[/red] from NSE")
                    return None
                return (await response.read()).decode("utf-8", errors="replace")

    try:
        csv_text = asyncio.run(_fetch())
    except Exception as exc:
        console.print(f"[red]fetch failed[/red]: {type(exc).__name__}: {exc}")
        return 5
    if csv_text is None:
        return 5

    conn = db.connect(cfg)
    try:
        ent.seed(conn, cfg)
        result = ent.refresh_from_nse(conn, cfg, csv_text)

        # L17: NSE's own industry classification, so company-derived sector tags rest on
        # an official mapping rather than one invented here.
        async def _fetch_one(u):
            async with aiohttp.ClientSession(
                connector=fetch_mod.make_connector(limit=1),
                headers={"User-Agent": cfg.get("http.user_agent")}) as s:
                async with s.get(u, timeout=aiohttp.ClientTimeout(total=60)) as r:
                    return (await r.read()).decode("utf-8", errors="replace") if r.status < 400 else None
        try:
            industry = asyncio.run(_fetch_one(cfg.get("entities.nse_industry_url")))
            banks = [asyncio.run(_fetch_one(u)) for u in cfg.get("entities.nse_bank_index_urls")]
            if industry:
                sec = ent.load_nse_sectors(conn, cfg, industry, [b for b in banks if b])
                for k, v in sec.items():
                    result[f"sector_{k}"] = v
            else:
                console.print("[yellow]industry list unreachable; sectors not updated[/yellow]")
        except Exception as exc:
            console.print(f"[yellow]industry fetch failed: {type(exc).__name__}: {exc}[/yellow]")
        table = Table(show_header=False, box=None, pad_edge=False)
        table.add_column("k", style="dim", width=26)
        table.add_column("v")
        for key, value in result.items():
            table.add_row(key, str(value))
        pct = 100 * result["aliases_ambiguous"] / max(result["aliases_written"], 1)
        table.add_row("ambiguous share", f"{pct:.0f}%")
        console.print(table)
    finally:
        conn.close()
    return 0


def cmd_sources_check(args: argparse.Namespace) -> int:
    from .report import print_sources_check
    cfg = load(args.config)
    conn = db.connect(cfg, readonly=True)
    try:
        print_sources_check(cfg, conn, _console())
    finally:
        conn.close()
    return 0


def cmd_sources_list(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    console = _console()
    table = Table(title="configured sources")
    for col in ("key", "tier", "enabled", "feed_url"):
        table.add_column(col)
    for entry in cfg["sources"]:
        table.add_row(entry["key"], str(entry["tier"]),
                      "yes" if entry.get("enabled", True) else "[red]no[/red]",
                      entry["feed_url"])
    console.print(table)
    return 0


def cmd_dedup(args: argparse.Namespace) -> int:
    from .dedup import Deduper
    from .report import print_dedup_report

    cfg = load(args.config)
    _setup_logging(cfg)
    console = _console()
    conn = db.connect(cfg)
    try:
        deduper = Deduper(cfg, conn)
        report = deduper.run(rebuild=args.rebuild, repin=args.repin, label=args.label)
        print_dedup_report(cfg, conn, report, console)
    finally:
        conn.close()
    return 0


def cmd_reprocess(args: argparse.Namespace) -> int:
    """Rebuild derived data from stored content. No network, no refetch."""
    from . import semantics

    cfg = load(args.config)
    console = _console()
    conn = db.connect(cfg)
    try:
        if args.stage == "entity":
            from . import entities as ent
            ent.seed(conn, cfg)
            result = ent.reprocess(conn, cfg)
        elif args.stage == "tag":
            from . import tagging
            result = tagging.reprocess(conn, cfg)
        elif args.stage == "semantics":
            result = semantics.reprocess(conn, cfg)
        elif args.stage == "subjects":
            from . import subjects
            result = subjects.reprocess(conn, cfg)
        elif args.stage == "score":
            from . import scoring
            result = scoring.reprocess(conn, cfg)
        else:
            console.print(f"[red]stage {args.stage!r} not implemented yet[/red]")
            return 1
        table = Table(show_header=False, box=None, pad_edge=False)
        table.add_column("k", style="dim", width=30)
        table.add_column("v")
        for key, value in result.items():
            table.add_row(key, ", ".join(value) if isinstance(value, list) else str(value))
        console.print(table)
        if "articles_before" in result:
            # The semantics stage must leave article rows untouched; that is the whole
            # point of the fetch/semantic identity split.
            unchanged = result["articles_before"] == result["articles_after"]
            console.print(
                f"[green]article rows unchanged: {result['articles_before']}[/green]"
                if unchanged else
                f"[red]ARTICLE COUNT MOVED: {result['articles_before']} -> "
                f"{result['articles_after']}[/red]"
            )
            return 0 if unchanged else 1
        return 0
    finally:
        conn.close()


def cmd_backup(args: argparse.Namespace) -> int:
    from . import backup as bk
    cfg = load(args.config)
    console = _console()
    result = bk.make_backup(cfg, label=args.label)
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("k", style="dim", width=22)
    table.add_column("v")
    table.add_row("file", str(result.path))
    table.add_row("size", f"{result.bytes/1e6:.1f} MB")
    table.add_row("articles", str(result.articles))
    table.add_row("raw payloads", str(result.raw_payloads))
    table.add_row("integrity_check", result.integrity)
    table.add_row("verified", "[green]yes[/green]" if result.verified
                  else f"[red]NO[/red] ({result.reason})")
    table.add_row("elapsed", f"{result.elapsed_ms:.0f} ms")
    console.print(table)
    return 0 if result.verified else 1


def cmd_reparse(args: argparse.Namespace) -> int:
    """Re-interpret stored timestamps under the current parser version. Deletes nothing."""
    from . import reparse as rp
    cfg = load(args.config)
    console = _console()
    conn = db.connect(cfg)
    try:
        keys = tuple(args.source) if args.source else ()
        st = rp.reparse(conn, cfg, limit_polls=args.limit, only_source_keys=keys)
        t0 = rp.t0_impact(conn, cfg)
    finally:
        conn.close()
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("k", style="dim", width=26); table.add_column("v")
    for k, v in st.items():
        table.add_row(k, str(v))
    console.print(table)
    # t0_impact reports stories and events separately; neither is ever applied.
    for layer in ("stories", "events"):
        if f"{layer}_error" in t0:
            console.print(f"[yellow]{layer} t0 impact not computable: {t0[f'{layer}_error']}[/yellow]")
            continue
        moved = t0.get(f"{layer}_t0_would_move", 0)
        console.print(
            f"{layer}: {t0.get(f'{layer}_examined', 0)} examined, "
            f"[bold]t0 would move for {moved}[/bold] "
            f"({t0.get(f'{layer}_t0_would_move_EARLIER', 0)} would move EARLIER). "
            f"Reported, NOT applied -- first_seen_at is write-once.")
        for eid, old_t0, new_t0 in t0.get(f"{layer}_examples", [])[:5]:
            console.print(f"    {layer[:-1]} {eid}: {str(old_t0)[:19]} -> {str(new_t0)[:19]}")
    return 0


def cmd_outages(args: argparse.Namespace) -> int:
    """Record global silences from fetch_log. Idempotent; safe to run at any time."""
    from . import outages as og
    cfg = load(args.config)
    console = _console()
    conn = db.connect(cfg)
    try:
        threshold = float(args.threshold or cfg.get("monitoring.outage_threshold_sec"))
        result = og.backfill(conn, threshold)
        conn.commit()
    finally:
        conn.close()
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("k", style="dim", width=22)
    table.add_column("v")
    for k in ("threshold_sec", "silences_found", "rows_before", "rows_after", "rows_added"):
        table.add_row(k, str(result[k]))
    table.add_row("blind time", f"{result['blind_sec']/3600:.1f} h")
    console.print(table)
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    """Restore a backup to a scratch path and report what came back."""
    from . import backup as bk
    cfg = load(args.config)
    console = _console()
    src = Path(args.backup)
    if not src.exists():
        console.print(f"[red]no such backup[/red]: {src}")
        return 1
    info = bk.restore(cfg, src, Path(args.target))
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("k", style="dim", width=24)
    table.add_column("v")
    for k, v in info.items():
        table.add_row(k, str(v))
    console.print(table)
    ok = info["integrity"] == "ok" and info["foreign_key_violations"] == 0
    console.print("[green]restore verified[/green]" if ok else "[red]RESTORE FAILED[/red]")
    return 0 if ok else 1


def cmd_stop(args: argparse.Namespace) -> int:
    """Stop the running daemon by pid, not by matching a command line."""
    import signal as _sig
    import time as _t
    from . import backup as bk
    cfg = load(args.config)
    console = _console()
    pid = bk.running_pid(cfg)
    if pid is None:
        console.print("no daemon running (no live pidfile)")
        return 0
    console.print(f"stopping daemon pid {pid} (SIGTERM; it drains in-flight polls)")
    os.kill(pid, _sig.SIGTERM)
    for _ in range(int(args.timeout)):
        _t.sleep(1)
        if bk.running_pid(cfg) is None:
            console.print("[green]stopped cleanly[/green]")
            return 0
    console.print(f"[red]still running after {args.timeout}s[/red]; send SIGKILL manually "
                  f"if you are sure: kill -9 {pid}")
    return 1


def cmd_events_link(args: argparse.Namespace) -> int:
    from .eventlink import EventLinker

    cfg = load(args.config)
    _setup_logging(cfg)
    console = _console()
    conn = db.connect(cfg)
    try:
        rep = EventLinker(cfg, conn).run(rebuild=args.rebuild)
        table = Table(show_header=False, box=None, pad_edge=False)
        table.add_column("k", style="dim", width=34)
        table.add_column("v")
        table.add_row("linker version", cfg.version_of("linkage"))
        table.add_row("link / review thresholds",
                      f"{cfg.get('linkage.thresholds.link')} / "
                      f"{cfg.get('linkage.thresholds.review_floor')}")
        for k in ("stories_seen", "stories_gated_out", "events_created", "links_written",
                  "candidates_written", "candidates_from_early_state", "transitions",
                  "multi_event_stories", "merge_hints"):
            table.add_row(k.replace("_", " "), str(getattr(rep, k)))
        table.add_row("events by supergroup",
                      ", ".join(f"{k}={v}" for k, v in sorted(rep.by_supergroup.items())))
        table.add_row("t0 trust of created events",
                      ", ".join(f"{k}={v}" for k, v in sorted(rep.t0_trust.items())))
        console.print(table)
    finally:
        conn.close()
    return 0


def cmd_events_show(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    console = _console()
    conn = db.connect(cfg, readonly=True)
    try:
        row = conn.execute("SELECT * FROM v_event_t0 WHERE event_id=?", (args.event_id,)).fetchone()
        ev = conn.execute("SELECT * FROM events WHERE id=?", (args.event_id,)).fetchone()
        if ev is None:
            console.print(f"[red]no event {args.event_id}[/red]")
            return 1
        console.rule(f"[bold]event {ev['id']}[/bold]  {ev['title'][:70]}")
        meta = Table(show_header=False, box=None, pad_edge=False)
        meta.add_column("k", style="dim", width=30)
        meta.add_column("v")
        meta.add_row("supergroup / family", f"{ev['supergroup']} / {ev['primary_family']}")
        meta.add_row("state", ev["state"])
        # The two t0s answer different questions and are never collapsed.
        meta.add_row("t0_information", f"{row['t0_information']}  ({row['t0_information_trust']})")
        meta.add_row("t0_information uncertainty",
                     f"{row['t0_information_uncertainty_sec']}s"
                     if row["t0_information_uncertainty_sec"] is not None
                     else "n/a (publisher-supplied timestamp)")
        meta.add_row("t0_official", f"{row['t0_official']}  ({row['t0_official_trust']})"
                     if row["t0_official"] else "[dim]not yet official[/dim]")
        meta.add_row("warning lead",
                     f"{row['warning_lead_sec'] / 3600:.1f}h" if row["warning_lead_sec"] else "-")
        console.print(meta)

        console.rule("state timeline")
        for t in conn.execute(
            "SELECT * FROM event_state_transitions WHERE event_id=? ORDER BY at_utc, id",
            (args.event_id,)):
            console.print(f"  {t['at_utc'][:19]}  {str(t['from_state'] or '-'):<11} -> "
                          f"[bold]{t['to_state']}[/bold]  ({t['at_trust']}, {t['rule_id']})")

        console.rule("linked stories")
        for s in conn.execute(
            "SELECT l.confidence, l.method, l.anchors_present, st.first_seen_at, "
            "st.corroboration_publishers p, a.title_raw FROM story_event_links l "
            "JOIN stories st ON st.id=l.story_id "
            "JOIN articles a ON a.id=st.canonical_article_id "
            "WHERE l.event_id=? ORDER BY st.first_seen_at", (args.event_id,)):
            console.print(f"  {s['first_seen_at'][:19]}  conf={s['confidence']:.3f} "
                          f"[{s['method']}, anchors={'y' if s['anchors_present'] else 'n'}, "
                          f"{s['p']} publisher(s)]")
            console.print(f"      {s['title_raw'][:88]}")

        console.rule("candidate links (declined, left unresolved)")
        rows = conn.execute(
            "SELECT c.confidence, c.surfaced_reason, c.status, a.title_raw "
            "FROM candidate_links c JOIN stories st ON st.id=c.story_id "
            "JOIN articles a ON a.id=st.canonical_article_id "
            "WHERE c.event_id=? ORDER BY c.confidence DESC LIMIT 8", (args.event_id,)).fetchall()
        if not rows:
            console.print("  [dim]none[/dim]")
        for r in rows:
            console.print(f"  {r['confidence']:.3f} [{r['surfaced_reason']}/{r['status']}] "
                          f"{r['title_raw'][:74]}")
    finally:
        conn.close()
    return 0


def cmd_stories(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    console = _console()
    conn = db.connect(cfg, readonly=True)
    try:
        table = Table(title="stories")
        for col in ("id", "pubs", "arts", "t0 (IST)", "trust", "canonical title"):
            table.add_column(col, overflow="fold")
        for row in conn.execute(
            "SELECT st.id, st.corroboration_publishers c, st.member_count m, st.first_seen_at, "
            "st.first_seen_trust, a.title_raw FROM stories st "
            "JOIN articles a ON a.id=st.canonical_article_id "
            "WHERE st.corroboration_publishers >= ? "
            "ORDER BY st.corroboration_publishers DESC, st.first_seen_at DESC LIMIT ?",
            (args.min_corroboration, args.limit),
        ):
            table.add_row(str(row["id"]), str(row["c"]), str(row["m"]),
                          _fmt_ist(__import__("newsfeed.dedup", fromlist=["_parse"])._parse(
                              row["first_seen_at"]), cfg.get("display.timezone")),
                          row["first_seen_trust"], row["title_raw"][:70])
        console.print(table)
    finally:
        conn.close()
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    return asyncio.run(_run_fetch(args, cfg))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="newsfeed", description=__doc__)
    parser.add_argument("--version", action="version", version=f"newsfeed {__version__}")
    parser.add_argument("--config", default=str(Path("config.yaml")), help="path to config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    p_config = sub.add_parser("config", help="configuration commands")
    config_sub = p_config.add_subparsers(dest="subcommand", required=True)
    config_sub.add_parser("check", help="validate config.yaml and show stage versions"
                          ).set_defaults(func=cmd_config_check)

    p_fetch = sub.add_parser("fetch", help="fetch and parse ONE feed (step 2 scope)")
    p_fetch.add_argument("url")
    p_fetch.add_argument("--key", default="adhoc", help="source key to record")
    p_fetch.add_argument("--tier", type=int, default=3, choices=[0, 1, 2, 3])
    p_fetch.add_argument("--limit", type=int, default=8, help="items to print")
    p_fetch.add_argument("--store", action="store_true", help="write to the database")
    p_fetch.add_argument("--etag", default=None, help="send If-None-Match")
    p_fetch.add_argument("--last-modified", default=None, help="send If-Modified-Since")
    p_fetch.set_defaults(func=cmd_fetch)

    p_run = sub.add_parser("run", help="run the polling daemon")
    p_run.add_argument("--duration", default=None, help="stop after e.g. 30m, 90s, 1h")
    p_run.add_argument("--sectors", default=None, help="comma-separated sector filter")
    p_run.add_argument("--tier", default=None, help="comma-separated tier filter, e.g. 0 or 0,1")
    p_run.add_argument("--publisher", default=None, help="comma-separated publisher host filter")
    p_run.add_argument("--min-importance", default=None, type=float,
                       help="only show items scoring at least this")
    p_run.set_defaults(func=cmd_run)

    p_dedup = sub.add_parser("dedup", help="run the STORY layer dedup passes")
    p_dedup.add_argument("--repin", action="store_true",
                         help="refit IDF from the current corpus and pin a new snapshot")
    p_dedup.add_argument("--label", default=None, help="label for the new IDF snapshot")
    p_dedup.add_argument("--rebuild", action="store_true",
                         help="discard existing stories and recluster from scratch")
    p_dedup.set_defaults(func=cmd_dedup)

    p_reproc = sub.add_parser("reprocess", help="rebuild derived data from stored content")
    p_reproc.add_argument("--stage", default="semantics",
                          choices=["semantics", "subjects", "tag", "entity", "score"])
    p_reproc.set_defaults(func=cmd_reprocess)

    p_backup = sub.add_parser("backup", help="verified snapshot of the corpus")
    p_backup.add_argument("--label", default=None)
    p_backup.set_defaults(func=cmd_backup)

    p_rep = sub.add_parser("reparse", help="re-interpret stored timestamps, non-destructively")
    p_rep.add_argument("--limit", type=int, default=None, help="max raw payloads to process")
    p_rep.add_argument("--source", action="append", help="restrict to a source key (repeatable)")
    p_rep.set_defaults(func=cmd_reparse)

    p_out = sub.add_parser("outages", help="record global ingestion silences from fetch_log")
    p_out.add_argument("--threshold", type=float, default=None,
                       help="seconds; defaults to monitoring.outage_threshold_sec")
    p_out.set_defaults(func=cmd_outages)

    p_restore = sub.add_parser("restore", help="restore a backup and verify it")
    p_restore.add_argument("backup")
    p_restore.add_argument("--target", default="data/restored.db")
    p_restore.set_defaults(func=cmd_restore)

    p_stop = sub.add_parser("stop", help="stop the running daemon by pid")
    p_stop.add_argument("--timeout", type=int, default=90)
    p_stop.set_defaults(func=cmd_stop)

    p_events = sub.add_parser("events", help="EVENT layer")
    ev_sub = p_events.add_subparsers(dest="subcommand", required=True)
    p_el = ev_sub.add_parser("link", help="run linkage over stories")
    p_el.add_argument("--rebuild", action="store_true")
    p_el.set_defaults(func=cmd_events_link)
    p_es = ev_sub.add_parser("show", help="one event with its state timeline and both t0s")
    p_es.add_argument("event_id", type=int)
    p_es.set_defaults(func=cmd_events_show)

    p_stories = sub.add_parser("stories", help="list stories")
    p_stories.add_argument("--limit", type=int, default=25)
    p_stories.add_argument("--min-corroboration", type=int, default=1)
    p_stories.set_defaults(func=cmd_stories)

    p_sources = sub.add_parser("sources", help="source management")
    sources_sub = p_sources.add_subparsers(dest="subcommand", required=True)
    p_disc = sources_sub.add_parser("discover", help="find and validate a publication's feeds")
    p_disc.add_argument("urls", nargs="+", help="publication homepage(s)")
    p_disc.add_argument("--tier", type=int, default=2, choices=[0, 1, 2, 3])
    p_disc.add_argument("--write", action="store_true", help="append verified feeds to config")
    p_disc.add_argument("--key-prefix", default="src")
    p_disc.add_argument("--quiet", action="store_true", help="hide unreachable candidates")
    p_disc.set_defaults(func=cmd_sources_discover)

    p_ent = sub.add_parser("entities", help="entity table management")
    ent_sub = p_ent.add_subparsers(dest="subcommand", required=True)
    ent_sub.add_parser("refresh", help="rebuild from NSE's equity list"
                       ).set_defaults(func=cmd_entities_refresh)

    sources_sub.add_parser("check", help="feed health table").set_defaults(func=cmd_sources_check)
    sources_sub.add_parser("list", help="configured sources").set_defaults(func=cmd_sources_list)

    p_db = sub.add_parser("db", help="database commands")
    db_sub = p_db.add_subparsers(dest="subcommand", required=True)
    db_sub.add_parser("init", help="create or migrate the schema").set_defaults(func=cmd_db_init)
    db_sub.add_parser("check", help="schema version and integrity").set_defaults(func=cmd_db_check)
    p_schema = db_sub.add_parser("schema", help="dump the live schema")
    p_schema.add_argument("--objects", action="store_true", help="list object names only")
    p_schema.add_argument("--type", choices=["table", "view", "trigger", "index"])
    p_schema.set_defaults(func=cmd_db_schema)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
