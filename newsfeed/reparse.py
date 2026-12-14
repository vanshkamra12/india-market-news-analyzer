"""Re-interpret stored timestamps under the current parser version. Non-destructive.

`articles.published_at` is the output of a VERSIONED algorithm written onto a row that can never
change. The parser has now been corrected three times and each correction stranded the rows parsed
before it -- 111 NSE filings were stored with `published_at = fetched_at` because
"24-Aug-2026 17:39:16" was unparseable, so a seven-week-old filing looked new. This is the same
mistake as storing a content hash on an immutable row, and the fix is the same: keep the raw string
as the source of truth and version every interpretation of it.

`raw_payloads` stores one JSON-serialised feedparser ENTRY per article, in
`payload_format = feedparser_entry_json_v1` -- not the feed body. So the original feed response is
not available and `articles.raw_payload_id` gives an exact one-to-one mapping instead, which needs
no matching heuristic at all.

The per-item parse is reproduced faithfully: the stored entry carries both the raw date string and
feedparser's `*_parsed` struct, which is exactly what `timestamps.parse_raw` was originally given.

**The feed-level assessment is the honest limitation.** `assess_feed` is a statistic over one poll's
batch (build-stamp detection, identical-timestamp ratio, naive and date-only counts), and the feed
body is gone. Payloads are therefore regrouped by `fetch_log_id`, which reconstructs the items
*stored* in that poll -- the complete batch on a source's first poll, and a subset afterwards, since
already-known items are never stored again. Each reparse records
`reparse:batch_{complete,partial}` against `fetch_log.items_seen` so a row interpreted from partial
evidence says so rather than looking equivalent to one interpreted from the full batch.

Writes to `article_timestamps`. Deletes nothing and updates no article row.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import zlib

from . import ingest
from .db import utcnow


def ensure_version(conn: sqlite3.Connection, version: str, note: str | None = None) -> None:
    """Register `version` WITHOUT making it current, so rows can be written under it."""
    conn.execute("""INSERT INTO timestamp_parser_versions (version, is_current, registered_at, note)
                    VALUES (?,0,?,?) ON CONFLICT(version) DO NOTHING""", (version, utcnow(), note))
    conn.commit()


def register_version(conn: sqlite3.Connection, version: str, note: str | None = None) -> None:
    """Make `version` the current one. Exactly one row can be current, enforced by a partial index."""
    ensure_version(conn, version, note)
    conn.execute("UPDATE timestamp_parser_versions SET is_current=0 WHERE is_current=1")
    conn.execute("UPDATE timestamp_parser_versions SET is_current=1 WHERE version=?", (version,))
    conn.commit()


def _payload_entry(blob: bytes | None) -> dict | None:
    """The stored feedparser entry, decompressed and decoded."""
    if blob is None:
        return None
    try:
        return json.loads(zlib.decompress(blob).decode("utf-8"))
    except (zlib.error, ValueError, UnicodeDecodeError):
        return None


def _first_text(entry: dict, *keys: str) -> str | None:
    """Same selection rule ingest uses, so the reparse sees what the original parse saw."""
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, list) and value and isinstance(value[0], dict):
            candidate = value[0].get("value")
            if candidate:
                return candidate
    return None


def _stamp_of(entry: dict):
    from . import timestamps
    field = next((f for f in ("published", "updated", "created", "dc_date") if entry.get(f)), None)
    struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if isinstance(struct, list):
        struct = tuple(struct)
    return timestamps.parse_raw(entry.get(field) if field else None, struct, field)


def _from_document(r) -> bool:
    """True when the stored timestamp was recovered from the article's page, not its feed entry."""
    if r["published_at_trust"] == "document":
        return True
    try:
        flags = json.loads(r["published_at_flags"] or "[]")
    except ValueError:
        return False
    return any(str(f).startswith("doc_date") for f in flags)


def _carry_flags(current_flags: str | None) -> list[str]:
    """The current interpretation's flags, minus the previous run's own reparse markers."""
    try:
        flags = json.loads(current_flags or "[]")
    except ValueError:
        flags = []
    return [f for f in flags if not str(f).startswith("reparse:")]


