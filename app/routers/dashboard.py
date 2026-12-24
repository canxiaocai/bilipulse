import asyncio
from collections import OrderedDict
import gzip
import hashlib
import json
import threading
import time
from typing import Any, AsyncIterator, Callable, NamedTuple, Optional
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.auth import (
    get_admin_status_payload,
    is_request_authenticated,
    refresh_admin_session_cookie_if_needed,
)
from app.database import reconcile_live_online_snapshot
from app.models import AdminAuthStatus, DashboardSummary

router = APIRouter(prefix="/api", tags=["dashboard"])

SSE_HEARTBEAT_SECONDS = 20.0
MAX_SSE_SUBSCRIBERS = 200
_NAMED_CACHE_INIT_LOCK = threading.Lock()
DASHBOARD_CACHE_MAX_ENTRIES = 96
DASHBOARD_CORE_CACHE_MAX_ENTRIES = 96
DASHBOARD_BATCH_CACHE_MAX_ENTRIES = 32
DASHBOARD_CACHE_TTL_SEC = 180.0
DASHBOARD_CORE_CACHE_TTL_SEC = 600.0
SNAPSHOTS_CACHE_MAX_ENTRIES = 128
SNAPSHOTS_WINDOW_CACHE_TTL_SEC = 180.0
SNAPSHOTS_ALL_CACHE_TTL_SEC = 600.0
VIDEOS_CACHE_MAX_ENTRIES = 48
VIDEOS_CACHE_TTL_SEC = 180.0
VIDEO_HISTORY_CACHE_MAX_ENTRIES = 256
VIDEO_HISTORY_CACHE_MAX_BYTES = 12 * 1024 * 1024
VIDEO_HISTORY_WINDOW_CACHE_TTL_SEC = 180.0
VIDEO_HISTORY_ALL_CACHE_TTL_SEC = 600.0
LAUNCH_BENCHMARK_CACHE_MAX_ENTRIES = 192
LAUNCH_BENCHMARK_CACHE_MAX_BYTES = 4 * 1024 * 1024
LAUNCH_BENCHMARK_CACHE_TTL_SEC = 180.0
LAUNCH_BENCHMARK_SAME_AGE_BUCKET_SEC = 180
BATCH_MAX_UIDS = 24
GZIP_MIN_SIZE = 512


def _json_etag(raw: bytes) -> str:
    return f'W/"{hashlib.blake2b(raw, digest_size=10).hexdigest()}"'


def _serialize_json_bytes(payload: Any) -> tuple[bytes, str]:
    """Serialize dict or Pydantic model to compact UTF-8 JSON bytes and a weak ETag."""
    if hasattr(payload, "model_dump_json"):
        raw = payload.model_dump_json().encode("utf-8")
    else:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return raw, _json_etag(raw)


def _precompress_gzip(raw: bytes) -> Optional[bytes]:
    if len(raw) < GZIP_MIN_SIZE:
        return None
    return gzip.compress(raw, compresslevel=5)


def _serialize_json_with_gzip(payload: Any) -> tuple[bytes, Optional[bytes], str]:
    raw, etag = _serialize_json_bytes(payload)
    return raw, _precompress_gzip(raw), etag


def _client_accepts_gzip(request: Request) -> bool:
    return "gzip" in request.headers.get("accept-encoding", "").lower()


def _normalize_weak_etag(tag: str) -> str:
    t = tag.strip()
    if t.startswith("W/") or t.startswith("w/"):
        return t[2:].strip()
    return t


def _etag_matches(request: Request, etag: str) -> bool:
    inm = request.headers.get("if-none-match", "").strip()
    if not inm:
        return False
    if inm == "*":
        return True
    target = _normalize_weak_etag(etag)
    for part in inm.split(","):
        cand = part.strip()
        if cand == "*" or _normalize_weak_etag(cand) == target:
            return True
    return False


def _current_revision(request: Request) -> Optional[int]:
    event_bus = getattr(request.app.state, "event_bus", None)
    return event_bus.revision if event_bus is not None else None


def _make_cached_json_response(
    request: Request,
    json_bytes: bytes,
    etag: str,
    *,
    gzip_bytes: Optional[bytes] = None,
    revision: Optional[int] = None,
) -> Response:
    headers = {
        "Cache-Control": "no-store",
        "ETag": etag,
    }
    if revision is not None:
        headers["X-Data-Revision"] = str(revision)
    else:
        event_bus = getattr(request.app.state, "event_bus", None)
        if event_bus is not None:
            headers["X-Data-Revision"] = str(event_bus.revision)
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    if gzip_bytes is not None and _client_accepts_gzip(request):
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        return Response(content=gzip_bytes, media_type="application/json", headers=headers)
    return Response(content=json_bytes, media_type="application/json", headers=headers)


def _get_named_cache(
    request: Request, cache_attr: str, lock_attr: str
) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    cache = getattr(request.app.state, cache_attr, None)
    lock = getattr(request.app.state, lock_attr, None)
    if cache is not None and lock is not None:
        return cache, lock
    with _NAMED_CACHE_INIT_LOCK:
        cache = getattr(request.app.state, cache_attr, None)
        lock = getattr(request.app.state, lock_attr, None)
        if cache is None or lock is None:
            cache = OrderedDict()
            lock = threading.Lock()
            setattr(request.app.state, cache_attr, cache)
            setattr(request.app.state, lock_attr, lock)
        return cache, lock


class _VideoJSONEntry(NamedTuple):
    uid: str
    stamp: Any
    cached_at: float
    body: bytes
    etag: str


