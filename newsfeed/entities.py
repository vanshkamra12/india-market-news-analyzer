"""Deterministic entity matching.

Two jobs, both of which the Step 4 near-miss analysis showed text similarity alone cannot
do:

  1. Separate "Priority Jewels IPO allotment" from "ESDS Software IPO allotment". Those
     score 0.43 against each other on templated language and are different stories; the
     only discriminator is the company name.
  2. Provide the gate for EVENT linkage in step 7, which requires at least one shared
     SPECIFIC entity before two stories may be linked.

Matching is exact-alias, case-insensitive, over normalised text. No fuzzy matching and no
model: a fuzzy company match is precisely the kind of confident-but-wrong link this
architecture treats as unrecoverable.

Ambiguity is handled by requiring corroboration rather than by dropping aliases. "Power"
alone never identifies Tata Power, but "Power" in an article that also says "Tata Power"
does -- so an ambiguous alias only counts when a specific alias for the same entity is
also present.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass

from . import normalize
from .db import utcnow
from .determinism import round_float


@dataclass(frozen=True)
class EntityHit:
    entity_id: int
    alias: str
    method: str           # specific | corroborated_ambiguous | symbol
    confidence: float


class EntityMatcher:
    def __init__(self, cfg, conn: sqlite3.Connection) -> None:
        self.cfg = cfg
        self.version = cfg.version_of("taxonomy")
        self.min_len = int(cfg.get("entities.min_alias_length"))
        self.ambiguous = {a.lower() for a in cfg.get("entities.ambiguous_aliases")}

        # alias -> set of entity ids. A alias mapping to several entities is itself
        # ambiguous, regardless of the configured list.
        self.by_alias: dict[str, set[int]] = defaultdict(set)
        self.entity_kind: dict[int, str] = {}
        # Ambiguity decided at refresh time and stored per alias: blocklisted, an ordinary
        # English word, or owned by more than one company. Reading the stored flag here is
        # what makes the dictionary-derived collision list actually take effect.
        self.flagged_ambiguous: set[str] = set()
        for row in conn.execute(
            "SELECT ea.alias_norm, ea.entity_id, ea.ambiguous, e.kind "
            "FROM entity_aliases ea JOIN entities e ON e.id = ea.entity_id "
            "WHERE e.active = 1 ORDER BY ea.alias_norm, ea.entity_id"
        ):
            alias = row["alias_norm"]
            if len(alias) < self.min_len:
                continue
            self.by_alias[alias].add(row["entity_id"])
            self.entity_kind[row["entity_id"]] = row["kind"]
            if row["ambiguous"]:
                self.flagged_ambiguous.add(alias)

        # First token -> aliases starting with it, so matching is a scan not a full sweep.
        self.by_head: dict[str, list[tuple[str, tuple[str, ...]]]] = defaultdict(list)
        for alias in sorted(self.by_alias):
            parts = tuple(alias.split())
            if parts:
                self.by_head[parts[0]].append((alias, parts))

    def _is_ambiguous(self, alias: str) -> bool:
        return (alias in self.flagged_ambiguous
                or alias in self.ambiguous
                or len(self.by_alias.get(alias, ())) > 1)

    def match(self, title: str, summary: str | None = None,
              body: str | None = None) -> list[EntityHit]:
        text = normalize.normalize_text(" ".join(filter(None, (title, summary, body))))
        tokens = text.split()
        if not tokens:
            return []

        # Collect every alias match with its token span, then keep only the longest
        # match over any given span. Without this, "Bank of India" matches inside
        # "Reserve Bank of India" and every RBI article is attributed to Bank of India
        # as well -- a wrong entity link, which is the expensive error here.
        spans: list[tuple[int, int, str, bool]] = []
        for index, token in enumerate(tokens):
            for alias, parts in self.by_head.get(token, ()):
                end = index + len(parts)
                if tuple(tokens[index:end]) == parts:
                    spans.append((index, end, alias, not self._is_ambiguous(alias)))
        # Longest first; ties broken deterministically by position then alias.
        spans.sort(key=lambda s: (-(s[1] - s[0]), s[0], s[2]))

        claimed: set[int] = set()
        found: dict[int, tuple[str, bool]] = {}
        for start, end, alias, specific in spans:
            positions = set(range(start, end))
            if positions & claimed:
                continue                       # covered by a longer alias already
            claimed |= positions
            for entity_id in sorted(self.by_alias[alias]):
                previous = found.get(entity_id)
                if previous is None or (specific and not previous[1]):
                    found[entity_id] = (alias, specific)

        hits: list[EntityHit] = []
        for entity_id, (alias, specific) in sorted(found.items()):
            if specific:
                hits.append(EntityHit(entity_id, alias, "specific", 1.0))
            else:
                # Ambiguous alias with no specific corroboration for the same entity is
                # dropped rather than recorded at low confidence: a wrong entity link is
                # the expensive error.
                continue
        return hits

    def store(self, conn: sqlite3.Connection, article_id: int, hits: list[EntityHit]) -> None:
        conn.executemany(
            "INSERT OR REPLACE INTO article_entities(article_id,entity_id,match_method,"
            "match_text,confidence,tagger_version) VALUES (?,?,?,?,?,?)",
            [(article_id, h.entity_id, h.method, h.alias, h.confidence, self.version)
             for h in hits],
        )


def seed(conn: sqlite3.Connection, cfg) -> int:
    """Load the hand-written non-listed entities: regulators, ministries, indices.

    These matter for event linkage regardless of whether NSE's equity list is reachable,
    so they are kept in config rather than depending on an external fetch.
    """
    written = 0
    for kind, members in sorted(cfg.get("entities.seed").items()):
        for name, aliases in sorted(members.items()):
            row = conn.execute("SELECT id FROM entities WHERE kind=? AND name=?",
                               (kind, name)).fetchone()
            # entity_type says which populated universe a row came from, and therefore
            # how the linkage gate may use it; kind says what it is.
            etype = {"regulator": "institution", "ministry": "institution",
                     "exchange": "institution"}.get(kind, kind)
            entity_id = row["id"] if row else conn.execute(
                "INSERT INTO entities(kind,name,active,source,entity_type,updated_at) "
                "VALUES (?,?,1,?,?,?)",
                (kind, name, "config", etype, utcnow())).lastrowid
            conn.execute("UPDATE entities SET entity_type=? WHERE id=? AND entity_type IS NULL",
                         (etype, entity_id))
            for alias in sorted({name, *aliases}):
                alias_norm = normalize.normalize_text(alias)
                if not alias_norm:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO entity_aliases(entity_id,alias,alias_norm,ambiguous) "
                    "VALUES (?,?,?,?)",
                    (entity_id, alias, alias_norm,
                     1 if alias_norm in {a.lower() for a in cfg.get("entities.ambiguous_aliases")} else 0))
                written += 1
    return written


_STOPWORDS_IN_NAME = {"of", "and", "the", "&", "for", "in", "on"}

# Words that appear immediately before "IPO" in a headline but are never part of the
# company's name. Drawn from real headlines: "IPO GMP Today Live Updates: Lumino
# Industries IPO GMP jumps 74%" must yield "Lumino Industries", not the whole prefix.
_IPO_NOISE = {
    "ipo", "gmp", "today", "live", "updates", "update", "day", "latest", "check", "the",
    "new", "upcoming", "mainboard", "sme", "anchor", "grey", "market", "premium", "issue",
    "subscription", "allotment", "listing", "date", "price", "band", "review", "open",
    "opens", "closes", "status", "size", "news", "week", "this", "next", "big", "all",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct", "nov",
    "dec", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
}
# The trigger words an IPO-stage company name can sit in front of.
_IPO_TRIGGERS = ("IPO", "listing", "allotment", "GMP")
_NAME_CONNECTORS = {"of", "and", "the", "&"}
_IPO_TOKEN = re.compile(r"^[A-Z][A-Za-z0-9&.\-]*$")


def generate_aliases(symbol: str, legal_name: str, cfg) -> set[str]:
    """Deterministic aliases for one listed company.

    Rules derived by studying the live 2,571-row NSE equity list against an English
    dictionary. The load-bearing constraint is the initialism floor: two-letter
    initialisms are structurally unusable -- 339 of them are shared by two or more
    companies, and "AI" alone matches 27.
    """
    aliases = {symbol}
    suffixes = {x.lower() for x in cfg.get("entities.legal_suffixes")}

    words = legal_name.replace("-", " ").split()
    while words and words[-1].lower().strip(".,") in suffixes:
        words.pop()
    if not words:
        return aliases
    core = " ".join(words)
    aliases.add(core)

    letters = [w[0] for w in words if w.lower() not in _STOPWORDS_IN_NAME]
    initialism = "".join(letters).upper()
    if len(initialism) >= int(cfg.get("entities.min_initialism_length")):
        aliases.add(initialism)

    generic = {g.lower() for g in cfg.get("entities.generic_head_words")}
    if len(words[0]) >= 4 and words[0].lower() not in generic:
        aliases.add(words[0])
    if len(words) >= 2:
        aliases.add(f"{words[0]} {words[1]}")

    aliases.update(cfg.get("entities.manual_aliases").get(symbol, []))
    return {a for a in aliases if a and a.strip()}


def refresh_from_nse(conn: sqlite3.Connection, cfg, csv_text: str) -> dict:
    """Rebuild the listed-company entities from NSE's published equity list."""
    import csv as _csv
    import io

    keep_series = {s.upper() for s in cfg.get("entities.series_filter")}
    blocklist = ({a.lower() for a in cfg.get("entities.ambiguous_aliases")}
                 | {a.lower() for a in cfg.get("entities.english_collisions")}
                 | {a.lower() for a in cfg.get("entities.generic_head_words")})
    min_len = int(cfg.get("entities.min_alias_length"))

    rows = list(_csv.DictReader(io.StringIO(csv_text)))
    # NSE's header has stray spaces after commas; normalise the keys once.
    rows = [{k.strip().upper(): (v or "").strip() for k, v in r.items() if k} for r in rows]

    companies, alias_owners = [], defaultdict(set)
    for row in rows:
        if keep_series and row.get("SERIES", "").upper() not in keep_series:
            continue
        symbol, name = row.get("SYMBOL", ""), row.get("NAME OF COMPANY", "")
        if not symbol or not name:
            continue
        aliases = generate_aliases(symbol, name, cfg)
        companies.append((symbol, name, row.get("ISIN NUMBER"), row.get("SERIES"), aliases))
        for alias in aliases:
            norm = normalize.normalize_text(alias)
            if len(norm) >= min_len:
                alias_owners[norm].add(symbol)

    written = ambiguous_count = 0
    for symbol, name, isin, series, aliases in sorted(companies):
        # The equity list contains a few distinct symbols sharing one legal name, so
        # look the entity up by symbol OR name and attach the extra symbol as an alias
        # rather than failing on the (kind, name) uniqueness constraint.
        existing = conn.execute(
            "SELECT id FROM entities WHERE kind='listed_company' AND (symbol=? OR name=?)",
            (symbol, name)).fetchone()
        if existing:
            entity_id = existing["id"]
            conn.execute("UPDATE entities SET name=?, isin=?, series=?, active=1, "
                         "source=?, updated_at=? WHERE id=?",
                         (name, isin, series, "nse_equity_list", utcnow(), entity_id))
        else:
            entity_id = conn.execute(
                "INSERT INTO entities(kind,symbol,name,isin,series,active,source,updated_at) "
                "VALUES ('listed_company',?,?,?,?,1,?,?)",
                (symbol, name, isin, series, "nse_equity_list", utcnow())).lastrowid
        for alias in sorted(aliases):
            norm = normalize.normalize_text(alias)
            if len(norm) < min_len:
                continue
            # Ambiguous if blocklisted, or owned by more than one company.
            is_ambiguous = norm in blocklist or len(alias_owners[norm]) > 1
            ambiguous_count += int(is_ambiguous)
            conn.execute(
                "INSERT OR IGNORE INTO entity_aliases(entity_id,alias,alias_norm,ambiguous) "
                "VALUES (?,?,?,?)", (entity_id, alias, norm, 1 if is_ambiguous else 0))
            written += 1
    return {"companies": len(companies), "aliases_written": written,
            "aliases_ambiguous": ambiguous_count,
            "distinct_alias_strings": len(alias_owners)}


