# RECOVERY.md — getting ingestion back after losing the VM

The ingestion host is an Oracle Always Free instance, and Oracle's own documentation says idle
Always Free instances **may be reclaimed**. This VM measures CPU p95 ≈ 0.5% against a 20%
threshold, so it meets the idle definition squarely. The decision taken is **no Pay-As-You-Go
upgrade and no synthetic load: recover fast instead.** This file is the other half of that bargain.
If it is not current and tested, the bargain is not real.

Oracle does not document what reclamation *does* — stop, terminate, whether the boot volume
survives. Assume total loss of the instance. The corpus is not at risk: it lives in `archive/` on
the Mac as one verified base plus an append-only delta chain.

**Measured time to recover: 2m 52s** from a genuinely bare Ubuntu 24.04 host, to a daemon polling
all 24 sources with every host-side test suite passing. See *Measured* below for what that number
does and does not promise.

---

## Recover

One command, run **on the Mac**:

```sh
./scripts/recover_vm.sh ubuntu@<new-ip>
```

Options: `--key PATH` (default: the path in `.vm_key`), `--remote-root PATH`,
`--no-start` to stop before starting the daemon, `--dry-run` to check reachability and change
nothing.

The Mac drives recovery because the Mac holds the archive. The corpus is rebuilt and verified **on
the Mac**, and the new host receives one finished database — it never replays a delta chain on
1/8 OCPU.

### Before that: create the instance

In the Oracle console, create a Compute instance:

- Shape `VM.Standard.E2.1.Micro` (Always Free), image **Ubuntu 24.04** (Minimal is fine)
- Region: any; the original was India South (Hyderabad)
- **Boot volume: 150 GB**, not the 50 GB default. Retention holds ~12× the database, so 50 GB
  runs out in about four months at the measured 30 MB/day. The bootstrap warns below 60 GB.
- Add the public half of the key named in `.vm_key` as the SSH key, so no new key is needed
- Security list: ingress TCP 22 only. Nothing else is needed — the daemon only makes outbound
  connections.

Then check the feeds are reachable from the new region **before** restoring anything, because the
PIB, RBI and SEBI endpoints sit behind WAFs that have blocked cloud ranges before:

```sh
ssh -i "$(cat .vm_key)" ubuntu@<new-ip> \
  'cd news-analyzer 2>/dev/null || true; for u in \
     https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3 \
     https://www.rbi.org.in/pressreleases_rss.xml \
     https://www.sebi.gov.in/sebirss.xml ; do \
     printf "%s %s\n" "$(curl -s -o /dev/null -w %{http_code} --max-time 25 "$u")" "$u"; done'
```

A Tier 0 source returning 403 is a stop condition, not a warning. Pick another region.

---

## What the two scripts do

`scripts/recover_vm.sh` (Mac) drives nine phases and times each one:

| phase | what |
|---|---|
| 0 | reach the target, print OS and arch |
| 1 | rebuild the corpus with `archive.rebuild()`: `migrate()` over `archive/base-*.db.gz`, then every `archive/delta-*.ndjson.gz`; refuse to ship it if `integrity_check` or `foreign_key_check` fails, or if its tables, views, triggers and indexes differ from a database built from the migration files alone |
| 2 | `rsync` the code tree, plus `.ntfy_topic` |
| 3 | run `scripts/bootstrap_vm.sh` on the target |
| 4 | transfer the rebuilt database |
| 5 | confirm it on the target: article count, integrity, pending migrations, enabled sources |
| 6 | run the suites that must pass on the host itself |
| 7 | start `newsfeed.service` and `newsfeed-alerts.timer`, then `boot_check.sh` |
| 8 | rewrite `.vm_host` so the Mac's puller, watcher and deploy script follow the new box |

`scripts/bootstrap_vm.sh` (target) is idempotent — re-run a half-finished one:

1. **preflight** — OS, arch, memory, disk; warns under 60 GB disk or 900 MB RAM
2. **packages** — `curl ca-certificates rsync gzip sysstat unattended-upgrades sqlite3`
3. **swap** — 2 GB, *and an `/etc/fstab` entry*, or it is gone after the first reboot
4. **security** — purge `rpcbind`; install the sshd hardening drop-in (validated with `sshd -t`
   **before** reload, since a bad config here locks the host out); enable `unattended-upgrades`
   with automatic reboot at 20:30 UTC; enable `sysstat`
5. **python** — `uv venv --python 3.13` and `requirements.txt`
6. **directories** — `data logs backups run archive`
7. **systemd** — install the three units from `deploy/`, rewriting paths and user for this host,
   and `enable` them at boot

The unit files and config drop-ins in `deploy/` were **captured from the running VM**, not
retyped, so what recovery installs is byte-identical to what was proven to work.

---

## Verify a recovery

```sh
ssh ... ./scripts/boot_check.sh     # unit active AND the DB got a clean poll: both, not either
./.venv/bin/python scripts/pull_archive.py --verify
./.venv/bin/python scripts/mac_watch.py
```