class _VideoJSONCache:
    """Bound both the number and total serialized size of variable-length video responses."""

    def __init__(self, max_entries: int, max_bytes: int) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._entries: OrderedDict[Any, _VideoJSONEntry] = OrderedDict()
        self._body_bytes = 0
        self._lock = threading.Lock()

    def get(
        self, key: Any, ttl: float, current_stamp: Callable[[str], Any]
    ) -> Optional[tuple[bytes, str]]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if time.monotonic() - entry.cached_at >= ttl or entry.stamp != current_stamp(entry.uid):
                self._body_bytes -= len(self._entries.pop(key).body)
                return None
            self._entries.move_to_end(key)
            return entry.body, entry.etag

    def put(self, key: Any, stamp: Any, body: bytes, etag: str, *, uid: str = "") -> None:
        if len(body) > self._max_bytes:
            return  # A one-off oversized response should not evict the entire working set.
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._body_bytes -= len(old.body)
            self._entries[key] = _VideoJSONEntry(uid, stamp, time.monotonic(), body, etag)
            self._body_bytes += len(body)
            while len(self._entries) > self._max_entries or self._body_bytes > self._max_bytes:
                _, evicted = self._entries.popitem(last=False)
                self._body_bytes -= len(evicted.body)


def _get_video_json_cache(
    request: Request, attr: str, max_entries: int, max_bytes: int
) -> _VideoJSONCache:
    state = request.app.state
    cache = getattr(state, attr, None)
    if cache is None:
        with _NAMED_CACHE_INIT_LOCK:
            cache = getattr(state, attr, None)
            if cache is None:
                cache = _VideoJSONCache(max_entries, max_bytes)
                setattr(state, attr, cache)
    return cache


def _get_launch_benchmark_cache(request: Request) -> _VideoJSONCache:
    return _get_video_json_cache(
        request, "launch_benchmark_cache", LAUNCH_BENCHMARK_CACHE_MAX_ENTRIES,
        LAUNCH_BENCHMARK_CACHE_MAX_BYTES,
    )


def _get_dashboard_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "dashboard_cache", "dashboard_cache_lock")


def _get_dashboard_core_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "dashboard_core_cache", "dashboard_core_cache_lock")


def _get_dashboard_batch_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "dashboard_batch_cache", "dashboard_batch_cache_lock")


def _get_snapshots_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "snapshots_cache", "snapshots_cache_lock")


def _get_multi_snapshots_cache(request: Request) -> tuple[OrderedDict[Any, Any], threading.Lock]:
    return _get_named_cache(request, "multi_snapshots_cache", "multi_snapshots_cache_lock")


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


def _db_uid_snap_version(db: Any, uid: str) -> Any:
    if hasattr(db, "get_uid_snap_version"):
        return db.get_uid_snap_version(uid)
    return _db_uid_version(db, uid)


def _db_uid_videos_version(db: Any, uid: str) -> Any:
    if hasattr(db, "get_uid_videos_version"):
        return db.get_uid_videos_version(uid)
    return _db_uid_version(db, uid)


def _db_accounts_version(db: Any) -> Any:
    if hasattr(db, "get_accounts_version"):
        return db.get_accounts_version()
    return getattr(db, "write_version", 0)


def _uid_resolved_stamp(db: Any, req_uid: Optional[str], resolved_uid: str) -> Any:
    uid_ver = _db_uid_version(db, resolved_uid)
    if req_uid is None or not req_uid or resolved_uid != req_uid:
        return (_db_accounts_version(db), uid_ver)
    return uid_ver


def _uid_snap_resolved_stamp(db: Any, req_uid: Optional[str], resolved_uid: str) -> Any:
    snap_ver = _db_uid_snap_version(db, resolved_uid)
    if req_uid is None or not req_uid or resolved_uid != req_uid:
        return (_db_accounts_version(db), snap_ver)
    return snap_ver


def _uid_videos_resolved_stamp(db: Any, req_uid: Optional[str], resolved_uid: str) -> Any:
    vid_ver = _db_uid_videos_version(db, resolved_uid)
    if req_uid is None or not req_uid or resolved_uid != req_uid:
        return (_db_accounts_version(db), vid_ver)
    return vid_ver


