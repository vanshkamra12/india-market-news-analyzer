#!/usr/bin/env bash
# Take a bare Ubuntu 24.04 host from nothing to ingesting. Run this ON THE MAC.
#
#   ./scripts/recover_vm.sh ubuntu@<new-ip> [--key ~/.ssh/key] [--no-start] [--dry-run]
#
# The Mac drives recovery because the Mac holds the archive. The corpus is rebuilt HERE from
# base + deltas and verified HERE before anything is sent, so the new host receives one finished
# database rather than replaying a delta chain on 1/8 OCPU.
#
# Timings are printed per phase. Network phases take the same time anywhere; CPU phases are
# faster on better hardware, so the total is a floor for an Oracle micro instance, not a promise.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
TARGET="${1:-}"
[ -n "$TARGET" ] || { echo "usage: $0 ubuntu@<host> [--key PATH] [--no-start] [--dry-run]"; exit 2; }
shift
KEY="${NEWSFEED_VM_KEY:-$(cat .vm_key 2>/dev/null || true)}"   # --key below overrides
REMOTE_ROOT=""          # asked of the target in phase 0 unless --remote-root says otherwise
START=1; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --key) KEY="$2"; shift 2 ;;
    --no-start) START=0; shift ;;
    --dry-run) DRY=1; shift ;;
    --remote-root) REMOTE_ROOT="$2"; shift 2 ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
done
KEY="${KEY/#\~/$HOME}"
[ -n "$KEY" ] || { echo "no SSH key: pass --key PATH, write the path into .vm_key, or set NEWSFEED_VM_KEY" >&2; exit 2; }
SSH=(ssh -i "$KEY" -o StrictHostKeyChecking=no -o ConnectTimeout=25 -o ServerAliveInterval=20)
T0=$(date +%s)
LAST=$T0
phase() {
  local now; now=$(date +%s)
  [ "${PHASE_NAME:-}" ] && printf '    ... %s took %ds\n' "$PHASE_NAME" "$((now-LAST))"
  LAST=$now; PHASE_NAME="$1"
  printf '\n########## %s ##########\n' "$1"
}
finish() {
  local now; now=$(date +%s)
  [ "${PHASE_NAME:-}" ] && printf '    ... %s took %ds\n' "$PHASE_NAME" "$((now-LAST))"
  printf '\n==========================================\n'
  printf 'TOTAL TIME TO RECOVER: %dm %ds\n' $(((now-T0)/60)) $(((now-T0)%60))
  printf '==========================================\n'
}
trap finish EXIT

phase "0. reach the target"
"${SSH[@]}" "$TARGET" 'echo "  connected as $(id -un)@$(hostname), $(. /etc/os-release; echo $PRETTY_NAME), $(uname -m)"'
if [ -z "$REMOTE_ROOT" ]; then
  # Ask the target where its home actually is. Deriving it from the ssh username guessed
  # /home/vanshk on a host whose home was /home/vanshk.guest, and the first write failed with
  # "Permission denied" -- which reads like a credentials problem and is not one.
  TARGET_HOME=$("${SSH[@]}" "$TARGET" 'printf %s "$HOME"')
  REMOTE_ROOT="$TARGET_HOME/news-analyzer"
fi
echo "  remote root: $REMOTE_ROOT"
[ "$DRY" = 1 ] && { echo "  --dry-run: stopping before any change"; exit 0; }

phase "1. rebuild the corpus on the Mac from base + deltas, and verify it"
BASE=$(ls -1 archive/base-*.db.gz 2>/dev/null | tail -1)
[ -n "$BASE" ] || { echo "  !! no archive/base-*.db.gz -- run scripts/pull_archive.py --base first"; exit 1; }
echo "  base   : $(basename "$BASE") ($(du -h "$BASE" | cut -f1))"
echo "  deltas : $(ls -1 archive/delta-*.ndjson.gz 2>/dev/null | wc -l | tr -d ' ')"
REBUILT="archive/recovered.db"
rm -f "$REBUILT" "$REBUILT-wal" "$REBUILT-shm"
./.venv/bin/python - "$BASE" "$REBUILT" <<'PY'
import glob, gzip, shutil, sqlite3, sys
sys.path.insert(0, ".")
from newsfeed import archive
base, out = sys.argv[1], sys.argv[2]
chain = sorted(glob.glob("archive/delta-*.ndjson.gz"))
# The shared restore path: migrate() over the base first, so the schema comes from the migration
# files and never from an archived ledger, then the deltas. (Replaying the ledger once produced a
# database claiming 032 while lacking the 031/032 tables and views.)
res = archive.rebuild(base, out, chain)
conn = sqlite3.connect(out)
print(f"  migrations applied over the base: {res['migrations_applied'] or 'none'}")
print(f"  replayed {len(chain)} delta(s): {res['total']} rows, "
      f"{res['fk_violations']} fk violations")
