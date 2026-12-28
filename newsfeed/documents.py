"""Tier 0 source-document fetch, text extraction, and timestamp recovery.

Two of our four Tier 0 feeds publish no usable timestamp: PIB emits none at all, SEBI
emits a date with no clock time. For those sources the linked release page is the only
place a real publication instant exists, which makes this module part of the ingestion
contract rather than a content enhancement.

A date recovered here is its own provenance -- published_at_trust = 'document'. It is
better than our observation time and worse than a feed timestamp, and it will break
silently the day the publisher changes their page. So every miss is recorded with the
rules that were tried, and a source whose match rate falls below the configured floor is
marked degraded rather than quietly reverting to observation time.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from .db import utcnow
from .determinism import stable_json

_SCRIPT_RE = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


@dataclass
class DocumentResult:
    url: str
    http_status: int | None = None
    body: bytes | None = None
    content_type: str | None = None
    text: str | None = None
    recovered_at: datetime | None = None
    rule_name: str | None = None
    rules_tried: list[str] = field(default_factory=list)
    failure_stage: str | None = None      # fetch | decode | selector | date_parse
    failure_detail: str | None = None

    @property
    def recovered(self) -> bool:
        return self.recovered_at is not None


async def fetch_document(session: aiohttp.ClientSession, url: str, cfg) -> DocumentResult:
    """Fetch one source document. Redirects are followed: PIB rewrites PRID links."""
    result = DocumentResult(url=url)
    max_bytes = int(cfg.get("documents.max_bytes"))
    try:
        async with session.get(
            url, allow_redirects=True,
            timeout=aiohttp.ClientTimeout(total=float(cfg.get("documents.timeout_sec"))),
        ) as response:
            result.http_status = response.status
            result.content_type = response.headers.get("Content-Type")
            if response.status >= 400:
                result.failure_stage = "fetch"
                result.failure_detail = f"HTTP {response.status}"
                return result
            # Stream up to the cap instead of reading the whole body and slicing it: read() buffered
            # a page of any size in full first, on a 1 GB host. The bytes kept are identical (the
            # first max_bytes), so stored text and everything derived from it are unchanged.
            result.body = await _read_capped(response.content, max_bytes)
    except Exception as exc:
        result.failure_stage = "fetch"
        result.failure_detail = f"{type(exc).__name__}: {exc}"[:300]
    return result


async def _read_capped(stream, max_bytes: int, chunk: int = 65536) -> bytes:
    """The first max_bytes of a response body, never pulling more than that from the stream."""
    parts: list[bytes] = []
    got = 0
    while got < max_bytes:
        piece = await stream.read(min(chunk, max_bytes - got))
        if not piece:
            break
        parts.append(piece)
        got += len(piece)
    return b"".join(parts)


def extract_text(body: bytes, cfg) -> str | None:
    """Plain text of the document. Derived, so it is versioned and re-runnable."""
    try:
        html = body.decode("utf-8", errors="replace")
    except Exception:
        return None
    html = _SCRIPT_RE.sub(" ", html)
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", html)).strip() or None


def rules_for(url: str, cfg) -> list[dict[str, Any]]:
    """Date rules configured for this URL's host. Empty means do not bother fetching."""
    return [r for r in cfg.get("documents.date_rules") if r["host_suffix"] in url]


def recover_timestamp(result: DocumentResult, cfg) -> DocumentResult:
    """Apply the configured date rules. Records which rules were tried either way."""
    if result.body is None:
        return result
    try:
        html = result.body.decode("utf-8", errors="replace")
    except Exception as exc:
        result.failure_stage = "decode"
        result.failure_detail = str(exc)[:200]
        return result

    rules = rules_for(result.url, cfg)
    result.rules_tried = [r["name"] for r in rules]
    if not rules:
        result.failure_stage = "selector"
        result.failure_detail = "no date rule configured for this host"
        return result

    for rule in rules:
        element = re.search(rule["element_regex"], html, re.I | re.S)
        if not element:
            result.failure_stage = "selector"
            result.failure_detail = f"{rule['name']}: element_regex did not match"
            continue
        block = element.groupdict().get("block") or element.group(0)
        stamp = re.search(rule["date_regex"], block, re.I)
        if not stamp:
            result.failure_stage = "date_parse"
            result.failure_detail = f"{rule['name']}: date_regex did not match inside the element"
            continue
        parsed = _build_datetime(stamp.groupdict(), int(rule.get("timezone_offset_minutes", 0)))
        if parsed is None:
            result.failure_stage = "date_parse"
            result.failure_detail = f"{rule['name']}: captured groups are not a valid datetime"
            continue
        result.recovered_at = parsed
        result.rule_name = rule["name"]
        result.failure_stage = None
        result.failure_detail = None
        return result
    return result


def _build_datetime(groups: dict[str, str | None], offset_minutes: int) -> datetime | None:
    """Assemble a UTC datetime from named capture groups, so rules stay config-driven."""
    try:
        year = int(groups["y"])
        day = int(groups["d"])
        month_raw = (groups.get("mon") or "").strip().lower()
        month = _MONTHS.get(month_raw[:3]) if month_raw else int(groups.get("m") or 0)
        if not month:
            return None
        hour = int(groups.get("h") or 0)
        minute = int(groups.get("mi") or 0)
        ampm = (groups.get("ampm") or "").upper()
        if ampm == "PM" and hour != 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        local = datetime(year, month, day, hour, minute,
                         tzinfo=timezone(timedelta(minutes=offset_minutes)))
        return local.astimezone(timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None


def record_failure(conn: sqlite3.Connection, source_id: int, result: DocumentResult, cfg) -> None:
    """A selector that stops matching must be loud. This is where the noise starts."""
    conn.execute(
        "INSERT INTO document_extraction_failures(source_id,article_url,http_status,stage,"
        "rules_tried,detail,extractor_version,detected_at) VALUES (?,?,?,?,?,?,?,?)",
        (
            source_id, result.url, result.http_status, result.failure_stage or "fetch",
            stable_json(result.rules_tried), result.failure_detail,
            cfg.get("documents.extractor_version"), utcnow(),
        ),
    )


def selector_health(conn: sqlite3.Connection, cfg) -> list[dict]:
    """Per-source document date match rate, for `sources check`."""
    floor = float(cfg.get("documents.min_selector_match_rate"))
    minimum = int(cfg.get("documents.min_selector_attempts"))
    rows = []
    for row in conn.execute(
        "SELECT id, key, tier, doc_attempts, doc_successes FROM sources "
        "WHERE doc_attempts > 0 ORDER BY tier, key"
    ):
        rate = row["doc_successes"] / row["doc_attempts"]
        rows.append({
            "key": row["key"], "tier": row["tier"],
            "attempts": row["doc_attempts"], "successes": row["doc_successes"],
            "rate": rate,
            "below_floor": row["doc_attempts"] >= minimum and rate < floor,
        })
    return rows