def _dashboard_cache_stamp(
    request: Request,
    *,
    resolved_uid: Optional[str] = None,
    include_accounts: bool = True,
    req_uid: Optional[str] = None,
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
    # Include accounts_version when accounts list is returned or UID was resolved via fallback;
    # for explicit-UID include_accounts=False requests, track only enabled count so other accounts' crawls don't thrash cache.
    need_acc_ver = include_accounts or not req_uid or resolved_uid != req_uid
    if need_acc_ver:
        acc_stamp: Any = _db_accounts_version(db)
    else:
        acc_stamp = len(db.get_enabled_accounts())
    return (
        uid_ver,
        acc_stamp,
        bool(crawl_service.is_crawling),
        crawl_service.crawling_uid or "",
        sched_running,
        next_run_iso,
        bjt_day,
    )


def _load_dashboard_core_cached_sync(
    request: Request,
    *,
    active_uid: str,
    hours: int,
    max_points: Optional[int],
    video_limit: Optional[int],
    bjt_day: int,
    include_snapshot_total: bool,
) -> dict[str, Any]:
    """Cache the heavy per-account telemetry payload independently of global crawl churn."""
    db = request.app.state.db
    core_cache, core_lock = _get_dashboard_core_cache(request)
    uid_ver = _db_uid_version(db, active_uid)
    core_key = (active_uid, hours, max_points, video_limit, bjt_day, include_snapshot_total)
    now_mono = time.monotonic()

    with core_lock:
        entry = core_cache.get(core_key)
        if entry is not None:
            cached_ver, cached_at, cached_core = entry
            if cached_ver == uid_ver and (now_mono - cached_at) < DASHBOARD_CORE_CACHE_TTL_SEC:
                core_cache.move_to_end(core_key)
                return cached_core
            core_cache.pop(core_key, None)

    pub_settings = db.get_public_settings(uid=active_uid)
    if not active_uid:
        core_data: dict[str, Any] = {
            "pub_settings": pub_settings,
            "latest": None,
            "previous": None,
            "follower_delta": None,
            "online_delta": None,
            "follower_daily": db.get_follower_daily_changes(""),
            "total_snapshots": 0,
            "total_videos": 0,
            "snapshots": [],
            "snapshots_downsampled": False,
            "top_videos": [],
        }
    else:
        # The browser's 24h view doesn't display a lifetime count. Only load
        # the full series up front for clients that actually request it.
        total_snapshots = db.count_snapshots(active_uid) if include_snapshot_total else None
        follower_daily = db.get_follower_daily_changes(active_uid)
        latest, prev = db.get_latest_two_snapshots(active_uid)
        follower_delta: Optional[int] = None
        online_delta: Optional[int] = None
        if latest and prev:
            if (
                latest.get("follower_count") is not None
                and prev.get("follower_count") is not None
            ):
                follower_delta = latest["follower_count"] - prev["follower_count"]
        if latest is not None and hasattr(db, "get_uid_live_online_summary"):
            live_online_total, max_checked_epoch, max_checked_at = (
                db.get_uid_live_online_summary(active_uid)
            )
            latest, online_delta, _ = reconcile_live_online_snapshot(
                latest,
                prev,
                live_online_total=live_online_total,
                max_checked_epoch=max_checked_epoch,
                max_checked_at=max_checked_at,
            )
        elif latest and prev:
            if (
                latest.get("online_viewers_total") is not None
                and prev.get("online_viewers_total") is not None
            ):
                online_delta = latest["online_viewers_total"] - prev["online_viewers_total"]

        if max_points is not None:
            snapshots, snapshots_downsampled, _ = db.get_chart_snapshots(
                active_uid,
                since_hours=hours if hours > 0 else None,
                max_points=max_points,
            )
        else:
            raw_snapshots = db.get_snapshots(
                active_uid, since_hours=hours if hours > 0 else None, limit=2001
            )
            snapshots_downsampled = len(raw_snapshots) > 2000
            snapshots = raw_snapshots[-2000:] if snapshots_downsampled else raw_snapshots

        videos, total_videos = db.get_dashboard_videos(active_uid, top_limit=video_limit)
        core_data = {
            "pub_settings": pub_settings,
            "latest": latest,
            "previous": prev,
            "follower_delta": follower_delta,
            "online_delta": online_delta,
            "follower_daily": follower_daily,
            "total_snapshots": total_snapshots,
            "total_videos": total_videos,
            "snapshots": snapshots,
            "snapshots_downsampled": snapshots_downsampled,
            "top_videos": videos,
        }

    end_ver = _db_uid_version(db, active_uid)
    if end_ver == uid_ver:
        with core_lock:
            core_cache[core_key] = (uid_ver, time.monotonic(), core_data)
            core_cache.move_to_end(core_key)
            while len(core_cache) > DASHBOARD_CORE_CACHE_MAX_ENTRIES:
                core_cache.popitem(last=False)
    return core_data


def _apply_no_store_headers(
    request: Request, response: Response, *, revision: Optional[int] = None
) -> None:
    response.headers["Cache-Control"] = "no-store"
    if revision is not None:
        response.headers["X-Data-Revision"] = str(revision)
    else:
        event_bus = getattr(request.app.state, "event_bus", None)
        if event_bus is not None:
            response.headers["X-Data-Revision"] = str(event_bus.revision)


def _assemble_single_dashboard_sync(
    request: Request,
    *,
    target_uid: Optional[str],
    hours: int,
    max_points: Optional[int],
    video_limit: Optional[int],
    include_accounts: bool,
    admin_auth: AdminAuthStatus,
    include_snapshot_total: bool = True,
) -> tuple[str, bytes, Optional[bytes], str]:
    """Assemble (or return cached) single-account dashboard payload with pre-serialized & pre-gzipped bytes."""
    db = request.app.state.db
    scheduler_mgr = request.app.state.scheduler
    crawl_service = request.app.state.crawl_service
    cache, cache_lock = _get_dashboard_cache(request)

    cache_key = (
        target_uid,
        hours,
        max_points,
        video_limit,
        include_accounts,
        include_snapshot_total,
        admin_auth.enabled,
        admin_auth.authenticated,
        admin_auth.source,
    )
    now_mono = time.monotonic()
    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_uid, cached_stamp, cached_at, cached_bytes, cached_gzip, cached_etag = entry
            expected_stamp = _dashboard_cache_stamp(
                request,
                resolved_uid=cached_uid,
                include_accounts=include_accounts,
                req_uid=target_uid,
            )
            if (
                cached_stamp == expected_stamp
                and (now_mono - cached_at) < DASHBOARD_CACHE_TTL_SEC
            ):
                cache.move_to_end(cache_key)
                return cached_uid, cached_bytes, cached_gzip, cached_etag
            cache.pop(cache_key, None)

    resolved_uid = db.resolve_dashboard_uid(target_uid)
    stamp = _dashboard_cache_stamp(
        request,
        resolved_uid=resolved_uid,
        include_accounts=include_accounts,
        req_uid=target_uid,
    )
    bjt_day = stamp[-1]
    core = _load_dashboard_core_cached_sync(
        request,
        active_uid=resolved_uid,
        hours=hours,
        max_points=max_points,
        video_limit=video_limit,
        bjt_day=bjt_day,
        include_snapshot_total=include_snapshot_total,
    )
    admin_auth_dict = {
        "enabled": admin_auth.enabled,
        "authenticated": admin_auth.authenticated,
        "source": admin_auth.source,
    }
    pub_settings = dict(core["pub_settings"])
    pub_settings["admin_auth"] = admin_auth_dict
    active_uid = str(pub_settings.get("uid") or "").strip()
    accounts = (
        db.get_accounts_summary(crawling_uid=crawl_service.crawling_uid)
        if include_accounts
        else []
    )
    sched_status = scheduler_mgr.get_status(
        uid=active_uid or None,
        pub_settings=pub_settings,
        latest_snapshot=core["latest"],
    )

    payload_dict: dict[str, Any] = {
        "settings": pub_settings,
        "scheduler": sched_status,
        "admin_auth": admin_auth_dict,
        "latest": core["latest"],
        "previous": core["previous"],
        "follower_delta": core["follower_delta"],
        "online_delta": core["online_delta"],
        "follower_daily": core["follower_daily"],
        "total_snapshots": core["total_snapshots"],
        "total_videos": core["total_videos"],
        "snapshots": core["snapshots"],
        "snapshots_downsampled": core["snapshots_downsampled"],
        "top_videos": core["top_videos"],
        "accounts": accounts,
    }
    if not include_snapshot_total:
        del payload_dict["total_snapshots"]

    json_bytes, gzip_bytes, etag = _serialize_json_with_gzip(payload_dict)
    end_stamp = _dashboard_cache_stamp(
        request,
        resolved_uid=resolved_uid,
        include_accounts=include_accounts,
        req_uid=target_uid,
    )
    if end_stamp == stamp:
        with cache_lock:
            cache[cache_key] = (
                active_uid,
                stamp,
                time.monotonic(),
                json_bytes,
                gzip_bytes,
                etag,
            )
            cache.move_to_end(cache_key)
            while len(cache) > DASHBOARD_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)
    return active_uid, json_bytes, gzip_bytes, etag


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/events")
async def stream_events(request: Request) -> StreamingResponse:
    """Server-Sent Events stream notifying browsers immediately when new data is persisted."""
    event_bus = request.app.state.event_bus
    crawl_service = request.app.state.crawl_service

    if event_bus.subscriber_count >= MAX_SSE_SUBSCRIBERS:
        raise HTTPException(status_code=503, detail="实时连接数已达上限，请稍后再试")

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
                    if event.get("_admin_only"):
                        try:
                            allowed = await asyncio.to_thread(is_request_authenticated, request)
                        except AttributeError:
                            allowed = False
                        if not allowed:
                            continue
                    public_event = (
                        {k: v for k, v in event.items() if k != "_admin_only"}
                        if "_admin_only" in event
                        else event
                    )
                    yield (
                        f"id: {public_event['rev']}\n"
                        "event: update\n"
                        f"data: {json.dumps(public_event, ensure_ascii=False)}\n\n"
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


def assemble_bootstrap_dashboard_sync(
    request: Request,
    *,
    target_uid: Optional[str] = None,
    hours: int = 24,
    max_points: int = 480,
    video_limit: int = 50,
) -> tuple[str, bytes, str, AdminAuthStatus]:
    """Assemble initial dashboard JSON bytes for SSR HTML bootstrap embedding."""
    db = request.app.state.db
    with db.read_session():
        admin_auth = AdminAuthStatus(**get_admin_status_payload(request))
        resolved_uid, json_bytes, _, etag = _assemble_single_dashboard_sync(
            request,
            target_uid=target_uid,
            hours=hours,
            max_points=max_points,
            video_limit=video_limit,
            include_accounts=True,
            include_snapshot_total=hours != 24,
            admin_auth=admin_auth,
        )
        return resolved_uid, json_bytes, etag, admin_auth


@router.get("/dashboard", response_model=DashboardSummary)
async def get_dashboard(
    request: Request,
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
        description="Optional per-leaderboard cap (returns union of top online and latest published videos)",
    ),
    include_accounts: bool = Query(
        default=True,
        description="Whether to include the full accounts summary list in the response",
    ),
    include_snapshot_total: bool = Query(
        default=True,
        description="Set false to omit the all-time total_snapshots field on windowed dashboards",
    ),
) -> Response:
    db = request.app.state.db
    rev_before = _current_revision(request)
    target_uid = uid.strip() if uid is not None else None

    def _run() -> tuple[AdminAuthStatus, bytes, Optional[bytes], str]:
        with db.read_session():
            admin_auth = AdminAuthStatus(**get_admin_status_payload(request))
            _, json_bytes, gzip_bytes, etag = _assemble_single_dashboard_sync(
                request,
                target_uid=target_uid,
                hours=hours,
                max_points=max_points,
                video_limit=video_limit,
                include_accounts=include_accounts,
                include_snapshot_total=include_snapshot_total,
                admin_auth=admin_auth,
            )
            return admin_auth, json_bytes, gzip_bytes, etag

    admin_auth, json_bytes, gzip_bytes, etag = await asyncio.to_thread(_run)
    resp = _make_cached_json_response(
        request, json_bytes, etag, gzip_bytes=gzip_bytes, revision=rev_before
    )
    if admin_auth.enabled and admin_auth.authenticated:
        await asyncio.to_thread(refresh_admin_session_cookie_if_needed, request, resp, db)
    return resp


