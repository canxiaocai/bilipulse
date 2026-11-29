import asyncio
from collections import OrderedDict
import json
import threading
import time
from typing import Any, AsyncIterator, Optional
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.auth import get_admin_status_payload, refresh_admin_session_cookie_if_needed
from app.models import AdminAuthStatus, ChartSnapshotOut, DashboardSummary, FollowerDailyChange

router = APIRouter(prefix="/api", tags=["dashboard"])

SSE_HEARTBEAT_SECONDS = 20.0
DASHBOARD_CACHE_MAX_ENTRIES = 32
DASHBOARD_CACHE_TTL_SEC = 20.0
SNAPSHOTS_CACHE_MAX_ENTRIES = 64
SNAPSHOTS_WINDOW_CACHE_TTL_SEC = 60.0
SNAPSHOTS_ALL_CACHE_TTL_SEC = 300.0
VIDEOS_CACHE_MAX_ENTRIES = 24
VIDEOS_CACHE_TTL_SEC = 60.0
VIDEO_HISTORY_CACHE_MAX_ENTRIES = 256
VIDEO_HISTORY_WINDOW_CACHE_TTL_SEC = 180.0
VIDEO_HISTORY_ALL_CACHE_TTL_SEC = 600.0
LAUNCH_BENCHMARK_CACHE_MAX_ENTRIES = 192
LAUNCH_BENCHMARK_CACHE_TTL_SEC = 180.0
LAUNCH_BENCHMARK_SAME_AGE_BUCKET_SEC = 180


def _get_named_cache(
    request: Request, cache_attr: str, lock_attr: str
) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    cache = getattr(request.app.state, cache_attr, None)
    lock = getattr(request.app.state, lock_attr, None)
    if cache is None or lock is None:
        cache = OrderedDict()
        lock = threading.Lock()
        setattr(request.app.state, cache_attr, cache)
        setattr(request.app.state, lock_attr, lock)
    return cache, lock


def _get_video_history_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "video_history_cache", "video_history_cache_lock")


def _get_launch_benchmark_cache(
    request: Request,
) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "launch_benchmark_cache", "launch_benchmark_cache_lock")


def _get_dashboard_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "dashboard_cache", "dashboard_cache_lock")


def _get_snapshots_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "snapshots_cache", "snapshots_cache_lock")


def _get_videos_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "videos_cache", "videos_cache_lock")


def _db_bvid_version(db: Any, bvid: str) -> Any:
    if hasattr(db, "get_bvid_version"):
        return db.get_bvid_version(bvid)
    return getattr(db, "write_version", 0)


def _db_uid_version(db: Any, uid: str) -> Any:
    if hasattr(db, "get_uid_version"):
        return db.get_uid_version(uid)
    return getattr(db, "write_version", 0)


def _db_accounts_version(db: Any) -> Any:
    if hasattr(db, "get_accounts_version"):
        return db.get_accounts_version()
    return getattr(db, "write_version", 0)


def _dashboard_cache_stamp(
    request: Request,
    *,
    resolved_uid: Optional[str] = None,
    include_accounts: bool = True,
) -> tuple[Any, ...]:
    db = request.app.state.db
    crawl_service = request.app.state.crawl_service
    scheduler_mgr = request.app.state.scheduler
    sched_running = bool(
        getattr(scheduler_mgr, "_started", False)
        and getattr(getattr(scheduler_mgr, "scheduler", None), "running", False)
    )
    next_run_iso = ""
    if sched_running:
        job = scheduler_mgr.scheduler.get_job("bilibili_monitor_crawl")
        if job and job.next_run_time:
            next_run_iso = job.next_run_time.isoformat()
    bjt_day = int(time.time() + 28800) // 86400
    uid_ver = (
        _db_uid_version(db, resolved_uid)
        if resolved_uid is not None
        else getattr(db, "write_version", 0)
    )
    acc_ver = _db_accounts_version(db) if include_accounts else 0
    return (
        uid_ver,
        acc_ver,
        bool(crawl_service.is_crawling),
        crawl_service.crawling_uid or "",
        sched_running,
        next_run_iso,
        bjt_day,
    )


