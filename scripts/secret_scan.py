#!/usr/bin/env python3
"""Refuse a commit that contains one of THIS machine's secret values, verbatim.

    python3 scripts/secret_scan.py --staged          # the pre-commit hook: staged blobs + paths
    python3 scripts/secret_scan.py PATH [PATH ...]   # any files or directories

gitleaks finds things shaped like secrets. It cannot know that a 30-character ntfy topic, a
healthchecks UUID or a VM address are secrets here, because they look like ordinary strings. This
scanner looks for the exact values, read at run time from the local git-ignored files that hold
them -- so the scanner itself contains none of them and is safe to publish:

    .vm_host            the host part (after '@')
    .vm_key             the key file's name (a path is not secret; its name identifies it)
    .ntfy_topic         the topic
    .healthchecks_url   the check's UUID (the last path segment)
    .secret_scan_extra  any other literal values, one per line (e.g. a personal email)
    $SECRET_SCAN_EXTRA  comma-separated literals, for planting a canary in a self-test

It prints which secret matched where, never the value. Exit 1 on any hit; exit 2 if no values
could be loaded at all, because a scanner with nothing to look for passes everything.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    try:
        return (ROOT / name).read_text().strip()
    except OSError:
        return ""


def load_values() -> dict[str, str]:
    vals: dict[str, str] = {}
    host = _read(".vm_host")
    if host:
        vals["VM host (.vm_host)"] = host.split("@", 1)[-1]
    key = _read(".vm_key")
    if key:
        vals["SSH key name (.vm_key)"] = Path(key).stem
    topic = _read(".ntfy_topic")
    if topic:
        vals["ntfy topic (.ntfy_topic)"] = topic
    hc = _read(".healthchecks_url")
    if hc:
        vals["healthchecks UUID (.healthchecks_url)"] = hc.rstrip("/").rsplit("/", 1)[-1]
    for i, line in enumerate(_read(".secret_scan_extra").splitlines()):
        if line.strip() and not line.startswith("#"):
            vals[f"extra value #{i + 1} (.secret_scan_extra)"] = line.strip()
    for i, v in enumerate(filter(None, os.environ.get("SECRET_SCAN_EXTRA", "").split(","))):
        vals[f"canary #{i + 1} ($SECRET_SCAN_EXTRA)"] = v.strip()
    # A value shorter than 6 characters would match ordinary text; refuse rather than guess.
    return {k: v for k, v in vals.items() if len(v) >= 6}


def staged() -> list[tuple[str, bytes]]:
    names = subprocess.run(["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"],
                           cwd=ROOT, capture_output=True, check=True).stdout.split(b"\0")
    out = []
    for n in filter(None, names):
        path = n.decode()
        blob = subprocess.run(["git", "show", f":{path}"], cwd=ROOT, capture_output=True,
                              check=True).stdout
        out.append((path, blob))
    return out


def files(args: list[str]) -> list[tuple[str, bytes]]:
    out = []
    for a in args:
        p = Path(a)
        for f in ([p] if p.is_file() else [x for x in p.rglob("*") if x.is_file()]):
            try:
                out.append((str(f), f.read_bytes()))
            except OSError:
                pass
    return out


def main() -> int:
    vals = load_values()
    if not vals:
        print("secret_scan: no secret values could be loaded; refusing to report clean")
        return 2
    targets = staged() if sys.argv[1:] == ["--staged"] else files(sys.argv[1:])
    hits = []
    for path, data in targets:
        for label, v in vals.items():
            b = v.encode()
            if b in data or b in path.encode():
                hits.append((path, label, data.count(b)))
    print(f"secret_scan: {len(vals)} values loaded, {len(targets)} files scanned, {len(hits)} hit(s)")
    for path, label, n in hits:
        print(f"  HIT  {path}: {label} x{n}")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
