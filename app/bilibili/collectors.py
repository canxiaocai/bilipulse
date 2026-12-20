import asyncio
from contextlib import AsyncExitStack
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from app.bilibili.client import BilibiliAPIError, BilibiliClient
from app.database import (
    FAST_ONLINE_THRESHOLD,
    FAST_PLAY_RATE_THRESHOLD,
    Database,
    reconcile_live_online_snapshot,
)
from app.earnings import get_active_campaign_window, is_earnings_owner_uid
from app.events import LiveEventBus

logger = logging.getLogger(__name__)

VIDEO_SYNC_RULE = "owner_only_v2"
ONLINE_COUNT_RULE = "single_cid_minus_1_v2"

# Adaptive 5-tier video scheduling levels (lower = higher priority)
TIER_FAST = 0      # T0: newly published (<=24h), high online (>=3), or surging play velocity
TIER_ACTIVE = 1    # T1: active viewers (1-2), recent (24-72h), or moderate play velocity
TIER_WARM = 2      # T2: warm/observation (3-14d, newest floor, or streak < 2)
TIER_SLEEP = 3     # T3: dormant (zero_online_streak 2..5 or low trickle plays)
TIER_FROZEN = 4    # T4: deep-frozen (>14d, zero_online_streak >= 6, near-zero plays)

FAST_PULSE_INTERVAL_MINUTES = 2
FAST_NEW_PUB_WINDOW_SEC = 24 * 3600
ACTIVE_NEW_PUB_WINDOW_SEC = 72 * 3600
WARM_NEW_PUB_WINDOW_SEC = 14 * 86400
WARM_NEWEST_FLOOR = 5
ACTIVE_PLAY_RATE_THRESHOLD = 25.0
WARM_PLAY_RATE_THRESHOLD = 5.0
SLEEP_PLAY_RATE_THRESHOLD = 1.0
SLEEP_ZERO_STREAK = 2
FROZEN_ZERO_STREAK = 6

# Effective online polling TTLs (slightly below nominal intervals to avoid scheduler jitter skips)
ONLINE_TTL_BY_TIER: dict[int, int] = {
    TIER_FAST: 105,      # nominal 2 min
    TIER_ACTIVE: 270,    # nominal 5 min
    TIER_WARM: 1740,     # nominal 30 min
    TIER_SLEEP: 21300,   # nominal 6 hours
    TIER_FROZEN: 86100,  # nominal 24 hours
}

# Stats (/x/web-interface/view) refresh TTLs
STATS_ACTIVE_TTL_SEC = 240
STATS_TTL_BY_TIER: dict[int, int] = {
    TIER_FAST: STATS_ACTIVE_TTL_SEC,  # 4 min
    TIER_ACTIVE: 900,                 # 15 min
    TIER_WARM: 7200,                  # 2 hours (when play_count changed)
    TIER_SLEEP: 21600,                # 6 hours (when play_count changed)
    TIER_FROZEN: 43200,               # 12 hours (when play_count changed)
}
STATS_UNCHANGED_TTL_BY_TIER: dict[int, int] = {
    TIER_WARM: 21600,     # 6 hours when play_count unchanged
    TIER_SLEEP: 259200,   # 72 hours when play_count unchanged
    TIER_FROZEN: 604800,  # 7 days when play_count unchanged
}

STATS_BACKOFF_ERROR_CODES = frozenset({-404, 62002, 62004, 62012, -403})
ONLINE_BACKOFF_ERROR_CODES = frozenset({-404, 62002, 62004, 62012})
STATS_BACKOFF_SECONDS = 24 * 3600
ONLINE_BACKOFF_SECONDS = 24 * 3600
ONLINE_TRANSIENT_BACKOFF_SECONDS = 10 * 60
ONLINE_BACKOFF_ESCALATION_WINDOW_SEC = 2 * 3600

# Budgets & sync intervals
TIERED_VIDEO_THRESHOLD = 80
COLD_POLL_BATCH_SIZE = 30
MAX_ONLINE_POLL_PER_ACCOUNT = 150
SHOWCASE_TOP_LIMIT = 50
STATS_REFRESH_QUOTA = 30
FAST_PULSE_MAX_VIDEOS = 100
FAST_PULSE_STATS_QUOTA = 24
FULL_VIDEO_SYNC_INTERVAL_SEC = 6 * 3600


def _normalize_cids_payload(raw: Any) -> list[dict[str, Any]]:
    """Return validated CID part dicts when raw is a non-empty list of valid part mappings."""
    if not isinstance(raw, list) or not raw:
        return []
    result: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        raw_cid = item.get("cid")
        if isinstance(raw_cid, bool) or raw_cid is None:
            continue
        try:
            cid_val = int(raw_cid)
        except (ValueError, TypeError):
            continue
        if cid_val <= 0:
            continue
        raw_page = item.get("page")
        try:
            page_val = int(raw_page) if raw_page is not None and not isinstance(raw_page, bool) else idx + 1
        except (ValueError, TypeError):
            page_val = idx + 1
        result.append(
            {
                "cid": cid_val,
                "page": page_val if page_val > 0 else idx + 1,
                "part": str(item.get("part") or ""),
            }
        )
    return result


def _cid_ids(cids: list[dict[str, Any]]) -> list[int]:
    """Extract ordered positive integer CIDs from a normalized part list."""
    ids: list[int] = []
    for part in cids:
        if not isinstance(part, dict):
            continue
        raw_cid = part.get("cid")
        if isinstance(raw_cid, bool) or raw_cid is None:
            continue
        try:
            cid_val = int(raw_cid)
        except (ValueError, TypeError):
            continue
        if cid_val > 0:
            ids.append(cid_val)
    return ids


def _choose_online_backoff_policy(
    video: dict[str, Any],
    *,
    now_ts: float,
    stat_refreshed_ok: bool,
    stat_hit_missing: bool,
    pagelist_alive: bool,
) -> tuple[int, bool]:
    """Choose (backoff_seconds, freeze) for a video whose online/total returned a missing code."""
    if stat_hit_missing:
        return (ONLINE_BACKOFF_SECONDS, True)

    pubdate = int(video.get("pubdate") or 0)
    is_recent = pubdate > 0 and (now_ts - pubdate) <= ACTIVE_NEW_PUB_WINDOW_SEC
    prev_backoff_ts = int(video.get("online_backoff_until_ts") or 0)
    recently_backed_off = (
        0 < prev_backoff_ts <= now_ts
        and (now_ts - prev_backoff_ts) <= ONLINE_BACKOFF_ESCALATION_WINDOW_SEC
    )
    if not recently_backed_off and (is_recent or stat_refreshed_ok or pagelist_alive):
        return (ONLINE_TRANSIENT_BACKOFF_SECONDS, False)
    return (ONLINE_BACKOFF_SECONDS, True)


async def _persist_online_backoffs(
    db: Database,
    backoff_entries: dict[str, tuple[int, bool]],
    *,
    now_ts: Optional[int] = None,
) -> None:
    """Persist online backoff entries grouped by (duration_sec, freeze)."""
    if not backoff_entries:
        return
    base_ts = int(now_ts if now_ts is not None else time.time())
    grouped: dict[tuple[int, bool], list[str]] = {}
    for bvid, (duration_sec, freeze) in backoff_entries.items():
        grouped.setdefault((int(duration_sec), bool(freeze)), []).append(bvid)
    for (duration_sec, freeze), bvids in grouped.items():
        until_ts = base_ts + max(60, duration_sec)
        if freeze:
            await asyncio.to_thread(
                db.set_video_online_backoff_batch,
                bvids,
                backoff_until_ts=until_ts,
            )
        else:
            try:
                await asyncio.to_thread(
                    db.set_video_online_backoff_batch,
                    bvids,
                    backoff_until_ts=until_ts,
                    freeze=False,
                )
            except TypeError:
                await asyncio.to_thread(
                    db.set_video_online_backoff_batch,
                    bvids,
                    backoff_until_ts=until_ts,
                )