print("  integrity_check:", conn.execute("pragma integrity_check").fetchone()[0])
print("  articles       :", conn.execute("select count(*) from articles").fetchone()[0])
print("  schema version :", conn.execute("select max(version) from schema_migrations").fetchone()[0])
bad = conn.execute("pragma foreign_key_check").fetchall()
print("  foreign_key_check rows:", len(bad))
# The VM is gone, so the schema reference is a database built from the migration files alone --
# shown identical to the live VM's 133 objects on 2026-10-11. Counts cannot see a missing view.
from newsfeed import db as nfdb
ref = sqlite3.connect(":memory:")
ref.row_factory = sqlite3.Row
nfdb.migrate(ref)
schema = archive.compare_schemas(archive.schema_objects(conn), archive.schema_objects(ref))
print(f"  schema objects : {schema['objects']} expected; missing {schema['missing'] or 0}, "
      f"extra {schema['extra'] or 0}, different {schema['differ'] or 0}")
conn.close()
if res["fk_violations"] or len(bad):
    sys.exit("  !! refusing to ship a database with referential damage")
if not schema["ok"]:
    sys.exit("  !! refusing to ship a database whose schema differs from the migrations")
PY
gzip -cf "$REBUILT" > "$REBUILT.gz"
echo "  shipping: $(du -h "$REBUILT.gz" | cut -f1) compressed"

phase "2. push code"
# rsync will not create the destination's parent, and it fails the whole batch on one missing
# source file -- both of which broke the first real run of this script.
for f in newsfeed tests scripts eval deploy config.yaml requirements.txt newsfeed.sh \
         CLAUDE.md NOTES.md ACCEPTANCE.md RECOVERY.md; do
  [ -e "$f" ] || { echo "  !! $f is in the recovery file list but does not exist"; exit 1; }
done
# tar, not rsync. Ubuntu 24.04 Minimal ships no rsync, and rsync needs it on BOTH ends -- but
# rsync is installed BY the bootstrap, which only arrives with this very transfer. The first clean
# run of this script died here for exactly that reason. tar and ssh are always present.
# `--exclude='._*'` is load-bearing: 27 macOS AppleDouble sidecars in newsfeed/migrations/ make
# pending() die with UnicodeDecodeError, leaving a host that cannot migrate.
# COPYFILE_DISABLE=1 and --no-mac-metadata are both required. macOS tar synthesises AppleDouble
# `._name` members for files carrying xattrs, and it does so AFTER exclusion filtering -- so
# `--exclude='._*'` does not stop them. The first tar-based run put 147 of them on the target.
# The sidecar count below is the check that caught it; it stays.
COPYFILE_DISABLE=1 tar czf - --no-mac-metadata \
  --exclude='._*' --exclude='.DS_Store' --exclude='__pycache__' --exclude='*.pyc' \
  newsfeed tests scripts eval deploy \
  config.yaml requirements.txt newsfeed.sh CLAUDE.md NOTES.md ACCEPTANCE.md RECOVERY.md \
  | "${SSH[@]}" "$TARGET" "mkdir -p $REMOTE_ROOT && tar xzf - -C $REMOTE_ROOT"
echo "  code transferred to $REMOTE_ROOT ($( "${SSH[@]}" "$TARGET" "find $REMOTE_ROOT -type f | wc -l" | tr -d ' ') files)"
SIDECARS=$("${SSH[@]}" "$TARGET" "find $REMOTE_ROOT -name '._*' | wc -l" | tr -d ' ')
[ "$SIDECARS" = "0" ] || { echo "  !! $SIDECARS AppleDouble sidecars reached the target"; exit 1; }
[ -f .ntfy_topic ] && { scp -i "$KEY" -q .ntfy_topic "$TARGET:$REMOTE_ROOT/.ntfy_topic"; \
  "${SSH[@]}" "$TARGET" "chmod 600 $REMOTE_ROOT/.ntfy_topic"; echo "  alert topic installed"; }
