"""Entity matching precision.

Every case here is a false positive that actually occurred against the live 2,304-company
NSE list, not an imagined one. A wrong entity link is the expensive error: it feeds the
Step 7 event-linkage gate, where a bad link is treated as unrecoverable.

    ./.venv/bin/python -m tests.entity_test
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed import db, entities
from tests import _skip
from tests import _summary
from newsfeed.config import load

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def main() -> int:
    cfg = load("config.yaml")

    print("== alias generation ==")
    a = entities.generate_aliases("RELIANCE", "Reliance Industries Limited", cfg)
    check("legal suffix stripped", "Reliance Industries" in a, str(sorted(a)))
    check("manual override applied (RIL is not derivable by rule)", "RIL" in a, str(sorted(a)))
    check("'Industries' is NOT stripped (Reliance Industries vs Reliance Power)",
          "Reliance Industries" in a)
    check("generic head word is not emitted as a bare alias", "Reliance" not in a, str(sorted(a)))

    b = entities.generate_aliases("TCS", "Tata Consultancy Services Limited", cfg)
    check("initialism generated", "TCS" in b, str(sorted(b)))
    c = entities.generate_aliases("SBIN", "State Bank of India", cfg)
    check("initialism skips stopwords (State Bank of India -> SBI)", "SBI" in c, str(sorted(c)))

    d = entities.generate_aliases("XX", "AI Industries Limited", cfg)
    check("two-letter initialism is never generated (AI matches 27 companies)",
          "AI" not in d, str(sorted(d)))

    print("\n== IPO-stage name extraction ==")
    from newsfeed.entities import extract_ipo_stage_name as ex
    check("plain IPO headline yields the company name",
          ex("Priority Jewels IPO Day 2: Issue subscribed 18.24x") == ("Priority Jewels", "IPO"),
          str(ex("Priority Jewels IPO Day 2: Issue subscribed 18.24x")))
    # Observed headline: the roundup prefix must not become part of the name.
    check("a roundup prefix is not absorbed into the name",
          ex("IPO GMP Today Live Updates: Lumino Industries IPO GMP jumps 74%")
          == ("Lumino Industries", "IPO"),
          str(ex("IPO GMP Today Live Updates: Lumino Industries IPO GMP jumps 74%")))
    check("lowercase connectors are carried, not truncated at",
          ex("Rays of Belief IPO Day 2: subscription status") == ("Rays of Belief", "IPO"),
          str(ex("Rays of Belief IPO Day 2: subscription status")))
    check("a non-IPO headline yields nothing",
          ex("Sensex falls 300 points as metal stocks slide") is None)
    check("a listing headline with no preceding name yields nothing",
          ex("Augmont Enterprises shares drop 2% after listing at 22% premium") is None,
          str(ex("Augmont Enterprises shares drop 2% after listing at 22% premium")))
    check("the two IPOs that text similarity could not separate get distinct names",
          ex("Priority Jewels IPO allotment likely today")[0]
          != ex("ESDS Software Solution IPO allotment in focus today")[0])

    print("\n== matching precision (all observed against the live list) ==")
    tmp = Path(tempfile.mkdtemp(prefix="newsfeed-ent-"))
    raw = yaml.safe_load(Path("config.yaml").read_text())
    raw["database"]["path"] = "t.db"
    (tmp / "c.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    tcfg = load(tmp / "c.yaml")
    conn = db.connect(tcfg)
    db.migrate(conn)
    entities.seed(conn, tcfg)

    csv_text = (
        "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
        "INDOTHAI,Indo Thai Securities Limited,EQ,01-JAN-2012,10,1,INE0,10\n"
        "SHAILY,Shaily Engineering Plastics Limited,EQ,01-JAN-2012,10,1,INE1,10\n"
        "BANKINDIA,Bank of India,EQ,01-JAN-2012,10,1,INE2,10\n"
        "NEXTMEDIA,Next Mediaworks Limited,EQ,01-JAN-2012,10,1,INE3,10\n"
        "TCS,Tata Consultancy Services Limited,EQ,01-JAN-2012,1,1,INE4,1\n"
    )
    entities.refresh_from_nse(conn, tcfg, csv_text)
    matcher = entities.EntityMatcher(tcfg, conn)

    def names(title):
        return {conn.execute("SELECT name FROM entities WHERE id=?", (h.entity_id,)
                             ).fetchone()["name"] for h in matcher.match(title)}

    got = names("Iran increases gasoline price for its heaviest consumers")
    check("'its' does not match Indo Thai Securities (initialism ITS)",
          "Indo Thai Securities Limited" not in got, str(got))

    got = names("Gold rate today September 7: prices ease in Delhi")
    check("'Sep' dateline does not match Shaily Engineering Plastics",
          "Shaily Engineering Plastics Limited" not in got, str(got))

    got = names("Reserve Bank of India keeps repo rate unchanged")
    check("'Reserve Bank of India' does not also match Bank of India (longest span wins)",
          "Bank of India" not in got, str(got))
    check("...and RBI itself is matched", "Reserve Bank of India" in got, str(got))

    got = names("Bank of India reports higher quarterly profit")
    check("Bank of India still matches when it is genuinely the subject",
          "Bank of India" in got, str(got))

    got = names("What happens next for the market")
    check("'next' does not match Next Mediaworks", "Next Mediaworks Limited" not in got, str(got))

    got = names("TCS says deal pipeline stable in Q2")
    check("a real initialism still matches", "Tata Consultancy Services Limited" in got, str(got))

    conn.close()
    shutil.rmtree(tmp)
    if _skip.have("data/newsfeed.db"):
        matcher_non_matches()
    else:
        _skip.skip("matcher matches whole tokens over the NSE entity list",
                   "needs data/newsfeed.db (entities are built from the NSE equity list)")
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed, {len(_skip.SKIPPED)} skipped")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return _skip.exit_code(FAIL)



def matcher_non_matches() -> None:
    """The matcher must match whole tokens only.

    Added after an alias audit raised doubt about whether substring matching was
    happening. It was not -- the doubt came from a diagnostic query that used
    LIKE '%alias%' to gather evidence for a token-based matcher. These assertions make
    the property checkable directly instead of inferable from example headlines.
    """
    import sqlite3 as _sq
    from newsfeed.config import load as _load
    from newsfeed.entities import EntityMatcher

    cfg = _load("config.yaml")
    conn = _sq.connect("data/newsfeed.db")
    conn.row_factory = _sq.Row
    m = EntityMatcher(cfg, conn)

    def names(text):
        return {r[0] for h in m.match(text)
                for r in conn.execute("SELECT name FROM entities WHERE id=?", (h.entity_id,))}

    print("\n== matcher matches whole tokens only ==")
    for text, forbidden in (
        ("the lowest price of the day", "west"),
        ("he raised his stake in the firm", "take"),
        ("a setback for the plan", "set"),
        ("a countryman arrived today", "country"),
        ("the management discussed it", "man"),
    ):
        check(f"no alias fires inside an ordinary word ({forbidden!r} in {text.split()[1]!r})",
              not names(text), str(names(text)))

    print("\n== longest span wins over a contained entity name ==")
    got = names("Reserve Bank of India keeps repo rate unchanged")
    check("'Reserve Bank of India' does not also yield 'Bank of India'",
          "Bank of India" not in got, str(got))
    check("...and RBI is matched", "Reserve Bank of India" in got, str(got))
    got = names("Bank of India reports higher quarterly profit")
    check("'Bank of India' still matches on its own", "Bank of India" in got, str(got))
    conn.close()

if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