def _apply_no_store_headers(request: Request, response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    event_bus = getattr(request.app.state, "event_bus", None)
    if event_bus is not None:
        response.headers["X-Data-Revision"] = str(event_bus.revision)


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/events")
async def stream_events(request: Request) -> StreamingResponse:
    """Server-Sent Events stream notifying browsers immediately when new data is persisted."""
    event_bus = request.app.state.event_bus
    crawl_service = request.app.state.crawl_service

    async def _event_stream() -> AsyncIterator[str]:
        async with event_bus.subscribe() as queue:
            ready_payload = {
                "rev": event_bus.revision,
                "is_crawling": crawl_service.is_crawling,
                "crawling_uid": crawl_service.crawling_uid or "",
            }
            yield (
                "retry: 3000\n"
                "event: ready\n"
                f"data: {json.dumps(ready_payload, ensure_ascii=False)}\n\n"
            )
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=SSE_HEARTBEAT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if event is None:
                        break
                    yield (
                        f"id: {event['rev']}\n"
                        "event: update\n"
                        f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    )
            except asyncio.CancelledError:
                return

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/dashboard", response_model=DashboardSummary)
async def get_dashboard(
    request: Request,
    response: Response,
    hours: int = Query(default=24, ge=0, le=8760, description="Time window in hours; 0 for all"),
    uid: Optional[str] = Query(default=None, description="Optional account UID to inspect"),
    max_points: Optional[int] = Query(
        default=None,
        ge=16,
        le=5000,
        description="Optional chart point cap; returns lightweight downsampled snapshots when set",
    ),
    video_limit: Optional[int] = Query(
        default=None,
        ge=1,
        le=5000,
        description="Optional per-leaderboard cap (returns union of top online and top play videos)",
    ),
    include_accounts: bool = Query(
        default=True,
        description="Whether to include the full accounts summary list in the response",
    ),
) -> DashboardSummary:
    db = request.app.state.db
    scheduler_mgr = request.app.state.scheduler
    crawl_service = request.app.state.crawl_service
    target_uid = uid.strip() if uid is not None else None

    _apply_no_store_headers(request, response)
    cache, cache_lock = _get_dashboard_cache(request)

    def _assemble_dashboard() -> DashboardSummary:
        with db.read_session():
            admin_auth = AdminAuthStatus(**get_admin_status_payload(request))
            cache_key = (
                target_uid,
                hours,
                max_points,
                video_limit,
                include_accounts,
                admin_auth.enabled,
                admin_auth.authenticated,
                admin_auth.source,
            )
            now_mono = time.monotonic()
            with cache_lock:
                entry = cache.get(cache_key)
                if entry is not None:
                    cached_uid, cached_stamp, cached_at, cached_summary = entry
                    expected_stamp = _dashboard_cache_stamp(
                        request,
                        resolved_uid=cached_uid,
                        include_accounts=include_accounts,
                    )
                    if (
                        cached_stamp == expected_stamp
                        and (now_mono - cached_at) < DASHBOARD_CACHE_TTL_SEC
                    ):
                        cache.move_to_end(cache_key)
                        return cached_summary
                    cache.pop(cache_key, None)

            resolved_uid = db.resolve_dashboard_uid(target_uid)
            stamp = _dashboard_cache_stamp(
                request,
                resolved_uid=resolved_uid,
                include_accounts=include_accounts,
            )
            pub_settings = db.get_public_settings(uid=resolved_uid)
            active_uid = pub_settings["uid"]
            accounts = (
                db.get_accounts_summary(crawling_uid=crawl_service.crawling_uid)
                if include_accounts
                else []
            )
            pub_settings["admin_auth"] = admin_auth

            if not active_uid:
                sched_status = scheduler_mgr.get_status(
                    uid=None,
                    pub_settings=pub_settings,
                    latest_snapshot=None,
                )
                summary = DashboardSummary(
                    settings=pub_settings,
                    scheduler=sched_status,
                    admin_auth=admin_auth,
                    follower_daily=FollowerDailyChange(**db.get_follower_daily_changes("")),
                    accounts=accounts,
                )
            else:
                latest, prev = db.get_latest_two_snapshots(active_uid)
                sched_status = scheduler_mgr.get_status(
                    uid=active_uid,
                    pub_settings=pub_settings,
                    latest_snapshot=latest,
                )

                follower_delta: Optional[int] = None
                online_delta: Optional[int] = None
                if latest and prev:
                    if (
                        latest.get("follower_count") is not None
                        and prev.get("follower_count") is not None
                    ):
                        follower_delta = latest["follower_count"] - prev["follower_count"]
                    if (
                        latest.get("online_viewers_total") is not None
                        and prev.get("online_viewers_total") is not None
                    ):
                        online_delta = latest["online_viewers_total"] - prev["online_viewers_total"]

                follower_daily = FollowerDailyChange(**db.get_follower_daily_changes(active_uid))
                if max_points is not None:
                    chart_snaps, snapshots_downsampled, _ = db.get_chart_snapshots(
                        active_uid,
                        since_hours=hours if hours > 0 else None,
                        max_points=max_points,
                    )
                    snapshots: list[Any] = [ChartSnapshotOut(**s) for s in chart_snaps]
                else:
                    snapshots = db.get_snapshots(
                        active_uid, since_hours=hours if hours > 0 else None, limit=2000
                    )
                    snapshots_downsampled = len(snapshots) >= 2000

                videos, total_videos = db.get_dashboard_videos(
                    active_uid, top_limit=video_limit
                )
                total_snapshots = db.count_snapshots(active_uid)

                summary = DashboardSummary(
                    settings=pub_settings,
                    scheduler=sched_status,
                    admin_auth=admin_auth,
                    latest=latest,
                    previous=prev,
                    follower_delta=follower_delta,
                    online_delta=online_delta,
                    follower_daily=follower_daily,
                    total_snapshots=total_snapshots,
                    total_videos=total_videos,
                    snapshots=snapshots,
                    snapshots_downsampled=snapshots_downsampled,
                    top_videos=videos,
                    accounts=accounts,
                )

            end_stamp = _dashboard_cache_stamp(
                request,
                resolved_uid=resolved_uid,
                include_accounts=include_accounts,
            )
            if end_stamp == stamp:
                with cache_lock:
                    cache[cache_key] = (resolved_uid, stamp, time.monotonic(), summary)
                    cache.move_to_end(cache_key)
                    while len(cache) > DASHBOARD_CACHE_MAX_ENTRIES:
                        cache.popitem(last=False)
            return summary

    summary = await asyncio.to_thread(_assemble_dashboard)
    if summary.admin_auth.enabled and summary.admin_auth.authenticated:
        await asyncio.to_thread(refresh_admin_session_cookie_if_needed, request, response, db)
    return summary


@router.get("/snapshots")
async def get_chart_snapshots(
    request: Request,
    response: Response,
    hours: int = Query(default=24, ge=0, le=8760, description="Time window in hours; 0 for all"),
    uid: Optional[str] = Query(default=None, description="Optional account UID"),
    max_points: Optional[int] = Query(
        default=480, ge=16, le=5000, description="Maximum chart points returned"
    ),
) -> dict[str, Any]:
    """Lightweight overview chart telemetry endpoint for fast time-window switching."""
    _apply_no_store_headers(request, response)
    db = request.app.state.db
    cache, cache_lock = _get_snapshots_cache(request)

    req_uid = uid.strip() if uid is not None else None
    cache_key = (req_uid, hours, max_points)
    ttl_sec = (
        SNAPSHOTS_WINDOW_CACHE_TTL_SEC if hours > 0 else SNAPSHOTS_ALL_CACHE_TTL_SEC
    )
    now_mono = time.monotonic()

    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_uid, cached_stamp, cached_at, cached_payload = entry
            current_stamp = (
                _db_uid_version(db, cached_uid)
                if req_uid is not None
                else (_db_accounts_version(db), _db_uid_version(db, cached_uid))
            )
            if cached_stamp == current_stamp and (now_mono - cached_at) < ttl_sec:
                cache.move_to_end(cache_key)
                return cached_payload
            cache.pop(cache_key, None)

    def _load() -> tuple[str, Any, dict[str, Any]]:
        with db.read_session():
            target_uid = db.resolve_dashboard_uid(req_uid)
            start_stamp = (
                _db_uid_version(db, target_uid)
                if req_uid is not None
                else (_db_accounts_version(db), _db_uid_version(db, target_uid))
            )
            if not target_uid:
                return (
                    "",
                    start_stamp,
                    {
                        "uid": "",
                        "hours": hours,
                        "snapshots": [],
                        "downsampled": False,
                        "total_in_window": 0,
                    },
                )
            snapshots, downsampled, total_in_window = db.get_chart_snapshots(
                target_uid,
                since_hours=hours if hours > 0 else None,
                max_points=max_points,
            )
            return (
                target_uid,
                start_stamp,
                {
                    "uid": target_uid,
                    "hours": hours,
                    "snapshots": snapshots,
                    "downsampled": downsampled,
                    "total_in_window": total_in_window,
                },
            )

    target_uid, stamp, payload = await asyncio.to_thread(_load)
    end_stamp = (
        _db_uid_version(db, target_uid)
        if req_uid is not None
        else (_db_accounts_version(db), _db_uid_version(db, target_uid))
    )
    if end_stamp == stamp:
        with cache_lock:
            cache[cache_key] = (target_uid, stamp, time.monotonic(), payload)
            cache.move_to_end(cache_key)
            while len(cache) > SNAPSHOTS_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)
    return payload


