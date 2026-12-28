"""The concurrent polling daemon.

One asyncio task per source. Failure isolation is structural: a task that raises logs
and reschedules itself, and can neither stop the loop nor perturb another source's
schedule. Concurrency is bounded globally and, more importantly, per host.

Scheduling uses monotonic time throughout; wall-clock is read only when a timestamp is
about to be written. SQLite is a single writer, so every write is serialised behind one
lock rather than pretending the connection is concurrent.
"""

from __future__ import annotations

import asyncio
import sqlite3
import logging
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import aiohttp

from . import (backup, documents, fetch as fetch_mod, ingest, normalize, outages,
               publishers, tail)
from .db import connect, utcnow
from .determinism import sha256_bytes, stable_json
from .hostpolicy import HostPolicy
from .scheduler import Scheduler, SourceState
from .timestamps import ValidatedStamp

log = logging.getLogger("newsfeed.daemon")


# "Never flushed". Not 0.0: time.monotonic() counts from boot on Linux, so on a host up for less
# than monitoring.state_flush_sec -- the VM after every reboot, a fresh CI runner -- 0.0 made the
# first flush wait until that many seconds after boot. Found by the first CI run.
INITIAL_STATE_FLUSH = float("-inf")


# Startup history, run once per source before the first poll. Both used to read EVERY row the
# source ever had and sort it (EXPLAIN: "USE TEMP B-TREE FOR ORDER BY"): fetch_log has ~126k rows per
# source, and on the VM one source took 18-30 s, so polling began ~4 min after every restart (deploy
# 2026-12-28: start 21:19:15Z, first poll 21:23:31Z). Now each walks an index and stops early:
#  - cadence: only rows inside the cadence window can be used (the caller drops older ones), so
#    the window bound is added and the unary + leaves idx_articles_fetched as the only usable index.
#  - last body size: idx_fetch_log_source_time orders by started_at within the source. It feeds a
#    report counter only; on the 2026-12-28 snapshot it picks the same row as ORDER BY id for all
#    50 sources (19 rows corpus-wide have a started_at that steps back against id).
SEED_CADENCE_SQL = (
    "SELECT fetched_at FROM articles WHERE +source_id=? AND +revision_of IS NULL "
    "AND fetched_at >= ? ORDER BY fetched_at DESC LIMIT ?")
SEED_BYTES_SQL = (
    "SELECT bytes FROM fetch_log WHERE source_id=? AND http_status=200 AND bytes>0 "
    "ORDER BY started_at DESC, id DESC LIMIT 1")


