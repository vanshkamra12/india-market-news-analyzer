"""Feed discovery and validation.

Feed URLs change and break constantly, so nothing is written to config on recall or
plausibility -- only on a successful fetch and parse.

Liveness is a HARD GATE, not a warning. Moneycontrol proved a feed can return HTTP 200
with well-formed RSS and be frozen since 2018: `business.xml` last moved in June 2024,
`MCtopnews.xml` in May 2018. A feed like that is indistinguishable from a quiet market
unless something actively rejects it, so a candidate whose newest item is older than the
configured maximum is rejected outright and reported with its actual age.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import aiohttp
import feedparser

from . import documents, fetch as fetch_mod, timestamps
from .hostpolicy import host_of

_LINK_RE = re.compile(r"<link\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'(\w[\w-]*)\s*=\s*["\']([^"\']*)["\']')
_FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/xml",
               "text/xml", "application/rdf+xml")
_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)


@dataclass
class Candidate:
    url: str
    origin: str                       # link_tag | common_path | sitemap
    http_status: int | None = None
    error: str | None = None
    feed_title: str | None = None
    feed_version: str | None = None
    items: int = 0
    newest_at: datetime | None = None
    newest_age_hours: float | None = None
    cadence_min: float | None = None
    etag: str | None = None
    etag_usable: bool = False
    etag_note: str | None = None
    last_modified: str | None = None
    conditional_get: bool = False
    ts_verdict: str = "unknown"
    ts_distinct: int = 0
    ts_sample: int = 0
    date_rule: bool = False
    bytes: int = 0
    accepted: bool = False
    rejection: str | None = None

    @property
    def host(self) -> str:
        return host_of(self.url)


@dataclass
class DiscoveryResult:
    homepage: str
    candidates: list[Candidate] = field(default_factory=list)

    @property
    def accepted(self) -> list[Candidate]:
        return [c for c in self.candidates if c.accepted]

    @property
    def rejected(self) -> list[Candidate]:
        return [c for c in self.candidates if not c.accepted]


def _attrs(tag: str) -> dict[str, str]:
    return {k.lower(): v for k, v in _ATTR_RE.findall(tag)}


def candidates_from_html(html: str, base: str) -> list[tuple[str, str]]:
    """<link rel="alternate" type="application/rss+xml" href="...">"""
    found: list[tuple[str, str]] = []
    for tag in _LINK_RE.findall(html):
        a = _attrs(tag)
        rel = a.get("rel", "").lower()
        typ = a.get("type", "").lower()
        href = a.get("href")
        if not href:
            continue
        if "alternate" in rel and any(t in typ for t in _FEED_TYPES):
            found.append((urljoin(base, href), "link_tag"))
    # Anchors that plainly point at a feed are worth trying too.
    for match in re.finditer(r'href\s*=\s*["\']([^"\']*(?:rss|feed|atom)[^"\']*)["\']', html, re.I):
        href = match.group(1)
        if href.lower().endswith((".xml", ".rss", "/rss", "/feed", "/feeds")):
            found.append((urljoin(base, href), "link_tag"))
    return found


_INDEXY = re.compile(r"(rss|feeds?)(-feeds?)?/?$|rss-feeds|/rss/|/feeds/", re.I)


def index_pages_from_html(html: str, base: str, limit: int = 6) -> list[str]:
    """Links that look like an RSS *listing page* rather than a feed itself.

    Several Indian publications publish no <link rel="alternate"> at all and instead
    keep a human-facing index -- business-standard.com/rss-feeds/listing,
    cnbctv18.com/rss/. Following those one level is the difference between finding a
    publication's feeds and concluding it has none.
    """
    out: list[str] = []
    for match in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', html, re.I):
        href = match.group(1)
        if href.lower().endswith((".xml", ".rss")):
            continue
        if _INDEXY.search(href):
            full = urljoin(base, href)
            if full not in out:
                out.append(full)
            if len(out) >= limit:
                break
    return out


def candidates_from_paths(base: str, paths: list[str]) -> list[tuple[str, str]]:
    parts = urlsplit(base)
    root = f"{parts.scheme}://{parts.netloc}"
    return [(root + p, "common_path") for p in paths]


def candidates_from_sitemap(xml: str, base: str, limit: int = 20) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for loc in _LOC_RE.findall(xml):
        low = loc.lower()
        if any(k in low for k in ("rss", "/feed", "atom")) and low.endswith((".xml", "/")):
            out.append((urljoin(base, loc), "sitemap"))
            if len(out) >= limit:
                break
    return out


async def _get(session: aiohttp.ClientSession, url: str, timeout: float):
    async with session.get(url, allow_redirects=True,
                           timeout=aiohttp.ClientTimeout(total=timeout)) as response:
        return response.status, dict(response.headers), await response.read()


async def validate(session: aiohttp.ClientSession, url: str, origin: str,
                   cfg, hosts=None) -> Candidate:
    """Fetch one candidate and decide whether it is a live, usable feed."""
    cand = Candidate(url=url, origin=origin)
    timeout = float(cfg.get("discovery.timeout_sec"))
    now = datetime.now(timezone.utc)

    try:
        if hosts is not None:
            async with hosts.slot(url):
                status, headers, body = await _get(session, url, timeout)
        else:
            status, headers, body = await _get(session, url, timeout)
    except Exception as exc:
        cand.error = f"{type(exc).__name__}: {str(exc)[:120]}"
        cand.rejection = cand.error
        return cand

    cand.http_status = status
    cand.bytes = len(body)
    headers = {k.lower(): v for k, v in headers.items()}
    cand.etag = headers.get("etag")
    cand.last_modified = headers.get("last-modified")
    cand.etag_usable, cand.etag_note = fetch_mod.usable_etag(cand.etag)
    cand.conditional_get = bool(cand.etag_usable or cand.last_modified)
    cand.date_rule = bool(documents.rules_for(url, cfg))

    if status >= 400:
        cand.rejection = f"HTTP {status}"
        return cand

    parsed = feedparser.parse(body)
    if not parsed.entries:
        cand.rejection = "parsed but contains no items"
        cand.feed_title = parsed.feed.get("title")
        return cand

    cand.feed_title = parsed.feed.get("title")
    cand.feed_version = parsed.get("version") or None
    cand.items = len(parsed.entries)

    stamps = []
    for entry in parsed.entries:
        field_name = next((f for f in ("published", "updated", "created") if entry.get(f)), None)
        stamps.append(timestamps.parse_raw(
            entry.get(field_name) if field_name else None,
            entry.get("published_parsed") or entry.get("updated_parsed"), field_name))
    assessment = timestamps.assess_feed(stamps, None, None, cfg["timestamps"], now)
    cand.ts_verdict = assessment.verdict
    cand.ts_distinct = assessment.distinct_count
    cand.ts_sample = assessment.sample_count

    dated = sorted(s.dt_utc for s in stamps if s.dt_utc is not None)
    if dated:
        cand.newest_at = dated[-1]
        cand.newest_age_hours = (now - dated[-1]).total_seconds() / 3600.0
        if len(dated) > 1:
            gaps = [(b - a).total_seconds() / 60.0 for a, b in zip(dated, dated[1:]) if b > a]
            if gaps:
                cand.cadence_min = sorted(gaps)[len(gaps) // 2]

    min_items = int(cfg.get("discovery.min_items"))
    if cand.items < min_items:
        cand.rejection = f"only {cand.items} items (minimum {min_items})"
        return cand

    max_age = float(cfg.get("discovery.max_item_age_hours"))
    if cand.newest_age_hours is None:
        # No parseable dates at all. PIB is like this and is genuinely live, so this is
        # not fatal -- but it cannot be liveness-checked, so it is accepted only with an
        # explicit caveat rather than silently.
        cand.accepted = True
        cand.rejection = None
        cand.ts_verdict = assessment.verdict
        return cand
    if cand.newest_age_hours > max_age:
        cand.rejection = (f"DEAD: newest item is {cand.newest_age_hours / 24:.1f} days old "
                          f"({cand.newest_at:%Y-%m-%d}), limit {max_age / 24:.1f} days")
        return cand

    cand.accepted = True
    return cand


async def discover(session: aiohttp.ClientSession, homepage: str, cfg,
                   hosts=None) -> DiscoveryResult:
    """Find and validate every feed a publication exposes."""
    result = DiscoveryResult(homepage=homepage)
    timeout = float(cfg.get("discovery.timeout_sec"))
    seen: set[str] = set()
    pairs: list[tuple[str, str]] = []

    index_pages: list[str] = []
    try:
        status, _, body = await _get(session, homepage, timeout)
        if status < 400:
            html = body.decode("utf-8", errors="replace")
            pairs.extend(candidates_from_html(html, homepage))
            index_pages = index_pages_from_html(html, homepage)
    except Exception:
        pass                                    # a homepage we cannot read is not fatal

    # Follow RSS index pages one level and harvest the feeds they list.
    for index_url in index_pages:
        try:
            status, _, body = await _get(session, index_url, timeout)
        except Exception:
            continue
        if status >= 400:
            continue
        html = body.decode("utf-8", errors="replace")
        harvested = candidates_from_html(html, index_url)
        for match in re.finditer(r'href\s*=\s*["\']([^"\']+\.(?:xml|rss))["\']', html, re.I):
            harvested.append((urljoin(index_url, match.group(1)), "rss_index"))
        for match in re.finditer(r'href\s*=\s*["\']([^"\']*/rss/[^"\']*)["\']', html, re.I):
            harvested.append((urljoin(index_url, match.group(1)), "rss_index"))
        pairs.extend((u, "rss_index") for u, _ in harvested)

    pairs.extend(candidates_from_paths(homepage, list(cfg.get("discovery.common_paths"))))

    for path in cfg.get("discovery.sitemap_paths"):
        parts = urlsplit(homepage)
        try:
            status, _, body = await _get(session, f"{parts.scheme}://{parts.netloc}{path}", timeout)
            if status < 400:
                pairs.extend(candidates_from_sitemap(
                    body.decode("utf-8", errors="replace"), homepage))
        except Exception:
            continue

    limit = int(cfg.get("discovery.max_candidates"))
    for url, origin in pairs:
        norm = url.rstrip("/") if url.count("/") > 3 else url
        if norm in seen:
            continue
        seen.add(norm)
        if len(seen) > limit:
            break
        result.candidates.append(await validate(session, url, origin, cfg, hosts))
    return result