@router.get("/dashboard/batch")
async def get_dashboard_batch(
    request: Request,
    uids: str = Query(default="", description="Comma-separated account UIDs to prewarm"),
    hours: int = Query(default=24, ge=0, le=8760, description="Time window in hours; 0 for all"),
    max_points: Optional[int] = Query(default=320, ge=16, le=5000),
    video_limit: Optional[int] = Query(default=50, ge=1, le=500),
) -> Response:
    """Batch-fetch lightweight per-account dashboards in one round-trip via zero-copy JSON splicing."""
    db = request.app.state.db
    rev_before = _current_revision(request)
    raw_uids = [
        u.strip()
        for u in uids.split(",")
        if u.strip().isascii() and u.strip().isdigit() and int(u.strip()) > 0
    ]
    dedup_uids: list[str] = []
    seen: set[str] = set()
    for u in raw_uids:
        if u not in seen:
            seen.add(u)
            dedup_uids.append(u)
        if len(dedup_uids) >= BATCH_MAX_UIDS:
            break

    batch_cache, batch_lock = _get_dashboard_batch_cache(request)

    def _run() -> tuple[bytes, Optional[bytes], str]:
        with db.read_session():
            admin_auth = AdminAuthStatus(**get_admin_status_payload(request))
            uids_tuple = tuple(dedup_uids)
            cache_key = (
                uids_tuple,
                hours,
                max_points,
                video_limit,
                admin_auth.enabled,
                admin_auth.authenticated,
                admin_auth.source,
            )
            now_mono = time.monotonic()
            # Build composite stamp across all requested UIDs
            stamps = tuple(
                _dashboard_cache_stamp(
                    request,
                    resolved_uid=u,
                    include_accounts=False,
                    req_uid=u,
                )
                for u in dedup_uids
            )
            with batch_lock:
                entry = batch_cache.get(cache_key)
                if entry is not None:
                    c_stamps, c_at, c_raw, c_gz, c_etag = entry
                    if c_stamps == stamps and (now_mono - c_at) < DASHBOARD_CACHE_TTL_SEC:
                        batch_cache.move_to_end(cache_key)
                        return c_raw, c_gz, c_etag
                    batch_cache.pop(cache_key, None)

            parts: list[bytes] = []
            for u in dedup_uids:
                resolved, raw_bytes, _, _ = _assemble_single_dashboard_sync(
                    request,
                    target_uid=u,
                    hours=hours,
                    max_points=max_points,
                    video_limit=video_limit,
                    include_accounts=False,
                    admin_auth=admin_auth,
                )
                if resolved == u:
                    parts.append(f'"{u}":'.encode("ascii") + raw_bytes)

            batch_raw = (
                f'{{"hours":{hours},"dashboards":{{'.encode("ascii")
                + b",".join(parts)
                + b"}}"
            )
            batch_etag = f'W/"{hashlib.blake2b(batch_raw, digest_size=10).hexdigest()}"'
            batch_gz = _precompress_gzip(batch_raw)

            end_stamps = tuple(
                _dashboard_cache_stamp(
                    request,
                    resolved_uid=u,
                    include_accounts=False,
                    req_uid=u,
                )
                for u in dedup_uids
            )
            if end_stamps == stamps:
                with batch_lock:
                    batch_cache[cache_key] = (
                        stamps,
                        time.monotonic(),
                        batch_raw,
                        batch_gz,
                        batch_etag,
                    )
                    batch_cache.move_to_end(cache_key)
                    while len(batch_cache) > DASHBOARD_BATCH_CACHE_MAX_ENTRIES:
                        batch_cache.popitem(last=False)
            return batch_raw, batch_gz, batch_etag

    json_bytes, gzip_bytes, etag = await asyncio.to_thread(_run)
    return _make_cached_json_response(
        request, json_bytes, etag, gzip_bytes=gzip_bytes, revision=rev_before
    )