Then confirm the alarms are live, both directions:

```sh
ssh ... sudo systemctl stop newsfeed.service    # wait >15 min: a liveness push must arrive
ssh ... sudo systemctl start newsfeed.service   #  a RECOVERED push must arrive
```

An alarm channel nobody has watched fire is not an alarm channel.

---

## Measured

A real run against a scratch Ubuntu 24.04 VM (1 GB RAM, 2 vCPU, 20 GB disk — deliberately under
the 60 GB floor, to confirm the preflight warning fires). The host was stripped first: `rsync`,
`sqlite3`, `sysstat`, `unattended-upgrades` purged, `uv` and its Python cache deleted, apt lists
emptied, swap off and removed from fstab, all units removed.

| phase | time |
|---|---|
| 1. rebuild + verify the corpus on the Mac | 10s |
| 2. push code (tar over ssh) | 1s |
| 3. bootstrap: apt, swap, security, uv + Python 3.13, systemd | 1m 33s |
| 3b. prove a fresh SSH session survives hardening | 0s |
| 4. transfer and install the 208 MB database | 3s |
| 5. confirm it on the target | 2s |
| 6. six test suites on the host | 2s |
| 7. start the daemon and confirm polling | 1m 1s |
| 8. repoint `.vm_host` / `.vm_root` | 0s |
| **total** | **2m 52s** |

Phase 7 is almost entirely a deliberate 60-second wait before checking that polling started, not
work. Real work is about **1m 50s**, dominated by `apt` and by building the virtualenv.

**What this does and does not promise.**

- The scratch VM was **arm64** under Apple's Virtualization.framework; the real target is **x86_64
  at 1/8 OCPU**. Phase 3 is CPU- and apt-bound and will be slower there — plausibly 2–3×.
- Phase 4 took 3s over a local link. The measured Mac↔Oracle link runs at ~4 MB/s, so 208 MB is
  about **50s** over the real link.
- Phases 1 and 2 happen on the Mac and are unaffected.

A realistic estimate for the real thing is **5–10 minutes**, and the measured 2m 52s is a floor,
not a promise.

**The real exposure is discovery, not recovery.** The Mac watcher probes every 30 minutes and only
while the Mac is awake, so noticing takes 0–30 minutes at best and arbitrarily long if the Mac is
asleep. Recovery is minutes; discovery can be hours. Closing that needs a third-party cron, which
is a known and accepted hole.

### Re-testing this runbook

The scratch VM definition is `deploy/recovery-target.lima.yaml` (needs `brew install lima`):

```sh
limactl start --name=recovery-target --tty=false deploy/recovery-target.lima.yaml
# add a ~/.ssh/config alias for it, then:
./scripts/recover_vm.sh recovery-target --key ~/.lima/_config/user --no-start
limactl delete --force recovery-target
```

Use `--no-start`. Starting the daemon on a scratch host makes it a second poller hitting real
publishers, and the test does not need it. Afterwards, restore `.vm_host` and `.vm_root` to the
real host — phase 8 rewrites them, and leaving them pointed at a deleted VM is how the archive pull
silently stops.

### Data loss on recovery

Whatever arrived on the VM since the last successful Mac pull. The pull runs daily and catches up
on wake, so the exposure is **up to ~24 hours of articles** — about 2,200 — plus anything the VM
had not yet written when it vanished. `fetch_identity` is a plain SHA-256 over stored bytes, so a
later re-fetch of the same item is idempotent and will not duplicate; but a feed that has already
rotated the item out is gone for good. Pulling more often shrinks this linearly.

---

## Faults this runbook already contains fixes for

Each of these was found by running it, not by reasoning about it.

- **The remote directory did not exist**, so `rsync` failed on the first phase that touched the
  target. The driver now creates it.
- **`RECOVERY.md` was in the rsync file list before it existed**, which aborted the whole transfer.
  rsync fails the batch on a missing source, so a stale file list breaks recovery entirely.
- **Swap must be in `/etc/fstab`**, not merely `swapon`'d. The original VM got this right only
  because it was checked; a recovery that forgets it loses swap at the first reboot, on a 1 GB box
  running `MemoryMax=800M`.
- **`sshd -t` before `systemctl reload ssh`.** Installing the hardening drop-in without validating
  it first can lock the host out, and the console is the only way back.
- **The captured units name `/home/ubuntu/news-analyzer`.** The bootstrap rewrites the path and the
  `User=`/`Group=` for whatever host it is run on, so a different username does not silently
  produce a unit that cannot start.
- **macOS AppleDouble files.** `rsync` excludes `._*`; without that, 27 binary sidecars land in
  `newsfeed/migrations/` and `pending()` dies with `UnicodeDecodeError`, leaving a host that cannot
  migrate. This is not hypothetical — it happened on the first VM.