def extract_ipo_stage_name(title: str, min_len: int = 4) -> tuple[str, str] | None:
    """Pull the company name out of an IPO headline.

    An IPO-stage company is by definition absent from the NSE equity list -- it has not
    listed yet -- and IPO headlines were 19% of the near-miss table. The extracted name
    does not need to be a real listed entity. It only needs to be a consistent token that
    distinguishes Priority Jewels from ESDS Software, which is exactly what text
    similarity fails to do on templated IPO copy.

    Returns (display_name, trigger) or None.
    """
    if not title:
        return None
    # Split on punctuation so a name cannot be assembled across a colon or dash.
    for segment in re.split(r"[:|\u2014\u2013,;()\[\]]", title):
        tokens = segment.split()
        for index, token in enumerate(tokens):
            bare = token.strip(".,;:'\u2019")
            if bare not in _IPO_TRIGGERS:
                continue
            # Walk backwards over tokens that look like parts of a proper name.
            # Lowercase connectors are carried through so "Rays of Belief" survives
            # instead of truncating to "Belief" at the "of", but a name may not begin
            # or end with one.
            parts: list[str] = []
            for previous in reversed(tokens[:index]):
                candidate = previous.strip(".,;:'\u2019")
                if candidate.lower() in _NAME_CONNECTORS and parts:
                    parts.append(candidate)
                    continue
                if not _IPO_TOKEN.match(candidate) or candidate.lower() in _IPO_NOISE:
                    break
                parts.append(candidate)
                if len([x for x in parts if x.lower() not in _NAME_CONNECTORS]) >= 4:
                    break
            while parts and parts[0].lower() in _NAME_CONNECTORS:
                parts.pop(0)
            while parts and parts[-1].lower() in _NAME_CONNECTORS:
                parts.pop()
            if not parts:
                continue
            name = " ".join(reversed(parts))
            if len(name) >= min_len and any(ch.isalpha() for ch in name):
                return name, bare
    return None