@router.get("/snapshots")
async def get_chart_snapshots(
    request: Request,
    hours: int = Query(default=24, ge=0, le=8760, description="Time window in hours; 0 for all"),
    uid: Optional[str] = Query(default=None, description="Optional account UID"),
    max_points: Optional[int] = Query(
        default=480, ge=16, le=5000, description="Maximum chart points returned"
    ),
) -> Response:
    """Lightweight overview chart telemetry endpoint for fast time-window switching."""
    db = request.app.state.db
    rev_before = _current_revision(request)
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
            cached_uid, cached_stamp, cached_at, cached_bytes, cached_gzip, cached_etag = entry
            current_stamp = _uid_snap_resolved_stamp(db, req_uid, cached_uid)
            if cached_stamp == current_stamp and (now_mono - cached_at) < ttl_sec:
                cache.move_to_end(cache_key)
                return _make_cached_json_response(
                    request, cached_bytes, cached_etag, gzip_bytes=cached_gzip, revision=rev_before
                )
            cache.pop(cache_key, None)

    def _load() -> tuple[str, Any, bytes, Optional[bytes], str]:
        with db.read_session():
            target_uid = db.resolve_dashboard_uid(req_uid)
            start_stamp = _uid_snap_resolved_stamp(db, req_uid, target_uid)
            if not target_uid:
                payload = {
                    "uid": "",
                    "hours": hours,
                    "snapshots": [],
                    "downsampled": False,
                    "total_in_window": 0,
                }
                raw_bytes, gz_bytes, etag = _serialize_json_with_gzip(payload)
                return ("", start_stamp, raw_bytes, gz_bytes, etag)
            snapshots, downsampled, total_in_window = db.get_chart_snapshots(
                target_uid,
                since_hours=hours if hours > 0 else None,
                max_points=max_points,
            )
            payload = {
                "uid": target_uid,
                "hours": hours,
                "snapshots": snapshots,
                "downsampled": downsampled,
                "total_in_window": total_in_window,
            }
            raw_bytes, gz_bytes, etag = _serialize_json_with_gzip(payload)
            return (target_uid, start_stamp, raw_bytes, gz_bytes, etag)

    target_uid, stamp, json_bytes, gzip_bytes, etag = await asyncio.to_thread(_load)
    end_stamp = _uid_snap_resolved_stamp(db, req_uid, target_uid)
    if end_stamp == stamp:
        with cache_lock:
            cache[cache_key] = (target_uid, stamp, time.monotonic(), json_bytes, gzip_bytes, etag)
            cache.move_to_end(cache_key)
            while len(cache) > SNAPSHOTS_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)
    return _make_cached_json_response(
        request, json_bytes, etag, gzip_bytes=gzip_bytes, revision=rev_before
    )


