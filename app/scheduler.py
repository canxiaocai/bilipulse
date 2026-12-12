import asyncio
import logging
from collections.abc import Coroutine
from datetime import datetime, timedelta
from typing import Any, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.bilibili.collectors import FAST_PULSE_INTERVAL_MINUTES, CrawlService
from app.database import Database

logger = logging.getLogger(__name__)

JOB_ID = "bilibili_monitor_crawl"
FAST_PULSE_JOB_ID = "bilibili_monitor_fast_pulse"
FAST_PULSE_STAGGER_SECONDS = 30
RETENTION_JOB_ID = "bilibili_monitor_retention"
RETENTION_INTERVAL_HOURS = 6
_UNSET = object()


class SchedulerManager:
    """Manages periodic background crawling and maintenance using APScheduler."""

    def __init__(self, database: Database, crawl_service: CrawlService) -> None:
        self.db = database
        self.crawl_service = crawl_service
        self.scheduler = AsyncIOScheduler()
        self._started = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def spawn_background_task(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        name: Optional[str] = None,
    ) -> asyncio.Task[Any]:
        """Track a fire-and-forget task, remove on completion, and log unexpected errors."""
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(done_task)
            try:
                done_task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Background task %s failed", done_task.get_name())

        task.add_done_callback(_on_done)
        return task

    def start(self) -> None:
        if not self._started:
            self.scheduler.start()
            self._started = True
        self.reschedule()

        self.spawn_background_task(self._startup_maintenance(), name="startup_maintenance")

        # Check & crawl accounts lacking snapshots asynchronously so port binding never blocks
        self.spawn_background_task(
            self._safe_detect_and_crawl_missing(),
            name="startup_missing_crawl",
        )

    def shutdown(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        if self._started:
            self.scheduler.shutdown(wait=False)
            self._started = False

    async def _safe_crawl(self, force_sync_videos: bool = False) -> None:
        try:
            result = await self.crawl_service.run_crawl_all(
                force_sync_videos=force_sync_videos,
                wait=True,
            )
            if isinstance(result, dict) and result.get("skipped"):
                logger.info(
                    "Scheduled crawl skipped: %s",
                    result.get("reason", "unknown"),
                )
        except Exception:
            logger.exception("Scheduled crawl task failed")

    async def _safe_fast_pulse(self) -> None:
        try:
            await self.crawl_service.run_fast_pulse()
        except Exception:
            logger.exception("Scheduled fast pulse task failed")

    async def _safe_detect_and_crawl_missing(self) -> None:
        try:
            def _find_missing() -> list[str]:
                with self.db.read_session() as conn:
                    enabled_accounts = self.db.get_enabled_accounts()
                    missing: list[str] = []
                    for acc in enabled_accounts:
                        uid = str(acc["uid"]).strip()
                        if not uid:
                            continue
                        row = conn.execute(
                            "SELECT 1 FROM account_snapshots WHERE uid = ? LIMIT 1",
                            (uid,),
                        ).fetchone()
                        if row is None:
                            missing.append(uid)
                    return missing

            missing_uids = await asyncio.to_thread(_find_missing)
            if missing_uids:
                await self._safe_crawl_missing(missing_uids)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Startup missing-account detection failed")

    async def _safe_crawl_missing(self, uids: list[str]) -> None:
        for uid in uids:
            try:
                await self.crawl_service.run_crawl(uid=uid, force_sync_videos=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Startup crawl task failed for UID %s", uid)

    async def _safe_warm_hot_caches(self) -> None:
        if not hasattr(self.db, "warm_hot_caches"):
            return

        def _warm_default() -> int:
            # Load the first dashboard right away, not every account's full
            # history. Other charts are loaded once when a user opens them.
            if hasattr(self.db, "resolve_dashboard_uid"):
                return self.db.warm_hot_caches(uids=[self.db.resolve_dashboard_uid()], recent_only=True)
            return self.db.warm_hot_caches()

        try:
            warmed = await asyncio.to_thread(_warm_default)
            if warmed > 0:
                logger.info("Warmed in-memory hot read caches for %d account(s)", warmed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Startup hot cache warming failed")

    async def _startup_maintenance(self) -> None:
        # Pruning invalidates the hot caches. Avoid racing it with the warmup
        # or reading the same launch profiles from two jobs on a cold disk.
        await self._safe_prune_snapshots(warm_profiles=False)
        await self._safe_warm_hot_caches()
        await self._safe_warm_launch_profiles(initial_delay_sec=5.0)

    async def _safe_prune_snapshots(self, *, warm_profiles: bool = True) -> None:
        if not hasattr(self.db, "prune_old_snapshots"):
            return
        try:
            result = await asyncio.to_thread(self.db.prune_old_snapshots)
            deleted = result.get("deleted_snapshots", 0) if isinstance(result, dict) else 0
            if deleted:
                logger.info(
                    "Pruned %d expired snapshot(s) (retention=%s days)",
                    deleted,
                    result.get("retention_days"),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled snapshot retention task failed")
        if warm_profiles and hasattr(self.db, "warm_launch_profiles_batch"):
            await self._safe_warm_launch_profiles(initial_delay_sec=0.0, max_batches=12)

    async def _safe_warm_launch_profiles(
        self,
        *,
        initial_delay_sec: float = 0.0,
        batch_size: int = 20,
        max_batches: int = 60,
    ) -> None:
        """Gently backfill settled video launch profiles in small batches so clicks never hit cold HDD."""
        if not hasattr(self.db, "warm_launch_profiles_batch"):
            return
        try:
            if initial_delay_sec > 0:
                await asyncio.sleep(initial_delay_sec)
            total_built = 0
            for _ in range(max_batches):
                built = await asyncio.to_thread(
                    self.db.warm_launch_profiles_batch,
                    batch_size=batch_size,
                    peer_days=90,
                )
                total_built += built
                if built < batch_size:
                    break
                await asyncio.sleep(0.25)
            if total_built > 0:
                logger.info("Warmed %d settled video launch profile(s)", total_built)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background launch profile warming failed")

    def _ensure_retention_job(self) -> None:
        if not self._started or not hasattr(self.db, "prune_old_snapshots"):
            return
        if self.scheduler.get_job(RETENTION_JOB_ID) is None:
            self.scheduler.add_job(
                self._safe_prune_snapshots,
                trigger=IntervalTrigger(hours=RETENTION_INTERVAL_HOURS),
                id=RETENTION_JOB_ID,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )

    def _compute_fast_pulse_start(
        self,
        crawl_next_run: Optional[datetime],
    ) -> Optional[datetime]:
        """Compute a staggered first-run timestamp for fast pulse so it never phase-locks with full crawl."""
        if crawl_next_run is None:
            return None
        pulse_delta = timedelta(minutes=FAST_PULSE_INTERVAL_MINUTES)
        stagger = timedelta(seconds=FAST_PULSE_STAGGER_SECONDS)
        now = datetime.now(crawl_next_run.tzinfo)
        min_first_run = now + timedelta(seconds=max(15, (FAST_PULSE_INTERVAL_MINUTES * 60) // 2))
        candidate = crawl_next_run + stagger
        while candidate - pulse_delta >= min_first_run:
            candidate -= pulse_delta
        while candidate < min_first_run:
            candidate += pulse_delta
        return candidate

    def _sync_fast_pulse_job(
        self,
        interval_minutes: int,
        enabled_count: int,
        *,
        crawl_next_run: Optional[datetime] = None,
        force_realign: bool = False,
    ) -> None:
        existing_fast = self.scheduler.get_job(FAST_PULSE_JOB_ID)
        if enabled_count <= 0 or interval_minutes <= FAST_PULSE_INTERVAL_MINUTES:
            if existing_fast:
                self.scheduler.remove_job(FAST_PULSE_JOB_ID)
            return

        if (
            not force_realign
            and existing_fast
            and isinstance(existing_fast.trigger, IntervalTrigger)
            and int(existing_fast.trigger.interval.total_seconds())
            == FAST_PULSE_INTERVAL_MINUTES * 60
        ):
            return

        if existing_fast:
            self.scheduler.remove_job(FAST_PULSE_JOB_ID)

        start_date = self._compute_fast_pulse_start(crawl_next_run)
        trigger = (
            IntervalTrigger(minutes=FAST_PULSE_INTERVAL_MINUTES, start_date=start_date)
            if start_date is not None
            else IntervalTrigger(minutes=FAST_PULSE_INTERVAL_MINUTES)
        )
        self.scheduler.add_job(
            self._safe_fast_pulse,
            trigger=trigger,
            id=FAST_PULSE_JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info(
            "Scheduled fast-tier video pulse every %d minute(s) for %d account(s)",
            FAST_PULSE_INTERVAL_MINUTES,
            enabled_count,
        )

    def reschedule(self) -> None:
        if not self._started:
            return
        self._ensure_retention_job()
        pub = self.db.get_public_settings()
        enabled_accounts = self.db.get_enabled_accounts()
        existing = self.scheduler.get_job(JOB_ID)

        if not enabled_accounts:
            if existing:
                self.scheduler.remove_job(JOB_ID)
            self._sync_fast_pulse_job(0, 0)
            logger.info("Crawl scheduler paused (no enabled accounts)")
            return

        interval = max(1, int(pub["interval_minutes"]))
        if existing and isinstance(existing.trigger, IntervalTrigger):
            if int(existing.trigger.interval.total_seconds()) == interval * 60:
                self._sync_fast_pulse_job(
                    interval,
                    len(enabled_accounts),
                    crawl_next_run=existing.next_run_time,
                    force_realign=False,
                )
                logger.info(
                    "Kept existing %d minute(s) crawl schedule for %d account(s)",
                    interval,
                    len(enabled_accounts),
                )
                return

        if existing:
            self.scheduler.remove_job(JOB_ID)

        crawl_job = self.scheduler.add_job(
            self._safe_crawl,
            trigger=IntervalTrigger(minutes=interval),
            id=JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._sync_fast_pulse_job(
            interval,
            len(enabled_accounts),
            crawl_next_run=crawl_job.next_run_time,
            force_realign=True,
        )
        logger.info(
            "Scheduled crawl every %d minute(s) for %d account(s)",
            interval,
            len(enabled_accounts),
        )

    def get_status(
        self,
        uid: Optional[str] = None,
        *,
        pub_settings: Optional[dict[str, Any]] = None,
        latest_snapshot: Any = _UNSET,
    ) -> dict[str, Any]:
        pub = pub_settings if pub_settings is not None else self.db.get_public_settings(uid=uid)
        enabled_accounts = self.db.get_enabled_accounts()
        job = self.scheduler.get_job(JOB_ID) if self._started else None
        next_run: Optional[str] = None
        if job and job.next_run_time:
            next_run = job.next_run_time.isoformat()

        if latest_snapshot is _UNSET:
            latest: Optional[dict[str, Any]] = None
            if pub["uid"]:
                latest, _ = self.db.get_latest_two_snapshots(pub["uid"])
        else:
            latest = latest_snapshot

        return {
            "running": bool(self._started and self.scheduler.running),
            "enabled": bool(enabled_accounts),
            "interval_minutes": pub["interval_minutes"],
            "next_run_time": next_run,
            "is_crawling": self.crawl_service.is_crawling,
            "crawling_uid": self.crawl_service.crawling_uid,
            "enabled_accounts_count": len(enabled_accounts),
            "last_crawl_at": latest["collected_at"] if latest else None,
            "last_crawl_status": latest["status"] if latest else None,
        }
