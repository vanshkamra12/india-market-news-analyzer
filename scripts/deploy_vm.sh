#!/usr/bin/env bash
# Push CODE to the ingestion VM. Never touches data, backups or logs.
#
# Written after the VM drifted from the Mac by scp'ing individual files: it ended up with
# migrations 001-027 against the Mac's 030, plus 182 macOS AppleDouble sidecars that broke
# migration discovery entirely. A single idempotent sync removes the drift as a category.
#
# Named sources rather than include/exclude filters: macOS ships rsync 2.6.9, and a long filter
# list against the VM's 3.2.7 dies with "buffer overflow: recv_rules".
set -euo pipefail
# One source of truth for which host is the ingestion host. Recovery rewrites .vm_host, so
# every script follows the new box without edits -- a recovery that needs three files patched by
# hand is a recovery that gets patched wrong at 3am.
#
# Host and key are read from .vm_host / .vm_key (or NEWSFEED_VM / NEWSFEED_VM_KEY), both
# git-ignored. There is no fallback address: a missing file is an error naming the file.
#
#   ./scripts/deploy_vm.sh             push the code, then check sidecars and pending migrations
#   ./scripts/deploy_vm.sh --dry-run   show what WOULD change (rsync -n) and run the same
#                                      read-only checks against the VM as it stands; pushes nothing
cd "$(dirname "$0")/.."
DRY=0
case "${1:-}" in
  --dry-run|-n) DRY=1 ;;
  "") ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac
VM="${NEWSFEED_VM:-$(cat .vm_host 2>/dev/null || true)}"
KEY="${NEWSFEED_VM_KEY:-$(cat .vm_key 2>/dev/null || true)}"
KEY="${KEY/#\~/$HOME}"
[ -n "$VM" ]  || { echo "deploy_vm.sh: no VM configured. Write user@host into .vm_host (or set NEWSFEED_VM)." >&2; exit 2; }
[ -n "$KEY" ] || { echo "deploy_vm.sh: no SSH key configured. Write the key path into .vm_key (or set NEWSFEED_VM_KEY)." >&2; exit 2; }
DEST="${NEWSFEED_VM_PATH:-$(cat .vm_root 2>/dev/null || echo /home/ubuntu/news-analyzer)}"

if [ "$DRY" = 1 ]; then
  echo "=== DRY RUN: nothing is sent; lines below are what a real deploy would change ==="
fi
rsync -az --delete --itemize-changes $([ "$DRY" = 1 ] && echo --dry-run) \
  -e "ssh -i $KEY -o StrictHostKeyChecking=no" \
  --exclude='._*' --exclude='.DS_Store' --exclude='__pycache__' --exclude='*.pyc' \
  newsfeed tests scripts eval \
  config.yaml requirements.txt newsfeed.sh CLAUDE.md NOTES.md ACCEPTANCE.md \
  "$VM:$DEST/"

echo "--- sidecars on the VM afterwards (must be 0):"
ssh -i "$KEY" "$VM" "find $DEST -name '._*' -not -path '*/.venv/*' | wc -l"
echo "--- migrations in sync:"
echo "    mac: $(ls newsfeed/migrations/[0-9]*.sql | wc -l | tr -d ' ')"
ssh -i "$KEY" "$VM" "echo \"     vm: \$(ls $DEST/newsfeed/migrations/[0-9]*.sql | wc -l)\""
# File counts above say the code arrived; they say nothing about the database. The daemon never
# migrates on start -- only `newsfeed.sh db init` does -- so new code ran against an old schema on
# 2026-11-01 and five Google News articles were stored unattributed (L107). Name what is pending.
echo "--- migrations NOT yet applied to the VM database (must be none before a restart):"
ssh -i "$KEY" "$VM" "cd $DEST && ./.venv/bin/python -c \"
from newsfeed import db; from newsfeed.config import load
c = db.connect(load('config.yaml'), readonly=True); p = [x.stem for x in db.pending(c)]
print('    ' + (', '.join(p) + '  -> stop the daemon, ./newsfeed.sh db init, start' if p else 'none'))\""
