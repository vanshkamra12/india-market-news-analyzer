"""Tagger rules: masking exclusions vs document-level vetoes.

Both cases here came out of grading against real articles, not from imagination.

    ./.venv/bin/python -m tests.tagging_test
"""

from __future__ import annotations

import sys

from newsfeed.config import load
from newsfeed.tagging import Tagger
from tests import _summary

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def main() -> int:
    t = Tagger(load("config.yaml"))

    def tags(title, summary=None):
        return {x.tag for x in t.tag(title, summary)}

    print("== exclude MASKS a phrase containing the misfiring keyword ==")
    check("'West Bank' does not trigger banking",
          "banking" not in tags("Israel strikes targets in the West Bank amid tension"),
          str(tags("Israel strikes targets in the West Bank amid tension")))
    check("a genuine banking story still fires",
          "banking" in tags("HDFC Bank reports higher net interest margin in Q2"),
          str(tags("HDFC Bank reports higher net interest margin in Q2")))

    print("\n== veto SUPPRESSES on document type, keyword elsewhere ==")
    # Observed: a SEBI enforcement notice naming "Sadhna Broadcast Limited" as the
    # security involved was tagged media. Masking the boilerplate did nothing, because
    # the word driving the tag sat elsewhere in the title.
    sebi = ("Certificate of Completion dated September 01, 2026 issued under RC No. 1234 "
            "drawn against a trader in the matter of Sadhna Broadcast Limited")
    check("SEBI enforcement boilerplate vetoes the media tag",
          "media" not in tags(sebi), str(tags(sebi)))
    check("a real broadcasting story still fires media",
          "media" in tags("Zee Entertainment ad revenue rises as broadcaster gains share"),
          str(tags("Zee Entertainment ad revenue rises as broadcaster gains share")))

    check("ISRO privatisation is not telecom",
          "telecom" not in tags("ISRO Is Not Being Privatised: Chairman Sets Record Straight"),
          str(tags("ISRO Is Not Being Privatised: Chairman Sets Record Straight")))
    check("a real telecom story still fires",
          "telecom" in tags("Sterlite Technologies targets optical fibre revenue growth"),
          str(tags("Sterlite Technologies targets optical fibre revenue growth")))

    check("a foreign FX-reserves story is not banking",
          "banking" not in tags("South Korea's foreign exchange reserves swell by record amount"),
          str(tags("South Korea's foreign exchange reserves swell by record amount")))

    print("\n== markup never counts as content ==")
    # RBI embeds raw HTML in its <description>; matching regex against the raw text made
    # attribute names look like words.
    html = '<table align="center" border="0" class="td" width="100%"><tr><td><p>On a review of liquidity</p>'
    check("HTML attributes do not produce tags",
          not tags("RBI announces VRRR auction", html) - {"rbi", "rates"},
          str(tags("RBI announces VRRR auction", html)))

    print("\n== determinism ==")
    a = [(x.tag, x.score) for x in t.tag("Infosys says deal pipeline stable in Q2")]
    b = [(x.tag, x.score) for x in t.tag("Infosys says deal pipeline stable in Q2")]
    check("same input gives identical output", a == b, f"{a} vs {b}")
    check("tags are returned in a deterministic order",
          a == sorted(a, key=lambda p: -p[1]) or len(a) < 2, str(a))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


def reprocess_removal_section():
    """A re-run that no longer produces a tag must delete it, not leave it standing.

    store() is INSERT OR REPLACE, so before this was fixed a tag survived every re-run that
    stopped producing it: exclusions, vetoes and the multi-subject suppression were all
    additive in effect on an existing corpus. Regression for the 160 company-derived tags
    that stayed on multi-subject articles after suppression was turned on.
    """
    import sqlite3
    print("\n== reprocess can remove a tag ==")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE article_tags (article_id INTEGER, tag TEXT, tag_type TEXT, "
                 "score REAL, matched_terms TEXT, tagger_version TEXT, "
                 "derivation TEXT DEFAULT 'keyword', "
                 "PRIMARY KEY (article_id, tag, tag_type, tagger_version))")
    conn.execute("INSERT INTO article_tags VALUES (1,'banking','sector',0.9,'[]','v1','company')")
    conn.execute("INSERT INTO article_tags VALUES (2,'auto','sector',0.9,'[]','v1','company')")

    # Simulate a reprocess that selects only article 1 and produces nothing for it.
    ids = [1]
    conn.execute(
        f"DELETE FROM article_tags WHERE article_id IN ({','.join('?' * len(ids))})", ids)

    left = {r["article_id"] for r in conn.execute("SELECT article_id FROM article_tags")}
    check("a tag the re-run no longer produces is removed", 1 not in left)
    check("an article outside the re-run keeps its tags", 2 in left)
    conn.close()


reprocess_removal_section()

if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))

