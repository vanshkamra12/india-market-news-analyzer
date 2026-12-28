"""newsfeed/documents.py recovers PIB/SEBI publication times from the linked page. A wrong
timezone shifts every Tier 0 t0 by hours and never errors, so it is pinned here.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from tests import _summary
from newsfeed import documents as D

PASS: list = []
FAIL: list = []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail and not ok else ""))


class Cfg:
    def __init__(self, rules): self.rules = rules
    def get(self, key):
        assert key == "documents.date_rules"
        return self.rules


RULE = {"name": "pib", "host_suffix": "pib.gov.in",
        "element_regex": r"<div class=\"date\">(?P<block>.*?)</div>",
        "date_regex": r"(?P<d>\d{1,2}) (?P<mon>[A-Za-z]{3})[a-z]* (?P<y>\d{4}) (?P<h>\d{1,2}):(?P<mi>\d{2})(?P<ampm>AM|PM)",
        "timezone_offset_minutes": 330}


def res(url, html):
    return D.DocumentResult(url=url, body=html.encode())


def main() -> int:
    cfg = Cfg([RULE])
    ist = lambda h, m: datetime(2026, 12, 1, h, m, tzinfo=timezone.utc)
    r = D.recover_timestamp(res("https://pib.gov.in/x", '<div class="date">01 Dec 2026 02:30PM</div>'), cfg)
    check("2:30PM IST -> 09:00 UTC", r.recovered_at == ist(9, 0), r.recovered_at)
    r = D.recover_timestamp(res("https://pib.gov.in/x", '<div class="date">01 Dec 2026 12:15AM</div>'), cfg)
    check("12:15AM IST -> 30 Nov 18:45 UTC (12AM is hour 0)",
          r.recovered_at == datetime(2026, 11, 30, 18, 45, tzinfo=timezone.utc), r.recovered_at)
    r = D.recover_timestamp(res("https://pib.gov.in/x", '<div class="date">01 Dec 2026 12:00PM</div>'), cfg)
    check("12:00PM IST -> 06:30 UTC (12PM stays 12)", r.recovered_at == ist(6, 30), r.recovered_at)
    r = D.recover_timestamp(res("https://pib.gov.in/x", '<div class="date">31 Feb 2026 01:00PM</div>'), cfg)
    check("impossible date -> no timestamp, date_parse failure",
          r.recovered_at is None and r.failure_stage == "date_parse", (r.recovered_at, r.failure_stage))
    r = D.recover_timestamp(res("https://pib.gov.in/x", "<p>layout changed</p>"), cfg)
    check("selector miss is recorded, rules_tried named",
          r.recovered_at is None and r.failure_stage == "selector" and r.rules_tried == ["pib"])
    r = D.recover_timestamp(res("https://other.example/x", "<div class=\"date\">x</div>"), cfg)
    check("host with no rule -> selector failure, nothing tried",
          r.recovered_at is None and r.rules_tried == [])
    check("extract_text drops script/style", D.extract_text(b"<p>a</p><script>var x=1</script><b>b</b>", cfg) == "a b")

    # fetch_document streams up to documents.max_bytes; it must never buffer a huge body whole.
    import asyncio

    class Stream:
        def __init__(self, data):
            self.data, self.pos, self.pulled = data, 0, 0

        async def read(self, n=-1):
            n = len(self.data) - self.pos if n is None or n < 0 else n
            piece = self.data[self.pos:self.pos + n]
            self.pos += len(piece)
            self.pulled += len(piece)
            return piece

    class Resp:
        def __init__(self, data):
            self.status, self.headers, self.content = 200, {"Content-Type": "text/html"}, Stream(data)

        async def read(self):                      # what the old code called: the whole body
            return await self.content.read(-1)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def __init__(self, data):
            self.resp = Resp(data)

        def get(self, url, **kw):
            return self.resp

    class Cfg2:
        def get(self, key):
            return {"documents.max_bytes": 2097152, "documents.timeout_sec": 20}[key]
    huge = bytes(range(256)) * (20 * 1024 * 1024 // 256)          # 20 MiB
    sess = Session(huge)
    r = asyncio.run(D.fetch_document(sess, "https://pib.gov.in/x", Cfg2()))
    check("a 20 MiB page keeps exactly its first max_bytes (2 MiB)",
          r.body == huge[:2097152], len(r.body or b""))
    check(f"...and never pulls more than max_bytes from the stream ({sess.resp.content.pulled})",
          sess.resp.content.pulled <= 2097152)
    small = b"<p>short page</p>"
    r = asyncio.run(D.fetch_document(Session(small), "https://pib.gov.in/x", Cfg2()))
    check("a small page is kept whole", r.body == small)

    # The PRODUCTION rule, read from config.yaml, not a copy: a lost IST offset or a regex edit
    # there must fail here too.
    from pathlib import Path
    from newsfeed.config import load
    real = load(Path("config.yaml"))
    page = '<div class="x" id="PrDateTime">Posted On: 01 December 2026 2:30 PM by PIB Delhi</div>'
    r = D.recover_timestamp(res("https://www.pib.gov.in/PressReleasePage.aspx?PRID=1", page), real)
    check("config.yaml's PIB rule: '01 December 2026 2:30 PM' IST -> 09:00 UTC",
          r.recovered_at == ist(9, 0), (r.recovered_at, r.failure_stage, r.rules_tried))
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