@router.get("/snapshots/multi")
async def get_multi_chart_snapshots(
    request: Request,
    hours: str = Query(
        default="168,720,0",
        description="Comma-separated time windows in hours (e.g. 168,720,0)",
    ),
    uid: Optional[str] = Query(default=None, description="Optional account UID"),
    max_points: Optional[int] = Query(
        default=480, ge=16, le=5000, description="Maximum chart points per window"
    ),
) -> Response:
    """Fetch multiple time-window chart series in one in-memory pass and one HTTP round-trip."""
    db = request.app.state.db
    rev_before = _current_revision(request)
    parsed_hours: list[int] = []
    for part in hours.split(","):
        text = part.strip()
        if not text:
            continue
        try:
            val = int(text)
        except ValueError:
            continue
        if 0 <= val <= 8760:
            parsed_hours.append(val)
    clean_hours = tuple(sorted(set(parsed_hours))[:8])
    if not clean_hours:
        clean_hours = (168, 720, 0)

    req_uid = uid.strip() if uid is not None else None
    cache, cache_lock = _get_multi_snapshots_cache(request)
    cache_key = (req_uid, clean_hours, max_points)
    now_mono = time.monotonic()

    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_uid, cached_stamp, cached_at, cached_bytes, cached_gzip, cached_etag = entry
            current_stamp = _uid_snap_resolved_stamp(db, req_uid, cached_uid)
            if (
                cached_stamp == current_stamp
                and (now_mono - cached_at) < SNAPSHOTS_WINDOW_CACHE_TTL_SEC
            ):
                cache.move_to_end(cache_key)
                return _make_cached_json_response(
                    request, cached_bytes, cached_etag, gzip_bytes=cached_gzip, revision=rev_before
                )
            cache.pop(cache_key, None)

    def _load() -> tuple[str, Any, bytes, Optional[bytes], str]:
        with db.read_session():
            target_uid = db.resolve_dashboard_uid(req_uid)
            start_stamp = _uid_snap_resolved_stamp(db, req_uid, target_uid)
            if not target_uid:
                raw_bytes, gz_bytes, etag = _serialize_json_with_gzip({"uid": "", "windows": {}})
                return "", start_stamp, raw_bytes, gz_bytes, etag
            windows = db.get_multi_window_chart_snapshots(
                target_uid,
                list(clean_hours),
                max_points=max_points,
            )
            raw_bytes, gz_bytes, etag = _serialize_json_with_gzip(
                {"uid": target_uid, "windows": windows}
            )
            return target_uid, start_stamp, raw_bytes, gz_bytes, etag

    target_uid, stamp, json_bytes, gzip_bytes, etag = await asyncio.to_thread(_load)
    end_stamp = _uid_snap_resolved_stamp(db, req_uid, target_uid)
    if end_stamp == stamp:
        with cache_lock:
            cache[cache_key] = (target_uid, stamp, time.monotonic(), json_bytes, gzip_bytes, etag)
            cache.move_to_end(cache_key)
            while len(cache) > SNAPSHOTS_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)
    return _make_cached_json_response(
        request, json_bytes, etag, gzip_bytes=gzip_bytes, revision=rev_before
    )


@router.get("/videos")
async def get_videos(
    request: Request,
    uid: Optional[str] = Query(default=None, description="Optional account UID"),
    lightweight: bool = Query(
        default=False,
        description="Return dashboard video fields only without parsing full cids arrays",
    ),
    top_limit: Optional[int] = Query(
        default=None, ge=1, le=5000,
        description="Lightweight only: return the union of the top N online and latest published videos, plus total_videos",
    ),
) -> Response:
    db = request.app.state.db
    rev_before = _current_revision(request)
    req_uid = uid.strip() if uid is not None else None
    cache, cache_lock = _get_videos_cache(request)
    board_limit = top_limit if lightweight else None
    cache_key = (req_uid, bool(lightweight), board_limit)
    now_mono = time.monotonic()

    with cache_lock:
        entry = cache.get(cache_key)
        if entry is not None:
            cached_uid, cached_stamp, cached_at, cached_bytes, cached_gzip, cached_etag = entry
            current_stamp = _uid_videos_resolved_stamp(db, req_uid, cached_uid)
            if cached_stamp == current_stamp and (now_mono - cached_at) < VIDEOS_CACHE_TTL_SEC:
                cache.move_to_end(cache_key)
                return _make_cached_json_response(
                    request, cached_bytes, cached_etag, gzip_bytes=cached_gzip, revision=rev_before
                )
            cache.pop(cache_key, None)

    def _load() -> tuple[str, Any, bytes, Optional[bytes], str]:
        with db.read_session():
            target_uid = db.resolve_dashboard_uid(req_uid)
            start_stamp = _uid_videos_resolved_stamp(db, req_uid, target_uid)
            payload: dict[str, Any] = {"uid": target_uid, "videos": []}
            if lightweight:
                videos, total = (
                    db.get_dashboard_videos(target_uid, top_limit=board_limit)
                    if target_uid else ([], 0)
                )
                payload["videos"] = videos
                if board_limit is not None:
                    payload["total_videos"] = total
            elif target_uid:
                payload["videos"] = db.get_videos(target_uid)
            raw_bytes, gz_bytes, etag = _serialize_json_with_gzip(payload)
            return target_uid, start_stamp, raw_bytes, gz_bytes, etag

    target_uid, stamp, json_bytes, gzip_bytes, etag = await asyncio.to_thread(_load)
    end_stamp = _uid_videos_resolved_stamp(db, req_uid, target_uid)
    if end_stamp == stamp:
        with cache_lock:
            cache[cache_key] = (target_uid, stamp, time.monotonic(), json_bytes, gzip_bytes, etag)
            cache.move_to_end(cache_key)
            while len(cache) > VIDEOS_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)
    return _make_cached_json_response(
        request, json_bytes, etag, gzip_bytes=gzip_bytes, revision=rev_before
    )


