"""Run and health reporting.

Kept out of the daemon so the numbers can be recomputed from the database afterwards
rather than existing only in a process that has exited.
"""

from __future__ import annotations

import sqlite3
import statistics

from rich.console import Console
from rich.table import Table

from . import documents


def _pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def print_run_report(cfg, daemon, console: Console) -> None:
    conn = None
    try:
        conn = sqlite3.connect(cfg.db_path)
        conn.row_factory = sqlite3.Row
        _run_tables(cfg, daemon, conn, console)
    finally:
        if conn is not None:
            conn.close()


def _run_tables(cfg, daemon, conn, console: Console) -> None:
    console.rule("[bold]per-source poll outcomes[/bold]")
    table = Table()
    for col, just in (("source", "left"), ("T", "right"), ("polls", "right"),
                      ("200", "right"), ("304", "right"), ("200-unchanged", "right"),
                      ("err", "right"), ("new", "right"), ("interval", "right"),
                      ("status", "left")):
        table.add_column(col, justify=just)
    for s in daemon.states:
        table.add_row(
            s.key, str(s.tier), str(s.polls), str(s.status_200), str(s.status_304),
            str(s.unchanged_200), str(s.errors + s.status_other), str(s.new_articles),
            f"{s.interval:.0f}s",
            f"[red]{s.status}[/red]" if s.status != "active" else "[green]active[/green]",
        )
    console.print(table)

    console.rule("[bold]conditional GET savings[/bold]")
    got = Table()
    for col in ("source", "downloaded", "avoided by 304", "saving", "note"):
        got.add_column(col)
    for s in daemon.states:
        total = s.bytes_downloaded + s.bytes_avoided
        pct = f"{100 * s.bytes_avoided / total:.0f}%" if total else "-"
        note = ""
        if s.status_304 == 0 and s.status_200 > 1:
            note = "no 304 support; novelty by body hash" if s.unchanged_200 else "always changes"
        got.add_row(s.key, f"{s.bytes_downloaded:,}", f"{s.bytes_avoided:,}", pct, note)
    console.print(got)

    console.rule("[bold]per-host spacing actually achieved[/bold]")
    hosts = Table()
    for col in ("host", "T", "reqs", "configured min", "min gap", "p50 gap", "violations"):
        hosts.add_column(col)
    for row in daemon.hosts.spacing_report():
        hosts.add_row(
            row["host"], str(row["tier"]), str(row["requests"]),
            f"{row['configured_min_sec']:.1f}s", f"{row['min_gap_sec']:.2f}s",
            f"{row['p50_gap_sec']:.2f}s",
            f"[red]{row['violations']}[/red]" if row["violations"] else "[green]0[/green]",
        )
    console.print(hosts)

    console.rule("[bold]scheduler drift[/bold] (fire time minus scheduled time)")
    drift = Table()
    for col in ("source", "n", "p50", "p90", "max"):
        drift.add_column(col)
    all_drifts: list[float] = []
    for s in daemon.states:
        d = [x for x in s.drifts if abs(x) < 3600]
        all_drifts.extend(d)
        if d:
            drift.add_row(s.key, str(len(d)), f"{_pct(d,.5):.3f}s",
                          f"{_pct(d,.9):.3f}s", f"{max(d):.3f}s")
    console.print(drift)
    if all_drifts:
        console.print(f"  overall p50={_pct(all_drifts,.5):.3f}s  "
                      f"p99={_pct(all_drifts,.99):.3f}s  max={max(all_drifts):.3f}s")

    console.rule("[bold]latency calibration[/bold] (item 4)")
    console.print("[dim]floor = lowest observed publish-to-detection gap; it is the "
                  "publisher's own delay. Anything above the floor is ours.[/dim]")
    cal = Table()
    for col in ("source", "T", "n", "floor (min)", "p50", "p90", "our share of p50"):
        cal.add_column(col)
    for row in conn.execute(
        "SELECT source_key, tier, COUNT(*) n, MIN(latency_sec) lo, "
        "GROUP_CONCAT(CAST(latency_sec AS TEXT)) vals FROM v_latency_sample "
        "GROUP BY source_key, tier ORDER BY tier, source_key"
    ):
        vals = sorted(float(v) for v in row["vals"].split(","))
        floor = row["lo"]
        p50 = _pct(vals, .5)
        cal.add_row(row["source_key"], str(row["tier"]), str(row["n"]),
                    f"{floor:.0f}s", f"{p50:.0f}s", f"{_pct(vals,.9):.0f}s",
                    f"{max(0.0, p50 - floor):.0f}s")
    console.print(cal)

    console.rule("[bold]t0 uncertainty[/bold] (item 1 — sources with no usable feed timestamp)")
    unc = Table()
    for col in ("source", "rows with error bar", "unbounded", "p50", "p90", "max"):
        unc.add_column(col)
    for row in conn.execute(
        "SELECT s.key, COUNT(a.t0_uncertainty_sec) n, "
        "SUM(CASE WHEN a.published_at_flags LIKE '%t0_unbounded%' THEN 1 ELSE 0 END) unb, "
        "GROUP_CONCAT(CAST(a.t0_uncertainty_sec AS TEXT)) vals "
        "FROM articles a JOIN sources s ON s.id=a.source_id "
        "WHERE a.published_at_flags LIKE '%fallback_fetched_at%' GROUP BY s.key"
    ):
        vals = sorted(float(v) for v in (row["vals"] or "").split(",") if v not in ("", None))
        unc.add_row(row["key"], str(row["n"]), str(row["unb"]),
                    f"{_pct(vals,.5):.0f}s" if vals else "-",
                    f"{_pct(vals,.9):.0f}s" if vals else "-",
                    f"{max(vals):.0f}s" if vals else "-")
    console.print(unc)

    console.rule("[bold]document timestamp recovery[/bold] (item 2)")
    health = documents.selector_health(conn, cfg)
    if not health:
        console.print("[dim]no document fetches attempted[/dim]")
    else:
        doc = Table()
        for col in ("source", "attempts", "recovered", "rate", "verdict"):
            doc.add_column(col)
        for row in health:
            doc.add_row(row["key"], str(row["attempts"]), str(row["successes"]),
                        f"{row['rate']:.0%}",
                        "[red]BELOW FLOOR[/red]" if row["below_floor"] else "[green]ok[/green]")
        console.print(doc)
        for row in conn.execute(
            "SELECT s.key, f.stage, f.detail, COUNT(*) n FROM document_extraction_failures f "
            "JOIN sources s ON s.id=f.source_id GROUP BY s.key, f.stage, f.detail "
            "ORDER BY n DESC LIMIT 8"
        ):
            console.print(f"  [yellow]{row['key']}[/yellow] {row['stage']} x{row['n']}: {row['detail']}")

    if daemon.health_events:
        console.rule("[bold red]health transitions[/bold red]")
        for event in daemon.health_events:
            console.print(f"  {event}")


