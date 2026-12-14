#!/usr/bin/env bash
# Runs ON a bare Ubuntu 24.04 host. Takes it from nothing to ready-to-ingest.
# Does NOT restore the corpus and does NOT start the daemon -- scripts/recover_vm.sh on the Mac
# drives those, because the Mac holds the archive and must do the heavy replay itself.
#
# Idempotent: every step checks before acting, so a half-finished run can simply be re-run.
set -euo pipefail

ROOT="${NEWSFEED_ROOT:-/home/$(id -un)/news-analyzer}"
SWAP_MB="${NEWSFEED_SWAP_MB:-2048}"
STEP=0
step() { STEP=$((STEP+1)); printf '\n[%s] === %s ===\n' "$STEP" "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

step "preflight"
. /etc/os-release
echo "  os       : $PRETTY_NAME"
echo "  arch     : $(uname -m)   kernel $(uname -r)"
MEM_MB=$(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo)
DISK_GB=$(df -BG --output=size / | tail -1 | tr -dc '0-9')
echo "  memory   : ${MEM_MB} MB"
echo "  disk /   : ${DISK_GB} GB"
case "$VERSION_ID" in
  24.04) ;;
  *) echo "  !! expected Ubuntu 24.04, got $VERSION_ID -- continuing, but untested" ;;
esac
# 12x the database is the measured steady-state retention cost. At 30 MB/day a year needs ~130 GB.
if [ "$DISK_GB" -lt 60 ]; then
  echo "  !! ${DISK_GB} GB is too small. Retention holds ~12x the database; 50 GB runs out in"
  echo "     roughly 4 months at the measured 30 MB/day. Resize before restoring."
fi
[ "$MEM_MB" -lt 900 ] && echo "  !! under 900 MB of RAM; MemoryMax=800M will not fit"

step "packages"
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq update
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq -y install \
  curl ca-certificates rsync gzip sysstat unattended-upgrades sqlite3 >/dev/null
echo "  installed: curl ca-certificates rsync gzip sysstat unattended-upgrades sqlite3"

step "swap (${SWAP_MB} MB)"
if [ -n "$(swapon --show=NAME --noheadings)" ]; then   # not `| grep -q`: see the pipefail note below
  echo "  swap already active: $(swapon --show=NAME,SIZE --noheadings | paste -sd' ' -)"
else
  sudo fallocate -l "${SWAP_MB}M" /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count="$SWAP_MB" status=none
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  echo "  created /swapfile"
fi
# Must be in fstab or it is gone after the first reboot.
[ -n "$(awk '/^\/swapfile/{print}' /etc/fstab)" ] || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
echo "  fstab: $(grep swap /etc/fstab | paste -sd' ' -)"

step "security"
# rpcbind listens on 0.0.0.0:111 and this host has no NFS. Not reachable through the Oracle
# security list, but it is free surface and real memory on a 1 GB box.
if [ -n "$(dpkg -l rpcbind 2>/dev/null | awk '/^ii/{print}')" ]; then
  sudo systemctl disable --now rpcbind.socket rpcbind.service >/dev/null 2>&1 || true
  sudo DEBIAN_FRONTEND=noninteractive apt-get -qq -y purge rpcbind >/dev/null
  echo "  purged rpcbind"
else
  echo "  rpcbind not installed"