def refresh_ipo_stage(conn: sqlite3.Connection, cfg) -> dict:
    """Scan stored headlines for IPO-stage company names and register them as entities."""
    version = cfg.version_of("taxonomy")
    blocked = ({a.lower() for a in cfg.get("entities.ambiguous_aliases")}
               | {a.lower() for a in cfg.get("entities.english_collisions")}
               | {a.lower() for a in cfg.get("entities.generic_head_words")})
    seen: dict[str, tuple[str, str, int]] = {}
    for row in conn.execute(
        "SELECT title_raw FROM articles WHERE revision_of IS NULL ORDER BY id"
    ):
        found = extract_ipo_stage_name(row["title_raw"])
        if not found:
            continue
        display, trigger = found
        norm = normalize.normalize_text(display)
        if len(norm) < int(cfg.get("entities.min_alias_length")):
            continue
        # A single generic word is not a company name. Reuse the same blocklists the
        # equity aliases are judged against, so "India IPO" cannot become an entity.
        if norm in blocked:
            continue
        if norm in seen:
            seen[norm] = (seen[norm][0], seen[norm][1], seen[norm][2] + 1)
        else:
            seen[norm] = (display, trigger, 1)

    # A name seen only once is as likely to be an extraction artefact as a real IPO.
    min_occurrences = int(cfg.get("entities.ipo_min_occurrences"))
    written = 0
    for norm, (display, trigger, count) in sorted(seen.items()):
        conn.execute(
            "INSERT INTO ipo_stage_names(name_norm,name_display,pattern,occurrences,"
            "first_seen_at,extractor_version) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(name_norm) DO UPDATE SET occurrences=excluded.occurrences",
            (norm, display, trigger, count, utcnow(), version))
        if count < min_occurrences:
            continue
        # If this name already resolves to an entity -- typically the same company
        # already present in the NSE list -- do NOT create a second one. Registering the
        # duplicate makes the alias map to two entity ids, which the matcher correctly
        # reads as ambiguous and then drops, silently killing BOTH. Observed with "ESDS
        # Software Solution", which is both an IPO headline and an NSE listing.
        collision = conn.execute(
            "SELECT ea.entity_id FROM entity_aliases ea JOIN entities e ON e.id=ea.entity_id "
            "WHERE ea.alias_norm=? AND e.entity_type <> 'ipo_stage' LIMIT 1", (norm,)
        ).fetchone()
        if collision:
            continue

        existing = conn.execute(
            "SELECT id FROM entities WHERE kind='other' AND name=?", (display,)).fetchone()
        entity_id = existing["id"] if existing else conn.execute(
            "INSERT INTO entities(kind,name,active,source,entity_type,updated_at) "
            "VALUES ('other',?,1,'ipo_headline','ipo_stage',?)",
            (display, utcnow())).lastrowid
        conn.execute(
            "INSERT OR IGNORE INTO entity_aliases(entity_id,alias,alias_norm,ambiguous) "
            "VALUES (?,?,?,0)", (entity_id, display, norm))
        written += 1
    return {"names_extracted": len(seen), "registered_as_entities": written,
            "min_occurrences": min_occurrences}