def _get_video_cids_list(video: dict[str, Any]) -> list[dict[str, Any]]:
    """Return parsed CIDs list for a video dict, decoding cids_json lazily if needed."""
    cids = video.get("cids")
    if isinstance(cids, list):
        return cids
    raw_json = video.get("cids_json")
    if not raw_json or raw_json == "[]":
        video["cids"] = []
        return []
    try:
        parsed = json.loads(raw_json)
        result = parsed if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        result = []
    video["cids"] = result
    return result


def _load_crawl_videos(db: Database, uid: str) -> list[dict[str, Any]]:
    """Load minimal video rows for crawling, falling back to get_videos for custom stubs."""
    if hasattr(db, "get_crawl_videos"):
        return db.get_crawl_videos(uid)
    return db.get_videos(uid)


def _load_fast_pulse_videos(db: Database, uid: str, now_ts: float) -> list[dict[str, Any]]:
    """Avoid loading cold video metadata during a pulse, retaining legacy DB support."""
    if hasattr(db, "get_fast_pulse_videos"):
        return db.get_fast_pulse_videos(
            uid, now_ts=now_ts, new_pub_window_sec=FAST_NEW_PUB_WINDOW_SEC
        )
    return _load_crawl_videos(db, uid)


def _allocate_round_robin(
    items_by_uid: list[tuple[str, list[Any]]],
    max_total: int,
) -> dict[str, list[Any]]:
    """Distribute a global budget fairly across accounts in round-robin waves preserving per-account priority."""
    budget = max(0, int(max_total))
    allocated: dict[str, list[Any]] = {uid: [] for uid, _ in items_by_uid}
    if budget <= 0 or not items_by_uid:
        return allocated

    active: list[tuple[str, list[Any], int]] = [
        (uid, items, 0) for uid, items in items_by_uid if items
    ]
    remaining = budget
    while remaining > 0 and active:
        next_active: list[tuple[str, list[Any], int]] = []
        for uid, items, idx in active:
            if remaining <= 0:
                break
            allocated[uid].append(items[idx])
            remaining -= 1
            if idx + 1 < len(items):
                next_active.append((uid, items, idx + 1))
        active = next_active
    return allocated