@router.get("/videos")
async def get_videos(
    request: Request,
    response: Response,
    uid: Optional[str] = Query(default=None, description="Optional account UID"),
    lightweight: bool = Query(
        default=False,
        description="Return dashboard video fields only without parsing full cids arrays",
    ),
) -> dict[str, Any]:
    _apply_no_store_headers(request, response)
    db = request.app.state.db
    req_uid = uid.strip() if uid is not None else None
    cache, cache_lock = _get_videos_cache(request)
    cache_key = (req_uid, bool(lightweight))
    now_mono = time.monotonic()

    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_uid, cached_stamp, cached_at, cached_payload = entry
            current_stamp = (
                _db_uid_version(db, cached_uid)
                if req_uid is not None
                else (_db_accounts_version(db), _db_uid_version(db, cached_uid))
            )
            if cached_stamp == current_stamp and (now_mono - cached_at) < VIDEOS_CACHE_TTL_SEC:
                cache.move_to_end(cache_key)
                return cached_payload
            cache.pop(cache_key, None)

    def _load() -> tuple[str, Any, dict[str, Any]]:
        with db.read_session():
            target_uid = db.resolve_dashboard_uid(req_uid)
            start_stamp = (
                _db_uid_version(db, target_uid)
                if req_uid is not None
                else (_db_accounts_version(db), _db_uid_version(db, target_uid))
            )
            if not target_uid:
                return "", start_stamp, {"uid": "", "videos": []}
            if lightweight:
                videos, _ = db.get_dashboard_videos(target_uid, top_limit=None)
                return target_uid, start_stamp, {"uid": target_uid, "videos": videos}
            return target_uid, start_stamp, {"uid": target_uid, "videos": db.get_videos(target_uid)}

    target_uid, stamp, payload = await asyncio.to_thread(_load)
    end_stamp = (
        _db_uid_version(db, target_uid)
        if req_uid is not None
        else (_db_accounts_version(db), _db_uid_version(db, target_uid))
    )
    if end_stamp == stamp:
        with cache_lock:
            cache[cache_key] = (target_uid, stamp, time.monotonic(), payload)
            cache.move_to_end(cache_key)
            while len(cache) > VIDEOS_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)
    return payload


