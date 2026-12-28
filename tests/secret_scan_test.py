"""scripts/secret_scan.py is the only thing between a verbatim secret and a PUBLIC repo.

It must (1) hit on a planted value, in content and in a path, (2) stay silent on clean input,
(3) refuse (exit 2) when it has nothing to look for rather than pass everything, and (4) drop
values under 6 characters. Each is driven in both directions; section 5 breaks the matcher and
shows the suite goes red.
"""
from __future__ import annotations

import importlib.util
import io
import os
import pathlib
import sys
import tempfile
from contextlib import redirect_stdout
from tests import _summary

ROOT = pathlib.Path(__file__).resolve().parents[1]
PASS: list = []
FAIL: list = []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail and not ok else ""))


def load():
    spec = importlib.util.spec_from_file_location("secret_scan_under_test", ROOT / "scripts/secret_scan.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def scan(m, *paths):
    argv, sys.argv = sys.argv, ["secret_scan.py", *paths]
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            rc = m.main()
    finally:
        sys.argv = argv
    return rc, buf.getvalue()


def main() -> int:
    m = load()
    d = pathlib.Path(tempfile.mkdtemp(prefix="nf-secscan-"))
    m.ROOT = d  # no real .vm_host etc. here: only the env canary is in play
    canary = "CANARY-7f3a91c2e5"
    clean = d / "clean.txt"; clean.write_text("nothing to see here\n")
    dirty = d / "dirty.txt"; dirty.write_text(f"x = '{canary}'\n")
    pathhit = d / f"{canary}.txt"; pathhit.write_text("innocent body\n")
    old = os.environ.get("SECRET_SCAN_EXTRA")
    try:
        print("-- no values loaded: refuse, never pass --")
        os.environ.pop("SECRET_SCAN_EXTRA", None)
        rc, out = scan(m, str(clean))
        check("nothing to look for -> exit 2", rc == 2, f"rc={rc}")
        os.environ["SECRET_SCAN_EXTRA"] = "short"   # 5 chars: below the floor
        rc, _ = scan(m, str(clean))
        check("a value under 6 chars is discarded (still exit 2)", rc == 2, f"rc={rc}")

        print("-- with a canary --")
        os.environ["SECRET_SCAN_EXTRA"] = canary
        rc, out = scan(m, str(clean))
        check("clean file -> exit 0", rc == 0, f"rc={rc}")
        rc, out = scan(m, str(dirty))
        check("planted value in content -> exit 1", rc == 1, f"rc={rc}")
        check("the report never prints the value", canary not in out, out)
        rc, out = scan(m, str(pathhit))
        check("planted value in a FILE NAME -> exit 1", rc == 1, f"rc={rc}")
        rc, out = scan(m, str(d))
        check("directory scan recurses and hits", rc == 1 and "2 hit" in out, out)

        print("-- falsifiability: break the matcher, the suite must go red --")
        real = m.load_values
        m.load_values = lambda: {"canary": "ZZZ-never-present"}
        rc, _ = scan(m, str(dirty))
        check("with the matcher blinded, the dirty file passes (so the checks above can fail)", rc == 0)
        m.load_values = real
        rc, _ = scan(m, str(dirty))
        check("restored -> hits again", rc == 1)
    finally:
        if old is None:
            os.environ.pop("SECRET_SCAN_EXTRA", None)
        else:
            os.environ["SECRET_SCAN_EXTRA"] = old
        for f in d.iterdir():
            f.unlink()
        d.rmdir()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
