"""Timestamp validation and feed-level build-stamp detection.

RSS published_at is frequently wrong: omitted, timezone-naive, stamped at fetch time,
backdated on update, or in the future. Indian publishers are worse than average. The
raw string is always kept verbatim; this module produces the validated value and, more
importantly, an honest trust level to go with it.

The failure this module exists for is not the obvious one. A feed that stamps every item
with the FEED's build time produces timestamps that parse cleanly, sit in the past, and
pass every per-item sanity check -- while being uniformly wrong. Only the ratio of
distinct stamps to sampled items catches it, so that assessment runs over the whole batch
before any item is assigned a trust level.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

IST = timezone(timedelta(hours=5, minutes=30))

# Trust is ordered: a downgrade anywhere in validation wins.
TRUST_ORDER = {"trusted": 2, "inferred": 1, "untrusted": 0}
TRUST_BY_RANK = {2: "trusted", 1: "inferred", 0: "untrusted"}

# Does the raw string carry any timezone information at all? If not, feedparser will
# have silently assumed UTC, which is 5h30m wrong for an Indian publisher.
# Does the string contain a clock time at all? SEBI emits "28 Aug, 2026 +0530" -- a date
# with a timezone and no time. That parses to midnight, which is a real date but a
# meaningless publication instant, so it is tracked separately from trust.
_HAS_TIME_RE = re.compile(r"\d{1,2}:\d{2}")

# Tolerant fallback for feeds that emit almost-RFC2822: missing weekday, a stray comma
# after the month, or no time component. SEBI does all three.
# The day/month and month/year separators accept a HYPHEN as well as whitespace. NSE publishes
# "24-Aug-2026 17:39:16", which this regex previously rejected, so parse_raw fell through to
# "unparseable" and the item was stored with published_at = fetched_at, trust untrusted and
# t0_unbounded. That is worse than a weak timestamp: a filing from weeks earlier was recorded as
# having arrived the moment we polled, which would corrupt any latency or event measurement built
# on it. A four-digit year still cannot match the day group, so ISO forms are unaffected.
_LOOSE_RE = re.compile(
    r"^\s*(?P<d>\d{1,2})[\s-]+(?P<mon>[A-Za-z]{3,9})[\s-]*,?[\s-]*(?P<y>\d{4})"
    r"(?:\s+(?P<h>\d{1,2}):(?P<mi>\d{2})(?::(?P<s>\d{2}))?)?"
    r"(?:\s*(?P<tz>[+-]\d{2}:?\d{2}))?\s*$"
)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

# The numeric-offset branch requires a TIME immediately before the offset, and the offset at the
# end of the string. Two bugs were found here in succession, both silent 5.5-hour errors on Indian
# timestamps, because a wrongly-detected timezone skips the naive-means-IST correction:
#   unanchored  "[+-]\d{2}:?\d{2}"  matched "-2026" inside "24-Aug-2026 17:39:16"
#   anchored at $ it still matched "-2026" in the date-only form "24-Aug-2026"
# A real offset is preceded by a clock time, or by a YEAR AND WHITESPACE: SEBI publishes the
# date-only "31 Aug, 2026 +0530". Requiring a clock time made that zone invisible, so the
# naive-means-IST correction was applied on top of the +0530 already honoured -- a third silent
# 5.5-hour error, 18:30Z (correct: midnight IST) becoming 13:00Z. Whitespace is required after the
# year so the hyphenated "24-Aug-2026" still cannot match. A named zone keeps its own branch.
_TZ_RE = re.compile(
    r"(?:(?:\d{1,2}:\d{2}(?::\d{2})?\s*|\b\d{4}\s+)[+-]\d{2}:?\d{2}\s*$"
    r"|\bZ\b|Z$|\b(?:UTC|GMT|IST|EST|EDT|PST|PDT|CET|CEST|BST)\b)",
    re.IGNORECASE,
)


def _downgrade(current: str, to: str) -> str:
    return TRUST_BY_RANK[min(TRUST_ORDER[current], TRUST_ORDER[to])]


@dataclass
class ParsedStamp:
    """Result of parsing one raw timestamp string, before validation."""

    raw: str | None
    source_field: str | None          # which feed field it came from
    dt_utc: datetime | None
    had_timezone: bool
    parse_error: str | None = None
    date_only: bool = False        # a date with no clock time; precision is one day
    parser_used: str | None = None


@dataclass
class FeedAssessment:
    """Feed-level timestamp health, computed over a batch before per-item validation."""

    sample_count: int = 0
    distinct_count: int = 0
    missing_count: int = 0
    parse_failed_count: int = 0
    future_count: int = 0
    naive_count: int = 0
    date_only_count: int = 0
    modal_stamp: str | None = None
    modal_share: float = 0.0
    equals_feed_build_count: int = 0
    feed_build_stamp: str | None = None
    verdict: str = "unknown"          # trusted | suspect | untrusted | unknown
    verdict_code: str = "ok"          # names WHICH failure, so item flags stay honest
    reasons: list[str] = field(default_factory=list)

    @property
    def distinct_ratio(self) -> float:
        return (self.distinct_count / self.sample_count) if self.sample_count else 0.0


@dataclass
class ValidatedStamp:
    """What actually gets written to the articles row."""

    published_at_raw: str | None
    published_at: datetime
    trust: str
    flags: list[str]


def parse_raw(raw: str | None, parsed_struct, source_field: str | None) -> ParsedStamp:
    """Parse one feed timestamp, recording whether the source string had a timezone.

    feedparser's *_parsed struct is already normalised to UTC, but it reaches that by
    assuming UTC for naive strings. We keep its parse and correct the assumption here.
    """
    if not raw and parsed_struct is None:
        return ParsedStamp(None, source_field, None, False, "missing")

    had_tz = bool(raw and _TZ_RE.search(raw))

    dt: datetime | None = None
    error: str | None = None

    if parsed_struct is not None:
        try:
            dt = datetime(*parsed_struct[:6], tzinfo=timezone.utc)
        except (TypeError, ValueError) as exc:
            error = f"struct_time invalid: {exc}"

    used = "feedparser" if dt is not None else None
    if dt is None and raw:
        for name, parser in (("rfc2822", _try_rfc2822), ("iso", _try_iso), ("loose", _try_loose)):
            dt = parser(raw)
            if dt is not None:
                used = name
                break
        if dt is None:
            error = "unparseable"

    if dt is not None and not had_tz:
        # feedparser read the wall clock as UTC. Re-interpret those same wall-clock
        # digits as IST, which is what an Indian publisher almost always means.
        dt = dt.replace(tzinfo=IST).astimezone(timezone.utc)

    date_only = bool(raw) and dt is not None and not _HAS_TIME_RE.search(raw)
    return ParsedStamp(raw, source_field, dt, had_tz, error, date_only, used)


def _try_rfc2822(raw: str) -> datetime | None:
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _try_iso(raw: str) -> datetime | None:
    candidate = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _try_loose(raw: str) -> datetime | None:
    """Parse almost-RFC2822 forms that both feedparser and email.utils reject."""
    match = _LOOSE_RE.match(raw)
    if not match:
        return None
    month = _MONTHS.get(match.group("mon")[:3].lower())
    if month is None:
        return None
    try:
        dt = datetime(
            int(match.group("y")), month, int(match.group("d")),
            int(match.group("h") or 0), int(match.group("mi") or 0), int(match.group("s") or 0),
        )
    except ValueError:
        return None

    offset = match.group("tz")
    if offset:
        sign = 1 if offset[0] == "+" else -1
        digits = offset[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))
        return dt.replace(tzinfo=tz).astimezone(timezone.utc)
    return dt.replace(tzinfo=timezone.utc)


def assess_feed(
    stamps: list[ParsedStamp],
    feed_build_raw: str | None,
    feed_build_dt: datetime | None,
    cfg_ts: dict,
    now: datetime,
) -> FeedAssessment:
    """Feed-level verdict. This is the build-stamp detector.

    A feed stamping every item with its own build time is the dangerous case: the values
    are valid, recent and in the past, so no per-item check fires.
    """
    window = int(cfg_ts["identical_ts_window"])
    sample = stamps[:window]

    assessment = FeedAssessment(sample_count=len(sample))
    if not sample:
        assessment.verdict = "unknown"
        assessment.reasons.append("no items in feed")
        return assessment

    assessment.feed_build_stamp = feed_build_raw
    resolved: list[str] = []
    for stamp in sample:
        if stamp.parse_error == "missing":
            assessment.missing_count += 1
            continue
        if stamp.dt_utc is None:
            assessment.parse_failed_count += 1
            continue
        if not stamp.had_timezone:
            assessment.naive_count += 1
        if stamp.date_only:
            assessment.date_only_count += 1
        if stamp.dt_utc > now + timedelta(seconds=int(cfg_ts["future_skew_tolerance_sec"])):
            assessment.future_count += 1
        resolved.append(stamp.dt_utc.isoformat())
        if feed_build_dt is not None and abs((stamp.dt_utc - feed_build_dt).total_seconds()) < 1.0:
            assessment.equals_feed_build_count += 1

    assessment.distinct_count = len(set(resolved))

    if resolved:
        stamp_value, count = Counter(resolved).most_common(1)[0]
        assessment.modal_stamp = stamp_value
        assessment.modal_share = count / len(resolved)

    ratio_threshold = float(cfg_ts["identical_ts_ratio_threshold"])
    distinct_min = int(cfg_ts["distinct_ts_min"])

    # A feed whose items carry a DATE with no clock time will necessarily show many
    # items sharing one timestamp -- SEBI publishes a dozen orders a day, all stamped
    # midnight. That is not a build stamp, it is coarse precision, and the date_only flag
    # already records it. Running the modal-dominance test here produced a false
    # "UNTRUSTED" verdict on a Tier 0 source and threw away a real date.
    date_only_dominant = (
        len(resolved) > 0 and assessment.date_only_count / len(resolved) > 0.5
    )

    if date_only_dominant:
        assessment.verdict = "suspect"
        assessment.verdict_code = "date_only_feed"
        assessment.reasons.append(
            f"{assessment.date_only_count}/{len(resolved)} items carry a date with no "
            "clock time; timestamps are real but only day-precise, so the "
            "shared-timestamp test does not apply"
        )
    elif not resolved:
        assessment.verdict = "untrusted"
        assessment.verdict_code = "no_item_timestamps"
        assessment.reasons.append(
            "no item timestamp could be parsed -- this feed publishes no publication date"
        )
    elif assessment.equals_feed_build_count / len(resolved) > ratio_threshold:
        assessment.verdict = "untrusted"
        assessment.verdict_code = "feed_build_stamp"
        assessment.reasons.append(
            f"{assessment.equals_feed_build_count}/{len(resolved)} items carry the feed build time"
        )
    elif assessment.modal_share > ratio_threshold:
        assessment.verdict = "untrusted"
        assessment.verdict_code = "modal_stamp_dominates"
        assessment.reasons.append(
            f"{assessment.modal_share:.0%} of items share one timestamp ({assessment.modal_stamp})"
        )
    elif len(resolved) >= distinct_min and assessment.distinct_count < distinct_min:
        assessment.verdict = "untrusted"
        assessment.verdict_code = "too_few_distinct"
        assessment.reasons.append(
            f"only {assessment.distinct_count} distinct stamps across {len(resolved)} items"
        )
    elif assessment.modal_share > ratio_threshold / 2 or assessment.missing_count:
        assessment.verdict = "suspect"
        assessment.verdict_code = "clustered_or_partial"
        if assessment.modal_share > ratio_threshold / 2:
            assessment.reasons.append(f"timestamps cluster ({assessment.modal_share:.0%} on one value)")
        if assessment.missing_count:
            assessment.reasons.append(f"{assessment.missing_count} items have no timestamp")
    else:
        assessment.verdict = "trusted"

    if assessment.naive_count:
        assessment.reasons.append(
            f"{assessment.naive_count} items had no timezone (assumed IST)"
        )
    if assessment.date_only_count:
        assessment.reasons.append(
            f"{assessment.date_only_count} items carry a date with no time "
            "(excluded from latency, not from ordering)"
        )
    return assessment


def validate(
    stamp: ParsedStamp,
    fetched_at: datetime,
    assessment: FeedAssessment,
    cfg_ts: dict,
    mode: str = "live",
) -> ValidatedStamp:
    """Apply the validation rules and produce the value, trust level and flags.

    published_at always holds the best estimate available and is never discarded to
    protect a metric. Falling back to fetched_at happens only when there is no usable
    value at all -- missing, unparseable, or impossibly future. A SEBI order genuinely
    dated three days ago keeps that date even though the feed's timestamps are judged
    untrusted, because overwriting it with "now" would destroy real ordering information
    to flatter a latency figure.

    The latency figure is protected instead by v_latency_sample, which excludes untrusted
    and date-only rows at query time.
    """
    flags: list[str] = []
    trust = "trusted"
    value: datetime | None = stamp.dt_utc

    if stamp.parse_error == "missing":
        flags.append("missing")
        trust = "untrusted"
        value = None
    elif value is None:
        flags.append("parse_failed")
        if stamp.parse_error and stamp.parse_error != "missing":
            flags.append(f"parse_error:{stamp.parse_error}")
        trust = "untrusted"

    if value is not None:
        skew = (value - fetched_at).total_seconds()
        tolerance = float(cfg_ts["future_skew_tolerance_sec"])
        if skew > tolerance:
            flags.append("future")
            trust = "untrusted"
            value = None
        elif skew > 0:
            # Small forward skew is clock drift, not a lie. Clamp, do not discard.
            flags.append("minor_future_skew")
            trust = _downgrade(trust, "inferred")
            value = fetched_at

    if value is not None and mode == "live":
        age_days = (fetched_at - value).total_seconds() / 86400.0
        if age_days > float(cfg_ts["max_backdate_days"]):
            flags.append(f"stale:{age_days:.0f}d")
            trust = _downgrade(trust, "inferred")

    if stamp.date_only:
        # A real date at one-day precision. Keeping it is better than falling back to
        # fetched_at, which would claim a three-day-old filing arrived just now -- but it
        # must never enter a latency percentile.
        flags.append("date_only")
        trust = _downgrade(trust, "inferred")

    if not stamp.had_timezone and stamp.raw:
        if cfg_ts.get("assume_ist_when_naive", True):
            flags.append("naive_assumed_ist")
            trust = _downgrade(trust, str(cfg_ts.get("naive_trust", "inferred")))
        else:
            flags.append("naive_assumed_utc")
            trust = _downgrade(trust, "inferred")

    if assessment.verdict == "untrusted":
        # Name the specific feed-level failure. "feed_build_stamp" must not be used as a
        # catch-all: a feed that carries no dates at all is a different diagnosis from
        # one that stamps every item with its own build time, and the stored flag is the
        # only place that distinction survives.
        flags.append(f"feed:{assessment.verdict_code}")
        trust = "untrusted"
        # deliberately NOT discarding `value`: see the docstring.
    elif assessment.verdict == "suspect":
        flags.append("feed_ts_suspect")
        trust = _downgrade(trust, "inferred")

    if value is None:
        flags.append("fallback_fetched_at")
        value = fetched_at
        trust = "untrusted"

    return ValidatedStamp(stamp.raw, value, trust, flags)


# --------------------------------------------------------------- stamp discipline

SYNDICATION_FLAG = "syndication_stamp"


def assess_stamp_discipline(
    deltas: list[float],
    late_fraction_threshold: float = 0.25,
    min_sample: int = 30,
) -> tuple[str, float | None, int]:
    """Classify a source by WHEN it stamps, from (published_at - feed appearance) deltas.

    A genuine publication timestamp always precedes the item's appearance in the feed: the
    article is published, then syndicated. PIB and RBI show this cleanly (0% and 1% of items
    stamped later than appearance). A source that stamps at syndication or update time
    straddles zero instead -- LiveMint's feeds run 51-58% late, median +15 to +43 seconds.

    Such a timestamp is not badly wrong, but it carries almost no information beyond
    `fetched_at`, so treating it as a trusted independent measurement of publication time
    overstates what is known. It is the reason `publisher_floor_sec` read as low as 3s on
    some feeds, and the reason 25.7% of `trusted` rows were arithmetically incoherent with
    our own detection latency.

    Returns (discipline, late_fraction, sample_count). Below `min_sample` the verdict is
    'unknown' with no evidence recorded, which the paired-value trigger requires.
    """
    n = len(deltas)
    if n < min_sample:
        return "unknown", None, n
    late = sum(1 for d in deltas if d > 0.0)
    fraction = late / n
    discipline = "syndication" if fraction >= late_fraction_threshold else "publication"
    return discipline, round(fraction, 6), n