def print_sources_check(cfg, conn: sqlite3.Connection, console: Console) -> None:
    """Feed health. A silently dead feed is the most dangerous failure in this system."""
    console.rule("[bold]source health[/bold]")
    # This is the command that makes a dead feed obvious, so it must not wrap into
    # unreadable slivers on a narrow terminal.
    table = Table(box=None, pad_edge=False)
    table.add_column("source", no_wrap=True, min_width=20)
    table.add_column("T", justify="right", width=1)
    table.add_column("status", no_wrap=True, width=8)
    table.add_column("ts trust", no_wrap=True, width=9)
    table.add_column("24h p/e/a", justify="right", no_wrap=True, width=11)
    table.add_column("last success", no_wrap=True, width=16)
    table.add_column("newest item", no_wrap=True, width=16)
    table.add_column("verdict", no_wrap=True)

    stale_h = float(cfg.get("health.stale_warning_hours"))
    stale_h0 = float(cfg.get("health.stale_warning_hours_tier0"))

    for row in conn.execute("SELECT * FROM v_source_health ORDER BY tier, key"):
        newest = conn.execute(
            "SELECT MAX(v.published_at) m FROM v_article_published v WHERE v.source_id=?", (row["id"],)
        ).fetchone()["m"]
        age_h = None
        if newest:
            age_h = conn.execute(
                "SELECT (julianday('now') - julianday(?)) * 24.0", (newest,)).fetchone()[0]
        limit = stale_h0 if row["tier"] == 0 else stale_h
        verdict = "[green]ok[/green]"
        if row["status"] == "disabled":
            verdict = "[bold red]DISABLED[/bold red]"
        elif row["status"] == "degraded":
            verdict = "[red]DEGRADED[/red]"
        elif age_h is not None and age_h > limit:
            verdict = f"[bold red]STALE {age_h/24:.0f}d[/bold red]"
        elif not row["enabled"]:
            verdict = "[dim]off[/dim]"

        table.add_row(
            row["key"], str(row["tier"]), row["status"], row["timestamp_trust"],
            f"{row['polls_24h']}/{row['errors_24h']}/{row['articles_24h']}",
            (row["last_success_at"] or "-")[5:16].replace("T", " "),
            (newest or "-")[5:16].replace("T", " "), verdict,
        )
    console.print(table)