fi
if [ -f "$ROOT/deploy/99-newsfeed-hardening.conf" ]; then
  ME="$(id -un)"
  # AllowUsers must name THIS host's user. The captured file says "ubuntu", which is right on the
  # original VM and locks you out of any host with a different login -- and `sshd -t` passes,
  # because the file is perfectly valid, just wrong. The first recovery test installed it on a
  # host whose user was "vanshk" and the next connection got "Permission denied (publickey)".
  # Syntax validation cannot catch this class; rewriting the value can.
  sudo sed "s/^AllowUsers .*/AllowUsers $ME/" "$ROOT/deploy/99-newsfeed-hardening.conf" \
    | sudo tee /etc/ssh/sshd_config.d/99-newsfeed-hardening.conf >/dev/null
  sudo chmod 0644 /etc/ssh/sshd_config.d/99-newsfeed-hardening.conf
  sudo sshd -t || { echo "  !! sshd config invalid; removing it rather than reloading"; \
                    sudo rm -f /etc/ssh/sshd_config.d/99-newsfeed-hardening.conf; exit 1; }
  # Assert the EFFECTIVE config lets this user in. Attempting a real login from inside the host
  # cannot work -- the private key lives on the Mac -- so a local ssh probe would fail for the
  # wrong reason and roll back a perfectly good config. The Mac driver makes the real
  # fresh-connection check straight after this, where the key actually is.
  sudo systemctl reload ssh
  # NOT `sshd -T | grep -q`. Under `set -o pipefail`, grep -q exits on the first match, sshd -T
  # takes SIGPIPE, and the pipeline returns 141 -- so the check reports FAILURE precisely because
  # it matched. That inverted this assertion and rolled back a correct config. Capture first,
  # match second.
  ALLOWED="$(sudo sshd -T | grep -i '^allowusers' || true)"
  if ! printf '%s' " $ALLOWED " | grep -q " ${ME}\( \|$\)"; then
    echo "  !! after hardening, allowusers does not include '$ME' -- rolling back"
    sudo rm -f /etc/ssh/sshd_config.d/99-newsfeed-hardening.conf
    sudo systemctl reload ssh
    exit 1
  fi
  echo "  sshd: $(sudo sshd -T | grep -E '^(passwordauthentication|permitrootlogin|allowusers)' | paste -sd' ' -)"
fi
if [ -f "$ROOT/deploy/51newsfeed-autoreboot" ]; then
  sudo install -m 0644 "$ROOT/deploy/51newsfeed-autoreboot" /etc/apt/apt.conf.d/
fi
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
  | sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null
sudo systemctl enable --now unattended-upgrades >/dev/null 2>&1 || true
echo "  unattended-upgrades: $(systemctl is-enabled unattended-upgrades 2>/dev/null)"
sudo sed -i 's/^ENABLED=.*/ENABLED="true"/' /etc/default/sysstat 2>/dev/null || true
sudo systemctl enable --now sysstat sysstat-collect.timer >/dev/null 2>&1 || true

step "python 3.13 via uv"
if [ ! -x "$ROOT/.venv/bin/python" ]; then
  have uv || { curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null; export PATH="$HOME/.local/bin:$PATH"; }
  have uv || export PATH="$HOME/.local/bin:$PATH"
  cd "$ROOT"
  uv venv --python 3.13 .venv >/dev/null
  uv pip install --python .venv/bin/python -q -r requirements.txt
fi
echo "  python: $("$ROOT/.venv/bin/python" -V)"
# `uv venv` does not install pip, so counting `pip list` output reported "0 installed" on a venv
# that was in fact fine -- and would equally have reported 0 on one that was broken. Import the
# packages the daemon actually needs instead.
"$ROOT/.venv/bin/python" - <<'PY'
import importlib.util, sys
need = ["aiohttp", "feedparser", "yaml", "rich", "rapidfuzz", "datasketch", "certifi"]
missing = [m for m in need if not importlib.util.find_spec(m)]
print("  imports ok:", ", ".join(m for m in need if m not in missing))
if missing:
    sys.exit("  !! missing from the venv: " + ", ".join(missing))
PY

step "directories"
mkdir -p "$ROOT"/{data,logs,backups,run,archive}
echo "  $(ls -d "$ROOT"/{data,logs,backups,run} | paste -sd' ' -)"

step "systemd units"
for u in newsfeed.service newsfeed-alerts.service newsfeed-alerts.timer; do
  [ -f "$ROOT/deploy/$u" ] || { echo "  !! missing $ROOT/deploy/$u"; exit 1; }
  # The captured units name the original home; rewrite to wherever this host actually puts it.
  sudo sed -e "s#/home/ubuntu/news-analyzer#$ROOT#g" \
           -e "s#^User=.*#User=$(id -un)#" -e "s#^Group=.*#Group=$(id -gn)#" \
           "$ROOT/deploy/$u" | sudo tee "/etc/systemd/system/$u" >/dev/null
  echo "  installed $u"
done
sudo systemctl daemon-reload
sudo systemctl enable newsfeed.service newsfeed-alerts.timer >/dev/null
echo "  enabled at boot: newsfeed.service newsfeed-alerts.timer"

step "done"
echo "  host is ready. The corpus is NOT restored and the daemon is NOT started;"
echo "  scripts/recover_vm.sh on the Mac does both."