def flag_common_aliases(conn: sqlite3.Connection, cfg) -> dict:
    """Mark over-common single-word EQUITY aliases as ambiguous, measured on the corpus.

    A dictionary check cannot catch everything: "metro" is absent from the system wordlist
    but appears in "metro cities", where it matched Metro Brands Limited. Measuring how
    often an alias actually occurs is a self-maintaining check that needs no wordlist.

    Two constraints learned by getting this wrong once:
      * Count WHOLE TOKENS, not substrings. Counting substrings made "ine" look like it
        appeared in 433 articles because of "line", "nine" and "engine".
      * Apply it only to rule-GENERATED equity aliases. Curated commodity and geography
        aliases are supposed to be common -- flagging "gold" because gold is discussed
        often defeats the purpose of having a gold entity.
    """
    limit = float(cfg.get("entities.max_alias_document_frequency"))
    # Counted over the same text the matcher reads, body included. Counting only
    # title+summary would understate how common an alias is in the documents where it
    # can actually match, and let a genuinely common word stay "specific".
    rows = conn.execute(
        "SELECT a.title_raw, a.summary_raw, b.body_text FROM articles a "
        "LEFT JOIN article_body_text b ON b.article_id = a.id "
        "WHERE a.revision_of IS NULL").fetchall()
    total = len(rows) or 1
    ceiling = max(2, int(total * limit))

    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        tokens = set(normalize.normalize_text(
            f"{row['title_raw']} {row['summary_raw'] or ''} {row['body_text'] or ''}").split())
        for token in tokens:
            counts[token] += 1

    flagged = []
    for row in conn.execute(
        "SELECT DISTINCT ea.alias_norm FROM entity_aliases ea "
        "JOIN entities e ON e.id = ea.entity_id "
        "WHERE ea.ambiguous = 0 AND instr(ea.alias_norm, ' ') = 0 "
        "AND e.entity_type = 'equity' ORDER BY ea.alias_norm"
    ).fetchall():
        alias = row["alias_norm"]
        hits = counts.get(alias, 0)
        if hits > ceiling:
            conn.execute(
                "UPDATE entity_aliases SET ambiguous=1 WHERE alias_norm=? AND entity_id IN "
                "(SELECT id FROM entities WHERE entity_type='equity')", (alias,))
            flagged.append((alias, hits))
    flagged.sort(key=lambda x: -x[1])
    return {"corpus_articles": total, "ceiling": ceiling,
            "flagged": len(flagged), "top": flagged[:10]}