@router.get("/videos/{bvid}/history")
async def get_video_history(
    request: Request,
    response: Response,
    bvid: str,
    hours: Optional[int] = Query(
        default=None, ge=0, le=8760, description="Time window in hours; 0 for all"
    ),
    limit: Optional[int] = Query(default=None, ge=1, le=20000),
    max_points: Optional[int] = Query(default=None, ge=8, le=5000),
) -> dict[str, Any]:
    _apply_no_store_headers(request, response)
    db = request.app.state.db
    cache, cache_lock = _get_video_history_cache(request)

    if hours is not None:
        effective_limit = limit if limit is not None else 20000
        effective_max_points = (
            max_points
            if max_points is not None
            else (320 if limit is None else None)
        )
        since_hours = hours if hours > 0 else None
    else:
        effective_limit = limit if limit is not None else 100
        effective_max_points = max_points
        since_hours = None

    stamp = _db_bvid_version(db, bvid)
    cache_key = (bvid, hours, effective_limit, effective_max_points)
    ttl_sec = (
        VIDEO_HISTORY_WINDOW_CACHE_TTL_SEC
        if since_hours is not None
        else VIDEO_HISTORY_ALL_CACHE_TTL_SEC
    )
    now_mono = time.monotonic()

    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_stamp, cached_at, cached_history, cached_downsampled = entry
            if cached_stamp == stamp and (now_mono - cached_at) < ttl_sec:
                cache.move_to_end(cache_key)
                return {
                    "bvid": bvid,
                    "hours": hours,
                    "history": cached_history,
                    "downsampled": cached_downsampled,
                }
            cache.pop(cache_key, None)

    def _load() -> tuple[list[dict[str, Any]], bool]:
        if hasattr(db, "get_video_history_with_meta"):
            return db.get_video_history_with_meta(
                bvid,
                limit=effective_limit,
                since_hours=since_hours,
                max_points=effective_max_points,
            )
        rows = db.get_video_history(
            bvid,
            limit=effective_limit,
            since_hours=since_hours,
            max_points=effective_max_points,
        )
        return rows, False

    history, downsampled = await asyncio.to_thread(_load)
    end_stamp = _db_bvid_version(db, bvid)
    if end_stamp == stamp:
        with cache_lock:
            cache[cache_key] = (stamp, time.monotonic(), history, downsampled)
            cache.move_to_end(cache_key)
            while len(cache) > VIDEO_HISTORY_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)

    return {
        "bvid": bvid,
        "hours": hours,
        "history": history,
        "downsampled": downsampled,
    }


