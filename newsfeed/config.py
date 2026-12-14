"""Configuration loader.

Every threshold, weight, interval and keyword lives in config.yaml. Code contains no
magic numbers; a missing config key is a startup error, not a silent default.

The loader also computes a config_hash per section. A taxonomy edit therefore changes
the tagger version automatically, which is what makes stored tags honest about which
rules produced them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .determinism import stable_hash


class ConfigError(Exception):
    """Raised for a missing, malformed, or self-inconsistent configuration."""


# Sections that must exist, and the keys that must exist inside them. Anything the code
# reads at runtime should be listed here so failures happen at startup, not at 03:00.
REQUIRED: dict[str, tuple[str, ...]] = {
    "database": ("path", "wal", "busy_timeout_ms"),
    "logging": ("path", "level", "rotate_bytes", "backup_count"),
    "http": ("user_agent", "timeout_sec", "max_concurrency", "respect_robots_txt", "per_host",
              "shutdown_grace_sec", "shutdown_lock_wait_sec"),
    "polling": ("default_interval_sec", "min_interval_sec", "max_interval_sec",
                "tier0_max_interval_sec", "tier3_interval_sec", "cadence_window_items", "backoff"),
    "health": ("degraded_after_failures", "disabled_after_failures"),
    "timestamps": ("max_backdate_days", "future_skew_tolerance_sec",
                   "identical_ts_window", "identical_ts_ratio_threshold", "distinct_ts_min",
                   "parser_version"),
    "documents": ("fetch_tiers", "timeout_sec", "max_bytes", "extractor_version",
                  "recover_timestamps", "date_rules", "min_selector_match_rate",
                  "hosts_without_dates"),
    "normalisation": ("version",),
    "dedup": ("version", "window_hours", "max_story_span_hours",
              "near_dup_threshold", "minhash_seed",
              "minhash_permutations", "shingle_size", "stopwords", "title_weight",
              "near_miss_margin", "trust_rank", "metric", "min_token_length",
              "index_top_terms", "cross_source_only", "wire_copy_threshold"),
    "linkage": ("version", "supergroups", "weights", "anchor_redistribution",
                "thresholds", "early_states", "entity_idf_floor", "entity_gate_max_df_share",
                "non_gating_kinds", "calendar_match_window_hours",
                "entity_gate_min_shared_topical",
                "recency_half_life_days", "max_gap_days"),
    "event_states": ("version", "states", "rules"),
    "taxonomy": ("version", "sectors", "macro", "event_families",
                 "min_tag_score_by_type"),
    "importance": ("version", "weights", "tier_weights", "severity_keywords", "wire_copy_discount",
                   "untrusted_freshness_value", "feed_prominence_weight",
                   "freshness_half_life_hours"),
    "publishers": ("multi_label_suffixes", "overrides", "names"),
    "discovery": ("timeout_sec", "min_items", "max_item_age_hours", "max_candidates",
                  "common_paths", "sitemap_paths"),
    "entities": ("nse_equity_list_url", "min_alias_length", "ambiguous_aliases", "seed",
                 "series_filter", "min_initialism_length", "legal_suffixes",
                 "generic_head_words", "english_collisions", "manual_aliases",
                 "ipo_min_occurrences", "max_alias_document_frequency",
                 "nse_industry_url", "nse_bank_index_urls", "nse_industry_map",
                 "company_sector_weight", "roundup_company_ceiling"),
    "backup": ("directory", "interval_sec", "keep", "keep_daily", "on_start",
               "offsite_directory", "offsite_keep"),
    "monitoring": ("outage_threshold_sec", "outage_backfill", "state_flush_sec"),
    "daemon": ("pidfile",),
    "display": ("timezone", "max_title_width"),
    "sources": (),
    "google_news": ("enabled", "template", "queries"),
}


@dataclass(frozen=True)
class Config:
    """Parsed configuration. Access sections by attribute, keys by dict lookup."""

    path: Path
    raw: dict[str, Any]
    section_hashes: dict[str, str]
    global_hash: str

    def __getitem__(self, section: str) -> Any:
        try:
            return self.raw[section]
        except KeyError as exc:
            raise ConfigError(f"missing config section: {section}") from exc

    def get(self, dotted: str, default: Any = ...) -> Any:
        """Fetch by dotted path, e.g. cfg.get('dedup.near_dup_threshold')."""
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                if default is ...:
                    raise ConfigError(f"missing config key: {dotted}")
                return default
            node = node[part]
        return node

    def version_of(self, section: str) -> str:
        """Version string for a processing stage: declared version + config hash.

        Stored on every derived row so a tag can always be traced back to the exact
        rule set that produced it.
        """
        declared = self.get(f"{section}.version", None)
        if declared is None:
            raise ConfigError(f"section '{section}' has no 'version' key")
        return f"{declared}+{self.section_hashes[section][:12]}"

    @property
    def db_path(self) -> Path:
        return (self.path.parent / self.get("database.path")).resolve()

    @property
    def log_path(self) -> Path:
        return (self.path.parent / self.get("logging.path")).resolve()


def _validate(raw: dict[str, Any], path: Path) -> None:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")

    for section, keys in REQUIRED.items():
        if section not in raw:
            raise ConfigError(f"{path}: missing required section '{section}'")
        node = raw[section]
        if keys and not isinstance(node, dict):
            raise ConfigError(f"{path}: section '{section}' must be a mapping")
        for key in keys:
            if key not in node:
                raise ConfigError(f"{path}: missing required key '{section}.{key}'")

    _validate_cross_section(raw, path)


SYSTEMD_STOP_TIMEOUT_SEC = 90     # TimeoutStopSec in newsfeed.service


def _validate_cross_section(raw: dict[str, Any], path: Path) -> None:
    """Checks that catch a config that parses but cannot be correct."""
    per_host = raw["http"]["per_host"]
    for key in ("default_concurrency", "tier0_concurrency", "min_interval_sec",
                "tier0_min_interval_sec"):
        if key not in per_host:
            raise ConfigError(f"{path}: missing http.per_host.{key}")
    if per_host["tier0_concurrency"] > per_host["default_concurrency"]:
        raise ConfigError(
            f"{path}: http.per_host.tier0_concurrency must not exceed default_concurrency; "
            "Tier 0 hosts are the ones we can least afford to annoy"
        )

    # newsfeed.service has TimeoutStopSec=90. The grace period and the bounded wait for the write
    # lock both happen before the final state save, so together they must leave it room: 75s of
    # grace alone plus a shutdown backup is how every observed stop ended in SIGKILL (L106).
    stop_budget = raw["http"]["shutdown_grace_sec"] + raw["http"]["shutdown_lock_wait_sec"]
    if stop_budget > SYSTEMD_STOP_TIMEOUT_SEC - 15:
        raise ConfigError(
            f"{path}: http.shutdown_grace_sec + shutdown_lock_wait_sec = {stop_budget}s leaves under "
            f"15s of systemd's {SYSTEMD_STOP_TIMEOUT_SEC}s stop timeout for the final state save")

    # Per-host request timeouts. Bounded by the shutdown grace so a slow host's in-flight poll still
    # finishes inside the stop budget above.
    for host, sec in (raw["http"].get("host_timeout_sec") or {}).items():
        if not isinstance(sec, (int, float)) or not 0 < sec <= raw["http"]["shutdown_grace_sec"]:
            raise ConfigError(
                f"{path}: http.host_timeout_sec.{host} = {sec!r} must be a number in "
                f"(0, shutdown_grace_sec={raw['http']['shutdown_grace_sec']}]")
        if "/" in host or ":" in host:
            raise ConfigError(f"{path}: http.host_timeout_sec key {host!r} must be a bare registrable domain, as HostPolicy names hosts")

    # An aggregator credited at feed level makes every outlet it carries one publisher, which
    # inflates corroboration_publishers against the originals (L107).
    for src in raw["sources"] or []:
        attribution = src.get("attribution")
        if attribution not in (None, "item_source"):
            raise ConfigError(f"{path}: sources.{src.get('key')}.attribution = {attribution!r}; "
                              "the only value is item_source")
        rule = src.get("identity")
        if rule is not None:
            from .item_identity import RULES
            if rule not in RULES:
                raise ConfigError(f"{path}: sources.{src.get('key')}.identity = {rule!r}; known "
                                  f"rules: {sorted(RULES)}")
        if "news.google." in str(src.get("feed_url", "")) and attribution != "item_source":
            raise ConfigError(f"{path}: sources.{src.get('key')} is a Google News feed and must "
                              "set attribution: item_source")

    poll = raw["polling"]
    if poll["min_interval_sec"] > poll["max_interval_sec"]:
        raise ConfigError(f"{path}: polling.min_interval_sec exceeds max_interval_sec")
    if poll["tier0_max_interval_sec"] > poll["max_interval_sec"]:
        raise ConfigError(f"{path}: polling.tier0_max_interval_sec exceeds max_interval_sec")

    health = raw["health"]
    if health["degraded_after_failures"] >= health["disabled_after_failures"]:
        raise ConfigError(f"{path}: health.degraded_after_failures must be < disabled_after_failures")

    dedup = raw["dedup"]
    if not 0.0 < dedup["near_dup_threshold"] <= 1.0:
        raise ConfigError(f"{path}: dedup.near_dup_threshold must be in (0, 1]")
    if not isinstance(dedup["minhash_seed"], int):
        raise ConfigError(f"{path}: dedup.minhash_seed must be an int (determinism)")

    ranks = raw["dedup"]["trust_rank"]
    for trust in ("trusted", "document", "inferred", "untrusted"):
        if trust not in ranks:
            raise ConfigError(f"{path}: dedup.trust_rank missing '{trust}'")
    if not (ranks["trusted"] > ranks["document"] > ranks["inferred"] > ranks["untrusted"]):
        raise ConfigError(
            f"{path}: dedup.trust_rank must be strictly ordered "
            "trusted > document > inferred > untrusted"
        )

    link = raw["linkage"]
    thresholds = link["thresholds"]
    for key in ("link", "review_floor"):
        if key not in thresholds:
            raise ConfigError(f"{path}: missing linkage.thresholds.{key}")
    if thresholds["review_floor"] > thresholds["link"]:
        raise ConfigError(f"{path}: linkage.thresholds.review_floor exceeds link threshold")

    # The linkage gate must not reuse the dedup metric. Guard against a future edit
    # that quietly points them at the same knob.
    if "near_dup_threshold" in link or "text_similarity" in link.get("weights", {}):
        raise ConfigError(
            f"{path}: linkage must not reference a text-similarity metric; "
            "event linkage is entity/supergroup/continuity based by design"
        )

    weights = link["weights"]
    for key in ("entity", "anchor", "supergroup", "recency"):
        if key not in weights:
            raise ConfigError(f"{path}: missing linkage.weights.{key}")
    total = sum(float(v) for v in weights.values())
    if abs(total - 1.0) > 1e-6:
        raise ConfigError(f"{path}: linkage.weights must sum to 1.0, got {total}")

    # Correction 2: when one side has no anchors, the anchor weight is redistributed
    # rather than scored as zero. The redistribution must itself sum to 1.0.
    redist = link["anchor_redistribution"]
    r_total = sum(float(v) for v in redist.values())
    if abs(r_total - 1.0) > 1e-6:
        raise ConfigError(f"{path}: linkage.anchor_redistribution must sum to 1.0, got {r_total}")
    for key in redist:
        if key not in weights or key == "anchor":
            raise ConfigError(
                f"{path}: linkage.anchor_redistribution key '{key}' must be a non-anchor weight"
            )

    # Correction 3: every fine-grained event family must roll up to exactly one supergroup,
    # and supergroups may only contain declared families.
    families = set(raw["taxonomy"]["event_families"])
    seen: dict[str, str] = {}
    for group, members in link["supergroups"].items():
        for family in members:
            if family not in families:
                raise ConfigError(
                    f"{path}: linkage.supergroups.{group} references unknown event family '{family}'"
                )
            if family in seen:
                raise ConfigError(
                    f"{path}: event family '{family}' is in two supergroups "
                    f"({seen[family]}, {group}); the gate requires exactly one"
                )
            seen[family] = group
    unmapped = sorted(families - set(seen))
    if unmapped:
        raise ConfigError(f"{path}: event families not mapped to a supergroup: {unmapped}")

    states = set(raw["event_states"]["states"])
    for state in link["early_states"]:
        if state not in states:
            raise ConfigError(f"{path}: linkage.early_states references unknown state '{state}'")

    # The feeds-vs-publishers distinction has now leaked into the scorer once. A config
    # that omits `prominence`, or that lets feed prominence weigh as much as genuine
    # multi-publisher corroboration, reintroduces the same error quietly -- so reject it
    # at load time rather than discovering it in a graded sample again.
    # A kind listed as non-gating must be a kind that exists, or the protection is a no-op
    # that reads as if it were active -- the same failure shape as the `ambiguous` flag that
    # was stored and never read, and as `last_item_at` which was read and never written.
    known_kinds = {"listed_company", "geography", "commodity", "scheme", "other",
                   "regulator", "currency", "ministry", "index", "exchange"}
    unknown = [k for k in link["non_gating_kinds"] if k not in known_kinds]
    if unknown:
        raise ConfigError(
            f"{path}: linkage.non_gating_kinds names kinds that do not exist: {unknown}; "
            f"known kinds are {sorted(known_kinds)}")

    dd = raw["dedup"]
    if float(dd["max_story_span_hours"]) < float(dd["window_hours"]):
        raise ConfigError(
            f"{path}: dedup.max_story_span_hours ({dd['max_story_span_hours']}) is below "
            f"window_hours ({dd['window_hours']}): a story could then be forbidden from "
            "containing a pair the matcher is allowed to link, which is incoherent")

    lt = link["thresholds"]
    if float(lt["link_multi_subject"]) <= float(lt["link"]):
        raise ConfigError(
            f"{path}: linkage.thresholds.link_multi_subject ({lt['link_multi_subject']}) must be "
            f"STRICTER than link ({lt['link']}); a multi-subject story is the case that "
            "over-merges, so an equal or looser bar silently disables the protection")

    iw = raw["importance"]["weights"]
    for name in ("tier", "corroboration", "prominence", "severity", "entity", "freshness"):
        if name not in iw:
            raise ConfigError(f"{path}: importance.weights missing '{name}'")
    if float(iw["prominence"]) >= float(iw["corroboration"]):
        raise ConfigError(
            f"{path}: importance.weights.prominence ({iw['prominence']}) must be well below "
            f"corroboration ({iw['corroboration']}): feeds are a weak prominence signal, "
            "publishers are the real corroboration signal, and they are never equivalent")

    for state in (raw["event_states"].get("vetoes") or {}):
        if state not in states:
            raise ConfigError(
                f"{path}: event_states.vetoes names unknown state '{state}'; a veto on a "
                "state that does not exist is a silent no-op")

    tiers = raw["importance"]["tier_weights"]
    for tier in (0, 1, 2, 3):
        if tier not in tiers:
            raise ConfigError(f"{path}: importance.tier_weights missing tier {tier}")


def load(path: str | os.PathLike[str] = "config.yaml") -> Config:
    """Load and validate config.yaml."""
    cfg_path = Path(path).resolve()
    if not cfg_path.exists():
        raise ConfigError(f"config not found: {cfg_path}")

    with cfg_path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)

    _validate(raw, cfg_path)

    section_hashes = {name: stable_hash(raw[name]) for name in raw}
    return Config(
        path=cfg_path,
        raw=raw,
        section_hashes=section_hashes,
        global_hash=stable_hash(raw),
    )


def supergroup_of(cfg: Config) -> dict[str, str]:
    """family -> supergroup lookup, used by the event linkage gate (correction 3)."""
    mapping: dict[str, str] = {}
    for group, members in cfg.get("linkage.supergroups").items():
        for family in members:
            mapping[family] = group
    return mapping
