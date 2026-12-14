"""Publisher identity, distinct from feed identity.

source_id was doing two jobs: identifying a FEED and standing in for a PUBLISHER. Those
were the same thing until discovery added four Business Standard feeds, at which point
"distinct sources carrying a story" stopped meaning "distinct outlets reporting it".

Publisher is derived from the registrable domain, with an override map for the cases the
domain does not resolve -- economictimes.indiatimes.com and timesofindia.indiatimes.com
share a registrable domain but are separate newsrooms.
"""

from __future__ import annotations

import sqlite3

from .db import utcnow
from .hostpolicy import host_of


def registrable_domain(host: str, multi_label_suffixes: list[str]) -> str:
    """Last label plus the public suffix. Handles rbi.org.in -> rbi.org.in correctly."""
    host = (host or "").lower().strip(".")
    if not host:
        return ""
    for suffix in sorted(multi_label_suffixes, key=len, reverse=True):
        if host.endswith("." + suffix):
            head = host[: -(len(suffix) + 1)]
            return f"{head.rsplit('.', 1)[-1]}.{suffix}" if head else host
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def publisher_for(feed_url: str, cfg) -> tuple[str, str]:
    """(key, display name) for a feed URL."""
    host = host_of(feed_url)
    overrides = cfg.get("publishers.overrides") or {}
    names = cfg.get("publishers.names") or {}

    # An override may key on the full host, a parent of it, or the registrable domain. Parents
    # matter for aggregator items: Google News credits bfsi.economictimes.indiatimes.com, an ET
    # vertical, which resolves to indiatimes.com, the Times of India's domain too.
    key = _override_for(host, overrides)
    if key is None:
        domain = registrable_domain(host, list(cfg.get("publishers.multi_label_suffixes")))
        key = overrides.get(domain, domain)
    return key, names.get(key, key)


def _override_for(host: str, overrides: dict) -> str | None:
    labels = (host or "").lower().strip(".").split(".")
    for i in range(len(labels) - 1):
        key = overrides.get(".".join(labels[i:]))
        if key is not None:
            return key
    return None


def _ensure_key(conn: sqlite3.Connection, key: str, name: str, domain: str) -> int:
    existing = conn.execute("SELECT id FROM publishers WHERE key=?", (key,)).fetchone()
    if existing:
        return existing["id"]
    return conn.execute(
        "INSERT INTO publishers(key,name,registrable_domain,created_at) VALUES (?,?,?,?)",
        (key, name, domain, utcnow()),
    ).lastrowid


def item_publisher(conn: sqlite3.Connection, cfg, source_url: str,
                   source_title: str | None) -> int | None:
    """Publisher id for an aggregator item's <source url>, created if this outlet is new.

    Keyed exactly as a feed would be, so a Google copy of an ET story resolves to the same row as
    our direct ET feeds. The configured display name wins; otherwise the outlet's own title.
    """
    host = host_of(source_url or "")
    if not host:
        return None
    key, name = publisher_for(source_url, cfg)
    if name == key and source_title:
        name = source_title.strip()
    domain = registrable_domain(host, list(cfg.get("publishers.multi_label_suffixes")))
    return _ensure_key(conn, key, name, domain)


def ensure(conn: sqlite3.Connection, cfg) -> dict[int, int]:
    """Create publisher rows and attach every source to one. Returns source_id -> publisher_id."""
    mapping: dict[int, int] = {}
    for row in conn.execute("SELECT id, feed_url FROM sources ORDER BY id"):
        key, name = publisher_for(row["feed_url"], cfg)
        publisher_id = _ensure_key(conn, key, name, registrable_domain(
            host_of(row["feed_url"]), list(cfg.get("publishers.multi_label_suffixes"))))
        conn.execute("UPDATE sources SET publisher_id=? WHERE id=?", (publisher_id, row["id"]))
        mapping[row["id"]] = publisher_id
    return mapping
