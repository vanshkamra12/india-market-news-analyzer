"""Blind precision grade of v2 qualification.

    python -m eventstudy.v2_grade sample <candidates.json> <outdir> [--per-family N]
    python -m eventstudy.v2_grade score  <outdir> <labels.json> [--sample A|B]

`sample` draws two DISJOINT stratified samples, A (graded now) and B (holdout, graded only after the
rules are frozen, so the reported precision is not measured on the sample the rules were tuned
against). The grader packets carry article text only: no family, no index, no arm, no event id.
The key mapping opaque ids back to the rule's output is a separate file the grader never sees.

The grader gives its own type, family and sector. "misclassified" is computed here, afterwards:
a real event whose grader family differs from the rule's family.
"""
from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

SEED = 20261103
TYPES = ("real_event", "commentary", "market_report", "other")
FAMILY_CHOICES = ("policy", "regulatory", "trade", "commodity", "geopolitical", "none_of_these")
# What the grader may name as the sector index, by plain description, so the rule's index names
# are not handed over as the expected answer format any more than any other option is.
SECTOR_CHOICES = ("Bank", "Financial Services", "IT", "Pharma", "Auto", "FMCG", "Metal", "Realty",
                  "Oil & Gas", "Energy", "Media", "Infrastructure", "India Defence", "Chemicals",
                  "Cement", "Telecommunications", "Capital Goods", "Transportation & Logistics",
                  "several sectors", "no specific sector")


def sample(cands_path: str, outdir: str, per_family: int) -> None:
    cands = json.loads(Path(cands_path).read_text())
    by_fam = defaultdict(list)
    for c in cands:
        by_fam[c["family"]].append(c)
    rng = random.Random(SEED)
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    for name in ("A", "B"):
        (out / name).mkdir(exist_ok=True)
    key: dict = {"A": {}, "B": {}}
    packets: dict = {"A": [], "B": []}
    ids = list(range(1, 10_000))
    rng.shuffle(ids)
    k = 0
    for fam in sorted(by_fam):
        pool = sorted(by_fam[fam], key=lambda c: c["event_id"])
        rng.shuffle(pool)
        take_a = pool[:per_family]
        take_b = pool[per_family:2 * per_family]
        for name, take in (("A", take_a), ("B", take_b)):
            for c in take:
                oid = f"item-{ids[k]:04d}"
                k += 1
                key[name][oid] = {"event_id": c["event_id"], "family": c["family"],
                                  "index": c["index"], "arms": c["arms"]}
                packets[name].append({"id": oid, "articles": [
                    {"source": a["source"], "title": a["title"], "summary": a["summary"]}
                    for a in c["articles"]]})
    for name in ("A", "B"):
        rng.shuffle(packets[name])
        (out / name / "packets.json").write_text(json.dumps(packets[name], ensure_ascii=False, indent=1))
        (out / name / "KEY_do_not_show_grader.json").write_text(json.dumps(key[name], indent=1))
        print(f"sample {name}: {len(packets[name])} items",
              dict(Counter(v["family"] for v in key[name].values())))


def score(outdir: str, labels_path: str, which: str) -> None:
    key = json.loads((Path(outdir) / which / "KEY_do_not_show_grader.json").read_text())
    labels = {r["id"]: r for r in json.loads(Path(labels_path).read_text())}
    missing = set(key) - set(labels)
    if missing:
        print(f"!! {len(missing)} items unlabelled")
    rows = defaultdict(Counter)
    sector_ok = defaultdict(Counter)
    for oid, k in key.items():
        lab = labels.get(oid)
        if not lab:
            continue
        for arm in ("all",) + tuple(k["arms"]):
            cell = (arm, k["family"])
            if lab["type"] != "real_event":
                rows[cell][lab["type"]] += 1
            elif lab["family"] != k["family"]:
                rows[cell]["misclassified"] += 1
            else:
                rows[cell]["correct"] += 1
                hit = lab["sector"] == k["index"].removeprefix("Nifty ")
                sector_ok[cell]["sector_match" if hit else "sector_differs"] += 1
    for (arm, fam), c in sorted(rows.items()):
        n = sum(c.values())
        print(f"{arm:14s} {fam:13s} n={n:3d} precision={c['correct'] / n:5.1%}  {dict(c)}  "
              f"sector among correct: {dict(sector_ok[(arm, fam)])}")


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample"); s.add_argument("cands"); s.add_argument("outdir")
    s.add_argument("--per-family", type=int, default=30)
    g = sub.add_parser("score"); g.add_argument("outdir"); g.add_argument("labels")
    g.add_argument("--sample", default="A", choices=["A", "B"])
    a = ap.parse_args()
    if a.cmd == "sample":
        sample(a.cands, a.outdir, a.per_family)
    else:
        score(a.outdir, a.labels, a.sample)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