def _parse_iso_ts(raw: Any) -> Optional[float]:
    """Parse an ISO-8601 timestamp string into epoch seconds, or None if invalid/empty."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _is_valid_stat_payload(stat: Any) -> bool:
    """Return True if stat is a dict with numeric like_count and coin_count fields."""
    if not isinstance(stat, dict):
        return False
    like_val = stat.get("like_count")
    coin_val = stat.get("coin_count")
    return (
        isinstance(like_val, (int, float))
        and not isinstance(like_val, bool)
        and isinstance(coin_val, (int, float))
        and not isinstance(coin_val, bool)
    )


def _get_newest_floor_bvids(videos: list[dict[str, Any]]) -> set[str]:
    """Return up to WARM_NEWEST_FLOOR most recently published BVids for an account."""
    if not videos:
        return set()
    return {
        v["bvid"]
        for v in sorted(
            videos,
            key=lambda x: (int(x.get("pubdate") or 0), x["bvid"]),
            reverse=True,
        )[:WARM_NEWEST_FLOOR]
    }


def classify_video_tier(
    video: dict[str, Any],
    now_ts: float,
    newest_floor_bvids: Optional[set[str]] = None,
) -> int:
    """Classify a video into adaptive polling tier T0 (fast) .. T4 (frozen)."""
    online = int(video.get("last_online_count") or 0)
    pubdate = int(video.get("pubdate") or 0)
    pub_age = (now_ts - pubdate) if pubdate > 0 else float("inf")
    fast_until = int(video.get("fast_until_ts") or 0)
    hot_until = int(video.get("hot_until_ts") or 0)
    play_rate = float(video.get("play_rate_per_hour") or 0.0)
    zero_streak = int(video.get("zero_online_streak") or 0)

    if (
        pub_age <= FAST_NEW_PUB_WINDOW_SEC
        or online >= FAST_ONLINE_THRESHOLD
        or play_rate >= FAST_PLAY_RATE_THRESHOLD
        or fast_until > now_ts
    ):
        return TIER_FAST

    if (
        pub_age <= ACTIVE_NEW_PUB_WINDOW_SEC
        or online >= 1
        or hot_until > now_ts
        or play_rate >= ACTIVE_PLAY_RATE_THRESHOLD
    ):
        return TIER_ACTIVE

    if (
        pub_age <= WARM_NEW_PUB_WINDOW_SEC
        or play_rate >= WARM_PLAY_RATE_THRESHOLD
        or (newest_floor_bvids is not None and video["bvid"] in newest_floor_bvids)
        or zero_streak < SLEEP_ZERO_STREAK
    ):
        return TIER_WARM

    if zero_streak < FROZEN_ZERO_STREAK or play_rate >= SLEEP_PLAY_RATE_THRESHOLD:
        return TIER_SLEEP

    return TIER_FROZEN


def is_video_online_due(
    video: dict[str, Any],
    tier: int,
    now_ts: float,
    *,
    base_interval_sec: int = 300,
) -> bool:
    """Return True if a video's online viewer count is due for polling under its tier TTL."""
    checked_ts = _parse_iso_ts(video.get("last_checked_at"))
    if checked_ts is None:
        return True

    age = now_ts - checked_ts
    if tier == TIER_FAST:
        ttl = min(ONLINE_TTL_BY_TIER[TIER_FAST], max(45, int(base_interval_sec) - 15))
    elif tier == TIER_ACTIVE:
        ttl = max(45, int(base_interval_sec) - min(30, max(10, int(base_interval_sec) // 10)))
    else:
        ttl = ONLINE_TTL_BY_TIER.get(tier, ONLINE_TTL_BY_TIER[TIER_FROZEN])
    return age >= ttl


def summarize_video_tiers(
    videos: list[dict[str, Any]], now_ts: float
) -> tuple[dict[str, int], dict[str, int]]:
    """Return (tier_by_bvid, tier_counts_dict) for all videos of an account."""
    newest_floor = _get_newest_floor_bvids(videos)
    tier_by_bvid: dict[str, int] = {}
    counts = {"t0": 0, "t1": 0, "t2": 0, "t3": 0, "t4": 0}
    for v in videos:
        tier = classify_video_tier(v, now_ts, newest_floor)
        tier_by_bvid[v["bvid"]] = tier
        counts[f"t{tier}"] += 1
    return tier_by_bvid, counts


def select_polled_videos(
    videos: list[dict[str, Any]],
    now_ts: float,
    *,
    base_interval_sec: int = 300,
    cold_batch_size: int = COLD_POLL_BATCH_SIZE,
    max_total: int = MAX_ONLINE_POLL_PER_ACCOUNT,
    force_active: bool = False,
    tier_by_bvid: Optional[dict[str, int]] = None,
) -> tuple[list[dict[str, Any]], set[str], bool]:
    """Select due videos to poll for online viewers using 5-tier adaptive scheduling."""
    if not videos:
        return [], set(), False

    if tier_by_bvid is None:
        tier_by_bvid, _ = summarize_video_tiers(videos, now_ts)
    priority_bvids = {
        v["bvid"]
        for v in videos
        if tier_by_bvid[v["bvid"]] <= TIER_ACTIVE
        and (force_active or int(v.get("online_backoff_until_ts") or 0) <= now_ts)
    }

    active_due: list[dict[str, Any]] = []
    background_due: list[dict[str, Any]] = []

    for v in videos:
        bvid = v["bvid"]
        if not force_active and int(v.get("online_backoff_until_ts") or 0) > now_ts:
            continue
        tier = tier_by_bvid[bvid]
        if tier <= TIER_ACTIVE:
            if force_active or is_video_online_due(
                v, tier, now_ts, base_interval_sec=base_interval_sec
            ):
                active_due.append(v)
        else:
            if is_video_online_due(v, tier, now_ts, base_interval_sec=base_interval_sec):
                background_due.append(v)

    active_due.sort(
        key=lambda x: (
            tier_by_bvid[x["bvid"]],
            -int(x.get("last_online_count") or 0),
            -float(x.get("play_rate_per_hour") or 0.0),
            -int(x.get("pubdate") or 0),
            x["bvid"],
        )
    )
    background_due.sort(
        key=lambda x: (
            0 if _parse_iso_ts(x.get("last_checked_at")) is None else 1,
            tier_by_bvid[x["bvid"]],
            _parse_iso_ts(x.get("last_checked_at")) or 0.0,
            -int(x.get("play_count") or 0),
            -int(x.get("pubdate") or 0),
            x["bvid"],
        )
    )

    limited_bg = background_due[: max(0, int(cold_batch_size))]
    polled = (active_due + limited_bg)[: max(0, int(max_total))]
    is_tiered = len(polled) < len(videos)
    return polled, priority_bvids, is_tiered


def select_fast_pulse_videos(
    videos: list[dict[str, Any]],
    now_ts: float,
    *,
    max_videos: int = FAST_PULSE_MAX_VIDEOS,
    tier_by_bvid: Optional[dict[str, int]] = None,
) -> list[dict[str, Any]]:
    """Select due T0 (fast-tier) videos for the high-frequency 2-minute pulse."""
    if not videos or max_videos <= 0:
        return []
    if tier_by_bvid is None:
        # The newest-video floor only affects T2 and below.
        tier_by_bvid = {v["bvid"]: classify_video_tier(v, now_ts) for v in videos}
    due_fast = [
        v
        for v in videos
        if tier_by_bvid[v["bvid"]] == TIER_FAST
        and int(v.get("online_backoff_until_ts") or 0) <= now_ts
        and is_video_online_due(v, TIER_FAST, now_ts, base_interval_sec=120)
    ]
    due_fast.sort(
        key=lambda x: (
            -int(x.get("last_online_count") or 0),
            -float(x.get("play_rate_per_hour") or 0.0),
            -int(x.get("pubdate") or 0),
            x["bvid"],
        )
    )
    return due_fast[:max_videos]


def _get_showcase_bvids(videos: list[dict[str, Any]]) -> set[str]:
    """Rank videos only when an unsynced lower-tier candidate needs a priority decision."""
    top_online = {
        v["bvid"]
        for v in sorted(
            videos,
            key=lambda x: (int(x.get("last_online_count") or 0), int(x.get("play_count") or 0)),
            reverse=True,
        )[:SHOWCASE_TOP_LIMIT]
    }
    top_plays = {
        v["bvid"]
        for v in sorted(
            videos,
            key=lambda x: (int(x.get("play_count") or 0), int(x.get("pubdate") or 0)),
            reverse=True,
        )[:SHOWCASE_TOP_LIMIT]
    }
    return top_online | top_plays


def select_stats_refresh_bvids(
    videos: list[dict[str, Any]],
    hot_bvids: set[str],
    now_ts: float,
    quota: int = STATS_REFRESH_QUOTA,
    *,
    tiers_filter: Optional[set[int]] = None,
    require_tags_window: Optional[tuple[int, int]] = None,
    tier_by_bvid: Optional[dict[str, int]] = None,
) -> list[str]:
    """Select up to `quota` BVids to refresh play/like/coin stats via /x/web-interface/view."""
    if quota <= 0 or not videos:
        return []

    if tier_by_bvid is None:
        tier_by_bvid, _ = summarize_video_tiers(videos, now_ts)
    showcase_bvids: Optional[set[str]] = None

    unsynced_priority: list[dict[str, Any]] = []
    unsynced_cold: list[dict[str, Any]] = []
    stale_fast: list[tuple[int, int, float, int, float, dict[str, Any]]] = []
    stale_active: list[tuple[int, int, float, int, float, dict[str, Any]]] = []
    stale_warm: list[tuple[int, float, dict[str, Any]]] = []
    stale_dormant: list[tuple[int, int, float, dict[str, Any]]] = []

    for v in videos:
        bvid = v["bvid"]
        tier = tier_by_bvid[bvid]
        if tiers_filter is not None and tier not in tiers_filter:
            continue
        if int(v.get("stats_backoff_until_ts") or 0) > now_ts:
            continue

        online_val = int(v.get("last_online_count") or 0)
        pubdate_val = int(v.get("pubdate") or 0)
        play_rate = float(v.get("play_rate_per_hour") or 0.0)
        synced_ts = _parse_iso_ts(v.get("stats_synced_at"))
        needs_zone_backfill = v.get("zone_synced") == 0
        needs_tags_backfill = bool(
            require_tags_window is not None
            and require_tags_window[0] <= pubdate_val <= require_tags_window[1]
            and not v.get("tags_synced_at")
        )

        if synced_ts is None or needs_zone_backfill or needs_tags_backfill:
            if tier <= TIER_ACTIVE or bvid in hot_bvids or needs_tags_backfill:
                unsynced_priority.append(v)
                continue
            if showcase_bvids is None:
                showcase_bvids = _get_showcase_bvids(videos)
            if bvid in showcase_bvids:
                unsynced_priority.append(v)
            else:
                unsynced_cold.append(v)
            continue

        age = now_ts - synced_ts
        if tier == TIER_FAST:
            if age >= STATS_TTL_BY_TIER[TIER_FAST]:
                stale_fast.append(
                    (1 if online_val > 0 else 0, online_val, play_rate, pubdate_val, -synced_ts, v)
                )
        elif tier == TIER_ACTIVE:
            if age >= STATS_TTL_BY_TIER[TIER_ACTIVE]:
                stale_active.append(
                    (1 if online_val > 0 else 0, online_val, play_rate, pubdate_val, -synced_ts, v)
                )
        else:
            stats_play = v.get("stats_play_count")
            cur_play = int(v.get("play_count") or 0)
            play_changed = stats_play is None or cur_play != int(stats_play)
            effective_ttl = (
                STATS_TTL_BY_TIER[tier]
                if play_changed
                else STATS_UNCHANGED_TTL_BY_TIER[tier]
            )
            if age >= effective_ttl:
                if tier == TIER_WARM:
                    stale_warm.append((0 if play_changed else 1, synced_ts, v))
                else:
                    stale_dormant.append((0 if play_changed else 1, tier, synced_ts, v))

    unsynced_priority.sort(
        key=lambda x: (
            -tier_by_bvid[x["bvid"]],
            1 if int(x.get("last_online_count") or 0) > 0 else 0,
            int(x.get("last_online_count") or 0),
            int(x.get("play_count") or 0),
            int(x.get("pubdate") or 0),
        ),
        reverse=True,
    )
    unsynced_cold.sort(
        key=lambda x: (int(x.get("play_count") or 0), int(x.get("pubdate") or 0)),
        reverse=True,
    )
    stale_fast.sort(
        key=lambda item: (item[0], item[1], item[2], item[3], item[4]),
        reverse=True,
    )
    stale_active.sort(
        key=lambda item: (item[0], item[1], item[2], item[3], item[4]),
        reverse=True,
    )
    stale_warm.sort(key=lambda item: (item[0], item[1]))
    stale_dormant.sort(key=lambda item: (item[0], item[1], item[2]))

    ordered = (
        [v["bvid"] for v in unsynced_priority]
        + [v["bvid"] for *_, v in stale_fast]
        + [v["bvid"] for *_, v in stale_active]
        + [v["bvid"] for v in unsynced_cold]
        + [v["bvid"] for _, _, v in stale_warm]
        + [v["bvid"] for _, _, _, v in stale_dormant]
    )
    return ordered[:quota]


def adjust_online_count(raw_count: int) -> int:
    """Subtract 1 baseline viewer reported by Bilibili /x/player/online/total for a video."""
    return max(0, int(raw_count) - 1)


async def _fetch_video_batch(
    *,
    client: BilibiliClient,
    db: Database,
    work_videos: list[dict[str, Any]],
    online_set: set[str],
    stat_set: set[str],
    delay_sec: float,
    abort_412: Optional[asyncio.Event] = None,
    tags_target_bvids: Optional[set[str]] = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[str],
    dict[str, tuple[int, bool]],
    list[str],
    bool,
]:
    """Fetch stats (/view) and real-time online counts for a batch of videos with concurrency control."""
    if not work_videos:
        return [], [], [], {}, [], False

    semaphore = asyncio.Semaphore(4)
    local_abort = abort_412 if abort_412 is not None else asyncio.Event()
    stat_updates: list[dict[str, Any]] = []
    stats_backoff_bvids: list[str] = []
    online_backoff_entries: dict[str, tuple[int, bool]] = {}
    errors: list[str] = []

    async def fetch_single_video(video: dict[str, Any]) -> Optional[dict[str, Any]]:
        if local_abort.is_set():
            return None
        async with semaphore:
            if local_abort.is_set():
                return None
            bvid = video["bvid"]
            stat_refreshed_ok = False
            stat_hit_missing = False

            if bvid in stat_set:
                try:
                    use_tags_api = bool(
                        tags_target_bvids
                        and bvid in tags_target_bvids
                        and hasattr(client, "get_video_stat_with_tags")
                    )
                    if use_tags_api:
                        stat = await client.get_video_stat_with_tags(bvid)
                    else:
                        stat = await client.get_video_stat(bvid)
                    if _is_valid_stat_payload(stat):
                        stat_refreshed_ok = True
                        raw_play = stat.get("play_count")
                        play_val = max(
                            0,
                            int(raw_play if raw_play is not None else (video.get("play_count") or 0)),
                        )
                        like_val = max(0, int(stat["like_count"]))
                        coin_val = max(0, int(stat["coin_count"]))
                        reply_raw = stat.get("reply_count")
                        reply_val = (
                            max(0, int(reply_raw))
                            if isinstance(reply_raw, (int, float)) and not isinstance(reply_raw, bool)
                            else None
                        )
                        tid_val = max(0, int(stat.get("tid") or 0))
                        tid_v2_val = max(0, int(stat.get("tid_v2") or 0))
                        sync_iso = datetime.now(timezone.utc).astimezone().isoformat()
                        video["play_count"] = max(int(video.get("play_count") or 0), play_val)
                        video["like_count"] = like_val
                        video["coin_count"] = coin_val
                        if reply_val is not None:
                            video["reply_count"] = reply_val
                        if tid_val > 0:
                            video["tid"] = tid_val
                        if tid_v2_val > 0:
                            video["tid_v2"] = tid_v2_val
                        video["zone_synced"] = 1
                        video["stats_synced_at"] = sync_iso
                        update_row: dict[str, Any] = {
                            "bvid": bvid,
                            "play_count": video["play_count"],
                            "like_count": like_val,
                            "coin_count": coin_val,
                            "tid": tid_val,
                            "tid_v2": tid_v2_val,
                        }
                        if reply_val is not None:
                            update_row["reply_count"] = reply_val
                        if isinstance(stat.get("tags"), list) and stat.get("tags_ok", True):
                            update_row["tags"] = stat["tags"]
                            video["tags_synced_at"] = sync_iso
                        stat_updates.append(update_row)
                        view_cids = _normalize_cids_payload(stat.get("cids"))
                        if view_cids and _cid_ids(view_cids) != _cid_ids(_get_video_cids_list(video)):
                            video["cids"] = view_cids
                            await asyncio.to_thread(db.update_video_cids, bvid, view_cids)
                        await asyncio.sleep(delay_sec)
                except BilibiliAPIError as exc:
                    errors.append(f"{bvid} 获取点赞投币失败: {exc}")
                    if exc.code == 412:
                        local_abort.set()
                        return None
                    if exc.code in STATS_BACKOFF_ERROR_CODES:
                        stat_hit_missing = True
                        stats_backoff_bvids.append(bvid)
                except Exception as exc:
                    errors.append(f"{bvid} 获取点赞投币失败: {exc}")

            if bvid not in online_set:
                return None

            cids = _get_video_cids_list(video)
            cids_fetched_via_pagelist = False
            pagelist_alive = False
            if not cids:
                cids_fetched_via_pagelist = True
                try:
                    raw_cids = await client.get_video_cids(bvid)
                    cids = _normalize_cids_payload(raw_cids)
                    if cids:
                        pagelist_alive = True
                        video["cids"] = cids
                        await asyncio.to_thread(db.update_video_cids, bvid, cids)
                    await asyncio.sleep(delay_sec)
                except BilibiliAPIError as exc:
                    errors.append(f"{bvid} 获取CID失败: {exc}")
                    if exc.code == 412:
                        local_abort.set()
                    elif exc.code in ONLINE_BACKOFF_ERROR_CODES:
                        online_backoff_entries[bvid] = _choose_online_backoff_policy(
                            video,
                            now_ts=time.time(),
                            stat_refreshed_ok=stat_refreshed_ok,
                            stat_hit_missing=stat_hit_missing,
                            pagelist_alive=False,
                        )
                    return None
                except Exception as exc:
                    errors.append(f"{bvid} 获取CID失败: {exc}")
                    return None

            if not cids:
                return None

            # Bilibili /x/player/online/total returns whole-video (BV-level) concurrent viewers
            # in `data.total` across all parts, so query the first CID and only fall back to
            # subsequent CIDs if an earlier CID fails.
            video_online: Optional[int] = None
            online_raw = ""
            hit_missing_code = False
            part_errors: list[str] = []
            tried_cids: set[int] = set()
            for part in cids:
                if local_abort.is_set():
                    return None
                cid_val = int(part["cid"])
                tried_cids.add(cid_val)
                try:
                    count, raw = await client.get_video_online_total(bvid, cid_val)
                    video_online = adjust_online_count(count)
                    online_raw = raw
                    await asyncio.sleep(delay_sec)
                    break
                except BilibiliAPIError as exc:
                    part_errors.append(f"{bvid}(cid={cid_val}) 在线人数失败: {exc}")
                    if exc.code == 412:
                        errors.extend(part_errors)
                        local_abort.set()
                        return None
                    if exc.code in ONLINE_BACKOFF_ERROR_CODES:
                        hit_missing_code = True
                    continue
                except Exception as exc:
                    part_errors.append(f"{bvid}(cid={cid_val}) 在线人数失败: {exc}")
                    continue

            if (
                video_online is None
                and hit_missing_code
                and not local_abort.is_set()
                and not cids_fetched_via_pagelist
                and hasattr(client, "get_video_cids")
            ):
                # Bilibili /x/player/online/total occasionally returns transient -404 on
                # newly published / re-encoded videos or stale cached CIDs. Re-check pagelist
                # before backing off so CID replacements and transient glitches self-heal.
                try:
                    refreshed_raw = await client.get_video_cids(bvid)
                    refreshed_cids = _normalize_cids_payload(refreshed_raw)
                except BilibiliAPIError as exc:
                    if exc.code == 412:
                        errors.extend(part_errors)
                        errors.append(f"{bvid} 刷新CID失败: {exc}")
                        local_abort.set()
                        return None
                    refreshed_cids = []
                except Exception:
                    refreshed_cids = []

                if refreshed_cids:
                    pagelist_alive = True
                    if _cid_ids(refreshed_cids) != _cid_ids(cids):
                        video["cids"] = refreshed_cids
                        await asyncio.to_thread(db.update_video_cids, bvid, refreshed_cids)
                    retry_parts = [
                        part for part in refreshed_cids if int(part["cid"]) not in tried_cids
                    ]
                    if not retry_parts:
                        retry_parts = refreshed_cids[:1]
                    await asyncio.sleep(delay_sec)
                    for part in retry_parts:
                        if local_abort.is_set():
                            return None
                        cid_val = int(part["cid"])
                        try:
                            count, raw = await client.get_video_online_total(bvid, cid_val)
                            video_online = adjust_online_count(count)
                            online_raw = raw
                            part_errors.clear()
                            await asyncio.sleep(delay_sec)
                            break
                        except BilibiliAPIError as exc:
                            part_errors.append(f"{bvid}(cid={cid_val}) 在线人数重试失败: {exc}")
                            if exc.code == 412:
                                errors.extend(part_errors)
                                local_abort.set()
                                return None
                            if exc.code in ONLINE_BACKOFF_ERROR_CODES:
                                hit_missing_code = True
                            continue
                        except Exception as exc:
                            part_errors.append(f"{bvid}(cid={cid_val}) 在线人数重试失败: {exc}")
                            continue

            if part_errors:
                errors.extend(part_errors)

            if video_online is None:
                if hit_missing_code:
                    online_backoff_entries[bvid] = _choose_online_backoff_policy(
                        video,
                        now_ts=time.time(),
                        stat_refreshed_ok=stat_refreshed_ok,
                        stat_hit_missing=stat_hit_missing,
                        pagelist_alive=pagelist_alive,
                    )
                return None
            raw_like = video.get("like_count")
            has_like_stat = bool(video.get("stats_synced_at")) or (
                raw_like is not None and int(raw_like) > 0
            )
            return {
                "bvid": bvid,
                "online_count": video_online,
                "online_raw": online_raw,
                "play_count": int(video.get("play_count") or 0),
                "like_count": int(raw_like or 0) if has_like_stat else None,
            }

    results = await asyncio.gather(*(fetch_single_video(v) for v in work_videos))
    succeeded_items = [item for item in results if item is not None]
    return (
        succeeded_items,
        stat_updates,
        stats_backoff_bvids,
        online_backoff_entries,
        errors,
        local_abort.is_set(),
    )


@dataclass
class CrawlContext:
    uid: str
    client: BilibiliClient
    db: Database
    settings: dict[str, str]
    force_sync_videos: bool = False
    track_deletion: bool = False
    aborted_deleted: bool = False
    follower_count: Optional[int] = None
    following_count: Optional[int] = None
    online_viewers_total: Optional[int] = None
    video_count: int = 0
    videos_polled: int = 0
    videos_succeeded: int = 0
    online_poll_planned: bool = False
    video_online_items: list[dict[str, Any]] = field(default_factory=list)
    extra_metrics: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    async def check_deleted(self) -> bool:
        """Return True if this monitored account was deleted while the crawl is in flight."""
        if not self.track_deletion:
            return False
        if self.aborted_deleted:
            return True
        acc = await asyncio.to_thread(self.db.get_account, self.uid)
        if acc is None:
            self.aborted_deleted = True
            return True
        return False


class BaseCollector(ABC):
    """Extensible collector interface for adding new Bilibili metrics."""

    name: str = "base"

    @abstractmethod
    async def collect(self, ctx: CrawlContext) -> None:
        """Populate metrics on CrawlContext."""


class AccountFollowerCollector(BaseCollector):
    """Collects follower count, following count, and profile metadata."""

    name = "account_follower"

    async def collect(self, ctx: CrawlContext) -> None:
        stat_res, card_res = await asyncio.gather(
            ctx.client.get_relation_stat(ctx.uid),
            ctx.client.get_account_card(ctx.uid),
            return_exceptions=True,
        )
        if isinstance(stat_res, BaseException):
            raise stat_res
        ctx.follower_count = stat_res["follower"]
        ctx.following_count = stat_res["following"]

        if isinstance(card_res, BaseException):
            logger.warning("Failed to fetch account card for %s: %s", ctx.uid, card_res)
            return

        if await ctx.check_deleted():
            return
        if card_res.get("name") or card_res.get("face"):
            await asyncio.to_thread(
                ctx.db.update_account_profile,
                ctx.uid,
                account_name=card_res.get("name") or None,
                account_face=card_res.get("face") or None,
            )
        ctx.extra_metrics["archive_count_reported"] = card_res.get("archive_count", 0)


class AllVideosOnlineCollector(BaseCollector):
    """Syncs user's uploaded videos and polls real-time concurrent viewers via 5-tier adaptive scheduling."""

    name = "all_videos_online"

    async def collect(self, ctx: CrawlContext) -> None:
        delay_sec = max(0.05, int(ctx.settings.get("request_delay_ms", "200") or 200) / 1000.0)
        base_interval_sec = max(
            60, int(ctx.settings.get("interval_minutes", "5") or 5) * 60
        )
        sync_interval_sec = (
            max(5, int(ctx.settings.get("video_sync_interval_minutes", "30") or 30)) * 60
        )

        cached_videos = await asyncio.to_thread(_load_crawl_videos, ctx.db, ctx.uid)
        now_ts = time.time()
        last_sync_ts = int(ctx.settings.get(f"last_video_sync_ts_{ctx.uid}", "0") or 0)
        rule_matches = ctx.settings.get(f"video_sync_rule_{ctx.uid}", "") == VIDEO_SYNC_RULE
        reported_count = int(ctx.extra_metrics.get("archive_count_reported", 0) or 0)
        last_reported_count = int(ctx.settings.get(f"last_archive_count_{ctx.uid}", "0") or 0)

        needs_sync = (
            ctx.force_sync_videos
            or not cached_videos
            or not rule_matches
            or (now_ts - last_sync_ts) >= sync_interval_sec
            or (
                reported_count > 0
                and last_reported_count > 0
                and reported_count != last_reported_count
            )
        )

        if needs_sync:
            raw_full_ts = ctx.settings.get(f"last_full_video_sync_ts_{ctx.uid}")
            if raw_full_ts is not None and str(raw_full_ts).strip() != "":
                try:
                    last_full_sync_ts = int(raw_full_ts)
                except (ValueError, TypeError):
                    last_full_sync_ts = last_sync_ts if rule_matches else 0
            else:
                last_full_sync_ts = last_sync_ts if rule_matches else 0
            count_decreased = (
                reported_count > 0
                and last_reported_count > 0
                and reported_count < last_reported_count
            )
            needs_full_sync = (
                ctx.force_sync_videos
                or not cached_videos
                or not rule_matches
                or len(cached_videos) <= TIERED_VIDEO_THRESHOLD
                or count_decreased
                or (now_ts - last_full_sync_ts) >= FULL_VIDEO_SYNC_INTERVAL_SEC
            )
            try:
                if needs_full_sync:
                    fetched_videos = await ctx.client.get_all_videos(ctx.uid)
                else:
                    try:
                        fetched_videos = await ctx.client.get_all_videos(ctx.uid, max_pages=1)
                    except TypeError:
                        fetched_videos = await ctx.client.get_all_videos(ctx.uid)
                        needs_full_sync = True

                target_uid = str(ctx.uid).strip()
                owned_videos = [
                    v
                    for v in fetched_videos
                    if not (v.get("up_mid") and str(v["up_mid"]).strip() != target_uid)
                ]
                if await ctx.check_deleted():
                    return

                anomalous_empty = bool(
                    needs_full_sync
                    and len(fetched_videos) == 0
                    and reported_count > 0
                    and len(cached_videos) > 0
                )
                if anomalous_empty:
                    msg = (
                        f"视频列表返回为空但账号汇报有 {reported_count} 个投稿"
                        f"（当前缓存 {len(cached_videos)} 个），跳过清空保护"
                    )
                    logger.warning("Anomalous empty video list for UID %s: %s", ctx.uid, msg)
                    ctx.errors.append(msg)
                else:
                    if owned_videos:
                        await asyncio.to_thread(ctx.db.upsert_videos, ctx.uid, owned_videos)
                    if needs_full_sync:
                        active_bvids = {v["bvid"] for v in owned_videos}
                        await asyncio.to_thread(
                            ctx.db.delete_stale_videos, ctx.uid, active_bvids, allow_empty=True
                        )
                    sync_now_str = str(int(time.time()))
                    sync_updates: dict[str, Any] = {
                        f"last_video_sync_ts_{ctx.uid}": sync_now_str,
                        f"video_sync_rule_{ctx.uid}": VIDEO_SYNC_RULE,
                    }
                    if needs_full_sync:
                        sync_updates[f"last_full_video_sync_ts_{ctx.uid}"] = sync_now_str
                    if (
                        "archive_count_reported" in ctx.extra_metrics
                        or not ctx.settings.get(f"last_archive_count_{ctx.uid}")
                    ):
                        sync_updates[f"last_archive_count_{ctx.uid}"] = str(reported_count)
                    await asyncio.to_thread(ctx.db.update_settings, sync_updates)
                    ctx.settings.update({k: str(v) for k, v in sync_updates.items()})
                    cached_videos = await asyncio.to_thread(_load_crawl_videos, ctx.db, ctx.uid)
            except Exception as exc:
                msg = f"同步视频列表失败: {exc}"
                logger.warning(msg)
                ctx.errors.append(msg)
                if not cached_videos:
                    raise

        ctx.video_count = len(cached_videos)
        ctx.online_poll_planned = True
        if not cached_videos:
            ctx.online_viewers_total = 0
            ctx.videos_polled = 0
            ctx.videos_succeeded = 0
            ctx.extra_metrics["total_video_plays"] = 0
            return

        poll_now_ts = time.time()
        tags_window = (
            get_active_campaign_window(int(poll_now_ts))
            if is_earnings_owner_uid(ctx.uid)
            else None
        )
        tier_by_bvid, tier_counts = summarize_video_tiers(cached_videos, poll_now_ts)
        polled_videos, priority_bvids, is_tiered = select_polled_videos(
            cached_videos,
            poll_now_ts,
            base_interval_sec=base_interval_sec,
            force_active=ctx.force_sync_videos,
            tier_by_bvid=tier_by_bvid,
        )
        stats_target_order = select_stats_refresh_bvids(
            cached_videos,
            priority_bvids,
            poll_now_ts,
            quota=STATS_REFRESH_QUOTA,
            require_tags_window=tags_window,
            tier_by_bvid=tier_by_bvid,
        )

        online_set = {v["bvid"] for v in polled_videos}
        stat_set = set(stats_target_order)
        tags_target_bvids: Optional[set[str]] = None
        if tags_window is not None:
            tags_target_bvids = {
                v["bvid"]
                for v in cached_videos
                if v["bvid"] in stat_set
                and tags_window[0] <= int(v.get("pubdate") or 0) <= tags_window[1]
            }
        by_bvid = {v["bvid"]: v for v in cached_videos}

        work_videos: list[dict[str, Any]] = list(polled_videos)
        for bvid in stats_target_order:
            if bvid not in online_set and bvid in by_bvid:
                work_videos.append(by_bvid[bvid])

        ctx.videos_polled = len(polled_videos)
        ctx.extra_metrics["videos_polled"] = len(polled_videos)
        ctx.extra_metrics["tiered_polling"] = is_tiered
        ctx.extra_metrics["tier_counts"] = tier_counts
        ctx.extra_metrics["total_video_plays"] = sum(
            int(v.get("play_count") or 0) for v in cached_videos
        )

        (
            succeeded_items,
            stat_updates,
            stats_backoff_bvids,
            online_backoff_bvids,
            batch_errors,
            _,
        ) = await _fetch_video_batch(
            client=ctx.client,
            db=ctx.db,
            work_videos=work_videos,
            online_set=online_set,
            stat_set=stat_set,
            delay_sec=delay_sec,
            tags_target_bvids=tags_target_bvids,
        )
        ctx.errors.extend(batch_errors)

        if await ctx.check_deleted():
            return
        if stat_updates:
            await asyncio.to_thread(ctx.db.update_video_stats_batch, stat_updates)
            ctx.extra_metrics["stats_refreshed"] = len(stat_updates)
            ctx.extra_metrics["total_video_plays"] = sum(
                int(v.get("play_count") or 0) for v in cached_videos
            )
        if stats_backoff_bvids:
            backoff_until = int(time.time()) + STATS_BACKOFF_SECONDS
            await asyncio.to_thread(
                ctx.db.set_video_stats_backoff_batch, stats_backoff_bvids, backoff_until
            )
        if online_backoff_bvids:
            await _persist_online_backoffs(ctx.db, online_backoff_bvids)

        succeeded_bvids = {item["bvid"] for item in succeeded_items}
        if len(online_set) > 0 and len(succeeded_items) == 0:
            ctx.video_online_items = []
            ctx.videos_succeeded = 0
            ctx.online_viewers_total = None
        else:
            carryover = sum(
                max(0, int(v.get("last_online_count") or 0))
                for v in cached_videos
                if v["bvid"] not in succeeded_bvids and v["bvid"] not in online_backoff_bvids
            )
            ctx.video_online_items = succeeded_items
            ctx.videos_succeeded = len(succeeded_items)
            ctx.online_viewers_total = (
                sum(item["online_count"] for item in succeeded_items) + carryover
            )


class CrawlService:
    """Coordinates modular collectors, fast-tier pulses, and persists snapshots safely."""

    def __init__(
        self,
        database: Database,
        collectors: Optional[list[BaseCollector]] = None,
        event_bus: Optional[LiveEventBus] = None,
    ) -> None:
        self.db = database
        self.collectors: list[BaseCollector] = collectors or [
            AccountFollowerCollector(),
            AllVideosOnlineCollector(),
        ]
        self.event_bus = event_bus
        self._lock = asyncio.Lock()
        self.crawling_uid: Optional[str] = None
        self._active_batch_client: Optional[BilibiliClient] = None
        self._active_batch_settings: Optional[dict[str, str]] = None

    def _emit(self, kind: str, *, uid: Optional[str] = None, **extra: Any) -> None:
        if self.event_bus is not None:
            self.event_bus.publish(kind, uid=uid, **extra)

    @property
    def is_crawling(self) -> bool:
        return self._lock.locked()

    def register_collector(self, collector: BaseCollector) -> None:
        """Register an additional collector for future metric extensions."""
        self.collectors.append(collector)

    async def _is_uid_still_enabled(self, uid: str) -> bool:
        """Verify that a scheduled UID has not been deleted or disabled while a batch crawl is running."""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return False
        enabled_accounts = await asyncio.to_thread(self.db.get_enabled_accounts)
        return any(acc["uid"] == clean_uid for acc in enabled_accounts)

    async def _crawl_single_uid(
        self,
        uid: str,
        force_sync_videos: bool = False,
    ) -> dict[str, Any]:
        target_uid = uid.strip()
        if not target_uid:
            return {"skipped": True, "reason": "尚未配置 B站 UID"}

        shared_client = self._active_batch_client
        shared_settings = self._active_batch_settings

        def _load_meta() -> tuple[dict[str, str], str, bool]:
            with self.db.read_session():
                s = (
                    dict(shared_settings)
                    if shared_settings is not None
                    else self.db.get_all_settings()
                )
                c = "" if shared_client is not None else self.db.get_effective_cookie(target_uid)
                mon = self.db.get_account(target_uid) is not None
                return s, c, mon

        settings, cookie, was_monitored = await asyncio.to_thread(_load_meta)

        started = time.perf_counter()
        self.crawling_uid = target_uid
        self._emit("crawl_started", uid=target_uid)
        snapshot_emitted = False
        try:
            async def _run_collectors(active_client: BilibiliClient) -> CrawlContext:
                ctx = CrawlContext(
                    uid=target_uid,
                    client=active_client,
                    db=self.db,
                    settings=settings,
                    force_sync_videos=force_sync_videos,
                    track_deletion=was_monitored,
                )
                for collector in self.collectors:
                    if await ctx.check_deleted():
                        break
                    try:
                        await collector.collect(ctx)
                    except BilibiliAPIError as exc:
                        err = f"[{collector.name}] {exc}"
                        logger.error(err)
                        ctx.errors.append(err)
                    except Exception as exc:
                        err = f"[{collector.name}] 未预期异常: {exc}"
                        logger.exception(err)
                        ctx.errors.append(err)
                return ctx

            if shared_client is not None:
                ctx = await _run_collectors(shared_client)
            else:
                async with BilibiliClient(cookie=cookie) as client:
                    ctx = await _run_collectors(client)

            if await ctx.check_deleted():
                logger.info("Skipping snapshot persistence for deleted UID %s", target_uid)
                return {"skipped": True, "uid": target_uid, "reason": "账号已被删除"}

            duration_ms = int((time.perf_counter() - started) * 1000)

            expected_online = (
                ctx.videos_polled if ctx.online_poll_planned else ctx.video_count
            )
            if ctx.follower_count is None and ctx.online_viewers_total is None:
                status = "error"
            elif ctx.errors or (expected_online > 0 and ctx.videos_succeeded < expected_online):
                status = "partial"
            else:
                status = "success"

            error_message = " | ".join(ctx.errors[:5]) if ctx.errors else None
            if ctx.errors and len(ctx.errors) > 5:
                error_message = f"{error_message} (共 {len(ctx.errors)} 条警告)"

            snapshot_id = await asyncio.to_thread(
                self.db.insert_snapshot,
                uid=target_uid,
                follower_count=ctx.follower_count,
                following_count=ctx.following_count,
                online_viewers_total=ctx.online_viewers_total,
                video_count=ctx.video_count,
                videos_succeeded=ctx.videos_succeeded,
                extra_metrics=ctx.extra_metrics,
                status=status,
                error_message=error_message,
                duration_ms=duration_ms,
                video_online_items=ctx.video_online_items,
            )

            def _post_snapshot_warm_and_summary() -> dict[str, Any]:
                if ctx.video_online_items and hasattr(self.db, "warm_uid_video_cache"):
                    self.db.warm_uid_video_cache(target_uid)
                latest, prev = self.db.get_latest_two_snapshots(target_uid)
                f_delta: Optional[int] = None
                o_delta: Optional[int] = None
                if latest and prev:
                    if (
                        latest.get("follower_count") is not None
                        and prev.get("follower_count") is not None
                    ):
                        f_delta = latest["follower_count"] - prev["follower_count"]
                    if (
                        latest.get("online_viewers_total") is not None
                        and prev.get("online_viewers_total") is not None
                    ):
                        o_delta = latest["online_viewers_total"] - prev["online_viewers_total"]
                return {
                    "follower_count": latest.get("follower_count") if latest else ctx.follower_count,
                    "online_viewers_total": (
                        latest.get("online_viewers_total") if latest else ctx.online_viewers_total
                    ),
                    "follower_delta": f_delta,
                    "online_delta": o_delta,
                    "video_count": ctx.video_count,
                    "collected_at": latest.get("collected_at") if latest else None,
                }

            snap_summary = await asyncio.to_thread(_post_snapshot_warm_and_summary)

            self.crawling_uid = None
            snapshot_emitted = True
            self._emit(
                "snapshot",
                uid=target_uid,
                snapshot_id=snapshot_id,
                status=status,
                **snap_summary,
            )

            return {
                "skipped": False,
                "snapshot_id": snapshot_id,
                "uid": target_uid,
                "status": status,
                "follower_count": ctx.follower_count,
                "online_viewers_total": ctx.online_viewers_total,
                "video_count": ctx.video_count,
                "videos_succeeded": ctx.videos_succeeded,
                "duration_ms": duration_ms,
                "error_message": error_message,
            }
        finally:
            self.crawling_uid = None
            if not snapshot_emitted:
                self._emit("crawl_finished", uid=target_uid)

    async def fetch_account_profile(self, uid: str, cookie: Optional[str] = None) -> None:
        """Best-effort fetch of account name and avatar without blocking on the crawl lock."""
        target_uid = uid.strip()
        if not target_uid:
            return
        clean_cookie = (cookie or "").strip()
        if not clean_cookie:
            clean_cookie = await asyncio.to_thread(self.db.get_effective_cookie, target_uid)
        try:
            async with BilibiliClient(cookie=clean_cookie) as client:
                card = await client.get_account_card(target_uid)
            if card.get("name") or card.get("face"):
                def _save_profile_if_exists() -> bool:
                    if (
                        self.db.get_account(target_uid) is None
                        and self.db.get_setting("uid", "").strip() != target_uid
                    ):
                        return False
                    self.db.update_account_profile(
                        target_uid,
                        account_name=card.get("name") or None,
                        account_face=card.get("face") or None,
                    )
                    return True

                if await asyncio.to_thread(_save_profile_if_exists):
                    self._emit("account_profile", uid=target_uid)
        except Exception as exc:
            logger.warning("Failed to prefetch account profile for %s: %s", target_uid, exc)

    async def run_crawl(
        self,
        force_sync_videos: bool = False,
        uid: Optional[str] = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        if not wait and self._lock.locked():
            return {"skipped": True, "reason": "已有采集任务正在进行中"}

        async with self._lock:
            target_uid = (
                uid.strip()
                if uid is not None
                else (await asyncio.to_thread(self.db.get_setting, "uid", "")).strip()
            )
            if not target_uid:
                return {"skipped": True, "reason": "尚未配置 B站 UID"}
            if uid is not None:
                if wait:
                    acc = await asyncio.to_thread(self.db.get_account, target_uid)
                    if acc is None or not acc.get("enabled"):
                        return {"skipped": True, "reason": "账号已删除或已暂停"}
                else:
                    def _uid_exists() -> bool:
                        with self.db.read_session():
                            if self.db.get_account(target_uid) is not None:
                                return True
                            return self.db.get_setting("uid", "").strip() == target_uid

                    if not await asyncio.to_thread(_uid_exists):
                        return {"skipped": True, "reason": "账号不存在"}
            return await self._crawl_single_uid(target_uid, force_sync_videos=force_sync_videos)

    async def run_crawl_all(
        self,
        force_sync_videos: bool = False,
        *,
        wait: bool = False,
    ) -> dict[str, Any]:
        if not wait and self._lock.locked():
            return {"skipped": True, "reason": "已有采集任务正在进行中"}

        async with self._lock:
            def _load_batch_init() -> tuple[list[dict[str, Any]], dict[str, str]]:
                with self.db.read_session():
                    return self.db.get_enabled_accounts(), self.db.get_all_settings()

            accounts, shared_settings = await asyncio.to_thread(_load_batch_init)
            if not accounts:
                return {"skipped": True, "reason": "没有启用的监控账号"}

            results: list[dict[str, Any]] = []
            client_pool: dict[str, BilibiliClient] = {}
            self._active_batch_settings = shared_settings
            try:
                async with AsyncExitStack() as stack:
                    for idx, acc in enumerate(accounts):
                        uid = acc["uid"]
                        if not await self._is_uid_still_enabled(uid):
                            logger.info(
                                "Skipping UID %s during batch crawl (deleted or paused)",
                                uid,
                            )
                            continue
                        if idx > 0:
                            def _refresh_turn() -> tuple[str, dict[str, str]]:
                                with self.db.read_session():
                                    return (
                                        self.db.get_effective_cookie(uid),
                                        self.db.get_all_settings(),
                                    )

                            cookie, refreshed_settings = await asyncio.to_thread(_refresh_turn)
                            self._active_batch_settings = refreshed_settings
                        else:
                            cookie = await asyncio.to_thread(self.db.get_effective_cookie, uid)
                        client = client_pool.get(cookie)
                        if client is None:
                            client = await stack.enter_async_context(BilibiliClient(cookie=cookie))
                            client_pool[cookie] = client
                        self._active_batch_client = client
                        try:
                            res = await self._crawl_single_uid(
                                uid,
                                force_sync_videos=force_sync_videos,
                            )
                        finally:
                            self._active_batch_client = None
                        if not res.get("skipped"):
                            results.append(res)
                        if idx < len(accounts) - 1 and int(res.get("videos_succeeded") or 0) > 0:
                            await asyncio.sleep(0.2)
            finally:
                self._active_batch_client = None
                self._active_batch_settings = None

            return {
                "skipped": False,
                "total": len(results),
                "results": results,
            }

    async def run_fast_pulse(
        self,
        *,
        max_videos: int = FAST_PULSE_MAX_VIDEOS,
        stats_quota: int = FAST_PULSE_STATS_QUOTA,
    ) -> dict[str, Any]:
        """Run a lightweight 2-minute high-frequency pulse for due T0 videos across enabled accounts."""
        if self._lock.locked():
            return {"skipped": True, "reason": "已有采集任务正在进行中"}

        async with self._lock:
            # Use one clock for both the SQL window and the due/priority checks.
            now_ts = time.time()
            online_budget = max(0, int(max_videos))
            stats_budget = max(0, int(stats_quota))

            def _load_pulse_inputs() -> tuple[
                list[dict[str, Any]], dict[str, str], dict[str, list[dict[str, Any]]]
            ]:
                with self.db.read_session():
                    enabled = self.db.get_enabled_accounts()
                    if not enabled:
                        return [], {}, {}
                    all_settings = self.db.get_all_settings()
                    videos_map = {
                        acc["uid"]: _load_fast_pulse_videos(self.db, acc["uid"], now_ts)
                        for acc in enabled
                        if online_budget or stats_budget
                    }
                    return enabled, all_settings, videos_map

            accounts, settings, videos_by_uid = await asyncio.to_thread(_load_pulse_inputs)
            if not accounts:
                return {"skipped": True, "reason": "没有启用的监控账号"}

            delay_sec = max(
                0.05, int(settings.get("request_delay_ms", "200") or 200) / 1000.0
            )
            started = time.perf_counter()

            # Pre-scan due T0 videos across all enabled accounts and allocate fairly via round-robin
            # so active accounts lower in sort_order are never starved by earlier accounts.
            due_online_by_uid: list[tuple[str, list[dict[str, Any]]]] = []
            stats_candidates_by_uid: list[tuple[str, list[str]]] = []
            for acc in accounts:
                uid = acc["uid"]
                cached_videos = videos_by_uid.get(uid) or []
                if not cached_videos:
                    continue
                # The newest-video floor cannot promote a video to T0. Checking the
                # remaining candidates once also covers legacy DBs without SQL filtering.
                tiers = {
                    v["bvid"]: classify_video_tier(v, now_ts) for v in cached_videos
                }
                due_fast = select_fast_pulse_videos(
                    cached_videos, now_ts, max_videos=online_budget, tier_by_bvid=tiers
                )
                if due_fast:
                    due_online_by_uid.append((uid, due_fast))

                # Every T0 video already has priority, even if its online poll
                # isn't due or it falls outside the independent online budget.
                if stats_budget > 0:
                    uid_tags_window = (
                        get_active_campaign_window(int(now_ts))
                        if is_earnings_owner_uid(uid)
                        else None
                    )
                    cand_stats = select_stats_refresh_bvids(
                        cached_videos,
                        set(),
                        now_ts,
                        quota=stats_budget,
                        tiers_filter={TIER_FAST},
                        require_tags_window=uid_tags_window,
                        tier_by_bvid=tiers,
                    )
                    if cand_stats:
                        stats_candidates_by_uid.append((uid, cand_stats))
            allocated_online = _allocate_round_robin(due_online_by_uid, online_budget)
            allocated_stats = _allocate_round_robin(stats_candidates_by_uid, stats_budget)

            accounts_touched = 0
            total_polled = 0
            total_succeeded = 0
            total_stats = 0
            aborted_412 = False
            global_abort = asyncio.Event()
            client_pool: dict[str, BilibiliClient] = {}

            try:
                async with AsyncExitStack() as stack:
                    for acc in accounts:
                        if global_abort.is_set():
                            break

                        uid = acc["uid"]
                        polled_videos = allocated_online.get(uid) or []
                        stats_bvids = allocated_stats.get(uid) or []
                        if not polled_videos and not stats_bvids:
                            continue

                        if not await self._is_uid_still_enabled(uid):
                            continue
                        was_monitored = (await asyncio.to_thread(self.db.get_account, uid)) is not None
                        cached_videos = videos_by_uid.get(uid) or []
                        if not cached_videos:
                            continue

                        fast_bvids = {v["bvid"] for v in polled_videos}
                        stat_set = set(stats_bvids)
                        uid_tags_window = (
                            get_active_campaign_window(int(now_ts))
                            if is_earnings_owner_uid(uid)
                            else None
                        )
                        tags_target_bvids: Optional[set[str]] = None
                        if uid_tags_window is not None and stat_set:
                            tags_target_bvids = {
                                v["bvid"]
                                for v in cached_videos
                                if v["bvid"] in stat_set
                                and uid_tags_window[0]
                                <= int(v.get("pubdate") or 0)
                                <= uid_tags_window[1]
                            }
                        by_bvid = {v["bvid"]: v for v in cached_videos}
                        work_videos: list[dict[str, Any]] = list(polled_videos)
                        for bvid in stats_bvids:
                            if bvid not in fast_bvids and bvid in by_bvid:
                                work_videos.append(by_bvid[bvid])

                        cookie = await asyncio.to_thread(self.db.get_effective_cookie, uid)
                        client = client_pool.get(cookie)
                        if client is None:
                            client = await stack.enter_async_context(BilibiliClient(cookie=cookie))
                            client_pool[cookie] = client

                        self.crawling_uid = uid
                        self._emit("crawl_started", uid=uid, pulse=True)
                        (
                            succeeded_items,
                            stat_updates,
                            stats_backoff_bvids,
                            online_backoff_bvids,
                            batch_errors,
                            hit_412,
                        ) = await _fetch_video_batch(
                            client=client,
                            db=self.db,
                            work_videos=work_videos,
                            online_set=fast_bvids,
                            stat_set=stat_set,
                            delay_sec=delay_sec,
                            abort_412=global_abort,
                            tags_target_bvids=tags_target_bvids,
                        )

                        if was_monitored and await asyncio.to_thread(self.db.get_account, uid) is None:
                            logger.info("Skipping fast pulse persistence for deleted UID %s", uid)
                            self.crawling_uid = None
                            self._emit("crawl_finished", uid=uid, pulse=True)
                            continue

                        if stat_updates:
                            await asyncio.to_thread(self.db.update_video_stats_batch, stat_updates)
                            total_stats += len(stat_updates)
                        if stats_backoff_bvids:
                            backoff_until = int(time.time()) + STATS_BACKOFF_SECONDS
                            await asyncio.to_thread(
                                self.db.set_video_stats_backoff_batch,
                                stats_backoff_bvids,
                                backoff_until,
                            )
                        if online_backoff_bvids:
                            await _persist_online_backoffs(self.db, online_backoff_bvids)
                        if succeeded_items:
                            await asyncio.to_thread(
                                self.db.insert_video_pulse, uid, succeeded_items
                            )

                        pulse_online_payload: dict[str, Any] = {}
                        if succeeded_items or stat_updates or online_backoff_bvids:
                            def _warm_and_summarize_pulse() -> dict[str, Any]:
                                if hasattr(self.db, "warm_uid_video_cache"):
                                    self.db.warm_uid_video_cache(uid)
                                if not (succeeded_items or online_backoff_bvids):
                                    return {}
                                if not hasattr(self.db, "get_uid_live_online_summary"):
                                    return {}
                                latest_snap, prev_snap = self.db.get_latest_two_snapshots(uid)
                                if latest_snap is None:
                                    return {}
                                live_sum, max_ep, max_iso = self.db.get_uid_live_online_summary(
                                    uid
                                )
                                rec, o_delta, reconciled = reconcile_live_online_snapshot(
                                    latest_snap,
                                    prev_snap,
                                    live_online_total=live_sum,
                                    max_checked_epoch=max_ep,
                                    max_checked_at=max_iso,
                                )
                                if not reconciled or rec is None:
                                    return {}
                                return {
                                    "online_viewers_total": rec.get("online_viewers_total"),
                                    "online_delta": o_delta,
                                    "online_updated_at": rec.get("online_updated_at"),
                                }

                            pulse_online_payload = await asyncio.to_thread(
                                _warm_and_summarize_pulse
                            )

                        if batch_errors:
                            logger.warning(
                                "Fast pulse for UID %s had %d error(s): %s",
                                uid,
                                len(batch_errors),
                                batch_errors[0],
                            )

                        self.crawling_uid = None
                        if succeeded_items or stat_updates or online_backoff_bvids:
                            self._emit(
                                "fast_pulse",
                                uid=uid,
                                videos_succeeded=len(succeeded_items),
                                stats_refreshed=len(stat_updates),
                                **pulse_online_payload,
                            )
                        else:
                            self._emit("crawl_finished", uid=uid, pulse=True)

                        accounts_touched += 1
                        total_polled += len(polled_videos)
                        total_succeeded += len(succeeded_items)
                        if hit_412:
                            aborted_412 = True
                            break
            finally:
                if self.crawling_uid is not None:
                    finished_uid = self.crawling_uid
                    self.crawling_uid = None
                    self._emit("crawl_finished", uid=finished_uid, pulse=True)

            duration_ms = int((time.perf_counter() - started) * 1000)
            if total_polled > 0:
                logger.info(
                    "Fast pulse finished: accounts=%d videos=%d/%d stats=%d duration=%dms aborted_412=%s",
                    accounts_touched,
                    total_succeeded,
                    total_polled,
                    total_stats,
                    duration_ms,
                    aborted_412,
                )
            return {
                "skipped": False,
                "accounts_touched": accounts_touched,
                "videos_polled": total_polled,
                "videos_succeeded": total_succeeded,
                "stats_refreshed": total_stats,
                "aborted_412": aborted_412,
                "duration_ms": duration_ms,
            }
