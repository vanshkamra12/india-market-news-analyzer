"""Where the ingestion VM is, and how to reach it -- read from local files, never from code.

Three settings, each an environment variable first and a one-line file in the project root
second. The files are git-ignored, so neither the host nor the key path is ever in the repo:

    NEWSFEED_VM       / .vm_host   user@host of the ingestion VM            (required)
    NEWSFEED_VM_KEY   / .vm_key    path to the SSH private key, ~ allowed    (required)
    NEWSFEED_VM_PATH  / .vm_root   project directory on the VM              (default below)

There is deliberately no fallback address. A hard-coded fallback is how a recovery ends up
half-pointed at a machine that no longer exists, and it put the host into every copy of the
code. A missing setting is an error that says which file to write.

Recovery (`scripts/recover_vm.sh`) rewrites .vm_host and .vm_root, so the puller, the watcher
and the deploy script all follow a replacement host without edits.
"""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_REMOTE_ROOT = "/home/ubuntu/news-analyzer"


def _setting(env: str, filename: str) -> str | None:
    value = os.environ.get(env)
    if not value:
        try:
            with open(os.path.join(ROOT, filename)) as fh:
                value = fh.read().strip()
        except OSError:
            value = None
    return value or None


def host() -> str | None:
    return _setting("NEWSFEED_VM", ".vm_host")


def key() -> str | None:
    value = _setting("NEWSFEED_VM_KEY", ".vm_key")
    return os.path.expanduser(value) if value else None


def remote_root() -> str:
    return _setting("NEWSFEED_VM_PATH", ".vm_root") or DEFAULT_REMOTE_ROOT


def require(host_value: str | None, key_value: str | None) -> None:
    """Exit with a message naming exactly what is missing. Called before any ssh/rsync."""
    missing = []
    if not host_value:
        missing.append("  .vm_host  (one line: user@host)          or set NEWSFEED_VM")
    if not key_value:
        missing.append("  .vm_key   (one line: path to SSH key)    or set NEWSFEED_VM_KEY")
    if missing:
        raise SystemExit("no ingestion VM configured. Create in the project root:\n"
                         + "\n".join(missing))