@router.get("/videos/{bvid}/launch-benchmark")
async def get_video_launch_benchmark(
    request: Request,
    response: Response,
    bvid: str,
    hours: Optional[float] = Query(
        default=None,
        ge=0.5,
        le=168.0,
        description="Post-publication checkpoint in hours; omit to auto-align with current video age",
    ),
    days: int = Query(
        default=90,
        ge=0,
        le=3650,
        description="Peer lookback window in days; default 90 (recent 3 months), 0 for all",
    ),
) -> dict[str, Any]:
    """Compare a video's early launch metrics against same-account peers at the same post-pub age."""
    _apply_no_store_headers(request, response)
    db = request.app.state.db
    cache, cache_lock = _get_launch_benchmark_cache(request)

    normalized_hours = round(float(hours), 1) if hours is not None else None
    age_bucket = int(time.time()) // LAUNCH_BENCHMARK_SAME_AGE_BUCKET_SEC if normalized_hours is None else 0
    cache_key = (bvid, normalized_hours, days)
    now_mono = time.monotonic()

    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_uid, cached_stamp, cached_at, cached_payload = entry
            current_stamp = (
                _db_uid_version(db, cached_uid),
                _db_bvid_version(db, bvid),
                age_bucket,
            )
            if cached_stamp == current_stamp and (now_mono - cached_at) < LAUNCH_BENCHMARK_CACHE_TTL_SEC:
                cache.move_to_end(cache_key)
                return cached_payload
            cache.pop(cache_key, None)

    known_uid = db.get_video_uid_cached(bvid) if hasattr(db, "get_video_uid_cached") else None
    pre_bvid_ver = _db_bvid_version(db, bvid)
    pre_uid_ver = _db_uid_version(db, known_uid) if known_uid else None

    def _load() -> Optional[dict[str, Any]]:
        return db.get_video_launch_benchmark(bvid, hours=normalized_hours, peer_days=days)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        raise HTTPException(status_code=404, detail="未找到该视频记录")

    resolved_uid = str(payload.get("uid") or "")
    post_uid_ver = _db_uid_version(db, resolved_uid)
    post_bvid_ver = _db_bvid_version(db, bvid)
    if post_bvid_ver == pre_bvid_ver and (pre_uid_ver is None or post_uid_ver == pre_uid_ver):
        end_stamp = (post_uid_ver, post_bvid_ver, age_bucket)
        with cache_lock:
            cache[cache_key] = (resolved_uid, end_stamp, time.monotonic(), payload)
            cache.move_to_end(cache_key)
            while len(cache) > LAUNCH_BENCHMARK_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)

    return payload