def print_dedup_report(cfg, conn: sqlite3.Connection, rep, console: Console) -> None:
    """Collapse rate plus a hand-checkable sample -- successes AND false negatives."""
    console.rule("[bold]dedup pass[/bold]")
    t = Table(show_header=False, box=None, pad_edge=False)
    t.add_column("k", style="dim", width=34)
    t.add_column("v")
    t.add_row("dedup version", cfg.version_of("dedup"))
    t.add_row("threshold / window", f"{cfg.get('dedup.near_dup_threshold')} / "
                                    f"{cfg.get('dedup.window_hours')}h")
    t.add_row("articles seen", str(rep.articles_seen))
    t.add_row("revisions skipped (not corroboration)", str(rep.revisions_skipped))
    t.add_row("articles clustered", str(rep.articles_clustered))
    t.add_row("stories created", str(rep.stories_created))
    t.add_row("members added", str(rep.members_added))
    t.add_row("collapse rate", f"[bold]{rep.collapse_rate:.1%}[/bold]")
    t.add_row("by match method", ", ".join(f"{k}={v}" for k, v in sorted(rep.by_method.items())))
    t.add_row("near misses recorded", str(rep.near_misses))
    t.add_row("wire-copy suspected stories", str(rep.wire_copy_flagged))
    t.add_row("canonical revisions filed", str(rep.canonical_revisions))
    console.print(t)

    console.rule("[bold]multi-PUBLISHER stories[/bold] (the real corroboration signal)")
    multi = conn.execute(
        "SELECT st.id, st.corroboration_publishers c, st.member_count m, st.first_seen_at, "
        "st.first_seen_trust, a.title_raw FROM stories st "
        "JOIN articles a ON a.id = st.canonical_article_id "
        "WHERE st.corroboration_publishers > 1 ORDER BY st.corroboration_publishers DESC, st.id LIMIT 10"
    ).fetchall()
    if not multi:
        console.print("[yellow]none: no story in this corpus was carried by more than one "
                      "source[/yellow]")
    else:
        for row in multi:
            console.print(f"[bold]story {row['id']}[/bold]  sources={row['c']}  "
                          f"articles={row['m']}  t0={row['first_seen_at'][:19]} "
                          f"({row['first_seen_trust']})")
            console.print(f"  {row['title_raw'][:100]}")
            for mem in conn.execute(
                "SELECT s.key, m.match_method, m.similarity, a.title_raw "
                "FROM story_members m JOIN articles a ON a.id=m.article_id "
                "JOIN v_article_published v ON v.article_id=a.id "
                "JOIN sources s ON s.id=a.source_id WHERE m.story_id=? ORDER BY v.published_at",
                (row["id"],)
            ):
                console.print(f"    [dim]{mem['key']:<20} {mem['match_method']:<10} "
                              f"{(mem['similarity'] or 0):.3f}[/dim]  {mem['title_raw'][:70]}")

    console.rule("[bold]clusters formed[/bold] (sample of 10, any size)")
    sample = conn.execute(
        "SELECT st.id, st.member_count m, st.corroboration_publishers c, a.title_raw "
        "FROM stories st JOIN articles a ON a.id=st.canonical_article_id "
        "ORDER BY st.member_count DESC, st.id LIMIT 10"
    ).fetchall()
    tbl = Table()
    for col in ("story", "articles", "sources", "canonical title"):
        tbl.add_column(col, overflow="fold")
    for row in sample:
        tbl.add_row(str(row["id"]), str(row["m"]), str(row["c"]), row["title_raw"][:80])
    console.print(tbl)

    console.rule("[bold red]near misses[/bold red] — candidate FALSE NEGATIVES")
    console.print("[dim]pairs that scored below the threshold and were therefore NOT "
                  "collapsed. These are the errors the collapse rate cannot show you.[/dim]")
    misses = conn.execute(
        "SELECT n.*, a.title_raw ta, b.title_raw tb, sa.key ka, sb.key kb "
        "FROM dedup_near_misses n "
        "JOIN articles a ON a.id=n.article_id JOIN articles b ON b.id=n.candidate_id "
        "JOIN sources sa ON sa.id=a.source_id JOIN sources sb ON sb.id=b.source_id "
        "ORDER BY n.similarity DESC LIMIT 10"
    ).fetchall()
    if not misses:
        console.print("[dim]none recorded[/dim]")
    for row in misses:
        console.print(f"[yellow]{row['similarity']:.3f}[/yellow] "
                      f"(title {row['title_jaccard']:.3f} / full {row['full_jaccard']:.3f})  "
                      f"{row['hours_apart']:.1f}h apart  "
                      f"{'SAME SOURCE' if row['same_source'] else 'cross-source'}")
        console.print(f"    [dim]{row['ka']:<20}[/dim] {row['ta'][:78]}")
        console.print(f"    [dim]{row['kb']:<20}[/dim] {row['tb'][:78]}")

    console.rule("[bold]revision chains[/bold] (one outlet editing itself)")
    revs = conn.execute(
        "SELECT s.key, o.id oid, o.title_raw otitle, COUNT(*) n "
        "FROM articles r JOIN articles o ON o.id = r.revision_of "
        "JOIN sources s ON s.id = r.source_id "
        "GROUP BY r.revision_of ORDER BY n DESC LIMIT 6"
    ).fetchall()
    if not revs:
        console.print("[dim]no revisions in this corpus[/dim]")
    for row in revs:
        console.print(f"  [cyan]{row['key']}[/cyan] article {row['oid']} has "
                      f"{row['n']} revision(s): {row['otitle'][:70]}")
        for rev in conn.execute(
            "SELECT revision_seq, title_raw, fetched_at FROM articles "
            "WHERE revision_of=? ORDER BY revision_seq", (row["oid"],)
        ):
            console.print(f"      [dim]v{rev['revision_seq']} {rev['fetched_at'][:19]}[/dim] "
                          f"{rev['title_raw'][:70]}")