def load_nse_sectors(conn: sqlite3.Connection, cfg, industry_csv: str,
                     bank_csvs: list[str]) -> dict:
    """Attach NSE's own industry classification to listed-company entities.

    NSE lumps banks, NBFCs and insurers into one "Financial Services" bucket that this
    taxonomy distinguishes, so bank-index membership is used to split it. Industries with
    no unambiguous mapping are left unset rather than guessed -- an unmapped company
    simply contributes no company-derived sector tag.
    """
    import csv as _csv
    import io

    banks: set[str] = set()
    for text in bank_csvs:
        for row in _csv.DictReader(io.StringIO(text)):
            sym = (row.get("Symbol") or "").strip()
            if sym:
                banks.add(sym)

    mapping = cfg.get("entities.nse_industry_map")
    matched = unmapped = 0
    unmapped_industries: dict[str, int] = defaultdict(int)
    for row in _csv.DictReader(io.StringIO(industry_csv)):
        symbol = (row.get("Symbol") or "").strip()
        industry = (row.get("Industry") or "").strip()
        if not symbol:
            continue
        sector = mapping.get(industry)
        if industry == "Financial Services":
            # Bank-index membership alone is too narrow: the Nifty Bank index holds ~14
            # names while dozens of banks are listed, so RBL Bank, Bandhan Bank, City
            # Union Bank and Equitas SFB were all being classified nbfc. A company whose
            # legal name contains "Bank" is a bank; that is deterministic and covers the
            # long tail. LIC Housing Finance correctly stays nbfc under the same rule.
            name = (row.get("Company Name") or "")
            is_bank = symbol in banks or re.search(r"\bBank\b", name, re.I) is not None
            sector = "banking" if is_bank else "nbfc"
        if sector is None:
            unmapped += 1
            unmapped_industries[industry] += 1
        conn.execute(
            "UPDATE entities SET sector=?, nse_industry=?, updated_at=? "
            "WHERE kind='listed_company' AND symbol=?",
            (sector, industry, utcnow(), symbol))
        matched += 1

    have = conn.execute(
        "SELECT COUNT(*) FROM entities WHERE sector IS NOT NULL").fetchone()[0]
    return {"rows": matched, "unmapped_industry_rows": unmapped,
            "entities_with_sector": have,
            "unmapped_industries": dict(sorted(unmapped_industries.items(),
                                               key=lambda kv: -kv[1])[:8])}