class Daemon:
    def __init__(self, cfg, console=None, tail_filter=None) -> None:
        self.cfg = cfg
        self.console = console
        self.conn = connect(cfg)
        self.scheduler = Scheduler(cfg)
        self.hosts = HostPolicy(cfg)
        self.states: list[SourceState] = []
        self.stop = asyncio.Event()
        self.write_lock = asyncio.Lock()
        self.session: aiohttp.ClientSession | None = None
        self.started_wall: str = ""
        self.started_monotonic: float = 0.0
        self.health_events: list[str] = []
        # The first poll flushes immediately, which corrects the stale values a restart leaves
        # behind rather than waiting out a full interval. See INITIAL_STATE_FLUSH.
        self._last_state_flush: float = INITIAL_STATE_FLUSH
        self._stop_requested_at: float | None = None
        self.stopped_by_signal: str | None = None
        # Set on stop so an hourly backup in progress (copy + integrity_check, ~3 min on the VM,
        # under the write lock) is abandoned instead of outliving systemd's stop timeout.
        self._backup_cancel = threading.Event()
        self.doc_tier_set = set(cfg.get("documents.fetch_tiers"))
        self.filter = tail_filter or tail.TailFilter()
        self.colour = tail.supports_colour()
        # Actual terminal width, not a guess: a hardcoded width wraps every line on an
        # 80-column terminal, which defeats the point of one line per item.
        import shutil
        self.width = max(80, min(200, shutil.get_terminal_size((100, 24)).columns))
        self.shown = 0
        self.suppressed = 0
        # Tagging and entity matching run inline so the tail can show what an item IS,
        # not just that it arrived. Both are pure regex/dict work and cost microseconds.
        from .entities import EntityMatcher
        from .scoring import Scorer
        from .tagging import Tagger
        self._tagger = Tagger(cfg)
        self._matcher = EntityMatcher(cfg, self.conn)
        self._scorer = Scorer(cfg, self.conn)

    # ---------------------------------------------------------------- setup

    def load_sources(self) -> None:
        """Upsert the configured sources and build in-memory scheduling state."""
        now = utcnow()
        # url_include lives in config, not in the sources table: it is a decision about what to
        # ingest, not state the daemon discovers, so it belongs with the source definition and is
        # reloaded on every start. Compiled here so a bad pattern fails at startup rather than on
        # the first poll of that feed.
        import re as _re
        url_includes: dict[str, str] = {}
        for entry in self.cfg["sources"]:
            pat = entry.get("url_include")
            if pat:
                _re.compile(pat)          # raises now, not mid-poll, if the pattern is malformed
                url_includes[entry["key"]] = pat
        for entry in self.cfg["sources"]:
            host = self.hosts.register(entry["feed_url"], int(entry["tier"]))
            row = self.conn.execute(
                "SELECT * FROM sources WHERE feed_url=?", (entry["feed_url"],)
            ).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO sources(key,name,tier,feed_url,enabled,host,"
                    "poll_interval_sec,discovered_via,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (entry["key"], entry["name"], entry["tier"], entry["feed_url"],
                     1 if entry.get("enabled", True) else 0, host,
                     int(self.cfg.get("polling.default_interval_sec")),
                     "config:step2-verified", now, now),
                )
                row = self.conn.execute(
                    "SELECT * FROM sources WHERE feed_url=?", (entry["feed_url"],)
                ).fetchone()
            else:
                self.conn.execute("UPDATE sources SET host=?, updated_at=? WHERE id=?",
                                  (host, now, row["id"]))

            enabled = bool(row["enabled"]) and entry.get("enabled", True)
            state = SourceState(
                source_id=row["id"], key=row["key"], name=row["name"], tier=row["tier"],
                feed_url=row["feed_url"], host=host, enabled=enabled,
                status=row["status"], interval=float(row["poll_interval_sec"]),
                etag=row["etag"], last_modified=row["last_modified"],
                last_body_sha256=row["last_body_sha256"],
                last_success_wall=row["last_success_at"],
                last_attempt_wall=row["last_attempt_at"],
                url_include=url_includes.get(row["key"]),
                item_attribution=entry.get("attribution") == "item_source",
                identity_rule=entry.get("identity"),
            )
            self._seed_history(state)
            self.states.append(state)

    def _ensure_publishers(self) -> None:
        publishers.ensure(self.conn, self.cfg)

    def _seed_history(self, state: SourceState) -> None:
        """Restore observed publish cadence and last body size from the database.

        Without this a restart begins with no cadence memory, so every feed idles out to
        its ceiling regardless of how often it actually publishes. In the Step 3 run that
        left Economic Times sitting at the 600s maximum for half an hour.

        Historical wall-clock instants are mapped onto the monotonic clock by offset;
        scheduling still never reads wall-clock directly.
        """
        now_mono = time.monotonic()
        now_wall = datetime.now(timezone.utc)
        window_sec = float(self.cfg.get("polling.cadence_window_hours")) * 3600.0
        limit = int(self.cfg.get("polling.cadence_window_items"))

        cutoff = (now_wall - timedelta(seconds=window_sec)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        rows = self.conn.execute(SEED_CADENCE_SQL, (state.source_id, cutoff, limit)).fetchall()
        events: list[float] = []
        for row in reversed(rows):
            try:
                seen = datetime.strptime(row["fetched_at"].rstrip("Z"), "%Y-%m-%dT%H:%M:%S.%f")
            except ValueError:
                continue
            age = (now_wall - seen.replace(tzinfo=timezone.utc)).total_seconds()
            if 0 <= age <= window_sec:
                events.append(now_mono - age)
        state.item_events.extend(events)

        size = self.conn.execute(SEED_BYTES_SQL, (state.source_id,)).fetchone()
        if size:
            # So an all-304 run can still report what conditional GET actually saved.
            state.__dict__["_last_body_bytes"] = size["bytes"]

        if events:
            state.interval = self.scheduler.next_interval(state, now_mono, found_new=False)

    # ----------------------------------------------------------------- run

    async def run(self, duration_sec: float | None) -> None:
        self.started_wall = utcnow()
        self.started_monotonic = time.monotonic()
        existing = backup.running_pid(self.cfg)
        if existing:
            raise RuntimeError(
                f"a newsfeed daemon is already running as pid {existing}. "
                "Run `newsfeed stop` first -- two daemons writing one SQLite file is "
                "how a corpus gets corrupted.")
        backup.write_pidfile(self.cfg)
        self.load_sources()
        self._ensure_publishers()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._request_stop, sig)
            except NotImplementedError:              # not available on every platform
                signal.signal(sig, lambda *_: self._request_stop(sig))

        timeout = aiohttp.ClientTimeout(total=float(self.cfg.get("http.timeout_sec")))
        connector = fetch_mod.make_connector(limit=int(self.cfg.get("http.max_concurrency")))
        async with aiohttp.ClientSession(
            connector=connector, timeout=timeout,
            headers={"User-Agent": self.cfg.get("http.user_agent")},
        ) as session:
            self.session = session
            now = time.monotonic()
            rng = self.scheduler.rng
            tasks = []
            for offset, state in enumerate(self.states):
                if not state.enabled:
                    self._emit(f"[dim]{state.key}: disabled in config, not scheduled[/dim]")
                    continue
                # Stagger the first poll so six feeds do not open six sockets at t=0.
                state.next_due = now + rng.uniform(0.0, 3.0) + offset * 0.4
                tasks.append(asyncio.create_task(self._source_loop(state), name=state.key))

            if duration_sec:
                tasks.append(asyncio.create_task(self._stop_after(duration_sec), name="timer"))
            tasks.append(asyncio.create_task(self._backup_loop(), name="backup"))

            await self.stop.wait()

            # "Finish in-flight writes" means exactly that. Cancelling immediately
            # discards a poll that is mid-ingest -- PIB's cold start spends ~50s
            # recovering timestamps from 20 release pages, and cancelling there loses
            # the whole batch. So: give the loops a grace period to finish the poll
            # they are in, and only then cancel whatever is still stuck.
            grace = float(self.cfg.get("http.shutdown_grace_sec"))
            done, pending = await asyncio.wait(tasks, timeout=grace)
            if pending:
                self._emit(f"[yellow]{len(pending)} task(s) still running after "
                           f"{grace:.0f}s grace; cancelling[/yellow]")
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        saved = await self._final_save(float(self.cfg.get("http.shutdown_lock_wait_sec")))
        elapsed = time.monotonic() - (self._stop_requested_at or time.monotonic())
        self._emit(f"[green]clean exit[/green] {elapsed:.1f}s after stop was requested; "
                   f"final state save {'done' if saved else 'SKIPPED'}")
        # stdout is a file under systemd and block-buffered: without this the exit line is the one
        # most likely to be lost, which is how three SIGKILLed shutdowns left no trace in the log.
        sys.stdout.flush()

    async def _final_save(self, lock_wait: float) -> bool:
        """Persist source state and close, inside systemd's TimeoutStopSec. Returns whether saved.

        This used to take a full verified backup here as well. On the VM that is a ~860 MB copy plus
        PRAGMA integrity_check at 1/8 OCPU, and it was still running when systemd's 90s stop
        timeout SIGKILLed the process -- on every stop observed (2026-10-10, 10-11, 10-27), so this
        state save never ran at all. The backup is now opt-in (`backup.on_stop`); verified hourly
        backups and the on-start backup already bracket every stop.

        The write lock guarantees no partial batch is in flight. Waiting for it is BOUNDED: a poll
        that outlived the grace period still holds it, and an unbounded wait is the same failure
        again. If it is not acquired the save is skipped and said so; the periodic flush
        (monitoring.state_flush_sec) bounds what is lost.
        """
        try:
            await asyncio.wait_for(self.write_lock.acquire(), timeout=lock_wait)
        except asyncio.TimeoutError:
            self._emit(f"[red]write lock still held after {lock_wait:.0f}s[/red]: final state save "
                       "skipped; the last periodic flush stands")
            backup.clear_pidfile(self.cfg)
            return False
        try:
            self._persist_all_state()
            if self.cfg.get("backup.on_stop", False):
                try:
                    backup.make_backup(self.cfg, label="onstop")
                except Exception:
                    pass                      # a failed shutdown backup must not hang exit
            backup.clear_pidfile(self.cfg)
            self.conn.commit() if self.conn.in_transaction else None
            self.conn.close()
            return True
        finally:
            self.write_lock.release()

    def _request_stop(self, sig) -> None:
        if not self.stop.is_set():
            self._stop_requested_at = time.monotonic()
            self.stopped_by_signal = getattr(sig, "name", str(sig))
            self._backup_cancel.set()
            self._emit(f"\n[yellow]signal {getattr(sig, 'name', sig)} received[/yellow]: "
                       "finishing in-flight writes and closing cleanly")
            self.stop.set()

    async def _backup_loop(self) -> None:
        """Periodic verified snapshots. The corpus cannot be reconstructed if lost."""
        interval = float(self.cfg.get("backup.interval_sec"))
        if self.cfg.get("backup.on_start"):
            await self._take_backup()
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                await self._take_backup()
            except asyncio.CancelledError:
                return

    async def _record_outages(self) -> None:
        """Record global silences that have ended.

        This call is load-bearing and was missing for the whole of the first month's running:
        outages.backfill() existed, had a passing test, and had no caller anywhere outside that
        test. The 227 rows in ingestion_outages came from a one-off manual invocation, so every
        silence after it went unrecorded -- including a 16.5 minute one -- while v_ingestion_health
        and the coverage spine went on reading the table as if it were complete. An instrument
        nothing calls is not an instrument.

        backfill() scans fetch_log history and is idempotent, so running it on the housekeeping
        cadence records each outage on the first pass after it ends. A daemon cannot record its
        own silence while silent; recording it on return is the most that is possible.
        """
        if not self.cfg.get("monitoring.outage_backfill"):
            return
        try:
            threshold = float(self.cfg.get("monitoring.outage_threshold_sec"))
            # The scan runs in a thread on its OWN read-only connection (the daemon's connection
            # cannot cross threads: ProgrammingError), and the write lock is held only for the few
            # inserts. It used to run on the loop under the lock, sized for "~100 ms at 124k rows";
            # at 1.28M rows it took 1-3.7 min on the VM and froze the daemon before every backup
            # (L113/L114). A WAL reader sees committed rows only, which is all a scan of ended
            # silences needs.
            found = await asyncio.to_thread(self._scan_silences, threshold)
            async with self.write_lock:
                result = outages.backfill(self.conn, threshold, found=found)
                self.conn.commit()
            if result["rows_added"]:
                self._emit(f"[yellow]outage recorded[/yellow]: {result['rows_added']} new "
                           f"global silence(s) at {threshold:.0f}s, "
                           f"{result['blind_sec']/3600:.1f}h blind in total")
        except Exception as exc:
            if self.stop.is_set():
                return                       # interrupted by a stop: the next start rescans
            self._emit(f"[red]outage backfill error[/red]: {type(exc).__name__}: {exc}")

    def _scan_silences(self, threshold: float) -> list:
        """Runs in a worker thread. Interruptible by a stop, like the backup it precedes."""
        conn = sqlite3.connect(f"file:{self.cfg.db_path}?mode=ro", uri=True, timeout=30,
                               check_same_thread=False)
        done = threading.Event()
        threading.Thread(target=backup._interrupt_when, args=(self._backup_cancel, conn, done),
                         daemon=True).start()
        try:
            return outages.find_global_silences(conn, threshold)
        finally:
            done.set()
            conn.close()

    async def _take_backup(self) -> None:
        await self._record_outages()
        try:
            # Only the copy excludes writers (SQLite restarts backup() if another connection
            # writes the source). Verify, prune/gzip and the offsite mirror read the copy and the
            # backup directory, so they run with the lock released: held across them, every
            # hourly backup stalled ingestion writes for 5-19 minutes (L113/L114).
            async with self.write_lock:
                snap = await asyncio.to_thread(backup.copy_snapshot, self.cfg, None,
                                               self._backup_cancel)
            result = await asyncio.to_thread(backup.finish_backup, self.cfg, snap,
                                             self._backup_cancel)
            if result.verified:
                self._emit(f"[dim]backup {result.path.name}: {result.articles} articles, "
                           f"{result.bytes/1e6:.1f} MB, verified[/dim]")
            else:
                self._emit(f"[red]BACKUP FAILED VERIFICATION[/red]: {result.reason}")
        except backup.BackupCancelled as exc:
            self._emit(f"[yellow]backup abandoned[/yellow]: {exc}; the previous verified backup stands")
        except Exception as exc:
            self._emit(f"[red]backup error[/red]: {type(exc).__name__}: {exc}")

    async def _stop_after(self, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        self._emit(f"\n[cyan]run duration {seconds:.0f}s reached[/cyan]")
        self.stop.set()

    # -------------------------------------------------------- per-source loop

    async def _source_loop(self, state: SourceState) -> None:
        """One source. Isolated: anything raised here dies here."""
        while not self.stop.is_set():
            delay = max(0.0, state.next_due - time.monotonic())
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=delay)
                return                                   # stop requested while waiting
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                return

            now = time.monotonic()
            state.note_drift(now)
            try:
                # Shielded so a stop request cannot tear a poll in half. The loop still
                # exits promptly: it checks self.stop before starting the next one.
                await asyncio.shield(self._poll(state, now))
                # At the CALL SITE, not inside _poll: _poll has several early returns and a flush
                # placed at its end would silently skip the 304 and error paths.
                await self._flush_state_if_due()
            except asyncio.CancelledError:
                return
            except Exception as exc:                     # never let one feed kill the loop
                state.errors += 1
                state.consecutive_failures += 1
                log.exception("poll failed for %s", state.key)
                self._emit(f"[red]{state.key}: unhandled {type(exc).__name__}: {exc}[/red]")
                change = self.scheduler.update_health(state)
                if change:
                    self.health_events.append(change)
                    self._emit(f"[red]HEALTH {change}[/red]")
                self.scheduler.apply_backoff(state, time.monotonic(), None)

    def _timeout_for(self, state: SourceState) -> float:
        """Per-request timeout: http.host_timeout_sec[host] if set, else http.timeout_sec."""
        overrides = self.cfg.get("http.host_timeout_sec", {}) or {}
        return float(overrides.get(state.host, self.cfg.get("http.timeout_sec")))

    async def _poll(self, state: SourceState, scheduled_at: float) -> None:
        state.polls += 1
        started_wall = utcnow()
        state.last_attempt_wall = started_wall

        send_etag = state.etag if fetch_mod.usable_etag(state.etag)[0] else None
        async with self.hosts.slot(state.feed_url):
            result = await fetch_mod.fetch_feed(
                self.session, state.feed_url,
                etag=send_etag, last_modified=state.last_modified,
                timeout_sec=self._timeout_for(state),
            )
        now = time.monotonic()

        async with self.write_lock:
            log_id = self.conn.execute(
                "INSERT INTO fetch_log(source_id,started_at,finished_at,http_status,"
                "not_modified,response_ms,bytes,items_seen,items_new,error_class,error_msg) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (state.source_id, started_wall, utcnow(), result.status,
                 1 if result.not_modified else 0, result.elapsed_ms,
                 len(result.body or b""), 0, 0, result.error_class, result.error_msg),
            ).lastrowid

        # ---- transport-level outcomes -------------------------------------
        if result.error_class:
            state.errors += 1
            state.consecutive_failures += 1
            self._on_failure(state, now, None, f"{result.error_class}: {result.error_msg}")
            return

        if result.status in self.scheduler.retry_statuses:
            state.status_other += 1
            state.consecutive_failures += 1
            if result.status in (429, 503):
                # Item 5: zero throttling responses across one run is weak evidence that
                # the per-host spacing is polite enough. Accumulate it across runs so a
                # wrong ceiling shows up as a trend rather than as a ban.
                gaps = self.hosts.observed.get(state.host)
                async with self.write_lock:
                    self.conn.execute(
                        "INSERT INTO host_throttle_events(host,source_id,http_status,"
                        "retry_after,spacing_sec,occurred_at) VALUES (?,?,?,?,?,?)",
                        (state.host, state.source_id, result.status, result.retry_after,
                         (sum(gaps) / len(gaps)) if gaps else None, utcnow()),
                    )
                self._emit(f"[red]THROTTLED {state.host} HTTP {result.status}[/red] "
                           f"retry_after={result.retry_after}")
            self._on_failure(state, now, result.retry_after, f"HTTP {result.status}")
            return

        if result.status and result.status >= 400:
            state.status_other += 1
            state.consecutive_failures += 1
            self._on_failure(state, now, None, f"HTTP {result.status}")
            return

        state.consecutive_failures = 0
        change = self.scheduler.update_health(state)
        if change:
            self.health_events.append(change)
            self._emit(f"[green]HEALTH {change}[/green]")

        if result.not_modified:
            state.status_304 += 1
            state.bytes_avoided += state.__dict__.setdefault("_last_body_bytes", 0)
            self._on_success(state, now, found_new=False, result=result)
            return

        state.status_200 += 1
        body = result.body or b""
        state.bytes_downloaded += len(body)
        state.__dict__["_last_body_bytes"] = len(body)

        # PIB never returns 304. That is normal for that source, not a fault: detect
        # novelty by body hash instead of treating the missing 304 as a problem.
        body_hash = sha256_bytes(body)
        changed = body_hash != state.last_body_sha256
        # Recorded on EVERY poll so that "stored nothing" can be told apart from "nothing new to
        # store". Without this the two are indistinguishable and a dead parser reads as healthy.
        async with self.write_lock:
            self.conn.execute(
                "UPDATE fetch_log SET body_sha256=?, body_changed=? WHERE id=?",
                (body_hash, 1 if changed else 0, log_id))
        if not changed:
            state.unchanged_200 += 1
            self._on_success(state, now, found_new=False, result=result, body_hash=body_hash)
            return

        await self._ingest(state, result, log_id, now, body_hash)

    # ------------------------------------------------------------- ingestion

    async def _ingest(self, state, result, log_id, now, body_hash) -> None:
        report, items = ingest.parse_feed(result.body, result.fetched_at, self.cfg)

        # Per-source URL filter, applied before anything is stored. Some official feeds mix
        # categories: the ECB publishes press releases, speeches and interviews together and only
        # /press/pr/ items are press releases. Dropping them here rather than downstream keeps the
        # corpus free of material we never intended to ingest, and the count is reported so a
        # filter that silently matches nothing is visible rather than looking like a quiet feed.
        if state.url_include is not None:
            import re as _re
            keep = [it for it in items if _re.search(state.url_include, it.url)]
            dropped = len(items) - len(keep)
            if dropped:
                self._emit(f"[dim]{state.key}: url_include dropped {dropped} of {len(items)} "
                           f"item(s)[/dim]")
            if keep or not items:
                items = keep
            else:
                self._emit(f"[yellow]{state.key}: url_include matched NONE of {len(items)} "
                           f"items -- check the pattern[/yellow]")
                items = keep

        # Identity is (url, content), not url alone -- an item whose URL we have seen but
        # whose content changed is a revision, and must still reach store() so the
        # suppression is logged rather than vanishing.
        #
        # Items we have already stored verbatim are dropped here rather than being
        # re-offered to store(). SQLite evaluates BEFORE INSERT triggers *before* it
        # checks UNIQUE constraints, so re-offering a known row does not produce a quiet
        # uniqueness skip: it produces a trigger abort. A re-seen PIB item carries
        # fallback_fetched_at with no error bar (it was never re-resolved this poll) and
        # so trips the t0-precision trigger. Filtering here is both the correctness fix
        # and a large saving: PIB now does ~2 document fetches a poll instead of
        # re-attempting 20 inserts.
        # Partitioned on fetch identity -- exact stored bytes -- so this filter cannot
        # be invalidated by a normaliser change.
        async with self.write_lock:
            fresh, already_known = ingest.partition(self.conn, state.source_id, items)

        # Elapsed since this source's previous successful poll. For a source with no
        # usable feed timestamp this IS the precision of t0 (item 1).
        if state.last_success_monotonic is not None:
            uncertainty = now - state.last_success_monotonic
        elif state.last_success_wall:
            uncertainty = max(0.0, (
                datetime.now(timezone.utc)
                - datetime.strptime(state.last_success_wall, "%Y-%m-%dT%H:%M:%S.%fZ")
                .replace(tzinfo=timezone.utc)
            ).total_seconds())
        else:
            uncertainty = None                     # first ever observation: unbounded

        for item in fresh:
            item.our_detection_sec = None if uncertainty is None else round(uncertainty, 3)
            await self._resolve_t0(state, item, uncertainty)

        async with self.write_lock:
            stored = ingest.store_atomic(self.conn, state.source_id, fresh, self.cfg, log_id,
                                         item_attribution=state.item_attribution,
                                         identity_rule=state.identity_rule)
            stored.idempotent_skips += already_known
            self.conn.execute(
                "UPDATE fetch_log SET items_seen=?, items_new=? WHERE id=?",
                (report.items_returned, stored.articles_written, log_id))
            if report.assessment:
                a = report.assessment
                self.conn.execute(
                    "UPDATE sources SET timestamp_trust=?, ts_sample_count=?, "
                    "ts_distinct_count=?, ts_missing_count=?, ts_future_count=? WHERE id=?",
                    (a.verdict, a.sample_count, a.distinct_count, a.missing_count,
                     a.future_count, state.source_id))

        state.new_articles += stored.articles_written
        for line in stored.trigger_aborts:
            self._emit(f"[red]TRIGGER ABORT {state.key}: {line}[/red]")
        for line in stored.suppressions:
            self._emit(f"[yellow]SUPPRESSED {state.key}: {line}[/yellow]")
        for line in stored.revision_details:
            self._emit(f"[cyan]REVISION {state.key}: {line}[/cyan]")

        if stored.articles_written:
            state.item_events.append(now)
            async with self.write_lock:
                self._tail_new_articles(state, log_id)
        self._on_success(state, now, found_new=bool(stored.articles_written),
                         result=result, body_hash=body_hash)

    def _tail_new_articles(self, state, log_id: int) -> None:
        """Render the items this poll actually added, with their provenance."""
        rows = self.conn.execute(
            "SELECT a.* FROM articles a JOIN raw_payloads r ON r.id = a.raw_payload_id "
            "WHERE r.fetch_log_id = ? AND a.source_id = ? AND a.revision_of IS NULL "
            "ORDER BY (SELECT v.published_at FROM v_article_published v WHERE v.article_id=a.id) DESC", (log_id, state.source_id)).fetchall()
        for row in rows:
            tags = self._tagger.tag(row["title_raw"], row["summary_raw"])
            self._tagger.store(self.conn, row["id"], tags)
            hits = self._matcher.match(row["title_raw"], row["summary_raw"])
            if hits:
                self._matcher.store(self.conn, row["id"], hits)

            sectors = [t.tag for t in tags if t.tag_type == "sector"]
            display = [t.tag for t in tags] or []
            severity, _ = self._scorer.severity_hits(
                f"{row['title_raw']} {row['summary_raw'] or ''}")
            specificity = self._scorer.entity_specificity([row["id"]])
            freshness, _ = self._scorer.freshness(
                row["published_at"], row["published_at_trust"], utcnow())
            w = self._scorer.w
            # Corroboration is omitted: the second outlet has not arrived yet. Marked
            # provisional on screen rather than quietly scored as zero corroboration.
            score = (w["tier"] * self._scorer.tier_weight.get(state.tier, 0.35)
                     + w["severity"] * severity + w["entity"] * specificity
                     + w["freshness"] * freshness)

            if not self.filter.accepts(tier=state.tier, publisher=state.host,
                                       tags=set(sectors), importance=score):
                self.suppressed += 1
                continue
            self.shown += 1
            latency = row["detection_latency_sec"]
            for line in tail.render(
                when=row["fetched_at"][11:19], tier=state.tier, source_key=state.key,
                importance=score, provisional=True, tags=display,
                title=row["title_raw"], trust=row["published_at_trust"],
                uncertainty_sec=row["t0_uncertainty_sec"],
                latency_sec=latency if latency and latency > 0 else None,
                width=self.width, colour=self.colour,
            ):
                self._emit(line)

    async def _resolve_t0(self, state, item, uncertainty) -> None:
        """Recover a real timestamp from the source document where the feed has none."""
        needs = (
            item.stamp.trust == "untrusted"
            and self.cfg.get("documents.recover_timestamps")
            and state.tier in self.doc_tier_set
        )
        if needs and any(h in item.url for h in self.cfg.get("documents.hosts_without_dates")):
            # Verified by hand to publish no date in any server-rendered form. Do not
            # spend a Tier 0 host's request budget failing, and do not pollute the
            # selector-health metric with a permanent 0%.
            item.stamp.flags.append("doc_date_unavailable")
            needs = False

        if needs and not documents.rules_for(item.url, self.cfg):
            # No date rule for this host. Fetching 30 SEBI pages to fail 30 times is
            # neither useful nor polite; record the gap once per article and move on.
            async with self.write_lock:
                self.conn.execute(
                    "UPDATE sources SET doc_attempts = doc_attempts + 1 WHERE id=?",
                    (state.source_id,))
                documents.record_failure(self.conn, state.source_id, documents.DocumentResult(
                    url=item.url, failure_stage="selector",
                    failure_detail="no date rule configured for this host"), self.cfg)
            item.stamp.flags.append("doc_recovery_failed:no_rule")
            needs = False

        if needs:
            async with self.hosts.slot(item.url):
                doc = await documents.fetch_document(self.session, item.url, self.cfg)
            doc = documents.recover_timestamp(doc, self.cfg)
            item.document = doc

            async with self.write_lock:
                self.conn.execute(
                    "UPDATE sources SET doc_attempts = doc_attempts + 1 WHERE id=?",
                    (state.source_id,))
                if doc.recovered and doc.recovered_at <= item.fetched_at:
                    self.conn.execute(
                        "UPDATE sources SET doc_successes = doc_successes + 1 WHERE id=?",
                        (state.source_id,))
                else:
                    if doc.recovered:
                        doc.failure_stage = "date_parse"
                        doc.failure_detail = "recovered date is later than the fetch"
                        doc.recovered_at = None
                    documents.record_failure(self.conn, state.source_id, doc, self.cfg)

            if doc.recovered:
                item.stamp = ValidatedStamp(
                    published_at_raw=item.stamp.published_at_raw,
                    published_at=doc.recovered_at,
                    trust="document",
                    flags=[f"doc_date:{self.cfg.get('documents.extractor_version')}",
                           f"doc_rule:{doc.rule_name}"],
                )
                item.t0_uncertainty_sec = None
                return
            item.stamp.flags.append(f"doc_recovery_failed:{doc.failure_stage}")

        if "fallback_fetched_at" in item.stamp.flags:
            if uncertainty is None:
                item.stamp.flags.append("t0_unbounded")
                item.t0_uncertainty_sec = None
            else:
                item.t0_uncertainty_sec = round(uncertainty, 3)

    # -------------------------------------------------------------- outcomes

    def _on_failure(self, state, now, retry_after, why) -> None:
        delay = self.scheduler.apply_backoff(state, now, retry_after)
        change = self.scheduler.update_health(state)
        if change:
            self.health_events.append(change)
            self._emit(f"[red]HEALTH {change}[/red]  ({why})")
        self._emit(f"[yellow]{state.key}: {why}; backing off {delay:.0f}s "
                   f"(failure {state.consecutive_failures})[/yellow]")

    def _on_success(self, state, now, *, found_new, result, body_hash=None) -> None:
        state.last_success_monotonic = now
        state.last_success_wall = utcnow()
        usable, _ = fetch_mod.usable_etag(result.etag)
        if usable:
            state.etag = result.etag
        if result.last_modified:
            state.last_modified = result.last_modified
        if body_hash:
            state.last_body_sha256 = body_hash
        self.scheduler.schedule_next(state, now, found_new=found_new)

    async def _flush_state_if_due(self) -> None:
        """Write the daemon-held source columns to the database on a cadence.

        These columns -- last_success_at, last_attempt_at, status, consecutive_failures,
        poll_interval_sec -- used to be written ONLY by the graceful-shutdown path, so while the
        daemon ran they stayed frozen at its start time and `sources.updated_at` froze with them.
        v_source_health, v_ingestion_health and v_story_t0_corrected all read them, which means a
        dead source would have shown its last good values indefinitely.

        This is the third column in this build that monitoring read and nothing kept current, after
        last_item_at having no writer and outages.backfill having no caller. The pattern is the
        fault, not the individual column.

        Piggybacked on polling rather than given its own task: no extra timer to fail silently, and
        it is naturally rate-limited to one write pass per interval however busy the daemon is.
        """
        interval = float(self.cfg.get("monitoring.state_flush_sec"))
        now = time.monotonic()
        if now - self._last_state_flush < interval:
            return
        self._last_state_flush = now
        async with self.write_lock:
            self._persist_all_state()
            self.conn.commit()

    def _persist_all_state(self) -> None:
        for state in self.states:
            self.conn.execute(
                "UPDATE sources SET etag=?, last_modified=?, last_body_sha256=?, "
                "poll_interval_sec=?, status=?, enabled=?, consecutive_failures=?, "
                "last_success_at=?, last_attempt_at=?, updated_at=? WHERE id=?",
                (state.etag, state.last_modified, state.last_body_sha256,
                 int(state.interval), state.status, 1 if state.enabled else 0,
                 state.consecutive_failures, state.last_success_wall,
                 state.last_attempt_wall, utcnow(),
                 state.source_id),
            )

    def _emit(self, message: str) -> None:
        if self.console is not None:
            self.console.print(message, highlight=False)
        log.info(message)
