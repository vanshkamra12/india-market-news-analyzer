"""Near-duplicate similarity metrics for the STORY layer.

Two implementations behind one interface, selected in config.

MinHash Jaccard over word 3-grams was the first choice and is empirically wrong for this
corpus. Headlines are 8-15 tokens, so a 3-gram shingle set holds 6-13 elements and two
paraphrases of the same headline share almost none of them. Measured on 235 real
articles: two outlets covering the same IPO scored 0.305, while two genuinely different
RBI circulars -- boilerplate identical, differing only in the words "Urban" and "Rural"
-- scored 0.786. No threshold separates those, so the metric is at fault, not its
tuning.

TF-IDF cosine fixes exactly that failure. It down-weights the boilerplate that makes
unrelated regulatory notices look alike, and up-weights the rare tokens ("Urban",
"Priority Jewels", "23%") that actually carry identity.

Determinism: IDF is computed from the stored corpus in sorted order and its fingerprint
is recorded with each run, so a reprocess over the same articles reproduces the same
scores. A changed corpus produces a changed fingerprint rather than silent drift.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass

from datasketch import MinHash

from . import normalize
from .determinism import round_float, stable_hash


@dataclass
class Scored:
    similarity: float
    title_component: float
    full_component: float


class MinHashMetric:
    """Jaccard over word n-gram shingles. Kept for comparison and reproducibility."""

    name = "minhash_jaccard"

    def __init__(self, cfg) -> None:
        self.perms = int(cfg.get("dedup.minhash_permutations"))
        self.seed = int(cfg.get("dedup.minhash_seed"))
        self.n = int(cfg.get("dedup.shingle_size"))
        self.title_weight = float(cfg.get("dedup.title_weight"))
        self.stopwords = frozenset(cfg.get("dedup.stopwords"))

    def fit(self, corpus) -> None:                    # no corpus statistics needed
        self.fingerprint = "minhash"

    def _shingles(self, text: str) -> list[str]:
        toks = normalize.tokens(text, self.stopwords)
        if not toks:
            return []
        if len(toks) < self.n:
            return sorted({" ".join(toks)})
        return sorted({" ".join(toks[i:i + self.n]) for i in range(len(toks) - self.n + 1)})

    def _sign(self, text: str) -> MinHash:
        m = MinHash(num_perm=self.perms, seed=self.seed)
        for sh in self._shingles(text):
            m.update(sh.encode("utf-8"))
        return m

    def vectorise(self, title: str, summary: str | None):
        return (self._sign(title), self._sign(f"{title} {summary or ''}".strip()))

    def score(self, a, b) -> Scored:
        tj = a[0].jaccard(b[0])
        fj = a[1].jaccard(b[1])
        combined = (self.title_weight * tj + fj) / (self.title_weight + 1.0)
        return Scored(round_float(combined), round_float(tj), round_float(fj))

    def index_terms(self, vec) -> list[str]:
        return []                                     # LSH is handled by the caller


class TfIdfCosineMetric:
    """TF-IDF weighted cosine over unigrams, title tokens up-weighted."""

    name = "tfidf_cosine"

    def __init__(self, cfg) -> None:
        self.title_weight = float(cfg.get("dedup.title_weight"))
        self.stopwords = frozenset(cfg.get("dedup.stopwords"))
        self.min_token_len = int(cfg.get("dedup.min_token_length"))
        self.index_top_k = int(cfg.get("dedup.index_top_terms"))
        self.idf: dict[str, float] = {}
        self.n_docs = 0
        self.fingerprint = "unfitted"

    def _terms(self, title: str, summary: str | None) -> Counter:
        """Weighted term counts. Title tokens count for more: summaries are frequently
        truncated, boilerplate, or missing entirely."""
        counts: Counter = Counter()
        for tok in normalize.tokens(title, self.stopwords):
            if len(tok) >= self.min_token_len:
                counts[tok] += self.title_weight
        for tok in normalize.tokens(summary or "", self.stopwords):
            if len(tok) >= self.min_token_len:
                counts[tok] += 1.0
        return counts

    def fit(self, corpus) -> None:
        """corpus: iterable of (title, summary). Sorted iteration keeps IDF stable."""
        df: Counter = Counter()
        n = 0
        for title, summary in corpus:
            n += 1
            for term in sorted(set(self._terms(title, summary))):
                df[term] += 1
        self.n_docs = n
        # Smoothed IDF. A term in every document contributes almost nothing, which is
        # precisely what makes "reserve bank of india" stop dominating.
        self.idf = {
            term: round_float(math.log((n + 1) / (count + 1)) + 1.0)
            for term, count in sorted(df.items())
        }
        self.fingerprint = stable_hash({"n": n, "idf": self.idf})[:16]

    def vectorise(self, title: str, summary: str | None) -> dict[str, float]:
        counts = self._terms(title, summary)
        # Unseen terms get the maximum idf: a token absent from the corpus is maximally
        # discriminative, not worthless.
        default = math.log(self.n_docs + 1) + 1.0 if self.n_docs else 1.0
        vec = {t: c * self.idf.get(t, default) for t, c in counts.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in sorted(vec.items())}

    def score(self, a: dict[str, float], b: dict[str, float]) -> Scored:
        if len(a) > len(b):
            a, b = b, a
        cos = sum(w * b[t] for t, w in a.items() if t in b)
        return Scored(round_float(cos), round_float(cos), round_float(cos))

    def index_terms(self, vec: dict[str, float]) -> list[str]:
        """Highest-weight terms, used as inverted-index keys for candidate retrieval."""
        return [t for t, _ in sorted(vec.items(), key=lambda kv: (-kv[1], kv[0]))[: self.index_top_k]]


def save_snapshot(conn, metric, cfg, label: str) -> int:
    """Persist the fitted IDF so scores stay reproducible as the corpus grows.

    Without this, every score is computed against whatever the corpus happened to be
    that day: the same pair of headlines scored 0.575 against 6 documents and 0.660
    against 155. A stored similarity is only interpretable alongside the snapshot that
    produced it, so every score records its snapshot id.
    """
    from .db import utcnow

    snapshot_id = conn.execute(
        "INSERT INTO idf_snapshots(label,fingerprint,n_docs,n_terms,metric,config_hash,"
        "created_at,active) VALUES (?,?,?,?,?,?,?,0)",
        (label, getattr(metric, "fingerprint", "-"), getattr(metric, "n_docs", 0),
         len(getattr(metric, "idf", {})), metric.name,
         cfg.section_hashes.get("dedup", ""), utcnow()),
    ).lastrowid
    conn.executemany(
        "INSERT INTO idf_terms(snapshot_id,term,idf) VALUES (?,?,?)",
        [(snapshot_id, term, value) for term, value in sorted(getattr(metric, "idf", {}).items())],
    )
    conn.execute("UPDATE idf_snapshots SET active=0")
    conn.execute("UPDATE idf_snapshots SET active=1 WHERE id=?", (snapshot_id,))
    return snapshot_id


def load_snapshot(conn, metric, snapshot_id: int) -> bool:
    """Restore a pinned IDF instead of refitting. Returns False if it does not exist."""
    row = conn.execute("SELECT * FROM idf_snapshots WHERE id=?", (snapshot_id,)).fetchone()
    if row is None:
        return False
    metric.idf = {r["term"]: r["idf"] for r in conn.execute(
        "SELECT term, idf FROM idf_terms WHERE snapshot_id=? ORDER BY term", (snapshot_id,))}
    metric.n_docs = row["n_docs"]
    metric.fingerprint = row["fingerprint"]
    return True


def active_snapshot(conn) -> int | None:
    row = conn.execute("SELECT id FROM idf_snapshots WHERE active=1").fetchone()
    return row["id"] if row else None


def build(cfg):
    name = cfg.get("dedup.metric")
    if name == "tfidf_cosine":
        return TfIdfCosineMetric(cfg)
    if name == "minhash_jaccard":
        return MinHashMetric(cfg)
    raise ValueError(f"unknown dedup.metric: {name!r}")