def _load_video_history_cached_sync(
    request: Request,
    bvid: str,
    *,
    hours: Optional[int],
    limit: Optional[int],
    max_points: Optional[int],
) -> tuple[bytes, str]:
    db = request.app.state.db
    cache = _get_video_json_cache(
        request, "video_history_cache", VIDEO_HISTORY_CACHE_MAX_ENTRIES,
        VIDEO_HISTORY_CACHE_MAX_BYTES,
    )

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
    cached = cache.get(cache_key, ttl_sec, lambda _: stamp)
    if cached is not None:
        return cached

    if hasattr(db, "get_video_history_with_meta"):
        history, downsampled = db.get_video_history_with_meta(
            bvid,
            limit=effective_limit,
            since_hours=since_hours,
            max_points=effective_max_points,
        )
    else:
        history = db.get_video_history(
            bvid,
            limit=effective_limit,
            since_hours=since_hours,
            max_points=effective_max_points,
        )
        downsampled = False

    payload = {
        "bvid": bvid,
        "hours": hours,
        "history": history,
        "downsampled": downsampled,
    }
    json_bytes, etag = _serialize_json_bytes(payload)
    end_stamp = _db_bvid_version(db, bvid)
    # Avoid caching empty results for unknown/non-existent BVids so random strings cannot thrash the cache
    known_video = bool(history) or (
        hasattr(db, "get_video_uid_cached") and db.get_video_uid_cached(bvid) is not None
    )
    if end_stamp == stamp and known_video:
        cache.put(cache_key, stamp, json_bytes, etag)

    return json_bytes, etag


def _load_launch_benchmark_cached_sync(
    request: Request,
    bvid: str,
    *,
    hours: Optional[float],
    days: int,
) -> Optional[tuple[bytes, str]]:
    db = request.app.state.db
    cache = _get_launch_benchmark_cache(request)

    normalized_hours = round(float(hours), 1) if hours is not None else None
    age_bucket = (
        int(time.time()) // LAUNCH_BENCHMARK_SAME_AGE_BUCKET_SEC
        if normalized_hours is None
        else 0
    )
    cache_key = (bvid, normalized_hours, days)
    cached = cache.get(
        cache_key, LAUNCH_BENCHMARK_CACHE_TTL_SEC,
        lambda uid: (_db_uid_version(db, uid), _db_bvid_version(db, bvid), age_bucket),
    )
    if cached is not None:
        return cached

    known_uid = db.get_video_uid_cached(bvid) if hasattr(db, "get_video_uid_cached") else None
    pre_bvid_ver = _db_bvid_version(db, bvid)
    pre_uid_ver = _db_uid_version(db, known_uid) if known_uid else None
    pre_write_ver = getattr(db, "write_version", 0) if pre_uid_ver is None else None

    payload = db.get_video_launch_benchmark(bvid, hours=normalized_hours, peer_days=days)
    if payload is None:
        return None

    json_bytes, etag = _serialize_json_bytes(payload)
    resolved_uid = str(payload.get("uid") or "")
    post_uid_ver = _db_uid_version(db, resolved_uid)
    post_bvid_ver = _db_bvid_version(db, bvid)
    uid_unchanged = (
        post_uid_ver == pre_uid_ver
        if pre_uid_ver is not None
        else getattr(db, "write_version", 0) == pre_write_ver
    )
    if post_bvid_ver == pre_bvid_ver and uid_unchanged:
        end_stamp = (post_uid_ver, post_bvid_ver, age_bucket)
        cache.put(cache_key, end_stamp, json_bytes, etag, uid=resolved_uid)

    return json_bytes, etag


@router.get("/videos/{bvid}/history")
async def get_video_history(
    request: Request,
    bvid: str,
    hours: Optional[int] = Query(
        default=None, ge=0, le=8760, description="Time window in hours; 0 for all"
    ),
    limit: Optional[int] = Query(default=None, ge=1, le=20000),
    max_points: Optional[int] = Query(default=None, ge=8, le=5000),
) -> Response:
    db = request.app.state.db
    rev_before = _current_revision(request)

    def _run() -> tuple[bytes, str]:
        with db.read_session():
            return _load_video_history_cached_sync(
                request,
                bvid,
                hours=hours,
                limit=limit,
                max_points=max_points,
            )

    json_bytes, etag = await asyncio.to_thread(_run)
    return _make_cached_json_response(request, json_bytes, etag, revision=rev_before)


