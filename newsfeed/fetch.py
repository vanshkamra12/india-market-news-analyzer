"""Single-feed HTTP fetch.

Step 2 scope: one request, no concurrency. Conditional GET is implemented here because
the ETag/Last-Modified round trip is part of the ingestion contract, not an optimisation
bolted on later -- a 304 must be distinguishable from an empty feed from the first day.
"""

from __future__ import annotations

import re
import ssl
import time
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import certifi


# A validator that never changes is worse than no validator. PIB serves a literal
# "XXXXXXXX" ETag on every response regardless of content; storing it and sending
# If-None-Match risks a permanent 304 from any intermediary that honours it, which would
# silence our highest-value source while looking exactly like a quiet news day.
_PLACEHOLDER_ETAG_RE = re.compile(
    r'^(?:W/)?"?(?:x+|y+|z+|0+|1+|-+|null|none|etag|todo|placeholder)"?$', re.IGNORECASE
)


def usable_etag(etag: str | None) -> tuple[bool, str | None]:
    """Decide whether an ETag is safe to store and replay as If-None-Match."""
    if not etag:
        return False, "absent"
    value = etag.strip()
    if _PLACEHOLDER_ETAG_RE.match(value):
        return False, f"placeholder ETag {value!r}: refusing to send If-None-Match"
    if len(value.strip('W/"')) < 4:
        return False, f"implausibly short ETag {value!r}"
    return True, None


def ssl_context() -> ssl.SSLContext:
    """Verify certificates against the certifi bundle.

    The interpreter's default trust store is empty on a stock macOS Python, which fails
    every https feed with CERTIFICATE_VERIFY_FAILED even though curl succeeds. Pinning
    certifi here makes the daemon independent of how the interpreter was installed.
    """
    return ssl.create_default_context(cafile=certifi.where())


def make_connector(limit: int = 1) -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(limit=limit, ssl=ssl_context())


@dataclass
class FetchResult:
    url: str
    status: int | None = None
    body: bytes | None = None
    headers: dict[str, str] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
    retry_after: str | None = None
    etag_usable: bool = False
    etag_reject_reason: str | None = None
    error_class: str | None = None
    error_msg: str | None = None
    robots_allowed: bool = True
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def ok(self) -> bool:
        return self.error_class is None and self.status is not None and self.status < 400


async def robots_allows(session: aiohttp.ClientSession, url: str, user_agent: str) -> tuple[bool, str]:
    """Check robots.txt for this URL. A robots.txt we cannot fetch is treated as allowing."""
    parts = urlsplit(url)
    robots_url = urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
    try:
        async with session.get(robots_url, allow_redirects=True) as response:
            if response.status >= 400:
                return True, f"robots.txt HTTP {response.status}; proceeding"
            text = await response.text(errors="replace")
    except Exception as exc:                       # network failure is not a denial
        return True, f"robots.txt unreachable ({type(exc).__name__}); proceeding"

    parser = urllib.robotparser.RobotFileParser()
    parser.parse(text.splitlines())
    allowed = parser.can_fetch(user_agent, url)
    return allowed, "allowed by robots.txt" if allowed else "DISALLOWED by robots.txt"


async def fetch_feed(
    session: aiohttp.ClientSession,
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout_sec: float = 10.0,
) -> FetchResult:
    """One conditional GET of one feed."""
    headers: dict[str, str] = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    result = FetchResult(url=url)
    started = time.perf_counter()
    try:
        async with session.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_sec)
        ) as response:
            result.status = response.status
            result.headers = {k.lower(): v for k, v in response.headers.items()}
            result.etag = response.headers.get("ETag")
            result.last_modified = response.headers.get("Last-Modified")
            result.retry_after = response.headers.get("Retry-After")
            result.etag_usable, result.etag_reject_reason = usable_etag(result.etag)
            result.not_modified = response.status == 304
            if not result.not_modified:
                result.body = await response.read()
    except Exception as exc:
        result.error_class = type(exc).__name__
        result.error_msg = str(exc)[:500]
    finally:
        result.elapsed_ms = (time.perf_counter() - started) * 1000.0
        result.fetched_at = datetime.now(timezone.utc)
    return result