@router.get("/videos/{bvid}/launch-curve")
async def get_video_launch_curve(
    request: Request,
    response: Response,
    bvid: str,
    horizon_hours: int = Query(
        default=72,
        ge=6,
        le=168,
        description="Fixed checkpoints horizon (default 72 for 6/12/24/48/72h)",
    ),
    days: int = Query(
        default=90,
        ge=0,
        le=3650,
        description="Peer lookback window in days; default 90 (recent 3 months), 0 for all",
    ),
) -> dict[str, Any]:
    """Return time-axis (0h..horizon) play growth curve vs same-account historical P25-P75 & hit bands."""
    _apply_no_store_headers(request, response)
    db = request.app.state.db
    cache, cache_lock = _get_launch_benchmark_cache(request)

    age_bucket = int(time.time()) // LAUNCH_BENCHMARK_SAME_AGE_BUCKET_SEC
    cache_key = ("curve", bvid, horizon_hours, days)
    now_mono = time.monotonic()

    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_uid, cached_stamp, cached_at, cached_payload = entry
            current_stamp = (
                _db_uid_version(db, cached_uid),
                _db_bvid_version(db, bvid),
                age_bucket,
            )
            if cached_stamp == current_stamp and (now_mono - cached_at) < LAUNCH_BENCHMARK_CACHE_TTL_SEC:
                cache.move_to_end(cache_key)
                return cached_payload
            cache.pop(cache_key, None)

    known_uid = db.get_video_uid_cached(bvid) if hasattr(db, "get_video_uid_cached") else None
    pre_bvid_ver = _db_bvid_version(db, bvid)
    pre_uid_ver = _db_uid_version(db, known_uid) if known_uid else None

    def _load() -> Optional[dict[str, Any]]:
        return db.get_video_launch_curve(bvid, horizon_hours=horizon_hours, peer_days=days)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        raise HTTPException(status_code=404, detail="未找到该视频记录")

    resolved_uid = str(payload.get("uid") or "")
    post_uid_ver = _db_uid_version(db, resolved_uid)
    post_bvid_ver = _db_bvid_version(db, bvid)
    if post_bvid_ver == pre_bvid_ver and (pre_uid_ver is None or post_uid_ver == pre_uid_ver):
        end_stamp = (post_uid_ver, post_bvid_ver, age_bucket)
        with cache_lock:
            cache[cache_key] = (resolved_uid, end_stamp, time.monotonic(), payload)
            cache.move_to_end(cache_key)
            while len(cache) > LAUNCH_BENCHMARK_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)

    return payload


@router.get("/crawl-logs")
async def get_crawl_logs(
    request: Request,
    response: Response,
    limit: int = Query(default=30, ge=1, le=200),
    uid: Optional[str] = Query(default=None, description="Optional account UID"),
) -> dict[str, Any]:
    _apply_no_store_headers(request, response)
    db = request.app.state.db

    def _load() -> dict[str, Any]:
        with db.read_session():
            target_uid = db.resolve_dashboard_uid(uid)
            if not target_uid:
                return {"uid": "", "logs": []}
            return {"uid": target_uid, "logs": db.get_recent_snapshots(target_uid, limit=limit)}

    return await asyncio.to_thread(_load)