@router.get("/videos/{bvid}/detail")
async def get_video_detail(
    request: Request,
    bvid: str,
    hours: Optional[int] = Query(
        default=24, ge=0, le=8760, description="History time window in hours; 0 for all"
    ),
    max_points: Optional[int] = Query(default=720, ge=8, le=5000),
    include_benchmark: bool = Query(default=True),
    benchmark_hours: Optional[float] = Query(default=None, ge=0.5, le=168.0),
    days: int = Query(default=90, ge=0, le=3650),
) -> Response:
    """Combined video history + launch benchmark in a single SQLite read_session and HTTP RTT."""
    db = request.app.state.db
    rev_before = _current_revision(request)

    def _run() -> tuple[bytes, str]:
        with db.read_session():
            history_bytes, _ = _load_video_history_cached_sync(
                request,
                bvid,
                hours=hours,
                limit=None,
                max_points=max_points,
            )
            benchmark_bytes = b"null"
            if include_benchmark:
                bench_res = _load_launch_benchmark_cached_sync(
                    request,
                    bvid,
                    hours=benchmark_hours,
                    days=days,
                )
                if bench_res is not None:
                    benchmark_bytes = bench_res[0]
            # Both fragments come from our compact JSON serializer. Extend the history
            # object in one allocation without parsing or re-encoding its points.
            raw = b"".join(
                (memoryview(history_bytes)[:-1], b',"benchmark":', benchmark_bytes, b"}")
            )
            return raw, _json_etag(raw)

    json_bytes, etag = await asyncio.to_thread(_run)
    return _make_cached_json_response(request, json_bytes, etag, revision=rev_before)


@router.get("/videos/{bvid}/launch-benchmark")
async def get_video_launch_benchmark(
    request: Request,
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
) -> Response:
    """Compare a video's early launch metrics against same-account peers at the same post-pub age."""
    db = request.app.state.db
    rev_before = _current_revision(request)

    def _run() -> Optional[tuple[bytes, str]]:
        with db.read_session():
            return _load_launch_benchmark_cached_sync(request, bvid, hours=hours, days=days)

    loaded = await asyncio.to_thread(_run)
    if loaded is None:
        raise HTTPException(status_code=404, detail="未找到该视频记录")
    return _make_cached_json_response(request, loaded[0], loaded[1], revision=rev_before)


@router.get("/videos/{bvid}/launch-curve")
async def get_video_launch_curve(
    request: Request,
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
) -> Response:
    """Return time-axis (0h..horizon) play growth curve vs same-account historical P25-P75 & hit bands."""
    db = request.app.state.db
    rev_before = _current_revision(request)
    cache = _get_launch_benchmark_cache(request)

    age_bucket = int(time.time()) // LAUNCH_BENCHMARK_SAME_AGE_BUCKET_SEC
    cache_key = ("curve", bvid, horizon_hours, days)
    cached = cache.get(
        cache_key, LAUNCH_BENCHMARK_CACHE_TTL_SEC,
        lambda uid: (_db_uid_version(db, uid), _db_bvid_version(db, bvid), age_bucket),
    )
    if cached is not None:
        return _make_cached_json_response(request, cached[0], cached[1], revision=rev_before)

    def _load() -> tuple[Optional[dict[str, Any]], Any, Any, Optional[int]]:
        with db.read_session():
            known_uid = db.get_video_uid_cached(bvid) if hasattr(db, "get_video_uid_cached") else None
            pre_bvid_ver = _db_bvid_version(db, bvid)
            pre_uid_ver = _db_uid_version(db, known_uid) if known_uid else None
            pre_write_ver = getattr(db, "write_version", 0) if pre_uid_ver is None else None
            data = db.get_video_launch_curve(bvid, horizon_hours=horizon_hours, peer_days=days)
            return data, pre_bvid_ver, pre_uid_ver, pre_write_ver

    payload, pre_bvid_ver, pre_uid_ver, pre_write_ver = await asyncio.to_thread(_load)
    if payload is None:
        raise HTTPException(status_code=404, detail="未找到该视频记录")

    json_bytes, etag = _serialize_json_bytes(payload)
    resolved_uid = str(payload.get("uid") or "")
    post_uid_ver = _db_uid_version(db, resolved_uid)
    post_bvid_ver = _db_bvid_version(db, bvid)
    uid_unchanged = (
        post_uid_ver == pre_uid_ver
        if pre_uid_ver is not None
        else getattr(db, "write_version", 0) == pre_write_ver
    )
    if post_bvid_ver == pre_bvid_ver and uid_unchanged:
        end_stamp = (post_uid_ver, post_bvid_ver, age_bucket)
        cache.put(cache_key, end_stamp, json_bytes, etag, uid=resolved_uid)

    return _make_cached_json_response(request, json_bytes, etag, revision=rev_before)


@router.get("/crawl-logs")
async def get_crawl_logs(
    request: Request,
    response: Response,
    limit: int = Query(default=30, ge=1, le=200),
    uid: Optional[str] = Query(default=None, description="Optional account UID"),
) -> dict[str, Any]:
    rev_before = _current_revision(request)
    _apply_no_store_headers(request, response, revision=rev_before)
    db = request.app.state.db

    def _load() -> dict[str, Any]:
        with db.read_session():
            target_uid = db.resolve_dashboard_uid(uid)
            if not target_uid:
                return {"uid": "", "logs": []}
            return {"uid": target_uid, "logs": db.get_recent_snapshots(target_uid, limit=limit)}

    return await asyncio.to_thread(_load)