def reparse(conn: sqlite3.Connection, cfg, *, limit_polls: int | None = None,
            only_source_keys: tuple[str, ...] = (), progress_every: int = 500) -> dict:
    """Re-interpret every article that has a stored payload. Returns a summary.

    Everything carried forward comes from the article's CURRENT interpretation -- the row
    `v_article_published` returns, i.e. the previous version's reinterpretation where one exists,
    else the stored column. Carrying from the `articles` column instead undid earlier corrections:
    the 111 NSE rows ts-2 had moved to `inferred` went back to the parse-failure `untrusted` they
    were stored with. To keep the view returning the PREVIOUS interpretation throughout the pass,
    the new version is registered at the start but made current only at the end, after every row
    has committed -- which also means an interrupted run never leaves a half-written version current.

    Because the view reads only the current version, an article that has an earlier
    reinterpretation but is skipped under the new one would silently fall back to the stored
    column the moment the new version becomes current. Such rows are therefore carried forward
    (`reparse:carried_unchanged`) rather than skipped.
    """
    from . import timestamps
    version = str(cfg.get("timestamps.parser_version"))
    ensure_version(conn, version, note="reparse")
    conn.row_factory = sqlite3.Row
    cfg_ts = cfg["timestamps"]

    where, args = "", []
    if only_source_keys:
        qs = ",".join("?" * len(only_source_keys))
        where = f" AND a.source_id IN (SELECT id FROM sources WHERE key IN ({qs}))"
        args = list(only_source_keys)
    polls = conn.execute(
        f"""SELECT p.fetch_log_id AS flid, COUNT(*) AS n
            FROM articles a JOIN raw_payloads p ON p.id = a.raw_payload_id
            WHERE p.fetch_log_id IS NOT NULL{where}
            GROUP BY p.fetch_log_id ORDER BY p.fetch_log_id""", args).fetchall()
    if limit_polls:
        polls = polls[:limit_polls]

    now = utcnow()
    st = {"version": version, "polls": 0, "articles": 0, "written": 0, "already": 0,
          "undecodable": 0, "changed_value": 0, "changed_trust": 0,
          "batch_complete": 0, "batch_partial": 0}

    def bump(key: str) -> None:
        st[key] = st.get(key, 0) + 1

    def write(r, published_at: str, trust: str, flags: list[str], unc) -> None:
        if conn.execute("""SELECT 1 FROM article_timestamps
                           WHERE article_id=? AND parser_version=?""",
                        (r["article_id"], version)).fetchone():
            st["already"] += 1
            return
        if trust == "untrusted" and unc is None:
            unc = 0.0
        conn.execute(
            """INSERT INTO article_timestamps (article_id, parser_version, published_at,
                   trust, flags, t0_uncertainty_sec, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (r["article_id"], version, published_at, trust, json.dumps(flags), unc, now))
        st["written"] += 1
        if published_at[:19] != str(r["cur_published_at"])[:19]:
            st["changed_value"] += 1
        if trust != r["cur_trust"]:
            st["changed_trust"] += 1

    def carry_unchanged(r) -> None:
        """Re-issue the current reinterpretation under the new version, unchanged."""
        write(r, str(r["cur_published_at"]), r["cur_trust"],
              _carry_flags(r["cur_flags"]) + ["reparse:carried_unchanged"],
              r["cur_t0_uncertainty_sec"])
        bump("carried_unchanged")

    for poll in polls:
        rows = conn.execute(
            """SELECT a.id AS article_id, a.published_at, a.published_at_trust,
                      a.published_at_flags, a.fetched_at, p.payload_zlib,
                      v.published_at AS cur_published_at, v.published_at_trust AS cur_trust,
                      v.published_at_flags AS cur_flags,
                      v.t0_uncertainty_sec AS cur_t0_uncertainty_sec,
                      v.reinterpreted AS cur_reinterpreted
               FROM articles a JOIN raw_payloads p ON p.id = a.raw_payload_id
               JOIN v_article_published v ON v.article_id = a.id
               WHERE p.fetch_log_id = ? ORDER BY a.id""", (poll["flid"],)).fetchall()
        entries, keep = [], []
        for r in rows:
            e = _payload_entry(r["payload_zlib"])
            if e is None:
                st["undecodable"] += 1
                continue
            entries.append(e)
            keep.append(r)
        if not keep:
            continue
        stamps = [_stamp_of(e) for e in entries]
        fetched = dt.datetime.strptime(keep[0]["fetched_at"][:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=dt.timezone.utc)
        assessment = timestamps.assess_feed(stamps, None, None, cfg_ts, fetched)
        seen = conn.execute("SELECT items_seen FROM fetch_log WHERE id=?", (poll["flid"],)).fetchone()
        items_seen = (seen[0] if seen else None) or len(keep)
        complete = len(keep) >= items_seen
        st["batch_complete" if complete else "batch_partial"] += 1

        st["polls"] += 1
        for r, stamp in zip(keep, stamps):
            st["articles"] += 1
            # A timestamp recovered from the fetched DOCUMENT PAGE did not come from the feed entry,
            # so the feed entry cannot reinterpret it. PIB's feed carries no item dates at all; a
            # full-corpus trial rewrote 2,165 of 2,166 page-recovered stamps as a fetched_at
            # fallback -- 1,965 of them still labelled `document`, because the partial-batch guard
            # carried the trust forward onto a value it no longer described. Re-deriving these
            # belongs to the document extractor, from article_documents, not to this pass.
            if _from_document(r):
                bump("skipped_document")
                if r["cur_reinterpreted"]:
                    carry_unchanged(r)
                continue
            v = timestamps.validate(stamp, fetched, assessment, cfg_ts)
            flags = list(v.flags) + [f"reparse:batch_{'complete' if complete else 'partial'}"]
            trust = v.trust
            unc = r["cur_t0_uncertainty_sec"]
            new_value = v.published_at.strftime("%Y-%m-%dT%H:%M:%S")
            value_changed = new_value != str(r["cur_published_at"])[:19]

            # A PARTIAL batch cannot support a feed-level verdict. assess_feed measures
            # distinctness and modal share across one poll's items; reconstructed from the two or
            # three items that happened to be STORED, it concludes "suspect" for feeds whose
            # timestamps are in fact fine. A full-corpus trial did exactly that: 11,186 articles
            # went trusted -> inferred and 6,096 trusted -> untrusted, every one of them carrying
            # feed_ts_suspect + reparse:batch_partial on stamps like
            # "Tue, 08 Sep 2026 13:25:27 +0530" -- properly zoned, distinct, and previously clean.
            # 44% of the corpus would have been downgraded by an artefact of reconstruction.
            #
            # So on a partial batch only the per-item PARSE is trusted, because that is all a
            # single stored entry can support. Trust and feed-level flags are carried forward from
            # the CURRENT interpretation, and a row whose value did not change is skipped -- or,
            # if it has an earlier reinterpretation, re-issued unchanged so it cannot revert.
            if not complete:
                if not value_changed:
                    if r["cur_reinterpreted"]:
                        carry_unchanged(r)
                    else:
                        bump("skipped_partial_unchanged")
                    continue
                trust = r["cur_trust"]
                carried = _carry_flags(r["cur_flags"])
                feed_flags = [f for f in carried if f.startswith("feed")]
                flags = [f for f in flags if not f.startswith("feed")]
                flags += feed_flags + ["reparse:trust_carried_forward"]
                bump("partial_value_only")

            write(r, v.published_at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                  trust, flags, unc)
        if st["polls"] % progress_every == 0:
            conn.commit()
            print(f"    {st['polls']}/{len(polls)} polls, {st['written']} written", flush=True)
    conn.commit()
    # Only now, with every row committed, does the new version become the one the view reads.
    register_version(conn, version, note="reparse")
    return st


def t0_impact(conn: sqlite3.Connection, cfg) -> dict:
    """Events and stories whose t0 WOULD move if the reinterpretation were applied. Never applies it.

    `events.first_seen_at` is write-once by trigger and records the trust level it derived from. A
    reparse that would move it is a revision to be audited -- `event_t0_revisions` exists for
    exactly that -- not a silent correction. The same holds for `stories.first_seen_at`.

    Measured over ALL members: the earliest member time through the effective timestamp (current
    version where one exists, else the stored column) against the earliest through the stored
    column alone. The first version took MIN over only the members that HAD a reinterpretation
    and compared it with first_seen_at, so a story whose earliest member was skipped as unchanged
    but which had a later reinterpreted member was reported as moving LATER: 61 stories and 30
    events on the 2026-10-11 full-corpus run, every one of them false. Comparing effective with
    stored isolates what the reinterpretation changes, independent of how t0 was chosen.
    """
    version = str(cfg.get("timestamps.parser_version"))
    out: dict = {"parser_version": version}
    for label, sql in (
        ("stories", """
            SELECT sm.story_id, MIN(substr(a.published_at, 1, 19)),
                   MIN(substr(COALESCE(t.published_at, a.published_at), 1, 19)) AS new_first
            FROM story_members sm
            JOIN articles a ON a.id = sm.article_id
            LEFT JOIN article_timestamps t ON t.article_id = sm.article_id
                 AND t.parser_version = ?
            GROUP BY sm.story_id"""),
        ("events", """
            SELECT sel.event_id, MIN(substr(a.published_at, 1, 19)),
                   MIN(substr(COALESCE(t.published_at, a.published_at), 1, 19)) AS new_first
            FROM story_event_links sel
            JOIN story_members sm ON sm.story_id = sel.story_id
            JOIN articles a ON a.id = sm.article_id
            LEFT JOIN article_timestamps t ON t.article_id = sm.article_id
                 AND t.parser_version = ?
            GROUP BY sel.event_id"""),
    ):
        try:
            rows = conn.execute(sql, (version,)).fetchall()
        except sqlite3.OperationalError as exc:
            out[f"{label}_error"] = str(exc)
            continue
        moved = [(r[0], r[1], r[2]) for r in rows
                 if r[2] and str(r[2])[:19] != str(r[1])[:19]]
        earlier = [m for m in moved if str(m[2])[:19] < str(m[1])[:19]]
        out[f"{label}_examined"] = len(rows)
        out[f"{label}_t0_would_move"] = len(moved)
        out[f"{label}_t0_would_move_EARLIER"] = len(earlier)
        out[f"{label}_examples"] = moved[:8]
    return out