# The external dead-man is the only observer of "the VM vanished". alerts.py reads its ping URL from
# this file; without it a rebuilt host reports the dead-man "unconfigured" and nobody is told.
if [ -f .healthchecks_url ]; then
  scp -i "$KEY" -q .healthchecks_url "$TARGET:$REMOTE_ROOT/.healthchecks_url"
  "${SSH[@]}" "$TARGET" "chmod 600 $REMOTE_ROOT/.healthchecks_url"
  echo "  dead-man ping url installed"
else
  echo "  !! no .healthchecks_url here: the external dead-man is UNCONFIGURED on the new host"
fi

phase "3. bootstrap the host (packages, swap, security, python, systemd)"
"${SSH[@]}" "$TARGET" "NEWSFEED_ROOT=$REMOTE_ROOT bash $REMOTE_ROOT/scripts/bootstrap_vm.sh"

phase "3b. prove a brand-new SSH session still works after hardening"
# ControlPath=none forces a genuinely new connection. The multiplexed one that ran the bootstrap
# survives a reload even when the new config would refuse a fresh login -- which is exactly how
# the first recovery test got all the way to the corpus transfer before failing with
# "Permission denied (publickey)". The hardening had locked out the target's own user.
ssh -i "$KEY" -o ControlPath=none -o StrictHostKeyChecking=no -o ConnectTimeout=20 \
    -o BatchMode=yes "$TARGET" 'echo "  fresh session accepted as $(id -un)"' || {
  echo "  !! a NEW SSH session is refused after hardening. The host is still reachable on the"
  echo "     existing connection; remove /etc/ssh/sshd_config.d/99-newsfeed-hardening.conf now."
  exit 1
}

phase "4. restore the corpus"
rsync -a --partial --timeout=180 \
  -e "ssh -i $KEY -o StrictHostKeyChecking=no" \
  "$REBUILT.gz" "$TARGET:$REMOTE_ROOT/data/recovered.db.gz"
"${SSH[@]}" "$TARGET" "cd $REMOTE_ROOT && gzip -df data/recovered.db.gz && mv -f data/recovered.db data/newsfeed.db && ls -la data/newsfeed.db"

phase "5. confirm the restored database on the target"
"${SSH[@]}" "$TARGET" "cd $REMOTE_ROOT && ./.venv/bin/python -c \"
from newsfeed import db
from newsfeed.config import load
c = db.connect(load('config.yaml'))
print('  articles        :', c.execute('select count(*) from articles').fetchone()[0])
print('  integrity       :', c.execute('pragma integrity_check').fetchone()[0])
print('  pending migr    :', [x.name for x in db.pending(c)] or 'none')
print('  enabled sources :', c.execute('select count(*) from sources where enabled=1').fetchone()[0])
\""

phase "6. the suites that must pass on the host itself"
"${SSH[@]}" "$TARGET" "cd $REMOTE_ROOT && for t in contract config instruments backup alerts decisions; do
  printf '  %-14s %s\n' \"\$t\" \"\$(./.venv/bin/python -m tests.\${t}_test 2>&1 | grep -E '^[0-9]+ passed' | tail -1)\"; done"

if [ "$START" = 1 ]; then
  phase "7. start ingesting"
  "${SSH[@]}" "$TARGET" "sudo systemctl start newsfeed.service newsfeed-alerts.timer && sleep 60 && cd $REMOTE_ROOT && ./scripts/boot_check.sh"
  phase "8. point the Mac at the new host"
  echo "$TARGET" > .vm_host
  echo "$REMOTE_ROOT" > .vm_root
  echo "  .vm_host -> $TARGET"
  echo "  .vm_root -> $REMOTE_ROOT   (deploy_vm.sh, pull_archive.py and mac_watch.py read both)"
  ./.venv/bin/python scripts/mac_watch.py || true
else
  echo "  --no-start: daemon left stopped"
fi