def recompute_idf(conn: sqlite3.Connection, version: str) -> int:
    """Entity specificity: an entity naming half the corpus cannot gate a link.

    Stored on entities.idf so the linkage gate in step 7 can apply entity_idf_floor
    without recomputing, and so 'Nifty' is visibly generic rather than implicitly so.
    """
    total = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE revision_of IS NULL").fetchone()[0] or 1
    updated = 0
    for row in conn.execute(
        "SELECT entity_id, COUNT(DISTINCT article_id) df FROM article_entities "
        "WHERE tagger_version=? GROUP BY entity_id", (version,)
    ).fetchall():
        idf = round_float(math.log((total + 1) / (row["df"] + 1)) + 1.0)
        conn.execute("UPDATE entities SET idf=?, updated_at=? WHERE id=?",
                     (idf, utcnow(), row["entity_id"]))
        updated += 1
    return updated


def reprocess(conn: sqlite3.Connection, cfg) -> dict:
    """Match every article against the entity table. Stored text only, no network."""
    matcher = EntityMatcher(cfg, conn)
    if not matcher.by_alias:
        return {"error": "entity table is empty; run `newsfeed entities refresh` first",
                "aliases": 0}
    extractor = cfg.get("documents.extractor_version")
    matched = total = 0
    for row in conn.execute(
        "SELECT a.id, a.title_raw, a.summary_raw, b.body_text FROM articles a "
        "LEFT JOIN article_body_text b ON b.article_id=a.id AND b.extractor_version=? "
        "WHERE a.revision_of IS NULL ORDER BY a.id", (extractor,)
    ).fetchall():
        hits = matcher.match(row["title_raw"], row["summary_raw"], row["body_text"])
        if hits:
            matcher.store(conn, row["id"], hits)
            matched += 1
            total += len(hits)
    idf_rows = recompute_idf(conn, matcher.version)
    return {"tagger_version": matcher.version, "aliases": len(matcher.by_alias),
            "articles_matched": matched, "entity_links": total, "idf_updated": idf_rows}
