from array import array
import bisect
from collections import OrderedDict
from heapq import merge
from itertools import islice
import json
from operator import itemgetter
import os
import sqlite3
import statistics
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from app.auth import hash_password
from app.bilibili.client import parse_online_count
from app.bilibili.zones import resolve_video_zone
from app.config import DB_PATH, DEFAULT_SETTINGS, get_default_admin_password
from app.launch_forecast import forecast_launch_72h, resolve_launch_stage, velocity_window

ONLINE_COUNT_RULE = "single_cid_minus_1_v2"
LEGACY_ONLINE_COUNT_RULE_V1 = "minus_1_per_cid_v1"
HOT_STICKY_SECONDS = 900
FAST_STICKY_SECONDS = 900
FAST_ONLINE_THRESHOLD = 3
FAST_PLAY_RATE_THRESHOLD = 80.0
ACTIVE_PLAY_RATE_THRESHOLD = 25.0
PLAY_RATE_MIN_INTERVAL_SEC = 180
PLAY_RATE_SETTLE_INTERVAL_SEC = 600
SEVEN_DAY_WINDOW_SECONDS = 7 * 86400
SEVEN_DAY_BRACKET_TOLERANCE_SECONDS = 12 * 3600
SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS = 6 * 3600
BJT_TZ = timezone(timedelta(hours=8))
_SQLITE_CHUNK_SIZE = 500

# Tuned for low-RAM / rotational-HDD deployments where OS page cache is frequently evicted:
# keep a small bounded pool of persistent read connections so hot B-tree pages stay in
# process-private SQLite cache (~32 MiB peak across pool) while allowing concurrent reads.
DEFAULT_READ_POOL_SIZE = max(1, min(8, int(os.getenv("BILI_SQLITE_READ_POOL_SIZE", "4") or 4)))
DEFAULT_READ_CACHE_KB = max(
    2000, min(65536, int(os.getenv("BILI_SQLITE_READ_CACHE_KB", "8000") or 8000))
)
HOT_SNAP_SERIES_MAX_UIDS = 48
HOT_VIDEOS_CACHE_MAX_UIDS = 48
_NONE_I64 = -(1 << 63)
LAUNCH_PROFILE_HORIZON_HOURS = 72
LAUNCH_PROFILE_SETTLE_PAD_SEC = 10800
LAUNCH_PROFILE_MAX_GAP_SEC = 900
LAUNCH_PROFILE_LRU_MAX = 1024
BVID_VERSION_MAX_ENTRIES = 16384
BVID_UID_MAP_MAX_ENTRIES = 16384
_INTERNAL_SYNC_SETTING_PREFIXES = (
    "last_video_sync_ts_",
    "last_full_video_sync_ts_",
    "video_sync_rule_",
    "last_archive_count_",
    "monitoring_started_ts_",
)


def _settle_play_count_7d(
    *,
    target_ts: int,
    pre_ts: Optional[int],
    pre_play: Optional[int],
    post_ts: Optional[int],
    post_play: Optional[int],
) -> tuple[Optional[int], int, int]:
    """Resolve and lock the 7-day post-publication play count from bounding observations."""
    has_pre = pre_ts is not None and pre_play is not None and pre_ts <= target_ts
    has_post = post_ts is not None and post_play is not None and post_ts >= target_ts

    if has_pre and has_post:
        assert pre_ts is not None and pre_play is not None
        assert post_ts is not None and post_play is not None
        gap_before = target_ts - pre_ts
        gap_after = post_ts - target_ts
        p_before = max(0, int(pre_play))
        p_after = max(p_before, int(post_play))
        if pre_ts == post_ts:
            return (p_after, target_ts, 1)
        if (
            gap_before <= SEVEN_DAY_BRACKET_TOLERANCE_SECONDS
            and gap_after <= SEVEN_DAY_BRACKET_TOLERANCE_SECONDS
        ):
            ratio = gap_before / (post_ts - pre_ts)
            interp = int(round(p_before + (p_after - p_before) * ratio))
            return (interp, target_ts, 1)
        if gap_before <= SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS:
            return (p_before, pre_ts, 1)
        if gap_after <= SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS:
            return (p_after, post_ts, 1)
        return (None, 0, 1)

    if has_pre:
        assert pre_ts is not None and pre_play is not None
        gap_before = target_ts - pre_ts
        if gap_before <= SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS:
            return (max(0, int(pre_play)), pre_ts, 1)
        return (None, 0, 1)

    if has_post:
        assert post_ts is not None and post_play is not None
        gap_after = post_ts - target_ts
        if gap_after <= SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS:
            return (max(0, int(post_play)), post_ts, 1)
        return (None, 0, 1)

    return (None, 0, 1)


def _compute_play_count_7d_update(
    *,
    pubdate: int,
    obs_play: int,
    obs_ts: int,
    old_play_7d: Optional[int],
    old_play_7d_ts: int,
    old_locked: int,
) -> tuple[Optional[int], int, int]:
    """Compute updated (play_count_7d, play_count_7d_ts, play_count_7d_locked) for a fresh play observation."""
    if old_locked:
        return (
            int(old_play_7d) if old_play_7d is not None else None,
            int(old_play_7d_ts or 0),
            1,
        )

    pub_ts = int(pubdate or 0)
    now_ts = int(obs_ts or 0)
    play_val = max(0, int(obs_play))
    if pub_ts <= 0 or now_ts <= 0:
        return (
            int(old_play_7d) if old_play_7d is not None else None,
            int(old_play_7d_ts or 0),
            0,
        )

    target_ts = pub_ts + SEVEN_DAY_WINDOW_SECONDS
    prev_ts = int(old_play_7d_ts or 0)
    prev_play = int(old_play_7d) if old_play_7d is not None else None

    if now_ts < target_ts:
        next_play = max(prev_play, play_val) if prev_play is not None else play_val
        next_ts = max(prev_ts, now_ts)
        return (next_play, next_ts, 0)

    valid_pre = prev_play is not None and 0 < prev_ts <= target_ts
    return _settle_play_count_7d(
        target_ts=target_ts,
        pre_ts=prev_ts if valid_pre else None,
        pre_play=prev_play if valid_pre else None,
        post_ts=now_ts,
        post_play=play_val,
    )


def _resolve_video_play_count_7d_view(
    *,
    pubdate: int,
    play_count: int,
    stored_play_7d: Optional[int],
    stored_play_7d_ts: int,
    stored_locked: int,
    now_ts: int,
) -> tuple[Optional[int], str]:
    """Return (display_play_count_7d, status) where status is 'tracking' | 'locked' | 'unavailable'."""
    if stored_locked:
        if stored_play_7d is not None:
            return (max(0, int(stored_play_7d)), "locked")
        return (None, "unavailable")

    pub_ts = int(pubdate or 0)
    if pub_ts <= 0:
        return (None, "unavailable")

    target_ts = pub_ts + SEVEN_DAY_WINDOW_SECONDS
    if now_ts < target_ts:
        cur_play = max(0, int(play_count or 0))
        if stored_play_7d is not None:
            cur_play = max(cur_play, max(0, int(stored_play_7d)))
        return (cur_play, "tracking")

    prev_ts = int(stored_play_7d_ts or 0)
    if stored_play_7d is not None and 0 < prev_ts <= target_ts:
        gap_before = target_ts - prev_ts
        since_target = now_ts - target_ts
        if since_target <= SEVEN_DAY_BRACKET_TOLERANCE_SECONDS:
            if gap_before <= SEVEN_DAY_BRACKET_TOLERANCE_SECONDS:
                return (max(0, int(stored_play_7d)), "tracking")
        elif gap_before <= SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS:
            return (max(0, int(stored_play_7d)), "locked")
    return (None, "unavailable")


def _compute_play_rate_update(
    *,
    old_play: int,
    new_play: int,
    old_play_ts: int,
    now_ts: int,
    old_rate: float,
    old_fast_until: int,
    old_hot_until: int,
    old_zero_streak: int,
    old_base_play: Optional[int] = None,
) -> tuple[int, float, int, int, int, int, int]:
    """Compute monotonic play_count, smoothed play_rate_per_hour, surge wake-up state, and base play."""
    old_play_safe = max(0, int(old_play))
    effective_play = max(old_play_safe, max(0, int(new_play)))
    base_play = (
        old_play_safe
        if (old_base_play is None or int(old_base_play) < 0)
        else max(0, int(old_base_play))
    )
    if old_play_ts <= 0:
        return (
            effective_play,
            max(0.0, float(old_rate or 0.0)),
            int(now_ts),
            int(old_fast_until or 0),
            int(old_hot_until or 0),
            max(0, int(old_zero_streak or 0)),
            effective_play,
        )

    dt = int(now_ts) - int(old_play_ts)
    delta = max(0, effective_play - base_play)
    if dt < PLAY_RATE_MIN_INTERVAL_SEC or (delta < 15 and dt < PLAY_RATE_SETTLE_INTERVAL_SEC):
        return (
            effective_play,
            max(0.0, float(old_rate or 0.0)),
            int(old_play_ts),
            int(old_fast_until or 0),
            int(old_hot_until or 0),
            max(0, int(old_zero_streak or 0)),
            base_play,
        )

    instant_rate = round(delta * 3600.0 / dt, 2)
    prev_rate = max(0.0, float(old_rate or 0.0))
    if instant_rate >= prev_rate or dt >= 900:
        new_rate = instant_rate
    else:
        new_rate = round(prev_rate * 0.5 + instant_rate * 0.5, 2)

    new_fast = int(old_fast_until or 0)
    new_hot = int(old_hot_until or 0)
    new_streak = max(0, int(old_zero_streak or 0))
    if delta >= 20 and instant_rate >= FAST_PLAY_RATE_THRESHOLD:
        new_fast = max(new_fast, int(now_ts) + FAST_STICKY_SECONDS)
        new_hot = max(new_hot, int(now_ts) + HOT_STICKY_SECONDS)
        new_streak = 0
    elif delta >= 15 and instant_rate >= ACTIVE_PLAY_RATE_THRESHOLD:
        new_hot = max(new_hot, int(now_ts) + HOT_STICKY_SECONDS)
        new_streak = 0

    return (effective_play, new_rate, int(now_ts), new_fast, new_hot, new_streak, effective_play)


def _split_legacy_online_raw(raw: str) -> list[str]:
    """Split legacy '+'-joined per-CID online_raw strings while preserving trailing '+' suffixes (e.g. '1000+')."""
    text = (raw or "").strip()
    if not text:
        return []
    parts: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        j = text.find("+", i)
        if j == -1:
            tok = text[i:].strip()
            if tok:
                parts.append(tok)
            break
        if j + 1 == n or text[j + 1] == "+":
            tok = text[i : j + 1].strip()
            if tok:
                parts.append(tok)
            i = j + 2
        else:
            tok = text[i:j].strip()
            if tok:
                parts.append(tok)
            i = j + 1
    return parts


def _adjusted_online_from_raw(
    raw: str, fallback_count: int, *, already_minus_one: bool = False
) -> tuple[int, str]:
    """Compute single-video adjusted online count (-1 baseline, floored at 0) and normalized raw text."""
    parts = _split_legacy_online_raw(raw)
    if not parts:
        count = max(0, int(fallback_count)) if already_minus_one else max(0, int(fallback_count) - 1)
        return count, (raw or "").strip()
    first_raw = parts[0]
    return max(0, parse_online_count(first_raw) - 1), first_raw


def _mask_cookie(cookie: str) -> str:
    if not cookie:
        return ""
    if len(cookie) <= 16:
        return "*" * len(cookie)
    return f"{cookie[:8]}...{cookie[-6:]}"


def _parse_retention_days(raw_val: Optional[str], default: int = 90) -> int:
    text = (raw_val or "").strip()
    if not text:
        return default
    try:
        return max(0, int(text))
    except ValueError:
        return default


def _parse_int_setting(raw_val: Any, default: int, min_val: int) -> int:
    text = str(raw_val if raw_val is not None else "").strip()
    if not text:
        return default
    try:
        return max(min_val, int(text))
    except (ValueError, TypeError):
        return default


def _parse_bool_setting(raw_val: Any, default: bool = True) -> bool:
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, (int, float)):
        return bool(raw_val)
    text = str(raw_val if raw_val is not None else "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _parse_iso_epoch_float(raw: Optional[str]) -> Optional[float]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _parse_iso_epoch(raw: Optional[str]) -> Optional[int]:
    val = _parse_iso_epoch_float(raw)
    return int(val) if val is not None else None


def reconcile_live_online_snapshot(
    latest: Optional[dict[str, Any]],
    prev: Optional[dict[str, Any]],
    *,
    live_online_total: int,
    max_checked_epoch: Optional[float],
    max_checked_at: Optional[str],
) -> tuple[Optional[dict[str, Any]], Optional[int], bool]:
    """Overlay newer fast-pulse video online totals onto the latest account snapshot view."""
    if latest is None:
        return None, None, False
    base_online = latest.get("online_viewers_total")
    prev_online = prev.get("online_viewers_total") if prev else None
    default_delta = (
        int(base_online) - int(prev_online)
        if base_online is not None and prev_online is not None
        else None
    )
    if max_checked_epoch is None or not max_checked_at:
        return latest, default_delta, False

    snap_epoch = _parse_iso_epoch_float(latest.get("collected_at"))
    if snap_epoch is None:
        raw_ts = latest.get("collected_at_ts")
        snap_epoch = float(raw_ts) if raw_ts is not None else None
    if snap_epoch is None or max_checked_epoch <= snap_epoch:
        return latest, default_delta, False

    reconciled = dict(latest)
    reconciled["online_viewers_total"] = int(live_online_total)
    reconciled["online_updated_at"] = max_checked_at
    reconciled["online_updated_at_ts"] = int(max_checked_epoch)
    if base_online is not None:
        live_delta: Optional[int] = int(live_online_total) - int(base_online)
    elif prev_online is not None:
        live_delta = int(live_online_total) - int(prev_online)
    else:
        live_delta = None
    return reconciled, live_delta, True


_NUMERIC_SETTING_BOUNDS: dict[str, int] = {
    "interval_minutes": 1,
    "request_delay_ms": 50,
    "video_sync_interval_minutes": 5,
    "snapshot_retention_days": 0,
}


class _ProfilePlays:
    """Packed, searchable play samples for the in-memory launch profile LRU.

    The on-disk v1 format stays unchanged. Benchmarks use raw observations,
    while curves need a running maximum if the source ever revises plays down.
    """

    __slots__ = ("offsets", "counts", "peaks")

    def __init__(self, points: Iterable[tuple[int, int]]) -> None:
        self.offsets = array("q")
        self.counts = array("q")
        self.peaks = self.counts
        peak = 0
        for offset, count in points:
            self.offsets.append(offset)
            if count < peak and self.peaks is self.counts:
                self.peaks = self.counts[:]
            self.counts.append(count)
            peak = max(peak, count)
            if self.peaks is not self.counts:
                self.peaks.append(peak)

    @classmethod
    def from_profile(cls, profile: dict[str, Any], key: str = "p") -> "_ProfilePlays":
        points = profile.get(key)
        return points if isinstance(points, cls) else cls(points or ())

    def bounds(
        self, offset: int, *, monotone: bool = False
    ) -> tuple[Optional[tuple[int, int]], Optional[tuple[int, int]]]:
        counts = self.peaks if monotone else self.counts
        pos = bisect.bisect_right(self.offsets, offset)
        before = (self.offsets[pos - 1], counts[pos - 1]) if pos else None
        if before is not None and before[0] == offset:
            return before, before
        after = (self.offsets[pos], counts[pos]) if pos < len(counts) else None
        return before, after


class _UidSnapSeries:
    """Compact in-memory account snapshot series for sub-millisecond chart & daily-delta queries."""

    __slots__ = ("ver", "ts_arr", "id_arr", "fc_arr", "ov_arr", "iso_list", "latest_two", "since_ts")

    def __init__(
        self,
        ver: tuple[int, int],
        ts_arr: array,
        id_arr: array,
        fc_arr: array,
        ov_arr: array,
        iso_list: list[str],
        latest_two: tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]],
        since_ts: Optional[int] = None,
    ) -> None:
        self.ver = ver
        self.ts_arr = ts_arr
        self.id_arr = id_arr
        self.fc_arr = fc_arr
        self.ov_arr = ov_arr
        self.iso_list = iso_list
        self.latest_two = latest_two
        self.since_ts = since_ts

    def covers(self, since_ts: Optional[int]) -> bool:
        return self.since_ts is None or (since_ts is not None and self.since_ts <= since_ts)


class Database:
    """SQLite persistence layer for settings, video cache, and crawl snapshots."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        *,
        read_pool_size: Optional[int] = None,
        read_cache_kb: Optional[int] = None,
    ) -> None:
        self.db_path = Path(db_path or DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._read_pool: list[sqlite3.Connection] = []
        self._read_pool_lock = threading.Lock()
        self._read_pool_size = max(1, int(read_pool_size or DEFAULT_READ_POOL_SIZE))
        self._read_cache_kb = max(2000, int(read_cache_kb or DEFAULT_READ_CACHE_KB))
        self._closed = False
        self._write_version = 0
        self._global_version = 0
        self._settings_version = 0
        self._accounts_version = 0
        self._uid_versions: dict[str, int] = {}
        self._uid_snap_versions: dict[str, int] = {}
        self._uid_videos_versions: dict[str, int] = {}
        self._bvid_versions: OrderedDict[str, int] = OrderedDict()
        self._bvid_uid_map: OrderedDict[str, str] = OrderedDict()
        self._launch_profile_cache: OrderedDict[str, tuple[int, dict[str, Any]]] = OrderedDict()
        self._launch_profile_lock = threading.Lock()
        self._hot_cache_lock = threading.RLock()
        # Coalesce concurrent cold chart reads without holding the global cache
        # lock during SQLite I/O. Keep lock count independent of requested UIDs.
        self._series_load_locks = tuple(threading.Lock() for _ in range(64))
        self._settings_cache: Optional[tuple[int, dict[str, str]]] = None
        self._accounts_rows_cache: Optional[tuple[tuple[int, int], list[dict[str, Any]]]] = None
        self._uid_snap_series_cache: OrderedDict[str, _UidSnapSeries] = OrderedDict()
        self._uid_videos_cache: OrderedDict[
            str,
            tuple[
                tuple[int, int],
                list[dict[str, Any]],
                list[int],
                list[int],
                list[int],
                int,
                Optional[float],
                Optional[str],
            ],
        ] = OrderedDict()
        self._write_version_lock = threading.Lock()
        self._write_lock = threading.RLock()
        self.init_schema()

    def close(self) -> None:
        """Close all pooled persistent read connections cleanly."""
        self._closed = True
        with self._read_pool_lock:
            conns = list(self._read_pool)
            self._read_pool.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @property
    def write_version(self) -> int:
        return self._write_version

    def _bump_write_version(self) -> None:
        with self._write_version_lock:
            self._write_version += 1
            self._settings_version += 1

    def _clear_hot_caches(self) -> None:
        with self._hot_cache_lock:
            self._settings_cache = None
            self._accounts_rows_cache = None
            self._uid_snap_series_cache.clear()
            self._uid_videos_cache.clear()

    def _mark_global_dirty(self) -> None:
        with self._write_version_lock:
            self._write_version += 1
            self._global_version += 1
            self._settings_version += 1
            self._accounts_version += 1
        with self._launch_profile_lock:
            self._launch_profile_cache.clear()
        self._clear_hot_caches()

    def _mark_accounts_dirty(self, uid: Optional[str] = None) -> None:
        clean_uid = (uid or "").strip()
        with self._write_version_lock:
            self._write_version += 1
            self._settings_version += 1
            self._accounts_version += 1
            if clean_uid:
                self._uid_versions[clean_uid] = self._uid_versions.get(clean_uid, 0) + 1

    def _mark_uid_dirty(
        self,
        uid: Optional[str] = None,
        *,
        bvids: Optional[Iterable[str]] = None,
        removed_bvids: Optional[Iterable[str]] = None,
        accounts: bool = False,
        snapshots: bool = False,
        videos: bool = True,
        settings: bool = False,
    ) -> None:
        clean_uid = (uid or "").strip()
        with self._write_version_lock:
            self._write_version += 1
            if accounts:
                self._accounts_version += 1
            if settings:
                self._settings_version += 1
            if clean_uid:
                self._uid_versions[clean_uid] = self._uid_versions.get(clean_uid, 0) + 1
                if snapshots:
                    self._uid_snap_versions[clean_uid] = (
                        self._uid_snap_versions.get(clean_uid, 0) + 1
                    )
                if videos:
                    self._uid_videos_versions[clean_uid] = (
                        self._uid_videos_versions.get(clean_uid, 0) + 1
                    )
            if bvids:
                for raw_bvid in bvids:
                    b = str(raw_bvid or "").strip()
                    if not b:
                        continue
                    self._bvid_versions[b] = self._bvid_versions.get(b, 0) + 1
                    self._bvid_versions.move_to_end(b)
                    if clean_uid:
                        self._bvid_uid_map[b] = clean_uid
                        self._bvid_uid_map.move_to_end(b)
            if removed_bvids:
                for raw_bvid in removed_bvids:
                    b = str(raw_bvid or "").strip()
                    if not b:
                        continue
                    self._bvid_uid_map.pop(b, None)
                    self._bvid_versions[b] = self._bvid_versions.get(b, 0) + 1
                    self._bvid_versions.move_to_end(b)
            evicted = False
            while len(self._bvid_versions) > BVID_VERSION_MAX_ENTRIES:
                self._bvid_versions.popitem(last=False)
                evicted = True
            if evicted:
                self._global_version += 1
            while len(self._bvid_uid_map) > BVID_UID_MAP_MAX_ENTRIES:
                self._bvid_uid_map.popitem(last=False)

    def _mark_bvids_dirty(
        self,
        bvids: Iterable[str],
        *,
        uids: Optional[Iterable[str]] = None,
        accounts: bool = False,
    ) -> None:
        has_uid_scope = False
        with self._write_version_lock:
            self._write_version += 1
            if accounts:
                self._accounts_version += 1
            if uids:
                for raw_uid in uids:
                    u = str(raw_uid or "").strip()
                    if u:
                        has_uid_scope = True
                        self._uid_versions[u] = self._uid_versions.get(u, 0) + 1
                        self._uid_videos_versions[u] = self._uid_videos_versions.get(u, 0) + 1
            for raw_bvid in bvids:
                b = str(raw_bvid or "").strip()
                if not b:
                    continue
                self._bvid_versions[b] = self._bvid_versions.get(b, 0) + 1
                self._bvid_versions.move_to_end(b)
            evicted = False
            while len(self._bvid_versions) > BVID_VERSION_MAX_ENTRIES:
                self._bvid_versions.popitem(last=False)
                evicted = True
            if evicted:
                self._global_version += 1
        if not has_uid_scope:
            with self._hot_cache_lock:
                self._uid_videos_cache.clear()

    def _purge_bvid_caches(
        self, bvids: Iterable[str], *, uid: Optional[str] = None
    ) -> None:
        clean_uid = (uid or "").strip()
        with self._write_version_lock:
            for raw_bvid in bvids:
                b = str(raw_bvid or "").strip()
                if not b:
                    continue
                self._bvid_uid_map.pop(b, None)
                self._bvid_versions.pop(b, None)
            if clean_uid:
                stale_keys = [
                    b for b, u in self._bvid_uid_map.items() if u == clean_uid
                ]
                for b in stale_keys:
                    self._bvid_uid_map.pop(b, None)
                    self._bvid_versions.pop(b, None)

    def _remember_bvid_uid(self, bvid: str, uid: str) -> None:
        b = str(bvid or "").strip()
        u = str(uid or "").strip()
        if not b or not u:
            return
        with self._write_version_lock:
            self._bvid_uid_map[b] = u
            self._bvid_uid_map.move_to_end(b)
            while len(self._bvid_uid_map) > BVID_UID_MAP_MAX_ENTRIES:
                self._bvid_uid_map.popitem(last=False)

    def get_video_uid_cached(self, bvid: str) -> Optional[str]:
        b = str(bvid or "").strip()
        if not b:
            return None
        with self._write_version_lock:
            uid = self._bvid_uid_map.get(b)
            if uid is not None:
                self._bvid_uid_map.move_to_end(b)
                return uid
        return None

    def get_bvid_version(self, bvid: str) -> tuple[int, int]:
        b = str(bvid or "").strip()
        with self._write_version_lock:
            return (self._global_version, self._bvid_versions.get(b, 0))

    def get_uid_version(self, uid: str) -> tuple[int, int]:
        u = str(uid or "").strip()
        with self._write_version_lock:
            return (self._global_version, self._uid_versions.get(u, 0))

    def get_uid_snap_version(self, uid: str) -> tuple[int, int]:
        u = str(uid or "").strip()
        with self._write_version_lock:
            return (self._global_version, self._uid_snap_versions.get(u, 0))

    def get_uid_videos_version(self, uid: str) -> tuple[int, int]:
        u = str(uid or "").strip()
        with self._write_version_lock:
            return (self._global_version, self._uid_videos_versions.get(u, 0))

    def get_settings_version(self) -> int:
        with self._write_version_lock:
            return self._settings_version

    def get_accounts_version(self) -> tuple[int, int]:
        with self._write_version_lock:
            return (self._global_version, self._accounts_version)

    def _get_all_settings_cached(self) -> dict[str, str]:
        ver = self.get_settings_version()
        with self._hot_cache_lock:
            cached = self._settings_cache
            if cached is not None and cached[0] == ver:
                return cached[1]
        with self.read_connection() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        result = dict(DEFAULT_SETTINGS)
        for row in rows:
            result[row["key"]] = row["value"]
        end_ver = self.get_settings_version()
        if end_ver == ver:
            with self._hot_cache_lock:
                self._settings_cache = (ver, result)
        return result

    def _get_monitored_accounts_cached(self) -> list[dict[str, Any]]:
        ver = self.get_accounts_version()
        with self._hot_cache_lock:
            cached = self._accounts_rows_cache
            if cached is not None and cached[0] == ver:
                return cached[1]
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM monitored_accounts ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
        items = [dict(r) for r in rows]
        end_ver = self.get_accounts_version()
        if end_ver == ver:
            with self._hot_cache_lock:
                self._accounts_rows_cache = (ver, items)
        return items

    def _cached_snap_series(self, uid: str, ver: tuple[int, int]) -> Optional[_UidSnapSeries]:
        with self._hot_cache_lock:
            cached = self._uid_snap_series_cache.get(uid)
            if cached is not None and cached.ver == ver:
                self._uid_snap_series_cache.move_to_end(uid)
                return cached
        return None

    def _get_uid_snap_series(self, uid: str, *, since_ts: Optional[int] = None) -> _UidSnapSeries:
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return _UidSnapSeries(
                (0, 0), array("q"), array("q"), array("q"), array("q"), [], (None, None)
            )
        cached = self._cached_snap_series(clean_uid, self.get_uid_snap_version(clean_uid))
        if cached is not None and cached.covers(since_ts):
            return cached
        lock = self._series_load_locks[hash(clean_uid) % len(self._series_load_locks)]
        with lock:
            ver = self.get_uid_snap_version(clean_uid)
            cached = self._cached_snap_series(clean_uid, ver)
            if cached is not None and cached.covers(since_ts):
                return cached
            return self._load_uid_snap_series(clean_uid, ver, since_ts=since_ts)

    def _load_uid_snap_series(
        self, clean_uid: str, ver: tuple[int, int], *, since_ts: Optional[int] = None
    ) -> _UidSnapSeries:
        ts_arr = array("q")
        id_arr = array("q")
        fc_arr = array("q")
        ov_arr = array("q")
        iso_list: list[str] = []
        none_i64 = _NONE_I64
        with self.read_connection() as conn:
            cur = conn.cursor()
            cur.row_factory = None
            # Walk the covering index backwards into the final arrays. Avoid holding
            # a second copy of the account's entire history as Python tuples.
            bound = "" if since_ts is None else " AND collected_at_ts >= ?"
            params = (clean_uid,) if since_ts is None else (clean_uid, since_ts)
            for ts, row_id, followers, viewers, iso in cur.execute(
                f"""
                SELECT collected_at_ts, id, follower_count, online_viewers_total, collected_at
                FROM account_snapshots
                WHERE uid = ?{bound}
                ORDER BY collected_at_ts ASC, id ASC
                """,
                params,
            ):
                ts_arr.append(int(ts or 0))
                id_arr.append(row_id)
                fc_arr.append(none_i64 if followers is None else int(followers))
                ov_arr.append(none_i64 if viewers is None else int(viewers))
                iso_list.append(iso or "")
            latest_rows = conn.execute(
                """
                SELECT * FROM account_snapshots
                WHERE uid = ?
                ORDER BY collected_at_ts DESC, id DESC
                LIMIT 2
                """,
                (clean_uid,),
            ).fetchall()

        latest_items = [self._row_to_snapshot(r) for r in latest_rows]
        latest_two: tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]] = (
            latest_items[0] if len(latest_items) >= 1 else None,
            latest_items[1] if len(latest_items) >= 2 else None,
        )

        series = _UidSnapSeries(ver, ts_arr, id_arr, fc_arr, ov_arr, iso_list, latest_two, since_ts)
        end_ver = self.get_uid_snap_version(clean_uid)
        if end_ver == ver:
            with self._hot_cache_lock:
                self._uid_snap_series_cache[clean_uid] = series
                self._uid_snap_series_cache.move_to_end(clean_uid)
                while len(self._uid_snap_series_cache) > HOT_SNAP_SERIES_MAX_UIDS:
                    self._uid_snap_series_cache.popitem(last=False)
        return series

    def _load_uid_videos_cache_entry(
        self, uid: str
    ) -> tuple[
        list[dict[str, Any]],
        list[int],
        list[int],
        list[int],
        int,
        Optional[float],
        Optional[str],
    ]:
        """Return cached video rows, sort orders, and live online summary for uid."""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return ([], [], [], [], 0, None, None)
        ver = self.get_uid_videos_version(clean_uid)
        with self._hot_cache_lock:
            cached = self._uid_videos_cache.get(clean_uid)
            if cached is not None and cached[0] == ver:
                self._uid_videos_cache.move_to_end(clean_uid)
                return cached[1], cached[2], cached[3], cached[4], cached[5], cached[6], cached[7]

        select_cols = """
            bvid, uid, aid, title, pic, pubdate, duration, play_count,
            play_count_7d, play_count_7d_ts, play_count_7d_locked,
            like_count, coin_count, tid, tid_v2, stats_synced_at,
            CASE
                WHEN json_valid(cids_json) THEN COALESCE(json_array_length(cids_json), 0)
                ELSE 0
            END AS cid_len,
            last_online_count, last_online_raw, last_checked_at
        """
        with self.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT {select_cols}
                FROM videos
                WHERE uid = ?
                """,
                (clean_uid,),
            ).fetchall()

        raw_items: list[dict[str, Any]] = []
        live_online_total = 0
        max_checked_epoch: Optional[float] = None
        max_checked_at: Optional[str] = None
        for r in rows:
            tid_val = int(r["tid"] or 0)
            tid_v2_val = int(r["tid_v2"] or 0)
            zone = resolve_video_zone(tid_val, tid_v2_val)
            online_val = max(0, int(r["last_online_count"] or 0))
            checked_at = r["last_checked_at"]
            live_online_total += online_val
            if checked_at:
                checked_epoch = _parse_iso_epoch_float(checked_at)
                if checked_epoch is not None and (
                    max_checked_epoch is None or checked_epoch > max_checked_epoch
                ):
                    max_checked_epoch = checked_epoch
                    max_checked_at = str(checked_at)
            raw_items.append(
                {
                    "bvid": r["bvid"],
                    "uid": r["uid"],
                    "aid": r["aid"],
                    "title": r["title"],
                    "pic": r["pic"],
                    "pubdate": int(r["pubdate"] or 0),
                    "duration": r["duration"],
                    "play_count": int(r["play_count"] or 0),
                    "_stored_play_7d": r["play_count_7d"],
                    "_stored_play_7d_ts": int(r["play_count_7d_ts"] or 0),
                    "_stored_play_7d_locked": int(r["play_count_7d_locked"] or 0),
                    "like_count": r["like_count"],
                    "coin_count": r["coin_count"],
                    "tid": tid_val,
                    "tid_v2": tid_v2_val,
                    "zone_primary": zone["zone_primary"],
                    "zone_sub": zone["zone_sub"],
                    "zone_version": zone["zone_version"],
                    "stats_synced_at": r["stats_synced_at"],
                    "cid_count": max(1, int(r["cid_len"] or 0)),
                    "last_online_count": online_val,
                    "last_online_raw": r["last_online_raw"],
                    "last_checked_at": checked_at,
                }
            )

        idxs = list(range(len(raw_items)))
        online_play_order = sorted(
            idxs,
            key=lambda i: (raw_items[i]["last_online_count"], raw_items[i]["play_count"]),
            reverse=True,
        )
        pubdate_online_order = sorted(
            idxs,
            key=lambda i: (raw_items[i]["pubdate"], raw_items[i]["last_online_count"]),
            reverse=True,
        )
        online_pubdate_order = sorted(
            idxs,
            key=lambda i: (raw_items[i]["last_online_count"], raw_items[i]["pubdate"]),
            reverse=True,
        )

        end_ver = self.get_uid_videos_version(clean_uid)
        if end_ver == ver:
            with self._hot_cache_lock:
                self._uid_videos_cache[clean_uid] = (
                    ver,
                    raw_items,
                    online_play_order,
                    pubdate_online_order,
                    online_pubdate_order,
                    live_online_total,
                    max_checked_epoch,
                    max_checked_at,
                )
                self._uid_videos_cache.move_to_end(clean_uid)
                while len(self._uid_videos_cache) > HOT_VIDEOS_CACHE_MAX_UIDS:
                    self._uid_videos_cache.popitem(last=False)
        return (
            raw_items,
            online_play_order,
            pubdate_online_order,
            online_pubdate_order,
            live_online_total,
            max_checked_epoch,
            max_checked_at,
        )

    def _get_uid_videos_cached(
        self, uid: str
    ) -> tuple[list[dict[str, Any]], list[int], list[int], list[int]]:
        """Return cached (raw_rows, online_play_order, pubdate_online_order, online_pubdate_order) for uid."""
        raw_items, online_play, pubdate_online, online_pubdate, _, _, _ = (
            self._load_uid_videos_cache_entry(uid)
        )
        return raw_items, online_play, pubdate_online, online_pubdate

    def get_uid_live_online_summary(
        self, uid: str
    ) -> tuple[int, Optional[float], Optional[str]]:
        """Return (live_online_total, max_checked_epoch, max_checked_at) from cached video states."""
        _, _, _, _, live_online_total, max_checked_epoch, max_checked_at = (
            self._load_uid_videos_cache_entry(uid)
        )
        return live_online_total, max_checked_epoch, max_checked_at

    def warm_uid_video_cache(self, uid: str) -> None:
        """Warm the per-UID lightweight dashboard videos cache in memory."""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return
        with self.read_session():
            self._get_uid_videos_cached(clean_uid)

    def warm_hot_caches(
        self, uids: Optional[list[str]] = None, *, recent_only: bool = False
    ) -> int:
        """Warm settings, accounts, snapshot series, and video caches for instant read latency."""
        warmed = 0
        with self.read_session():
            self._get_all_settings_cached()
            accounts = self._get_monitored_accounts_cached()
            target_uids = (
                [str(u).strip() for u in uids if str(u).strip()]
                if uids is not None
                else [str(a["uid"]).strip() for a in accounts if str(a.get("uid") or "").strip()]
            )
            since_ts = int(time.time()) - 72 * 3600 if recent_only else None
            for u in target_uids[:HOT_SNAP_SERIES_MAX_UIDS]:
                self._get_uid_snap_series(u, since_ts=since_ts)
                self._get_uid_videos_cached(u)
                warmed += 1
        return warmed

    def _evict_launch_profiles(self, bvids: Iterable[str]) -> None:
        with self._launch_profile_lock:
            for raw_bvid in bvids:
                self._launch_profile_cache.pop(str(raw_bvid or "").strip(), None)

    def _evict_launch_profiles_in_window(
        self, bvids: Iterable[str], collected_ts: int
    ) -> None:
        horizon_pad = LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC
        with self._launch_profile_lock:
            for raw_bvid in bvids:
                b = str(raw_bvid or "").strip()
                cached = self._launch_profile_cache.get(b)
                if (
                    cached is not None
                    and cached[0] > 0
                    and collected_ts <= cached[0] + horizon_pad
                ):
                    self._launch_profile_cache.pop(b, None)

    @staticmethod
    def _invalidate_launch_profiles_in_window(
        conn: sqlite3.Connection,
        bvids: list[str],
        collected_ts: int,
    ) -> list[str]:
        """Delete persisted launch profiles if a sample lands within their [0..72h+pad] settle window."""
        if not bvids:
            return []
        unique_bvids = list(dict.fromkeys(bvids))
        horizon_pad = LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC
        stale: list[str] = []
        for i in range(0, len(unique_bvids), _SQLITE_CHUNK_SIZE):
            chunk = unique_bvids[i : i + _SQLITE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT bvid, pubdate
                FROM video_launch_profiles
                WHERE bvid IN ({placeholders})
                """,
                chunk,
            ).fetchall()
            for r in rows:
                pub = int(r["pubdate"] or 0)
                if pub > 0 and collected_ts <= pub + horizon_pad:
                    stale.append(str(r["bvid"]))
        if stale:
            for i in range(0, len(stale), _SQLITE_CHUNK_SIZE):
                chunk = stale[i : i + _SQLITE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM video_launch_profiles WHERE bvid IN ({placeholders})",
                    chunk,
                )
        return stale

    def _open_read_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute(f"PRAGMA cache_size=-{self._read_cache_kb};")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA query_only=ON;")
        return conn

    def _acquire_read_connection(self) -> sqlite3.Connection:
        with self._read_pool_lock:
            if self._read_pool:
                return self._read_pool.pop()
        return self._open_read_connection()

    def _release_read_connection(
        self, conn: sqlite3.Connection, *, broken: bool = False
    ) -> None:
        if broken or self._closed:
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._read_pool_lock:
            if not self._closed and len(self._read_pool) < self._read_pool_size:
                self._read_pool.append(conn)
                return
        try:
            conn.close()
        except Exception:
            pass

    @contextmanager
    def read_session(self) -> Iterator[sqlite3.Connection]:
        """Share a single pooled read-only SQLite connection across multiple read queries on the current thread."""
        existing: Optional[sqlite3.Connection] = getattr(self._local, "read_conn", None)
        if existing is not None:
            try:
                yield existing
            except sqlite3.Error:
                self._local.read_conn_broken = True
                raise
            return
        conn = self._acquire_read_connection()
        self._local.read_conn = conn
        self._local.read_conn_broken = False
        broken = False
        try:
            yield conn
        except sqlite3.Error:
            broken = True
            raise
        finally:
            broken = broken or bool(getattr(self._local, "read_conn_broken", False))
            self._local.read_conn = None
            self._local.read_conn_broken = False
            self._release_read_connection(conn, broken=broken)

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Reuse the active thread-local read session if present, else checkout a pooled read-only connection."""
        existing: Optional[sqlite3.Connection] = getattr(self._local, "read_conn", None)
        if existing is not None:
            try:
                yield existing
            except sqlite3.Error:
                self._local.read_conn_broken = True
                raise
            return
        conn = self._acquire_read_connection()
        broken = False
        try:
            yield conn
        except sqlite3.Error:
            broken = True
            raise
        finally:
            self._release_read_connection(conn, broken=broken)

    @contextmanager
    def connection(
        self, *, _scoped: bool = False, _bump_version: bool = True
    ) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys=ON;")
                conn.execute("PRAGMA busy_timeout=30000;")
                conn.execute("PRAGMA cache_size=-4000;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA temp_store=MEMORY;")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    if conn.in_transaction:
                        conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    raise
                if _bump_version and not _scoped:
                    self._mark_global_dirty()
            finally:
                conn.close()

    @staticmethod
    def _safe_add_column(conn: sqlite3.Connection, sql: str) -> bool:
        """Execute ALTER TABLE ... ADD COLUMN tolerating concurrent multi-process duplicate column errors."""
        try:
            conn.execute(sql)
            return True
        except sqlite3.OperationalError as exc:
            if "duplicate column" in str(exc).lower():
                return False
            raise

    @classmethod
    def _record_monitoring_started_ts(
        cls, conn: sqlite3.Connection, uid: str, candidate_ts: int, now: str
    ) -> bool:
        clean_uid = str(uid or "").strip()
        ts_val = int(candidate_ts or 0)
        if not clean_uid or ts_val <= 0:
            return False
        key = f"monitoring_started_ts_{clean_uid}"
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is not None:
            try:
                existing = int(str(row["value"]).strip())
                if 0 < existing <= ts_val:
                    return False
            except (ValueError, TypeError):
                pass
        cls._upsert_setting(conn, key, str(ts_val), now)
        return True

    @staticmethod
    def _read_monitoring_started_ts(
        conn: sqlite3.Connection, uid: str
    ) -> tuple[int, Optional[int], Optional[int]]:
        """Return (effective_monitoring_started_ts, snap_min_ts, stored_min_ts)."""
        clean_uid = str(uid or "").strip()
        min_snap_row = conn.execute(
            "SELECT MIN(collected_at_ts) FROM account_snapshots WHERE uid = ?",
            (clean_uid,),
        ).fetchone()
        snap_min: Optional[int] = (
            int(min_snap_row[0])
            if min_snap_row and min_snap_row[0] is not None and int(min_snap_row[0]) > 0
            else None
        )
        stored_row = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (f"monitoring_started_ts_{clean_uid}",),
        ).fetchone()
        stored_min: Optional[int] = None
        if stored_row is not None:
            try:
                parsed = int(str(stored_row["value"]).strip())
                if parsed > 0:
                    stored_min = parsed
            except (ValueError, TypeError):
                stored_min = None
        if snap_min is not None and stored_min is not None:
            return (min(snap_min, stored_min), snap_min, stored_min)
        if snap_min is not None:
            return (snap_min, snap_min, stored_min)
        if stored_min is not None:
            return (stored_min, snap_min, stored_min)
        return (0, None, None)

    @staticmethod
    def _snapshot_origins(conn: sqlite3.Connection) -> Iterator[tuple[str, int]]:
        """Seek to each UID's oldest snapshot, including UIDs no longer monitored.

        GROUP BY uid, even with a covering index, visits every historical row.
        The (uid, timestamp DESC, id DESC) index lets us skip directly between
        UIDs and then read just the last entry for each one.
        """
        row = conn.execute("SELECT uid FROM account_snapshots ORDER BY uid LIMIT 1").fetchone()
        while row is not None:
            uid = row[0]
            oldest = conn.execute(
                """SELECT collected_at_ts FROM account_snapshots
                   WHERE uid = ? ORDER BY collected_at_ts ASC, id ASC LIMIT 1""",
                (uid,),
            ).fetchone()
            if oldest is not None:
                yield uid, int(oldest[0])
            row = conn.execute(
                "SELECT uid FROM account_snapshots WHERE uid > ? ORDER BY uid LIMIT 1",
                (uid,),
            ).fetchone()

    def init_schema(self) -> None:
        with self._write_lock:
            setup_conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            try:
                setup_conn.execute("PRAGMA busy_timeout=30000;")
                setup_conn.execute("PRAGMA journal_mode=WAL;")
                setup_conn.execute("PRAGMA synchronous=NORMAL;")
                setup_conn.execute("PRAGMA wal_autocheckpoint=2000;")
                setup_conn.execute("PRAGMA journal_size_limit=16777216;")
            finally:
                setup_conn.close()

            with self.connection() as conn:
                schema_statements = (
                    """
                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """,
                    """
                    CREATE TABLE IF NOT EXISTS account_snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        uid TEXT NOT NULL,
                        collected_at TEXT NOT NULL,
                        collected_at_ts INTEGER NOT NULL,
                        follower_count INTEGER,
                        following_count INTEGER,
                        online_viewers_total INTEGER,
                        video_count INTEGER NOT NULL DEFAULT 0,
                        videos_succeeded INTEGER NOT NULL DEFAULT 0,
                        extra_metrics TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'success',
                        error_message TEXT,
                        duration_ms INTEGER
                    )
                    """,
                    """
                    CREATE INDEX IF NOT EXISTS idx_snapshots_uid_ts_cover
                        ON account_snapshots (
                            uid, collected_at_ts DESC, id DESC,
                            follower_count, online_viewers_total, collected_at, status, video_count
                        )
                    """,
                    """
                    CREATE TABLE IF NOT EXISTS videos (
                        bvid TEXT PRIMARY KEY,
                        uid TEXT NOT NULL,
                        aid INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        pic TEXT NOT NULL DEFAULT '',
                        pubdate INTEGER NOT NULL DEFAULT 0,
                        duration INTEGER NOT NULL DEFAULT 0,
                        play_count INTEGER NOT NULL DEFAULT 0,
                        play_count_7d INTEGER,
                        play_count_7d_ts INTEGER NOT NULL DEFAULT 0,
                        play_count_7d_locked INTEGER NOT NULL DEFAULT 0,
                        like_count INTEGER NOT NULL DEFAULT 0,
                        coin_count INTEGER NOT NULL DEFAULT 0,
                        reply_count INTEGER NOT NULL DEFAULT 0,
                        tags_json TEXT NOT NULL DEFAULT '[]',
                        tags_synced_at TEXT,
                        tid INTEGER NOT NULL DEFAULT 0,
                        tid_v2 INTEGER NOT NULL DEFAULT 0,
                        zone_synced INTEGER NOT NULL DEFAULT 1,
                        stats_synced_at TEXT,
                        stats_play_count INTEGER,
                        stats_backoff_until_ts INTEGER NOT NULL DEFAULT 0,
                        online_backoff_until_ts INTEGER NOT NULL DEFAULT 0,
                        cids_json TEXT NOT NULL DEFAULT '[]',
                        last_online_count INTEGER NOT NULL DEFAULT 0,
                        last_online_raw TEXT NOT NULL DEFAULT '',
                        last_checked_at TEXT,
                        hot_until_ts INTEGER NOT NULL DEFAULT 0,
                        fast_until_ts INTEGER NOT NULL DEFAULT 0,
                        zero_online_streak INTEGER NOT NULL DEFAULT 0,
                        play_rate_per_hour REAL NOT NULL DEFAULT 0.0,
                        play_rate_base_play INTEGER,
                        last_play_ts INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                    """,
                    """
                    CREATE INDEX IF NOT EXISTS idx_videos_uid_pubdate
                        ON videos (uid, pubdate DESC)
                    """,
                    """
                    CREATE INDEX IF NOT EXISTS idx_videos_uid_online_pubdate
                        ON videos (uid, last_online_count DESC, pubdate DESC)
                    """,
                    """
                    CREATE INDEX IF NOT EXISTS idx_videos_uid_online_play
                        ON videos (uid, last_online_count DESC, play_count DESC)
                    """,
                    """
                    CREATE INDEX IF NOT EXISTS idx_videos_uid_play_online
                        ON videos (uid, play_count DESC, last_online_count DESC)
                    """,
                    """
                    CREATE TABLE IF NOT EXISTS video_online_snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        snapshot_id INTEGER NOT NULL REFERENCES account_snapshots(id) ON DELETE CASCADE,
                        bvid TEXT NOT NULL,
                        collected_at_ts INTEGER,
                        online_count INTEGER NOT NULL,
                        online_raw TEXT NOT NULL DEFAULT '',
                        play_count INTEGER,
                        like_count INTEGER
                    )
                    """,
                    """
                    CREATE INDEX IF NOT EXISTS idx_video_snapshots_snapshot
                        ON video_online_snapshots (snapshot_id)
                    """,
                    """
                    CREATE TABLE IF NOT EXISTS video_pulse_snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        uid TEXT NOT NULL,
                        bvid TEXT NOT NULL,
                        collected_at TEXT NOT NULL,
                        collected_at_ts INTEGER NOT NULL,
                        online_count INTEGER NOT NULL,
                        online_raw TEXT NOT NULL DEFAULT '',
                        play_count INTEGER,
                        like_count INTEGER
                    )
                    """,
                    """
                    CREATE TABLE IF NOT EXISTS monitored_accounts (
                        uid TEXT PRIMARY KEY,
                        account_name TEXT NOT NULL DEFAULT '',
                        account_face TEXT NOT NULL DEFAULT '',
                        cookie TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """,
                    """
                    CREATE TABLE IF NOT EXISTS earnings_frozen_snapshots (
                        uid TEXT NOT NULL,
                        period_id TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        frozen_at TEXT NOT NULL,
                        PRIMARY KEY (uid, period_id)
                    )
                    """,
                    """
                    CREATE TABLE IF NOT EXISTS video_launch_profiles (
                        bvid TEXT PRIMARY KEY,
                        pubdate INTEGER NOT NULL,
                        horizon_hours INTEGER NOT NULL DEFAULT 72,
                        profile_json TEXT NOT NULL,
                        updated_at_ts INTEGER NOT NULL
                    )
                    """,
                )
                for stmt in schema_statements:
                    conn.execute(stmt)

                # Drop redundant prefix indexes superseded by idx_snapshots_uid_ts_cover
                conn.execute("DROP INDEX IF EXISTS idx_snapshots_uid_ts;")
                conn.execute("DROP INDEX IF EXISTS idx_snapshots_uid_ts_id;")

                video_cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(videos)").fetchall()
                }
                if "like_count" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN like_count INTEGER NOT NULL DEFAULT 0"
                    )
                if "coin_count" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN coin_count INTEGER NOT NULL DEFAULT 0"
                    )
                if "stats_synced_at" not in video_cols:
                    self._safe_add_column(conn, "ALTER TABLE videos ADD COLUMN stats_synced_at TEXT")
                if "stats_play_count" not in video_cols:
                    if self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN stats_play_count INTEGER"
                    ):
                        conn.execute(
                            "UPDATE videos SET stats_play_count = play_count WHERE stats_synced_at IS NOT NULL"
                        )
                if "stats_backoff_until_ts" not in video_cols:
                    self._safe_add_column(
                        conn,
                        "ALTER TABLE videos ADD COLUMN stats_backoff_until_ts INTEGER NOT NULL DEFAULT 0",
                    )
                if "online_backoff_until_ts" not in video_cols:
                    self._safe_add_column(
                        conn,
                        "ALTER TABLE videos ADD COLUMN online_backoff_until_ts INTEGER NOT NULL DEFAULT 0",
                    )
                if "hot_until_ts" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN hot_until_ts INTEGER NOT NULL DEFAULT 0"
                    )
                if "fast_until_ts" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN fast_until_ts INTEGER NOT NULL DEFAULT 0"
                    )
                if "zero_online_streak" not in video_cols:
                    if self._safe_add_column(
                        conn,
                        "ALTER TABLE videos ADD COLUMN zero_online_streak INTEGER NOT NULL DEFAULT 0",
                    ):
                        dormant_cutoff = int(time.time()) - 14 * 86400
                        conn.execute(
                            """
                            UPDATE videos
                            SET zero_online_streak = 2
                            WHERE last_checked_at IS NOT NULL
                              AND last_online_count = 0
                              AND hot_until_ts = 0
                              AND pubdate > 0
                              AND pubdate < ?
                            """,
                            (dormant_cutoff,),
                        )
                if "play_rate_per_hour" not in video_cols:
                    self._safe_add_column(
                        conn,
                        "ALTER TABLE videos ADD COLUMN play_rate_per_hour REAL NOT NULL DEFAULT 0.0",
                    )
                if "play_rate_base_play" not in video_cols:
                    if self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN play_rate_base_play INTEGER"
                    ):
                        conn.execute(
                            "UPDATE videos SET play_rate_base_play = play_count WHERE play_rate_base_play IS NULL"
                        )
                if "last_play_ts" not in video_cols:
                    if self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN last_play_ts INTEGER NOT NULL DEFAULT 0"
                    ):
                        now_epoch = int(time.time())
                        conn.execute(
                            "UPDATE videos SET last_play_ts = ? WHERE last_play_ts = 0 AND play_count > 0",
                            (now_epoch,),
                        )
                if "play_count_7d" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN play_count_7d INTEGER"
                    )
                if "play_count_7d_ts" not in video_cols:
                    self._safe_add_column(
                        conn,
                        "ALTER TABLE videos ADD COLUMN play_count_7d_ts INTEGER NOT NULL DEFAULT 0",
                    )
                if "play_count_7d_locked" not in video_cols:
                    self._safe_add_column(
                        conn,
                        "ALTER TABLE videos ADD COLUMN play_count_7d_locked INTEGER NOT NULL DEFAULT 0",
                    )
                if "tid" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN tid INTEGER NOT NULL DEFAULT 0"
                    )
                if "tid_v2" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN tid_v2 INTEGER NOT NULL DEFAULT 0"
                    )
                if "zone_synced" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN zone_synced INTEGER NOT NULL DEFAULT 0"
                    )
                if "reply_count" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN reply_count INTEGER NOT NULL DEFAULT 0"
                    )
                if "tags_json" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'"
                    )
                if "tags_synced_at" not in video_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE videos ADD COLUMN tags_synced_at TEXT"
                    )
                video_snap_cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(video_online_snapshots)").fetchall()
                }
                if "play_count" not in video_snap_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE video_online_snapshots ADD COLUMN play_count INTEGER"
                    )
                if "like_count" not in video_snap_cols:
                    self._safe_add_column(
                        conn, "ALTER TABLE video_online_snapshots ADD COLUMN like_count INTEGER"
                    )
                if "collected_at_ts" not in video_snap_cols:
                    if self._safe_add_column(
                        conn,
                        "ALTER TABLE video_online_snapshots ADD COLUMN collected_at_ts INTEGER",
                    ):
                        conn.execute(
                            """
                            UPDATE video_online_snapshots
                            SET collected_at_ts = (
                                SELECT s.collected_at_ts
                                FROM account_snapshots s
                                WHERE s.id = video_online_snapshots.snapshot_id
                            )
                            WHERE collected_at_ts IS NULL
                            """
                        )
                # Covering indexes for zero-table-lookup video history queries (supersede legacy non-covering bvid indexes)
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_video_snapshots_bvid_ts_cover
                        ON video_online_snapshots (
                            bvid, collected_at_ts DESC, snapshot_id DESC,
                            online_count, online_raw, play_count, like_count
                        )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_video_pulse_bvid_ts_cover
                        ON video_pulse_snapshots (
                            bvid, collected_at_ts DESC, id DESC,
                            online_count, online_raw, play_count, like_count
                        )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_video_pulse_ts
                        ON video_pulse_snapshots (collected_at_ts)
                    """
                )
                conn.execute("DROP INDEX IF EXISTS idx_video_snapshots_bvid;")
                conn.execute("DROP INDEX IF EXISTS idx_video_pulse_bvid_ts;")
                conn.execute("DROP INDEX IF EXISTS idx_video_pulse_uid_ts;")
                now = datetime.now(timezone.utc).astimezone().isoformat()
                conn.executemany(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    [(key, str(default_val), now) for key, default_val in DEFAULT_SETTINGS.items()],
                )
                for uid, oldest_ts in self._snapshot_origins(conn):
                    self._record_monitoring_started_ts(conn, uid, oldest_ts, now)
                self._migrate_online_count_rule(conn, now)
                self._migrate_initial_account(conn, now)
                self._migrate_global_cookie(conn, now)
                self._migrate_play_count_7d(conn, now)
                self._seed_default_admin_password(conn, now)

    @classmethod
    def _migrate_play_count_7d(cls, conn: sqlite3.Connection, now: str) -> None:
        """One-time backfill of 7-day post-publication play counts from historical snapshots."""
        flag_row = conn.execute(
            "SELECT value FROM settings WHERE key = 'play_count_7d_backfilled_v1'"
        ).fetchone()
        if flag_row and flag_row["value"] == "1":
            return

        video_rows = conn.execute(
            """
            SELECT bvid, pubdate, play_count, last_play_ts,
                   play_count_7d, play_count_7d_ts, play_count_7d_locked
            FROM videos
            WHERE pubdate > 0
            """
        ).fetchall()
        if video_rows:
            now_epoch = int(time.time())
            acc_bounds = conn.execute(
                "SELECT MIN(collected_at_ts) AS min_ts, MAX(collected_at_ts) AS max_ts FROM account_snapshots"
            ).fetchone()
            pulse_bounds = conn.execute(
                "SELECT MIN(collected_at_ts) AS min_ts, MAX(collected_at_ts) AS max_ts FROM video_pulse_snapshots"
            ).fetchone()
            min_candidates = [
                int(r["min_ts"])
                for r in (acc_bounds, pulse_bounds)
                if r is not None and r["min_ts"] is not None
            ]
            min_snap_ts = min(min_candidates) if min_candidates else None

            updates: list[tuple[Optional[int], int, int, str]] = []
            for row in video_rows:
                if int(row["play_count_7d_locked"] or 0):
                    continue
                bvid = row["bvid"]
                pubdate = int(row["pubdate"] or 0)
                cur_play = max(0, int(row["play_count"] or 0))
                last_play_ts = int(row["last_play_ts"] or 0)
                target_ts = pubdate + SEVEN_DAY_WINDOW_SECONDS

                if now_epoch < target_ts:
                    checkpoint_ts = (
                        min(last_play_ts, target_ts - 1)
                        if last_play_ts > 0
                        else min(now_epoch, target_ts - 1)
                    )
                    updates.append((cur_play, checkpoint_ts, 0, bvid))
                    continue

                # Video is already >= 7 days old. Skip snapshot scan if 7d mark predates all snapshots.
                if (
                    min_snap_ts is None
                    or target_ts < min_snap_ts - SEVEN_DAY_BRACKET_TOLERANCE_SECONDS
                ):
                    if (
                        last_play_ts >= target_ts
                        and (last_play_ts - target_ts) <= SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS
                    ):
                        updates.append((cur_play, last_play_ts, 1, bvid))
                    elif now_epoch - target_ts <= SEVEN_DAY_SINGLE_SIDE_TOLERANCE_SECONDS:
                        updates.append((None, 0, 0, bvid))
                    else:
                        updates.append((None, 0, 1, bvid))
                    continue

                pre_row = conn.execute(
                    """
                    SELECT collected_at_ts, play_count
                    FROM (
                        SELECT s.collected_at_ts AS collected_at_ts, v.play_count AS play_count
                        FROM video_online_snapshots v
                        JOIN account_snapshots s ON s.id = v.snapshot_id
                        WHERE v.bvid = ? AND v.play_count IS NOT NULL AND s.collected_at_ts <= ?
                        UNION ALL
                        SELECT p.collected_at_ts AS collected_at_ts, p.play_count AS play_count
                        FROM video_pulse_snapshots p
                        WHERE p.bvid = ? AND p.play_count IS NOT NULL AND p.collected_at_ts <= ?
                    )
                    ORDER BY collected_at_ts DESC, play_count DESC
                    LIMIT 1
                    """,
                    (bvid, target_ts, bvid, target_ts),
                ).fetchone()

                post_row = conn.execute(
                    """
                    SELECT collected_at_ts, play_count
                    FROM (
                        SELECT s.collected_at_ts AS collected_at_ts, v.play_count AS play_count
                        FROM video_online_snapshots v
                        JOIN account_snapshots s ON s.id = v.snapshot_id
                        WHERE v.bvid = ? AND v.play_count IS NOT NULL AND s.collected_at_ts >= ?
                        UNION ALL
                        SELECT p.collected_at_ts AS collected_at_ts, p.play_count AS play_count
                        FROM video_pulse_snapshots p
                        WHERE p.bvid = ? AND p.play_count IS NOT NULL AND p.collected_at_ts >= ?
                    )
                    ORDER BY collected_at_ts ASC, play_count ASC
                    LIMIT 1
                    """,
                    (bvid, target_ts, bvid, target_ts),
                ).fetchone()

                pre_ts = int(pre_row["collected_at_ts"]) if pre_row is not None else None
                pre_play = int(pre_row["play_count"]) if pre_row is not None else None
                post_ts = int(post_row["collected_at_ts"]) if post_row is not None else None
                post_play = int(post_row["play_count"]) if post_row is not None else None

                # If no post-7d sample exists yet and we're still within the bracket window,
                # keep unlocked so the next live crawl can bracket and interpolate accurately.
                if (
                    post_ts is None
                    and (now_epoch - target_ts) <= SEVEN_DAY_BRACKET_TOLERANCE_SECONDS
                ):
                    if pre_ts is not None and pre_play is not None:
                        updates.append((max(0, pre_play), pre_ts, 0, bvid))
                    else:
                        updates.append((None, 0, 0, bvid))
                    continue

                settled_play, settled_ts, settled_locked = _settle_play_count_7d(
                    target_ts=target_ts,
                    pre_ts=pre_ts,
                    pre_play=pre_play,
                    post_ts=post_ts,
                    post_play=post_play,
                )
                updates.append((settled_play, settled_ts, settled_locked, bvid))

            if updates:
                conn.executemany(
                    """
                    UPDATE videos
                    SET play_count_7d = ?,
                        play_count_7d_ts = ?,
                        play_count_7d_locked = ?
                    WHERE bvid = ?
                    """,
                    updates,
                )

        cls._upsert_setting(conn, "play_count_7d_backfilled_v1", "1", now)

    @staticmethod
    def _seed_default_admin_password(conn: sqlite3.Connection, now: str) -> None:
        """Seed initial admin password hash once when admin_password_hash is absent."""
        existing = conn.execute(
            "SELECT 1 FROM settings WHERE key = 'admin_password_hash'"
        ).fetchone()
        if existing is not None:
            return
        default_pw = get_default_admin_password()
        if not default_pw:
            return
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ('admin_password_hash', ?, ?)",
            (hash_password(default_pw), now),
        )

    @staticmethod
    def _migrate_online_count_rule(conn: sqlite3.Connection, now: str) -> None:
        """One-time migration normalizing online viewer counts to whole-video single-CID minus-1 rule."""
        rule_row = conn.execute(
            "SELECT value FROM settings WHERE key = 'online_count_rule'"
        ).fetchone()
        current_rule = rule_row["value"] if rule_row else ""
        if current_rule == ONLINE_COUNT_RULE:
            return

        already_minus_one = current_rule == LEGACY_ONLINE_COUNT_RULE_V1

        if already_minus_one:
            vos_rows = conn.execute(
                """
                SELECT v.id, v.snapshot_id, v.bvid, v.online_count, v.online_raw,
                       s.uid, s.collected_at_ts
                FROM video_online_snapshots v
                JOIN account_snapshots s ON s.id = v.snapshot_id
                WHERE v.online_raw LIKE '%+%'
                """
            ).fetchall()
        else:
            vos_rows = conn.execute(
                """
                SELECT v.id, v.snapshot_id, v.bvid, v.online_count, v.online_raw,
                       s.uid, s.collected_at_ts
                FROM video_online_snapshots v
                JOIN account_snapshots s ON s.id = v.snapshot_id
                """
            ).fetchall()

        vos_updates: list[tuple[int, str, int]] = []
        affected_bvids_by_uid: dict[str, set[str]] = {}
        snap_polled_deltas: dict[int, dict[str, int]] = {}
        snap_polled_delta_totals: dict[int, int] = {}
        for r in vos_rows:
            raw_text = r["online_raw"] or ""
            if already_minus_one and len(_split_legacy_online_raw(raw_text)) <= 1:
                continue
            new_count, new_raw = _adjusted_online_from_raw(
                raw_text, r["online_count"], already_minus_one=already_minus_one
            )
            old_count = int(r["online_count"])
            if new_count != old_count or new_raw != raw_text:
                vos_updates.append((new_count, new_raw, int(r["id"])))
            delta = old_count - new_count
            if delta != 0:
                affected_bvids_by_uid.setdefault(r["uid"], set()).add(r["bvid"])
            sid = int(r["snapshot_id"])
            snap_polled_deltas.setdefault(sid, {})[r["bvid"]] = delta
            snap_polled_delta_totals[sid] = snap_polled_delta_totals.get(sid, 0) + delta

        if already_minus_one:
            vps_rows = conn.execute(
                """
                SELECT id, uid, bvid, collected_at_ts, online_count, online_raw
                FROM video_pulse_snapshots
                WHERE online_raw LIKE '%+%'
                """
            ).fetchall()
        else:
            vps_rows = conn.execute(
                """
                SELECT id, uid, bvid, collected_at_ts, online_count, online_raw
                FROM video_pulse_snapshots
                """
            ).fetchall()

        vps_updates: list[tuple[int, str, int]] = []
        pulse_events_by_uid: dict[str, list[tuple[int, int, str, int]]] = {}
        for r in vps_rows:
            raw_text = r["online_raw"] or ""
            if already_minus_one and len(_split_legacy_online_raw(raw_text)) <= 1:
                continue
            new_count, new_raw = _adjusted_online_from_raw(
                raw_text, r["online_count"], already_minus_one=already_minus_one
            )
            old_count = int(r["online_count"])
            if new_count != old_count or new_raw != raw_text:
                vps_updates.append((new_count, new_raw, int(r["id"])))
            delta = old_count - new_count
            if delta != 0:
                affected_bvids_by_uid.setdefault(r["uid"], set()).add(r["bvid"])
            pulse_events_by_uid.setdefault(r["uid"], []).append(
                (int(r["collected_at_ts"]), int(r["id"]), r["bvid"], delta)
            )

        if already_minus_one:
            video_rows = conn.execute(
                """
                SELECT bvid, last_online_count, last_online_raw, last_checked_at
                FROM videos
                WHERE last_online_raw LIKE '%+%'
                """
            ).fetchall()
        else:
            video_rows = conn.execute(
                """
                SELECT bvid, last_online_count, last_online_raw, last_checked_at
                FROM videos
                """
            ).fetchall()

        vid_updates: list[tuple[int, str, str]] = []
        for r in video_rows:
            raw_text = r["last_online_raw"] or ""
            old_count = int(r["last_online_count"] or 0)
            if r["last_checked_at"] is None and not raw_text and old_count == 0:
                continue
            if already_minus_one and len(_split_legacy_online_raw(raw_text)) <= 1:
                continue
            new_count, new_raw = _adjusted_online_from_raw(
                raw_text, old_count, already_minus_one=already_minus_one
            )
            if new_count != old_count or new_raw != raw_text:
                vid_updates.append((new_count, new_raw, r["bvid"]))

        # Recompute account_snapshots.online_viewers_total before mutating video_online_snapshots
        # so historical tiered carryover (old_total - old_sum_polled) is adjusted accurately.
        acc_updates: list[tuple[int, int]] = []
        if affected_bvids_by_uid:
            existing_bvids = {
                r["bvid"] for r in conn.execute("SELECT bvid FROM videos").fetchall()
            }
            for uid, aff_bvids in affected_bvids_by_uid.items():
                snaps = conn.execute(
                    """
                    SELECT s.id, s.collected_at_ts, s.online_viewers_total,
                           (SELECT COALESCE(SUM(v.online_count), 0)
                            FROM video_online_snapshots v
                            WHERE v.snapshot_id = s.id) AS old_sum
                    FROM account_snapshots s
                    WHERE s.uid = ? AND s.online_viewers_total IS NOT NULL
                    ORDER BY s.collected_at_ts ASC, s.id ASC
                    """,
                    (uid,),
                ).fetchall()
                if not snaps:
                    continue

                aff_list = sorted(aff_bvids)
                pulses = list(pulse_events_by_uid.get(uid, []))
                max_seen_ts: dict[str, int] = {}
                for ts_val, _pid, pbvid, _pdelta in pulses:
                    if ts_val > max_seen_ts.get(pbvid, 0):
                        max_seen_ts[pbvid] = ts_val

                for i in range(0, len(aff_list), _SQLITE_CHUNK_SIZE):
                    chunk = aff_list[i : i + _SQLITE_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    for r in conn.execute(
                        f"""
                        SELECT v.snapshot_id, v.bvid, s.collected_at_ts
                        FROM video_online_snapshots v
                        JOIN account_snapshots s ON s.id = v.snapshot_id
                        WHERE s.uid = ? AND v.bvid IN ({placeholders})
                        """,
                        [uid, *chunk],
                    ).fetchall():
                        snap_polled_deltas.setdefault(int(r["snapshot_id"]), {}).setdefault(
                            r["bvid"], 0
                        )
                        sts_val = int(r["collected_at_ts"])
                        if sts_val > max_seen_ts.get(r["bvid"], 0):
                            max_seen_ts[r["bvid"]] = sts_val

                    if already_minus_one:
                        for r in conn.execute(
                            f"""
                            SELECT id, bvid, collected_at_ts, online_raw
                            FROM video_pulse_snapshots
                            WHERE uid = ? AND bvid IN ({placeholders})
                            """,
                            [uid, *chunk],
                        ).fetchall():
                            if len(_split_legacy_online_raw(r["online_raw"] or "")) <= 1:
                                pts_val = int(r["collected_at_ts"])
                                pulses.append((pts_val, int(r["id"]), r["bvid"], 0))
                                if pts_val > max_seen_ts.get(r["bvid"], 0):
                                    max_seen_ts[r["bvid"]] = pts_val

                pulses.sort(key=lambda item: (item[0], item[1]))
                latest_delta: dict[str, int] = {}
                p_idx = 0
                for s in snaps:
                    sid = int(s["id"])
                    sts = int(s["collected_at_ts"])
                    while p_idx < len(pulses) and pulses[p_idx][0] <= sts:
                        _, _, pbvid, pdelta = pulses[p_idx]
                        latest_delta[pbvid] = pdelta
                        p_idx += 1

                    old_total = int(s["online_viewers_total"])
                    old_sum = int(s["old_sum"])
                    polled_map = snap_polled_deltas.get(sid, {})
                    polled_delta = snap_polled_delta_totals.get(sid, 0)
                    old_carryover = max(0, old_total - old_sum)
                    unpolled_delta = 0
                    if old_carryover > 0:
                        raw_unpolled = sum(
                            d
                            for b, d in latest_delta.items()
                            if b not in polled_map
                            and d > 0
                            and (b in existing_bvids or sts <= max_seen_ts.get(b, 0))
                        )
                        unpolled_delta = min(old_carryover, raw_unpolled)
                    new_total = max(0, old_total - polled_delta - unpolled_delta)
                    for b, d in polled_map.items():
                        latest_delta[b] = d
                    if new_total != old_total:
                        acc_updates.append((new_total, sid))

        if vos_updates:
            conn.executemany(
                "UPDATE video_online_snapshots SET online_count = ?, online_raw = ? WHERE id = ?",
                vos_updates,
            )
        if vps_updates:
            conn.executemany(
                "UPDATE video_pulse_snapshots SET online_count = ?, online_raw = ? WHERE id = ?",
                vps_updates,
            )
        if vid_updates:
            conn.executemany(
                "UPDATE videos SET last_online_count = ?, last_online_raw = ? WHERE bvid = ?",
                vid_updates,
            )
        if acc_updates:
            conn.executemany(
                "UPDATE account_snapshots SET online_viewers_total = ? WHERE id = ?",
                acc_updates,
            )

        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES ('online_count_rule', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (ONLINE_COUNT_RULE, now),
        )

    @staticmethod
    def _migrate_initial_account(conn: sqlite3.Connection, now: str) -> None:
        """Seed monitored_accounts from legacy single-account settings if table is empty."""
        cnt = conn.execute("SELECT COUNT(*) AS cnt FROM monitored_accounts").fetchone()["cnt"]
        if cnt > 0:
            return
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key IN ('uid', 'account_name', 'account_face', 'cookie', 'enabled')"
        ).fetchall()
        vals = {r["key"]: r["value"] for r in rows}
        uid = vals.get("uid", "").strip()
        if not uid:
            return
        enabled_int = 1 if _parse_bool_setting(vals.get("enabled", "true"), default=True) else 0
        created_at_utc = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO monitored_accounts (
                uid, account_name, account_face, cookie, enabled, sort_order, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                uid,
                vals.get("account_name", "").strip(),
                vals.get("account_face", "").strip(),
                vals.get("cookie", "").strip(),
                enabled_int,
                created_at_utc,
                now,
            ),
        )

    @classmethod
    def _migrate_global_cookie(cls, conn: sqlite3.Connection, now: str) -> None:
        """One-time migration promoting any legacy per-account cookie to global settings.cookie."""
        flag_row = conn.execute(
            "SELECT value FROM settings WHERE key = 'global_cookie_migrated_v1'"
        ).fetchone()
        if flag_row and flag_row["value"] == "1":
            return

        cookie_row = conn.execute("SELECT value FROM settings WHERE key = 'cookie'").fetchone()
        global_cookie = cookie_row["value"].strip() if cookie_row else ""
        if not global_cookie:
            active_row = conn.execute("SELECT value FROM settings WHERE key = 'uid'").fetchone()
            active_uid = active_row["value"].strip() if active_row else ""
            acc_row = conn.execute(
                """
                SELECT cookie FROM monitored_accounts
                WHERE TRIM(cookie) != ''
                ORDER BY CASE WHEN uid = ? THEN 0 ELSE 1 END, sort_order ASC, created_at ASC
                LIMIT 1
                """,
                (active_uid,),
            ).fetchone()
            if acc_row and acc_row["cookie"].strip():
                cls._upsert_setting(conn, "cookie", acc_row["cookie"].strip(), now)

        conn.execute("UPDATE monitored_accounts SET cookie = '' WHERE TRIM(cookie) != ''")
        cls._upsert_setting(conn, "global_cookie_migrated_v1", "1", now)

    def get_all_settings(self) -> dict[str, str]:
        return dict(self._get_all_settings_cached())

    def resolve_dashboard_uid(self, uid: Optional[str] = None) -> str:
        """Resolve account UID for read/dashboard endpoints.

        If ``uid`` is provided and exists in ``monitored_accounts``, return it.
        Otherwise fall back to the first monitored account in display sort order
        (``sort_order ASC, created_at ASC``), or ``""`` when no accounts exist.
        """
        requested = (uid or "").strip()
        accounts = self._get_monitored_accounts_cached()
        if requested:
            for acc in accounts:
                if str(acc.get("uid") or "").strip() == requested:
                    return requested

        if accounts:
            return str(accounts[0].get("uid") or "").strip()

        if uid is None:
            return str(self._get_all_settings_cached().get("uid", "")).strip()
        return ""

    def get_public_settings(self, uid: Optional[str] = None) -> dict[str, Any]:
        raw = self._get_all_settings_cached()
        target_uid = (uid if uid is not None else raw.get("uid", "")).strip()
        account: Optional[dict[str, Any]] = None
        if target_uid:
            for acc in self._get_monitored_accounts_cached():
                if str(acc.get("uid") or "").strip() == target_uid:
                    account = acc
                    break

        global_cookie = raw.get("cookie", "").strip()
        effective_cookie = (
            (account.get("cookie") or "").strip()
            if account and (account.get("cookie") or "").strip()
            else global_cookie
        )

        if account is not None:
            enabled = bool(account["enabled"])
            account_name = account["account_name"]
            account_face = account["account_face"]
        else:
            enabled = _parse_bool_setting(raw.get("enabled", "true"), default=True)
            account_name = raw.get("account_name", "") if target_uid == raw.get("uid", "").strip() else ""
            account_face = raw.get("account_face", "") if target_uid == raw.get("uid", "").strip() else ""

        return {
            "uid": target_uid,
            "has_cookie": bool(effective_cookie),
            "cookie_preview": _mask_cookie(effective_cookie),
            "interval_minutes": _parse_int_setting(raw.get("interval_minutes"), default=5, min_val=1),
            "enabled": enabled,
            "request_delay_ms": _parse_int_setting(raw.get("request_delay_ms"), default=200, min_val=50),
            "video_sync_interval_minutes": _parse_int_setting(
                raw.get("video_sync_interval_minutes"), default=30, min_val=5
            ),
            "snapshot_retention_days": _parse_retention_days(raw.get("snapshot_retention_days")),
            "account_name": account_name,
            "account_face": account_face,
        }

    @staticmethod
    def _upsert_setting(conn: sqlite3.Connection, key: str, str_val: str, now: str) -> None:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, str_val, now),
        )

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).astimezone().isoformat()
        created_at_utc = datetime.now(timezone.utc).isoformat()
        non_null_keys = [k for k, v in updates.items() if v is not None]
        is_internal_sync_only = bool(non_null_keys) and all(
            k.startswith(_INTERNAL_SYNC_SETTING_PREFIXES) for k in non_null_keys
        )

        normalized_updates: dict[str, str] = {}
        for key, value in updates.items():
            if value is None:
                continue
            if key == "enabled":
                normalized_updates[key] = (
                    "true" if _parse_bool_setting(value, default=True) else "false"
                )
            elif key in _NUMERIC_SETTING_BOUNDS:
                min_bound = _NUMERIC_SETTING_BOUNDS[key]
                try:
                    parsed_int = int(str(value).strip())
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"Invalid integer setting for {key}: {value!r}") from exc
                normalized_updates[key] = str(max(min_bound, parsed_int))
            elif isinstance(value, bool):
                normalized_updates[key] = "true" if value else "false"
            else:
                normalized_updates[key] = str(value).strip()

        with self.connection(_scoped=True) as conn:
            current_uid_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'uid'"
            ).fetchone()
            old_uid = current_uid_row["value"].strip() if current_uid_row else ""

            for key, str_val in normalized_updates.items():
                self._upsert_setting(conn, key, str_val, now)

            target_uid = (
                normalized_updates["uid"] if "uid" in normalized_updates else old_uid
            )
            if target_uid and not is_internal_sync_only:
                existing = conn.execute(
                    "SELECT * FROM monitored_accounts WHERE uid = ?", (target_uid,)
                ).fetchone()
                if existing is None:
                    max_row = conn.execute(
                        "SELECT COALESCE(MAX(sort_order), -1) AS max_ord FROM monitored_accounts"
                    ).fetchone()
                    next_ord = int(max_row["max_ord"]) + 1 if max_row else 0
                    enabled_bool = (
                        _parse_bool_setting(updates["enabled"], default=True)
                        if updates.get("enabled") is not None
                        else True
                    )
                    enabled_val = 1 if enabled_bool else 0
                    new_name = str(updates.get("account_name") or "").strip()
                    new_face = str(updates.get("account_face") or "").strip()
                    conn.execute(
                        """
                        INSERT INTO monitored_accounts (
                            uid, account_name, account_face, cookie, enabled, sort_order, created_at, updated_at
                        ) VALUES (?, ?, ?, '', ?, ?, ?, ?)
                        """,
                        (
                            target_uid,
                            new_name,
                            new_face,
                            enabled_val,
                            next_ord,
                            created_at_utc,
                            now,
                        ),
                    )
                    if updates.get("account_name") is None:
                        self._upsert_setting(conn, "account_name", new_name, now)
                    if updates.get("account_face") is None:
                        self._upsert_setting(conn, "account_face", new_face, now)
                    if updates.get("enabled") is None:
                        self._upsert_setting(
                            conn, "enabled", "true" if enabled_bool else "false", now
                        )
                else:
                    acc_fields: list[str] = []
                    acc_params: list[Any] = []
                    if updates.get("enabled") is not None:
                        en = 1 if _parse_bool_setting(updates["enabled"], default=True) else 0
                        acc_fields.append("enabled = ?")
                        acc_params.append(en)
                    elif target_uid != old_uid:
                        self._upsert_setting(
                            conn, "enabled", "true" if existing["enabled"] else "false", now
                        )

                    if updates.get("account_name") is not None:
                        acc_fields.append("account_name = ?")
                        acc_params.append(str(updates["account_name"]).strip())
                    elif target_uid != old_uid:
                        self._upsert_setting(conn, "account_name", existing["account_name"], now)

                    if updates.get("account_face") is not None:
                        acc_fields.append("account_face = ?")
                        acc_params.append(str(updates["account_face"]).strip())
                    elif target_uid != old_uid:
                        self._upsert_setting(conn, "account_face", existing["account_face"], now)

                    if acc_fields:
                        acc_fields.append("updated_at = ?")
                        acc_params.append(now)
                        acc_params.append(target_uid)
                        conn.execute(
                            f"UPDATE monitored_accounts SET {', '.join(acc_fields)} WHERE uid = ?",
                            acc_params,
                        )
        if is_internal_sync_only:
            self._bump_write_version()
        else:
            self._mark_global_dirty()
        return self.get_public_settings()

    def get_setting(self, key: str, default: str = "") -> str:
        return self._get_all_settings_cached().get(key, default)

    def get_effective_cookie(self, uid: Optional[str] = None) -> str:
        """Return account-specific cookie override if set, otherwise the global cookie."""
        clean_uid = str(uid or "").strip()
        if clean_uid:
            for acc in self._get_monitored_accounts_cached():
                if str(acc.get("uid") or "").strip() == clean_uid:
                    acc_cookie = (acc.get("cookie") or "").strip()
                    if acc_cookie:
                        return acc_cookie
                    break
        return self._get_all_settings_cached().get("cookie", "").strip()

    def get_account(self, uid: str) -> Optional[dict[str, Any]]:
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return None
        with self.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM monitored_accounts WHERE uid = ?", (clean_uid,)
            ).fetchone()
        return dict(row) if row else None

    def list_accounts(self) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM monitored_accounts ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_enabled_accounts(self) -> list[dict[str, Any]]:
        all_accounts = self._get_monitored_accounts_cached()
        if all_accounts:
            return [dict(a) for a in all_accounts if a.get("enabled")]
        # Fallback if monitored_accounts is empty (e.g. unmigrated edge case)
        vals = self._get_all_settings_cached()
        uid = vals.get("uid", "").strip()
        enabled = vals.get("enabled", "true").lower() == "true"
        if uid and enabled:
            return [
                {
                    "uid": uid,
                    "account_name": vals.get("account_name", ""),
                    "account_face": vals.get("account_face", ""),
                    "cookie": vals.get("cookie", ""),
                    "enabled": 1,
                    "sort_order": 0,
                }
            ]
        return []

    def get_accounts_summary(self, crawling_uid: Optional[str] = None) -> list[dict[str, Any]]:
        acc_rows = self._get_monitored_accounts_cached()
        if not acc_rows:
            return []

        global_cookie = self._get_all_settings_cached().get("cookie", "").strip()
        vid_counts: dict[str, int] = {}
        vid_live_online: dict[str, tuple[int, Optional[float], Optional[str]]] = {}
        missing_vid_uids: list[str] = []
        snaps_by_uid: dict[str, list[dict[str, Any]]] = {}
        missing_snap_uids: list[str] = []

        for acc_row in acc_rows:
            acc_uid = str(acc_row["uid"]).strip()
            v_ver = self.get_uid_videos_version(acc_uid)
            s_ver = self.get_uid_snap_version(acc_uid)
            with self._hot_cache_lock:
                v_cached = self._uid_videos_cache.get(acc_uid)
                s_cached = self._uid_snap_series_cache.get(acc_uid)
            if v_cached is not None and v_cached[0] == v_ver:
                vid_counts[acc_uid] = len(v_cached[1])
                vid_live_online[acc_uid] = (v_cached[5], v_cached[6], v_cached[7])
            else:
                missing_vid_uids.append(acc_uid)
            if s_cached is not None and s_cached.ver == s_ver:
                l0, l1 = s_cached.latest_two
                pair = [x for x in (l0, l1) if x is not None]
                if pair:
                    snaps_by_uid[acc_uid] = pair
            else:
                missing_snap_uids.append(acc_uid)

        if missing_vid_uids or missing_snap_uids:
            with self.read_connection() as conn:
                if missing_vid_uids:
                    placeholders = ",".join("?" for _ in missing_vid_uids)
                    for r in conn.execute(
                        f"""
                        SELECT uid,
                               COUNT(*) AS cnt,
                               COALESCE(SUM(CASE WHEN last_online_count > 0 THEN last_online_count ELSE 0 END), 0) AS online_sum,
                               MAX(last_checked_at) AS max_checked_at
                        FROM videos
                        WHERE uid IN ({placeholders})
                        GROUP BY uid
                        """,
                        missing_vid_uids,
                    ).fetchall():
                        r_uid = str(r["uid"])
                        vid_counts[r_uid] = int(r["cnt"])
                        raw_checked = r["max_checked_at"]
                        vid_live_online[r_uid] = (
                            int(r["online_sum"] or 0),
                            _parse_iso_epoch_float(raw_checked),
                            str(raw_checked) if raw_checked else None,
                        )
                for acc_uid in missing_snap_uids:
                    snap_rows = conn.execute(
                        """
                        SELECT id, uid, collected_at, collected_at_ts, follower_count,
                               online_viewers_total, video_count, status
                        FROM account_snapshots
                        WHERE uid = ?
                        ORDER BY collected_at_ts DESC, id DESC
                        LIMIT 2
                        """,
                        (acc_uid,),
                    ).fetchall()
                    if snap_rows:
                        snaps_by_uid[acc_uid] = [dict(r) for r in snap_rows]

        summaries: list[dict[str, Any]] = []
        for acc_row in acc_rows:
            acc = dict(acc_row)
            uid = acc["uid"]
            snaps = snaps_by_uid.get(uid, [])
            latest = snaps[0] if len(snaps) >= 1 else None
            prev = snaps[1] if len(snaps) >= 2 else None

            follower_delta: Optional[int] = None
            online_delta: Optional[int] = None
            if latest and prev:
                if (
                    latest.get("follower_count") is not None
                    and prev.get("follower_count") is not None
                ):
                    follower_delta = latest["follower_count"] - prev["follower_count"]
            live_sum, max_checked_epoch, max_checked_at = vid_live_online.get(
                uid, (0, None, None)
            )
            reconciled_latest, online_delta, _ = reconcile_live_online_snapshot(
                latest,
                prev,
                live_online_total=live_sum,
                max_checked_epoch=max_checked_epoch,
                max_checked_at=max_checked_at,
            )

            vid_cnt = vid_counts.get(uid, 0)
            if vid_cnt == 0 and reconciled_latest:
                vid_cnt = int(reconciled_latest.get("video_count") or 0)

            cookie_str = (acc.get("cookie") or "").strip() or global_cookie
            summaries.append(
                {
                    "uid": uid,
                    "account_name": acc.get("account_name") or "",
                    "account_face": acc.get("account_face") or "",
                    "has_cookie": bool(cookie_str),
                    "cookie_preview": _mask_cookie(cookie_str),
                    "enabled": bool(acc.get("enabled")),
                    "sort_order": int(acc.get("sort_order") or 0),
                    "latest_follower_count": (
                        reconciled_latest.get("follower_count") if reconciled_latest else None
                    ),
                    "latest_online_viewers_total": (
                        reconciled_latest.get("online_viewers_total")
                        if reconciled_latest
                        else None
                    ),
                    "follower_delta": follower_delta,
                    "online_delta": online_delta,
                    "video_count": vid_cnt,
                    "last_crawl_at": (
                        reconciled_latest.get("collected_at") if reconciled_latest else None
                    ),
                    "last_crawl_status": (
                        reconciled_latest.get("status") if reconciled_latest else None
                    ),
                    "is_crawling": bool(crawling_uid and crawling_uid == uid),
                }
            )
        return summaries

    def create_account(
        self,
        uid: str,
        cookie: str = "",
        enabled: bool = True,
        account_name: str = "",
        account_face: str = "",
        set_active: bool = True,
    ) -> dict[str, Any]:
        clean_uid = str(uid).strip()
        clean_cookie = str(cookie or "").strip()
        now = datetime.now(timezone.utc).astimezone().isoformat()
        created_at_utc = datetime.now(timezone.utc).isoformat()
        with self.connection(_scoped=True) as conn:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) AS max_ord FROM monitored_accounts"
            ).fetchone()
            next_ord = int(max_row["max_ord"]) + 1 if max_row else 0
            conn.execute(
                """
                INSERT INTO monitored_accounts (
                    uid, account_name, account_face, cookie, enabled, sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_uid,
                    account_name.strip(),
                    account_face.strip(),
                    clean_cookie,
                    1 if enabled else 0,
                    next_ord,
                    created_at_utc,
                    now,
                ),
            )
            current_uid_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'uid'"
            ).fetchone()
            current_uid = current_uid_row["value"].strip() if current_uid_row else ""
            if set_active or not current_uid:
                self._upsert_setting(conn, "uid", clean_uid, now)
                self._upsert_setting(conn, "account_name", account_name.strip(), now)
                self._upsert_setting(conn, "account_face", account_face.strip(), now)
                self._upsert_setting(conn, "enabled", "true" if enabled else "false", now)
        self._mark_accounts_dirty(uid=clean_uid)

        return next(
            (a for a in self.get_accounts_summary() if a["uid"] == clean_uid),
            {"uid": clean_uid},
        )

    def update_account(
        self,
        uid: str,
        cookie: Optional[str] = None,
        enabled: Optional[bool] = None,
        account_name: Optional[str] = None,
        account_face: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        clean_uid = str(uid).strip()
        now = datetime.now(timezone.utc).astimezone().isoformat()
        with self.connection(_scoped=True) as conn:
            existing = conn.execute(
                "SELECT * FROM monitored_accounts WHERE uid = ?", (clean_uid,)
            ).fetchone()
            if existing is None:
                return None

            fields: list[str] = []
            params: list[Any] = []
            if cookie is not None:
                fields.append("cookie = ?")
                params.append(cookie.strip())
            if enabled is not None:
                fields.append("enabled = ?")
                params.append(1 if enabled else 0)
            if account_name is not None:
                fields.append("account_name = ?")
                params.append(account_name.strip())
            if account_face is not None:
                fields.append("account_face = ?")
                params.append(account_face.strip())

            if fields:
                fields.append("updated_at = ?")
                params.append(now)
                params.append(clean_uid)
                conn.execute(
                    f"UPDATE monitored_accounts SET {', '.join(fields)} WHERE uid = ?",
                    params,
                )

            active_row = conn.execute("SELECT value FROM settings WHERE key = 'uid'").fetchone()
            active_uid = active_row["value"].strip() if active_row else ""
            if active_uid == clean_uid:
                if enabled is not None:
                    self._upsert_setting(conn, "enabled", "true" if enabled else "false", now)
                if account_name is not None:
                    self._upsert_setting(conn, "account_name", account_name.strip(), now)
                if account_face is not None:
                    self._upsert_setting(conn, "account_face", account_face.strip(), now)
        self._mark_accounts_dirty(uid=clean_uid)

        return next((a for a in self.get_accounts_summary() if a["uid"] == clean_uid), None)

    def update_account_profile(
        self,
        uid: str,
        account_name: Optional[str] = None,
        account_face: Optional[str] = None,
    ) -> None:
        clean_uid = str(uid).strip()
        if not clean_uid or (account_name is None and account_face is None):
            return
        clean_name = account_name.strip() if account_name is not None else None
        clean_face = account_face.strip() if account_face is not None else None

        # Avoid opening a SQLite write transaction on every crawl when profile is unchanged.
        with self.read_connection() as rconn:
            acc_row = rconn.execute(
                "SELECT account_name, account_face FROM monitored_accounts WHERE uid = ?",
                (clean_uid,),
            ).fetchone()
            active_row = rconn.execute(
                "SELECT value FROM settings WHERE key = 'uid'"
            ).fetchone()
            active_uid = active_row["value"].strip() if active_row else ""
            acc_unchanged = (
                acc_row is not None
                and (clean_name is None or acc_row["account_name"] == clean_name)
                and (clean_face is None or acc_row["account_face"] == clean_face)
            )
            if acc_unchanged:
                if active_uid != clean_uid:
                    return
                s_rows = rconn.execute(
                    "SELECT key, value FROM settings WHERE key IN ('account_name', 'account_face')"
                ).fetchall()
                s_vals = {r["key"]: r["value"] for r in s_rows}
                if (
                    (clean_name is None or s_vals.get("account_name", "") == clean_name)
                    and (clean_face is None or s_vals.get("account_face", "") == clean_face)
                ):
                    return

        now = datetime.now(timezone.utc).astimezone().isoformat()
        with self.connection(_scoped=True) as conn:
            fields: list[str] = []
            params: list[Any] = []
            if clean_name is not None:
                fields.append("account_name = ?")
                params.append(clean_name)
            if clean_face is not None:
                fields.append("account_face = ?")
                params.append(clean_face)
            fields.append("updated_at = ?")
            params.append(now)
            params.append(clean_uid)
            conn.execute(
                f"UPDATE monitored_accounts SET {', '.join(fields)} WHERE uid = ?",
                params,
            )

            active_row = conn.execute("SELECT value FROM settings WHERE key = 'uid'").fetchone()
            active_uid = active_row["value"].strip() if active_row else ""
            if active_uid == clean_uid:
                if clean_name is not None:
                    self._upsert_setting(conn, "account_name", clean_name, now)
                if clean_face is not None:
                    self._upsert_setting(conn, "account_face", clean_face, now)
        self._mark_accounts_dirty(uid=clean_uid)

    def set_active_account(
        self,
        uid: str,
        *,
        include_summary: bool = True,
        crawling_uid: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        clean_uid = str(uid).strip()
        now = datetime.now(timezone.utc).astimezone().isoformat()
        with self.connection(_scoped=True) as conn:
            row = conn.execute(
                "SELECT * FROM monitored_accounts WHERE uid = ?", (clean_uid,)
            ).fetchone()
            if row is None:
                return None
            self._upsert_setting(conn, "uid", clean_uid, now)
            self._upsert_setting(conn, "account_name", row["account_name"], now)
            self._upsert_setting(conn, "account_face", row["account_face"], now)
            self._upsert_setting(
                conn, "enabled", "true" if row["enabled"] else "false", now
            )
            basic_account = {
                "uid": clean_uid,
                "account_name": row["account_name"] or "",
                "account_face": row["account_face"] or "",
                "enabled": bool(row["enabled"]),
                "sort_order": int(row["sort_order"] or 0),
            }
        self._mark_accounts_dirty(uid=clean_uid)
        if not include_summary:
            return basic_account
        return next(
            (a for a in self.get_accounts_summary(crawling_uid=crawling_uid) if a["uid"] == clean_uid),
            basic_account,
        )

    @staticmethod
    def _delete_video_snapshots_by_bvids(conn: sqlite3.Connection, bvids: list[str]) -> None:
        for i in range(0, len(bvids), _SQLITE_CHUNK_SIZE):
            chunk = bvids[i : i + _SQLITE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            conn.execute(
                f"DELETE FROM video_online_snapshots WHERE bvid IN ({placeholders})",
                chunk,
            )
            conn.execute(
                f"DELETE FROM video_pulse_snapshots WHERE bvid IN ({placeholders})",
                chunk,
            )
            conn.execute(
                f"DELETE FROM video_launch_profiles WHERE bvid IN ({placeholders})",
                chunk,
            )

    def reorder_accounts(
        self, ordered_uids: list[str], crawling_uid: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Persist custom display/crawl sort_order for monitored accounts."""
        now = datetime.now(timezone.utc).astimezone().isoformat()
        seen: set[str] = set()
        requested: list[str] = []
        for raw in ordered_uids:
            clean = str(raw or "").strip()
            if clean and clean not in seen:
                seen.add(clean)
                requested.append(clean)

        with self.connection(_scoped=True) as conn:
            rows = conn.execute(
                "SELECT uid FROM monitored_accounts ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
            existing_order = [r["uid"] for r in rows]
            existing_set = set(existing_order)

            final_order = [u for u in requested if u in existing_set]
            final_set = set(final_order)
            for u in existing_order:
                if u not in final_set:
                    final_order.append(u)

            if final_order:
                conn.executemany(
                    "UPDATE monitored_accounts SET sort_order = ?, updated_at = ? WHERE uid = ?",
                    [(idx, now, uid) for idx, uid in enumerate(final_order)],
                )
        self._mark_accounts_dirty()

        return self.get_accounts_summary(crawling_uid=crawling_uid)

    def delete_account(self, uid: str, delete_data: bool = False) -> Optional[dict[str, Any]]:
        clean_uid = str(uid).strip()
        now = datetime.now(timezone.utc).astimezone().isoformat()
        deleted_bvids: list[str] = []
        with self.connection(_scoped=True) as conn:
            existing = conn.execute(
                "SELECT uid FROM monitored_accounts WHERE uid = ?", (clean_uid,)
            ).fetchone()
            if existing is None:
                return None

            conn.execute("DELETE FROM monitored_accounts WHERE uid = ?", (clean_uid,))
            if delete_data:
                video_rows = conn.execute(
                    "SELECT bvid FROM videos WHERE uid = ?", (clean_uid,)
                ).fetchall()
                deleted_bvids = [r["bvid"] for r in video_rows]
                conn.execute("DELETE FROM account_snapshots WHERE uid = ?", (clean_uid,))
                if deleted_bvids:
                    self._delete_video_snapshots_by_bvids(conn, deleted_bvids)
                conn.execute("DELETE FROM video_pulse_snapshots WHERE uid = ?", (clean_uid,))
                conn.execute("DELETE FROM earnings_frozen_snapshots WHERE uid = ?", (clean_uid,))
                conn.execute("DELETE FROM videos WHERE uid = ?", (clean_uid,))
                conn.execute(
                    "DELETE FROM settings WHERE key IN (?, ?, ?, ?, ?)",
                    (
                        f"last_video_sync_ts_{clean_uid}",
                        f"last_full_video_sync_ts_{clean_uid}",
                        f"video_sync_rule_{clean_uid}",
                        f"last_archive_count_{clean_uid}",
                        f"monitoring_started_ts_{clean_uid}",
                    ),
                )

            active_row = conn.execute("SELECT value FROM settings WHERE key = 'uid'").fetchone()
            active_uid = active_row["value"].strip() if active_row else ""
            if active_uid == clean_uid:
                next_acc = conn.execute(
                    "SELECT * FROM monitored_accounts ORDER BY sort_order ASC, created_at ASC LIMIT 1"
                ).fetchone()
                if next_acc is not None:
                    new_active = next_acc["uid"]
                    self._upsert_setting(conn, "uid", new_active, now)
                    self._upsert_setting(conn, "account_name", next_acc["account_name"], now)
                    self._upsert_setting(conn, "account_face", next_acc["account_face"], now)
                    self._upsert_setting(
                        conn, "enabled", "true" if next_acc["enabled"] else "false", now
                    )
                else:
                    new_active = ""
                    self._upsert_setting(conn, "uid", "", now)
                    self._upsert_setting(conn, "account_name", "", now)
                    self._upsert_setting(conn, "account_face", "", now)
            else:
                new_active = active_uid

        if delete_data:
            self._purge_bvid_caches(deleted_bvids, uid=clean_uid)
            self._mark_global_dirty()
            if deleted_bvids:
                self._evict_launch_profiles(deleted_bvids)
        else:
            self._mark_accounts_dirty(uid=clean_uid)

        return {"deleted": True, "uid": clean_uid, "active_uid": new_active}

    def upsert_videos(
        self, uid: str, videos: list[dict[str, Any]], now_ts: Optional[int] = None
    ) -> None:
        if not videos:
            return
        now_dt = (
            datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone()
            if now_ts is not None
            else datetime.now(timezone.utc).astimezone()
        )
        now = now_dt.isoformat()
        effective_now_ts = int(now_ts if now_ts is not None else now_dt.timestamp())

        bvids = list(dict.fromkeys(v["bvid"] for v in videos))
        existing_map: dict[str, dict[str, Any]] = {}
        existing_bvids: set[str] = set()
        old_uids_transferred: set[str] = set()
        transferred_bvids: list[str] = []
        clean_uid = str(uid).strip()
        with self.connection(_scoped=True) as conn:
            for i in range(0, len(bvids), _SQLITE_CHUNK_SIZE):
                chunk = bvids[i : i + _SQLITE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT bvid, uid, pubdate, play_count, play_rate_base_play,
                           last_play_ts, play_rate_per_hour,
                           fast_until_ts, hot_until_ts, zero_online_streak,
                           play_count_7d, play_count_7d_ts, play_count_7d_locked,
                           like_count, coin_count, tid, tid_v2, zone_synced, stats_synced_at
                    FROM videos WHERE bvid IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    row_dict = dict(row)
                    existing_map[row_dict["bvid"]] = row_dict
                    existing_bvids.add(row_dict["bvid"])

            params = []
            for v in videos:
                bvid = v["bvid"]
                existing = existing_map.get(bvid)
                if existing is not None:
                    prev_uid = str(existing.get("uid") or "").strip()
                    if prev_uid and prev_uid != clean_uid:
                        old_uids_transferred.add(prev_uid)
                        transferred_bvids.append(bvid)

                has_like = "like_count" in v and v["like_count"] is not None
                has_coin = "coin_count" in v and v["coin_count"] is not None
                has_stats = has_like or has_coin
                like_val = (
                    max(0, int(v["like_count"]))
                    if has_like
                    else (int(existing["like_count"] or 0) if existing is not None else 0)
                )
                coin_val = (
                    max(0, int(v["coin_count"]))
                    if has_coin
                    else (int(existing["coin_count"] or 0) if existing is not None else 0)
                )
                synced_val = v.get("stats_synced_at") or (now if has_stats else None)
                incoming_play = max(0, int(v.get("play_count", 0)))
                incoming_pubdate = int(v.get("pubdate", 0))

                if existing is not None:
                    (
                        eff_play,
                        play_rate,
                        play_ts,
                        fast_until,
                        hot_until,
                        zero_streak,
                        play_base,
                    ) = _compute_play_rate_update(
                        old_play=int(existing["play_count"] or 0),
                        new_play=incoming_play,
                        old_play_ts=int(existing["last_play_ts"] or 0),
                        now_ts=effective_now_ts,
                        old_rate=float(existing["play_rate_per_hour"] or 0.0),
                        old_fast_until=int(existing["fast_until_ts"] or 0),
                        old_hot_until=int(existing["hot_until_ts"] or 0),
                        old_zero_streak=int(existing["zero_online_streak"] or 0),
                        old_base_play=existing.get("play_rate_base_play"),
                    )
                    effective_pubdate = (
                        incoming_pubdate if incoming_pubdate > 0 else int(existing["pubdate"] or 0)
                    )
                    play_7d, play_7d_ts, play_7d_locked = _compute_play_count_7d_update(
                        pubdate=effective_pubdate,
                        obs_play=eff_play,
                        obs_ts=effective_now_ts,
                        old_play_7d=existing["play_count_7d"],
                        old_play_7d_ts=int(existing["play_count_7d_ts"] or 0),
                        old_locked=int(existing["play_count_7d_locked"] or 0),
                    )
                else:
                    eff_play = incoming_play
                    play_rate = max(0.0, float(v.get("play_rate_per_hour") or 0.0))
                    play_ts = int(v.get("last_play_ts") or effective_now_ts)
                    play_base = (
                        max(0, int(v["play_rate_base_play"]))
                        if v.get("play_rate_base_play") is not None
                        else eff_play
                    )
                    fast_until = int(v.get("fast_until_ts") or 0)
                    hot_until = int(v.get("hot_until_ts") or 0)
                    zero_streak = max(0, int(v.get("zero_online_streak") or 0))
                    effective_pubdate = incoming_pubdate
                    play_7d, play_7d_ts, play_7d_locked = _compute_play_count_7d_update(
                        pubdate=effective_pubdate,
                        obs_play=eff_play,
                        obs_ts=effective_now_ts,
                        old_play_7d=v.get("play_count_7d"),
                        old_play_7d_ts=int(v.get("play_count_7d_ts") or 0),
                        old_locked=int(v.get("play_count_7d_locked") or 0),
                    )

                stats_play_val = eff_play if synced_val is not None else None
                tid_val = max(0, int(v.get("tid") or 0))
                tid_v2_val = max(0, int(v.get("tid_v2") or 0))
                zone_synced_insert = (
                    int(v["zone_synced"])
                    if ("zone_synced" in v and v["zone_synced"] is not None)
                    else (1 if (tid_v2_val > 0 or has_stats) else 0)
                )
                params.append(
                    (
                        bvid,
                        uid,
                        int(v["aid"]),
                        v["title"],
                        v.get("pic", ""),
                        effective_pubdate,
                        int(v.get("duration", 0)),
                        eff_play,
                        play_7d,
                        play_7d_ts,
                        play_7d_locked,
                        like_val,
                        coin_val,
                        tid_val,
                        tid_v2_val,
                        zone_synced_insert,
                        synced_val,
                        stats_play_val,
                        json.dumps(v.get("cids", []), ensure_ascii=False),
                        hot_until,
                        fast_until,
                        zero_streak,
                        play_rate,
                        play_base,
                        play_ts,
                        now,
                    )
                )
                # Keep in-memory state current for intra-batch duplicate bvids
                prev_locked = int(existing["play_count_7d_locked"] or 0) if existing is not None else 0
                prev_zone_synced = int(existing["zone_synced"] or 0) if existing is not None else zone_synced_insert
                existing_map[bvid] = {
                    "bvid": bvid,
                    "uid": clean_uid,
                    "pubdate": effective_pubdate,
                    "play_count": eff_play,
                    "play_rate_base_play": play_base,
                    "last_play_ts": play_ts,
                    "play_rate_per_hour": play_rate,
                    "fast_until_ts": max(int(existing["fast_until_ts"] or 0), fast_until) if existing is not None else fast_until,
                    "hot_until_ts": max(int(existing["hot_until_ts"] or 0), hot_until) if existing is not None else hot_until,
                    "zero_online_streak": zero_streak,
                    "play_count_7d": existing["play_count_7d"] if (existing is not None and prev_locked) else play_7d,
                    "play_count_7d_ts": int(existing["play_count_7d_ts"] or 0) if (existing is not None and prev_locked) else play_7d_ts,
                    "play_count_7d_locked": max(prev_locked, play_7d_locked),
                    "like_count": like_val,
                    "coin_count": coin_val,
                    "tid": tid_val if tid_val > 0 else (int(existing["tid"] or 0) if existing is not None else 0),
                    "tid_v2": tid_v2_val if tid_v2_val > 0 else (int(existing["tid_v2"] or 0) if existing is not None else 0),
                    "zone_synced": 1 if tid_v2_val > 0 else prev_zone_synced,
                    "stats_synced_at": synced_val or (existing["stats_synced_at"] if existing is not None else None),
                }

            conn.executemany(
                """
                INSERT INTO videos (
                    bvid, uid, aid, title, pic, pubdate, duration, play_count,
                    play_count_7d, play_count_7d_ts, play_count_7d_locked,
                    like_count, coin_count, tid, tid_v2, zone_synced,
                    stats_synced_at, stats_play_count, cids_json,
                    hot_until_ts, fast_until_ts, zero_online_streak, play_rate_per_hour,
                    play_rate_base_play, last_play_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bvid) DO UPDATE SET
                    uid=excluded.uid,
                    aid=excluded.aid,
                    title=excluded.title,
                    pic=excluded.pic,
                    pubdate=CASE
                        WHEN excluded.pubdate > 0 THEN excluded.pubdate
                        ELSE videos.pubdate
                    END,
                    duration=CASE
                        WHEN excluded.duration > 0 THEN excluded.duration
                        ELSE videos.duration
                    END,
                    play_count=MAX(videos.play_count, excluded.play_count),
                    play_count_7d=CASE
                        WHEN videos.play_count_7d_locked = 1 THEN videos.play_count_7d
                        ELSE excluded.play_count_7d
                    END,
                    play_count_7d_ts=CASE
                        WHEN videos.play_count_7d_locked = 1 THEN videos.play_count_7d_ts
                        ELSE excluded.play_count_7d_ts
                    END,
                    play_count_7d_locked=MAX(videos.play_count_7d_locked, excluded.play_count_7d_locked),
                    like_count=CASE
                        WHEN excluded.stats_synced_at IS NOT NULL THEN excluded.like_count
                        ELSE videos.like_count
                    END,
                    coin_count=CASE
                        WHEN excluded.stats_synced_at IS NOT NULL THEN excluded.coin_count
                        ELSE videos.coin_count
                    END,
                    tid=CASE
                        WHEN excluded.tid > 0 THEN excluded.tid
                        ELSE videos.tid
                    END,
                    tid_v2=CASE
                        WHEN excluded.tid_v2 > 0 THEN excluded.tid_v2
                        ELSE videos.tid_v2
                    END,
                    zone_synced=CASE
                        WHEN excluded.tid_v2 > 0 THEN 1
                        ELSE videos.zone_synced
                    END,
                    stats_synced_at=COALESCE(excluded.stats_synced_at, videos.stats_synced_at),
                    stats_play_count=COALESCE(excluded.stats_play_count, videos.stats_play_count),
                    cids_json=CASE
                        WHEN excluded.cids_json != '[]' THEN excluded.cids_json
                        ELSE videos.cids_json
                    END,
                    hot_until_ts=MAX(videos.hot_until_ts, excluded.hot_until_ts),
                    fast_until_ts=MAX(videos.fast_until_ts, excluded.fast_until_ts),
                    zero_online_streak=excluded.zero_online_streak,
                    play_rate_per_hour=excluded.play_rate_per_hour,
                    play_rate_base_play=excluded.play_rate_base_play,
                    last_play_ts=excluded.last_play_ts,
                    online_backoff_until_ts=CASE
                        WHEN excluded.play_count > videos.play_count THEN 0
                        ELSE videos.online_backoff_until_ts
                    END,
                    updated_at=excluded.updated_at
                """,
                params,
            )
            if transferred_bvids:
                unique_transferred = list(dict.fromkeys(transferred_bvids))
                for i in range(0, len(unique_transferred), _SQLITE_CHUNK_SIZE):
                    chunk = unique_transferred[i : i + _SQLITE_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"UPDATE video_pulse_snapshots SET uid = ? WHERE bvid IN ({placeholders})",
                        [uid, *chunk],
                    )
        has_new_videos = len(existing_bvids) < len(bvids)
        for old_u in old_uids_transferred:
            self._mark_uid_dirty(old_u, accounts=True)
        self._mark_uid_dirty(uid, bvids=bvids, accounts=has_new_videos or bool(old_uids_transferred))

    def update_video_stats_batch(
        self, items: list[dict[str, Any]], now_ts: Optional[int] = None
    ) -> None:
        """Persist refreshed play, like, and coin counts and update play velocity."""
        if not items:
            return
        now_dt = (
            datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone()
            if now_ts is not None
            else datetime.now(timezone.utc).astimezone()
        )
        now = now_dt.isoformat()
        effective_now_ts = int(now_ts if now_ts is not None else now_dt.timestamp())

        bvids = list(dict.fromkeys(item["bvid"] for item in items))
        existing_map: dict[str, dict[str, Any]] = {}
        affected_uids: set[str] = set()
        with self.connection(_scoped=True) as conn:
            for i in range(0, len(bvids), _SQLITE_CHUNK_SIZE):
                chunk = bvids[i : i + _SQLITE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT bvid, uid, pubdate, play_count, like_count, coin_count,
                           play_rate_base_play, last_play_ts, play_rate_per_hour,
                           fast_until_ts, hot_until_ts, zero_online_streak,
                           play_count_7d, play_count_7d_ts, play_count_7d_locked
                    FROM videos WHERE bvid IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    row_dict = dict(row)
                    existing_map[row_dict["bvid"]] = row_dict
                    if row_dict["uid"]:
                        affected_uids.add(str(row_dict["uid"]).strip())

            params = []
            for item in items:
                bvid = item["bvid"]
                incoming_play = max(0, int(item["play_count"]))
                new_like = max(0, int(item["like_count"]))
                new_coin = max(0, int(item["coin_count"]))
                existing = existing_map.get(bvid)
                metrics_grew = False
                if existing is not None:
                    prev_play = int(existing["play_count"] or 0)
                    prev_like = int(existing["like_count"] or 0)
                    prev_coin = int(existing["coin_count"] or 0)
                    (
                        eff_play,
                        play_rate,
                        play_ts,
                        fast_until,
                        hot_until,
                        zero_streak,
                        play_base,
                    ) = _compute_play_rate_update(
                        old_play=prev_play,
                        new_play=incoming_play,
                        old_play_ts=int(existing["last_play_ts"] or 0),
                        now_ts=effective_now_ts,
                        old_rate=float(existing["play_rate_per_hour"] or 0.0),
                        old_fast_until=int(existing["fast_until_ts"] or 0),
                        old_hot_until=int(existing["hot_until_ts"] or 0),
                        old_zero_streak=int(existing["zero_online_streak"] or 0),
                        old_base_play=existing.get("play_rate_base_play"),
                    )
                    metrics_grew = (
                        eff_play > prev_play
                        or new_like > prev_like
                        or new_coin > prev_coin
                    )
                    play_7d, play_7d_ts, play_7d_locked = _compute_play_count_7d_update(
                        pubdate=int(existing["pubdate"] or 0),
                        obs_play=eff_play,
                        obs_ts=effective_now_ts,
                        old_play_7d=existing["play_count_7d"],
                        old_play_7d_ts=int(existing["play_count_7d_ts"] or 0),
                        old_locked=int(existing["play_count_7d_locked"] or 0),
                    )
                    # Keep in-memory state current for intra-batch duplicate bvids
                    prev_locked = int(existing["play_count_7d_locked"] or 0)
                    existing["play_count"] = eff_play
                    existing["like_count"] = new_like
                    existing["coin_count"] = new_coin
                    existing["play_rate_base_play"] = play_base
                    existing["last_play_ts"] = play_ts
                    existing["play_rate_per_hour"] = play_rate
                    existing["fast_until_ts"] = max(int(existing["fast_until_ts"] or 0), fast_until)
                    existing["hot_until_ts"] = max(int(existing["hot_until_ts"] or 0), hot_until)
                    existing["zero_online_streak"] = zero_streak
                    if not prev_locked:
                        existing["play_count_7d"] = play_7d
                        existing["play_count_7d_ts"] = play_7d_ts
                    existing["play_count_7d_locked"] = max(prev_locked, play_7d_locked)
                else:
                    eff_play = incoming_play
                    play_rate = 0.0
                    play_ts = effective_now_ts
                    play_base = eff_play
                    fast_until = 0
                    hot_until = 0
                    zero_streak = 0
                    play_7d = None
                    play_7d_ts = 0
                    play_7d_locked = 0

                tid_val = max(0, int(item.get("tid") or 0))
                tid_v2_val = max(0, int(item.get("tid_v2") or 0))
                has_reply = item.get("reply_count") is not None
                reply_val = max(0, int(item["reply_count"])) if has_reply else 0
                raw_tags = item.get("tags")
                has_tags = isinstance(raw_tags, list)
                tags_json_val = (
                    json.dumps(
                        list(dict.fromkeys(str(t).strip() for t in raw_tags if str(t).strip())),
                        ensure_ascii=False,
                    )
                    if has_tags
                    else "[]"
                )
                params.append(
                    (
                        eff_play,
                        play_7d,
                        play_7d_ts,
                        play_7d_locked,
                        new_like,
                        new_coin,
                        1 if has_reply else 0,
                        reply_val,
                        1 if has_tags else 0,
                        tags_json_val,
                        1 if has_tags else 0,
                        now,
                        tid_val,
                        tid_val,
                        tid_v2_val,
                        tid_v2_val,
                        now,
                        eff_play,
                        0,
                        1 if metrics_grew else 0,
                        play_rate,
                        play_base,
                        play_ts,
                        fast_until,
                        hot_until,
                        zero_streak,
                        now,
                        bvid,
                    )
                )

            conn.executemany(
                """
                UPDATE videos
                SET play_count = MAX(play_count, ?),
                    play_count_7d = CASE
                        WHEN play_count_7d_locked = 1 THEN play_count_7d
                        ELSE ?
                    END,
                    play_count_7d_ts = CASE
                        WHEN play_count_7d_locked = 1 THEN play_count_7d_ts
                        ELSE ?
                    END,
                    play_count_7d_locked = MAX(play_count_7d_locked, ?),
                    like_count = ?,
                    coin_count = ?,
                    reply_count = CASE WHEN ? = 1 THEN ? ELSE reply_count END,
                    tags_json = CASE WHEN ? = 1 THEN ? ELSE tags_json END,
                    tags_synced_at = CASE WHEN ? = 1 THEN ? ELSE tags_synced_at END,
                    tid = CASE WHEN ? > 0 THEN ? ELSE tid END,
                    tid_v2 = CASE WHEN ? > 0 THEN ? ELSE tid_v2 END,
                    zone_synced = 1,
                    stats_synced_at = ?,
                    stats_play_count = ?,
                    stats_backoff_until_ts = ?,
                    online_backoff_until_ts = CASE
                        WHEN ? = 1 THEN 0
                        ELSE online_backoff_until_ts
                    END,
                    play_rate_per_hour = ?,
                    play_rate_base_play = ?,
                    last_play_ts = ?,
                    fast_until_ts = MAX(fast_until_ts, ?),
                    hot_until_ts = MAX(hot_until_ts, ?),
                    zero_online_streak = ?,
                    updated_at = ?
                WHERE bvid = ?
                """,
                params,
            )
        self._mark_bvids_dirty(bvids, uids=affected_uids)

    def set_video_stats_backoff_batch(self, bvids: list[str], backoff_until_ts: int) -> None:
        """Record a stats-refresh backoff window for permanently failing or missing videos."""
        if not bvids:
            return
        unique_bvids = list(dict.fromkeys(bvids))
        now = datetime.now(timezone.utc).astimezone().isoformat()
        affected_uids: set[str] = set()
        with self.connection(_scoped=True) as conn:
            for i in range(0, len(unique_bvids), _SQLITE_CHUNK_SIZE):
                chunk = unique_bvids[i : i + _SQLITE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT DISTINCT uid FROM videos WHERE bvid IN ({placeholders})",
                    chunk,
                ).fetchall():
                    if row["uid"]:
                        affected_uids.add(str(row["uid"]).strip())
            conn.executemany(
                """
                UPDATE videos
                SET stats_backoff_until_ts = MAX(stats_backoff_until_ts, ?),
                    updated_at = ?
                WHERE bvid = ?
                """,
                [(int(backoff_until_ts), now, bvid) for bvid in unique_bvids],
            )
        self._mark_bvids_dirty(unique_bvids, uids=affected_uids)

    def set_video_online_backoff_batch(
        self,
        bvids: list[str],
        checked_at: Optional[datetime] = None,
        backoff_until_ts: Optional[int] = None,
        *,
        freeze: bool = True,
    ) -> None:
        """Back off missing/unavailable videos so they stop failing online polls and clear stale viewers."""
        if not bvids:
            return
        unique_bvids = list(dict.fromkeys(bvids))
        dt = checked_at or datetime.now(timezone.utc).astimezone()
        checked_iso = dt.isoformat()
        effective_backoff_until = (
            int(backoff_until_ts)
            if backoff_until_ts is not None
            else int(dt.timestamp()) + 24 * 3600
        )
        affected_uids: set[str] = set()
        with self.connection(_scoped=True) as conn:
            for i in range(0, len(unique_bvids), _SQLITE_CHUNK_SIZE):
                chunk = unique_bvids[i : i + _SQLITE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT DISTINCT uid FROM videos WHERE bvid IN ({placeholders})",
                    chunk,
                ).fetchall():
                    if row["uid"]:
                        affected_uids.add(str(row["uid"]).strip())
            if freeze:
                conn.executemany(
                    """
                    UPDATE videos
                    SET last_checked_at = ?,
                        last_online_count = 0,
                        last_online_raw = '',
                        zero_online_streak = MAX(zero_online_streak, 6),
                        hot_until_ts = 0,
                        fast_until_ts = 0,
                        online_backoff_until_ts = MAX(online_backoff_until_ts, ?),
                        updated_at = ?
                    WHERE bvid = ?
                    """,
                    [(checked_iso, effective_backoff_until, checked_iso, bvid) for bvid in unique_bvids],
                )
            else:
                conn.executemany(
                    """
                    UPDATE videos
                    SET last_checked_at = ?,
                        last_online_count = 0,
                        last_online_raw = '',
                        online_backoff_until_ts = MAX(online_backoff_until_ts, ?),
                        updated_at = ?
                    WHERE bvid = ?
                    """,
                    [(checked_iso, effective_backoff_until, checked_iso, bvid) for bvid in unique_bvids],
                )
        self._mark_bvids_dirty(unique_bvids, uids=affected_uids, accounts=True)

    def delete_stale_videos(
        self, uid: str, active_bvids: set[str], allow_empty: bool = False
    ) -> int:
        if not active_bvids and not allow_empty:
            return 0
        to_delete: list[str] = []
        with self.connection(_scoped=True) as conn:
            rows = conn.execute("SELECT bvid FROM videos WHERE uid = ?", (uid,)).fetchall()
            to_delete = [r["bvid"] for r in rows if r["bvid"] not in active_bvids]
            if to_delete:
                self._delete_video_snapshots_by_bvids(conn, to_delete)
                if not active_bvids:
                    conn.execute("DELETE FROM videos WHERE uid = ?", (uid,))
                else:
                    for i in range(0, len(to_delete), _SQLITE_CHUNK_SIZE):
                        chunk = to_delete[i : i + _SQLITE_CHUNK_SIZE]
                        placeholders = ",".join("?" for _ in chunk)
                        conn.execute(
                            f"DELETE FROM videos WHERE uid = ? AND bvid IN ({placeholders})",
                            [uid, *chunk],
                        )
        if to_delete:
            self._mark_uid_dirty(uid, removed_bvids=to_delete, accounts=True)
            self._evict_launch_profiles(to_delete)
        return len(to_delete)

    def get_videos(self, uid: str, now_ts: Optional[int] = None) -> list[dict[str, Any]]:
        effective_now_ts = int(now_ts if now_ts is not None else time.time())
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT bvid, uid, aid, title, pic, pubdate, duration, play_count,
                       play_count_7d, play_count_7d_ts, play_count_7d_locked,
                       like_count, coin_count, reply_count, tags_json, tags_synced_at,
                       tid, tid_v2, zone_synced,
                       stats_synced_at, stats_play_count,
                       stats_backoff_until_ts, online_backoff_until_ts,
                       cids_json, last_online_count,
                       last_online_raw, last_checked_at, hot_until_ts, fast_until_ts,
                       zero_online_streak, play_rate_per_hour, last_play_ts, updated_at
                FROM videos
                WHERE uid = ?
                ORDER BY last_online_count DESC, pubdate DESC
                """,
                (uid,),
            ).fetchall()
        items = []
        for r in rows:
            raw_cids = r["cids_json"]
            try:
                cids = [] if (not raw_cids or raw_cids == "[]") else json.loads(raw_cids)
                if not isinstance(cids, list):
                    cids = []
            except (ValueError, TypeError):
                cids = []
            raw_tags = r["tags_json"]
            try:
                tags = [] if (not raw_tags or raw_tags == "[]") else json.loads(raw_tags)
                if not isinstance(tags, list):
                    tags = []
            except (ValueError, TypeError):
                tags = []
            tid_val = int(r["tid"] or 0)
            tid_v2_val = int(r["tid_v2"] or 0)
            zone = resolve_video_zone(tid_val, tid_v2_val)
            display_7d, status_7d = _resolve_video_play_count_7d_view(
                pubdate=int(r["pubdate"] or 0),
                play_count=int(r["play_count"] or 0),
                stored_play_7d=r["play_count_7d"],
                stored_play_7d_ts=int(r["play_count_7d_ts"] or 0),
                stored_locked=int(r["play_count_7d_locked"] or 0),
                now_ts=effective_now_ts,
            )
            items.append(
                {
                    "bvid": r["bvid"],
                    "uid": r["uid"],
                    "aid": r["aid"],
                    "title": r["title"],
                    "pic": r["pic"],
                    "pubdate": r["pubdate"],
                    "duration": r["duration"],
                    "play_count": r["play_count"],
                    "play_count_7d": display_7d,
                    "play_count_7d_status": status_7d,
                    "play_count_7d_ts": int(r["play_count_7d_ts"] or 0),
                    "play_count_7d_locked": bool(r["play_count_7d_locked"]),
                    "like_count": r["like_count"],
                    "coin_count": r["coin_count"],
                    "reply_count": int(r["reply_count"] or 0),
                    "tags": tags,
                    "tags_synced_at": r["tags_synced_at"],
                    "tid": tid_val,
                    "tid_v2": tid_v2_val,
                    "zone_primary": zone["zone_primary"],
                    "zone_sub": zone["zone_sub"],
                    "zone_version": zone["zone_version"],
                    "zone_synced": int(r["zone_synced"] if r["zone_synced"] is not None else 1),
                    "stats_synced_at": r["stats_synced_at"],
                    "stats_play_count": r["stats_play_count"],
                    "stats_backoff_until_ts": int(r["stats_backoff_until_ts"] or 0),
                    "online_backoff_until_ts": int(r["online_backoff_until_ts"] or 0),
                    "cids": cids,
                    "cid_count": max(1, len(cids)),
                    "last_online_count": r["last_online_count"],
                    "last_online_raw": r["last_online_raw"],
                    "last_checked_at": r["last_checked_at"],
                    "hot_until_ts": int(r["hot_until_ts"] or 0),
                    "fast_until_ts": int(r["fast_until_ts"] or 0),
                    "zero_online_streak": int(r["zero_online_streak"] or 0),
                    "play_rate_per_hour": float(r["play_rate_per_hour"] or 0.0),
                    "last_play_ts": int(r["last_play_ts"] or 0),
                    "updated_at": r["updated_at"],
                }
            )
        return items

    def get_earnings_videos(self, uid: str, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        """Fetch videos published within [start_ts, end_ts] with tags and engagement stats for earnings."""
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT bvid, uid, aid, title, pic, pubdate, duration,
                       play_count, like_count, coin_count, reply_count,
                       tags_json, tags_synced_at, stats_synced_at
                FROM videos
                WHERE uid = ? AND pubdate >= ? AND pubdate <= ?
                ORDER BY play_count DESC, pubdate DESC
                """,
                (uid, int(start_ts), int(end_ts)),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            raw_tags = r["tags_json"]
            try:
                tags = [] if (not raw_tags or raw_tags == "[]") else json.loads(raw_tags)
                if not isinstance(tags, list):
                    tags = []
            except (ValueError, TypeError):
                tags = []
            items.append(
                {
                    "bvid": r["bvid"],
                    "uid": r["uid"],
                    "aid": int(r["aid"] or 0),
                    "title": r["title"],
                    "pic": r["pic"],
                    "pubdate": int(r["pubdate"] or 0),
                    "duration": int(r["duration"] or 0),
                    "play_count": int(r["play_count"] or 0),
                    "like_count": int(r["like_count"] or 0),
                    "coin_count": int(r["coin_count"] or 0),
                    "reply_count": int(r["reply_count"] or 0),
                    "tags": tags,
                    "tags_synced_at": r["tags_synced_at"],
                    "stats_synced_at": r["stats_synced_at"],
                }
            )
        return items

    def get_earnings_frozen_snapshot(
        self, uid: str, period_id: str
    ) -> Optional[dict[str, Any]]:
        """Return stored frozen earnings payload for a completed period, if any."""
        with self.read_connection() as conn:
            row = conn.execute(
                """
                SELECT payload_json, frozen_at
                FROM earnings_frozen_snapshots
                WHERE uid = ? AND period_id = ?
                """,
                (uid, period_id),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        if isinstance(payload.get("period"), dict):
            payload["period"]["frozen"] = True
            payload["period"]["frozen_at"] = row["frozen_at"]
        return payload

    def save_earnings_frozen_snapshot(
        self,
        uid: str,
        period_id: str,
        payload: dict[str, Any],
        *,
        overwrite: bool = False,
    ) -> str:
        """Persist a frozen earnings snapshot for an ended period."""
        frozen_at = datetime.now(timezone.utc).astimezone().isoformat()
        stored = dict(payload)
        if isinstance(stored.get("period"), dict):
            stored["period"] = {
                **stored["period"],
                "frozen": True,
                "frozen_at": frozen_at,
            }
        raw_json = json.dumps(stored, ensure_ascii=False)
        actual_frozen_at = frozen_at
        with self.connection(_scoped=True) as conn:
            if overwrite:
                conn.execute(
                    """
                    INSERT INTO earnings_frozen_snapshots (uid, period_id, payload_json, frozen_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(uid, period_id) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        frozen_at = excluded.frozen_at
                    """,
                    (uid, period_id, raw_json, frozen_at),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO earnings_frozen_snapshots (uid, period_id, payload_json, frozen_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(uid, period_id) DO NOTHING
                    """,
                    (uid, period_id, raw_json, frozen_at),
                )
                if cur.rowcount == 0:
                    row = conn.execute(
                        """
                        SELECT frozen_at
                        FROM earnings_frozen_snapshots
                        WHERE uid = ? AND period_id = ?
                        """,
                        (uid, period_id),
                    ).fetchone()
                    if row is not None and row["frozen_at"]:
                        actual_frozen_at = str(row["frozen_at"])
        self._mark_uid_dirty(uid)
        return actual_frozen_at

    def get_crawl_videos(self, uid: str) -> list[dict[str, Any]]:
        """Fetch minimal video scheduling/polling fields without parsing cids_json or resolving UI zone metadata."""
        return self._query_crawl_videos(uid)

    def get_fast_pulse_videos(
        self, uid: str, *, now_ts: float, new_pub_window_sec: int
    ) -> list[dict[str, Any]]:
        """Only materialize T0 candidates; online and stats have independent due/backoff rules."""
        return self._query_crawl_videos(uid, fast_window=(now_ts - new_pub_window_sec, now_ts))

    def _query_crawl_videos(
        self, uid: str, *, fast_window: Optional[tuple[float, float]] = None
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT bvid, pubdate, play_count, like_count, coin_count, reply_count,
                   tags_synced_at, tid, tid_v2, zone_synced, stats_synced_at, stats_play_count,
                   stats_backoff_until_ts, online_backoff_until_ts, cids_json,
                   last_online_count, last_checked_at, hot_until_ts, fast_until_ts,
                   zero_online_streak, play_rate_per_hour
            FROM videos
            WHERE uid = ?
        """
        params: tuple[Any, ...] = (uid,)
        if fast_window is not None:
            # Match classify_video_tier's T0 branch, including the strict sticky-time boundary.
            min_pubdate, now_ts = fast_window
            sql += """
                AND ((pubdate > 0 AND pubdate >= ?) OR last_online_count >= ?
                     OR play_rate_per_hour >= ? OR fast_until_ts > ?)
            """
            params += (min_pubdate, FAST_ONLINE_THRESHOLD, FAST_PLAY_RATE_THRESHOLD, now_ts)
        with self.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "bvid": r["bvid"],
                "pubdate": r["pubdate"],
                "play_count": r["play_count"],
                "like_count": r["like_count"],
                "coin_count": r["coin_count"],
                "reply_count": int(r["reply_count"] or 0),
                "tags_synced_at": r["tags_synced_at"],
                "tid": int(r["tid"] or 0),
                "tid_v2": int(r["tid_v2"] or 0),
                "zone_synced": int(r["zone_synced"] if r["zone_synced"] is not None else 1),
                "stats_synced_at": r["stats_synced_at"],
                "stats_play_count": r["stats_play_count"],
                "stats_backoff_until_ts": int(r["stats_backoff_until_ts"] or 0),
                "online_backoff_until_ts": int(r["online_backoff_until_ts"] or 0),
                "cids_json": r["cids_json"] or "[]",
                "last_online_count": r["last_online_count"],
                "last_checked_at": r["last_checked_at"],
                "hot_until_ts": int(r["hot_until_ts"] or 0),
                "fast_until_ts": int(r["fast_until_ts"] or 0),
                "zero_online_streak": int(r["zero_online_streak"] or 0),
                "play_rate_per_hour": float(r["play_rate_per_hour"] or 0.0),
            }
            for r in rows
        ]

    def get_dashboard_videos(
        self,
        uid: str,
        *,
        top_limit: Optional[int] = None,
        now_ts: Optional[int] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Fetch lightweight dashboard video rows from in-memory cache with optional dual-board top-N cap."""
        effective_now_ts = int(now_ts if now_ts is not None else time.time())
        raw_items, online_play_order, pubdate_online_order, online_pubdate_order = (
            self._get_uid_videos_cached(uid)
        )
        total_videos = len(raw_items)
        if top_limit is not None:
            if top_limit <= 0 or total_videos == 0:
                return ([], total_videos)
            seen_idxs: set[int] = set()
            selected_idxs: list[int] = []
            for idx in (*online_play_order[:top_limit], *pubdate_online_order[:top_limit]):
                if idx not in seen_idxs:
                    seen_idxs.add(idx)
                    selected_idxs.append(idx)
        else:
            selected_idxs = online_pubdate_order

        items: list[dict[str, Any]] = []
        for idx in selected_idxs:
            r = raw_items[idx]
            display_7d, status_7d = _resolve_video_play_count_7d_view(
                pubdate=r["pubdate"],
                play_count=r["play_count"],
                stored_play_7d=r["_stored_play_7d"],
                stored_play_7d_ts=r["_stored_play_7d_ts"],
                stored_locked=r["_stored_play_7d_locked"],
                now_ts=effective_now_ts,
            )
            items.append(
                {
                    "bvid": r["bvid"],
                    "uid": r["uid"],
                    "aid": r["aid"],
                    "title": r["title"],
                    "pic": r["pic"],
                    "pubdate": r["pubdate"],
                    "duration": r["duration"],
                    "play_count": r["play_count"],
                    "play_count_7d": display_7d,
                    "play_count_7d_status": status_7d,
                    "like_count": r["like_count"],
                    "coin_count": r["coin_count"],
                    "tid": r["tid"],
                    "tid_v2": r["tid_v2"],
                    "zone_primary": r["zone_primary"],
                    "zone_sub": r["zone_sub"],
                    "zone_version": r["zone_version"],
                    "stats_synced_at": r["stats_synced_at"],
                    "cid_count": r["cid_count"],
                    "last_online_count": r["last_online_count"],
                    "last_online_raw": r["last_online_raw"],
                    "last_checked_at": r["last_checked_at"],
                }
            )
        return (items, total_videos)

    def update_video_cids(self, bvid: str, cids: list[dict[str, Any]]) -> None:
        now = datetime.now(timezone.utc).astimezone().isoformat()
        new_cids_json = json.dumps(cids, ensure_ascii=False)
        uid_val: Optional[str] = None
        with self.connection(_scoped=True) as conn:
            row = conn.execute(
                "SELECT uid, cids_json FROM videos WHERE bvid = ?", (bvid,)
            ).fetchone()
            old_cids_json = ""
            if row is not None:
                if row["uid"]:
                    uid_val = str(row["uid"]).strip()
                old_cids_json = str(row["cids_json"] or "")
            cids_changed = old_cids_json != new_cids_json
            if cids_changed:
                conn.execute(
                    """
                    UPDATE videos
                    SET cids_json = ?,
                        online_backoff_until_ts = 0,
                        updated_at = ?
                    WHERE bvid = ?
                    """,
                    (new_cids_json, now, bvid),
                )
            else:
                conn.execute(
                    "UPDATE videos SET cids_json = ?, updated_at = ? WHERE bvid = ?",
                    (new_cids_json, now, bvid),
                )
        self._mark_uid_dirty(uid_val, bvids=[bvid])

    @staticmethod
    def _resolve_video_snapshot_rows(
        conn: sqlite3.Connection,
        video_online_items: list[dict[str, Any]],
    ) -> tuple[dict[str, int], dict[str, Optional[int]]]:
        """Batch-fetch fallback play_count and like_count for snapshot items missing them."""
        missing_bvids = list(
            dict.fromkeys(
                item["bvid"]
                for item in video_online_items
                if item.get("play_count") is None or "like_count" not in item
            )
        )
        fallback_plays: dict[str, int] = {}
        fallback_likes: dict[str, Optional[int]] = {}
        for i in range(0, len(missing_bvids), _SQLITE_CHUNK_SIZE):
            chunk = missing_bvids[i : i + _SQLITE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            v_rows = conn.execute(
                f"SELECT bvid, play_count, like_count, stats_synced_at FROM videos WHERE bvid IN ({placeholders})",
                chunk,
            ).fetchall()
            for v_row in v_rows:
                bvid_key = v_row["bvid"]
                if v_row["play_count"] is not None:
                    fallback_plays[bvid_key] = int(v_row["play_count"])
                raw_like = v_row["like_count"]
                has_like_stat = bool(v_row["stats_synced_at"]) or (
                    raw_like is not None and int(raw_like) > 0
                )
                fallback_likes[bvid_key] = (
                    int(raw_like) if (has_like_stat and raw_like is not None) else None
                )
        return fallback_plays, fallback_likes

    @staticmethod
    def _apply_video_online_updates(
        conn: sqlite3.Connection,
        video_online_items: list[dict[str, Any]],
        collected_iso: str,
        collected_ts: int,
    ) -> None:
        """Update videos table online state, zero_online_streak, hot_until_ts, and fast_until_ts."""
        hot_until_ts = collected_ts + HOT_STICKY_SECONDS
        fast_until_ts = collected_ts + FAST_STICKY_SECONDS
        unique_bvids = list(dict.fromkeys(item["bvid"] for item in video_online_items))
        existing_checked_ts: dict[str, Optional[int]] = {}
        for i in range(0, len(unique_bvids), _SQLITE_CHUNK_SIZE):
            chunk = unique_bvids[i : i + _SQLITE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT bvid, last_checked_at FROM videos WHERE bvid IN ({placeholders})",
                chunk,
            ).fetchall():
                existing_checked_ts[row["bvid"]] = _parse_iso_epoch(row["last_checked_at"])

        video_updates: list[tuple[Any, ...]] = []
        for item in video_online_items:
            bvid = item["bvid"]
            prev_ts = existing_checked_ts.get(bvid)
            if prev_ts is not None and collected_ts < prev_ts:
                continue
            online_count = max(0, int(item["online_count"]))
            online_raw = item.get("online_raw", "")
            existing_checked_ts[bvid] = collected_ts
            video_updates.append(
                (
                    online_count,
                    online_raw,
                    collected_iso,
                    online_count,
                    online_count,
                    hot_until_ts,
                    online_count,
                    FAST_ONLINE_THRESHOLD,
                    fast_until_ts,
                    bvid,
                )
            )
        if not video_updates:
            return
        conn.executemany(
            """
            UPDATE videos
            SET last_online_count = ?,
                last_online_raw = ?,
                last_checked_at = ?,
                zero_online_streak = CASE
                    WHEN ? > 0 THEN 0
                    ELSE MIN(zero_online_streak + 1, 10000)
                END,
                hot_until_ts = CASE
                    WHEN ? > 0 THEN MAX(hot_until_ts, ?)
                    ELSE hot_until_ts
                END,
                fast_until_ts = CASE
                    WHEN ? >= ? THEN MAX(fast_until_ts, ?)
                    ELSE fast_until_ts
                END,
                online_backoff_until_ts = 0
            WHERE bvid = ?
            """,
            video_updates,
        )

    def insert_snapshot(
        self,
        uid: str,
        follower_count: Optional[int],
        following_count: Optional[int],
        online_viewers_total: Optional[int],
        video_count: int,
        videos_succeeded: int,
        extra_metrics: dict[str, Any],
        status: str,
        error_message: Optional[str],
        duration_ms: int,
        video_online_items: list[dict[str, Any]],
        collected_at: Optional[datetime] = None,
    ) -> int:
        dt = collected_at or datetime.now(timezone.utc).astimezone()
        collected_iso = dt.isoformat()
        collected_ts = int(dt.timestamp())
        item_bvids = [item["bvid"] for item in video_online_items]
        stale_profile_bvids: list[str] = []

        with self.connection(_scoped=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO account_snapshots (
                    uid, collected_at, collected_at_ts, follower_count, following_count,
                    online_viewers_total, video_count, videos_succeeded,
                    extra_metrics, status, error_message, duration_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    collected_iso,
                    collected_ts,
                    follower_count,
                    following_count,
                    online_viewers_total,
                    video_count,
                    videos_succeeded,
                    json.dumps(extra_metrics, ensure_ascii=False),
                    status,
                    error_message,
                    duration_ms,
                ),
            )
            snapshot_id = int(cur.lastrowid)
            recorded_start = self._record_monitoring_started_ts(conn, uid, collected_ts, collected_iso)

            if video_online_items:
                fallback_plays, fallback_likes = self._resolve_video_snapshot_rows(
                    conn, video_online_items
                )
                snapshot_rows: list[
                    tuple[int, str, int, int, str, Optional[int], Optional[int]]
                ] = []
                for item in video_online_items:
                    bvid = item["bvid"]
                    online_count = max(0, int(item["online_count"]))
                    online_raw = item.get("online_raw", "")
                    raw_play_count = item.get("play_count")
                    play_count_val = (
                        fallback_plays.get(bvid)
                        if raw_play_count is None
                        else int(raw_play_count)
                    )
                    if "like_count" in item:
                        raw_like_count = item["like_count"]
                        like_count_val = (
                            None if raw_like_count is None else int(raw_like_count)
                        )
                    else:
                        like_count_val = fallback_likes.get(bvid)
                    snapshot_rows.append(
                        (
                            snapshot_id,
                            bvid,
                            collected_ts,
                            online_count,
                            online_raw,
                            play_count_val,
                            like_count_val,
                        )
                    )

                conn.executemany(
                    """
                    INSERT INTO video_online_snapshots (
                        snapshot_id, bvid, collected_at_ts, online_count, online_raw, play_count, like_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    snapshot_rows,
                )
                self._apply_video_online_updates(
                    conn, video_online_items, collected_iso, collected_ts
                )
                stale_profile_bvids = self._invalidate_launch_profiles_in_window(
                    conn, item_bvids, collected_ts
                )
        if stale_profile_bvids:
            self._evict_launch_profiles(stale_profile_bvids)
        if item_bvids:
            self._evict_launch_profiles_in_window(item_bvids, collected_ts)
        pre_snap_ver = self.get_uid_snap_version(uid)
        self._mark_uid_dirty(
            uid,
            bvids=item_bvids,
            accounts=True,
            snapshots=True,
            videos=bool(item_bvids),
            settings=recorded_start,
        )
        post_snap_ver = self.get_uid_snap_version(uid)
        clean_uid = str(uid or "").strip()
        if clean_uid:
            new_snap_dict = {
                "id": snapshot_id,
                "uid": clean_uid,
                "collected_at": collected_iso,
                "collected_at_ts": collected_ts,
                "follower_count": follower_count,
                "following_count": following_count,
                "online_viewers_total": online_viewers_total,
                "video_count": video_count,
                "videos_succeeded": videos_succeeded,
                "extra_metrics": dict(extra_metrics) if isinstance(extra_metrics, dict) else {},
                "status": status,
                "error_message": error_message,
                "duration_ms": duration_ms,
            }
            with self._hot_cache_lock:
                series = self._uid_snap_series_cache.get(clean_uid)
                if series is not None and series.ver == pre_snap_ver:
                    if series.since_ts is not None and collected_ts < series.since_ts:
                        # An older backfill can still change the latest pair of
                        # an inactive account with no samples in this window.
                        self._uid_snap_series_cache.pop(clean_uid, None)
                    elif not series.ts_arr or (
                        collected_ts > series.ts_arr[-1]
                        or (collected_ts == series.ts_arr[-1] and snapshot_id > series.id_arr[-1])
                    ):
                        series.ts_arr.append(collected_ts)
                        series.id_arr.append(snapshot_id)
                        series.fc_arr.append(
                            _NONE_I64 if follower_count is None else int(follower_count)
                        )
                        series.ov_arr.append(
                            _NONE_I64 if online_viewers_total is None else int(online_viewers_total)
                        )
                        series.iso_list.append(collected_iso)
                        series.latest_two = (new_snap_dict, series.latest_two[0])
                        series.ver = post_snap_ver
                        self._uid_snap_series_cache.move_to_end(clean_uid)
                    else:
                        self._uid_snap_series_cache.pop(clean_uid, None)
        return snapshot_id

    def insert_video_pulse(
        self,
        uid: str,
        video_online_items: list[dict[str, Any]],
        collected_at: Optional[datetime] = None,
    ) -> int:
        """Persist high-frequency video-only pulse samples without creating an account_snapshot."""
        if not video_online_items:
            return 0
        dt = collected_at or datetime.now(timezone.utc).astimezone()
        collected_iso = dt.isoformat()
        collected_ts = int(dt.timestamp())
        item_bvids = [item["bvid"] for item in video_online_items]
        stale_profile_bvids: list[str] = []

        with self.connection(_scoped=True) as conn:
            fallback_plays, fallback_likes = self._resolve_video_snapshot_rows(
                conn, video_online_items
            )
            pulse_rows: list[
                tuple[str, str, str, int, int, str, Optional[int], Optional[int]]
            ] = []
            for item in video_online_items:
                bvid = item["bvid"]
                online_count = max(0, int(item["online_count"]))
                online_raw = item.get("online_raw", "")
                raw_play_count = item.get("play_count")
                play_count_val = (
                    fallback_plays.get(bvid)
                    if raw_play_count is None
                    else int(raw_play_count)
                )
                if "like_count" in item:
                    raw_like_count = item["like_count"]
                    like_count_val = (
                        None if raw_like_count is None else int(raw_like_count)
                    )
                else:
                    like_count_val = fallback_likes.get(bvid)
                pulse_rows.append(
                    (
                        uid,
                        bvid,
                        collected_iso,
                        collected_ts,
                        online_count,
                        online_raw,
                        play_count_val,
                        like_count_val,
                    )
                )

            conn.executemany(
                """
                INSERT INTO video_pulse_snapshots (
                    uid, bvid, collected_at, collected_at_ts, online_count,
                    online_raw, play_count, like_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                pulse_rows,
            )
            self._apply_video_online_updates(
                conn, video_online_items, collected_iso, collected_ts
            )
            stale_profile_bvids = self._invalidate_launch_profiles_in_window(
                conn, item_bvids, collected_ts
            )
        if stale_profile_bvids:
            self._evict_launch_profiles(stale_profile_bvids)
        self._evict_launch_profiles_in_window(item_bvids, collected_ts)
        self._mark_uid_dirty(
            uid,
            bvids=item_bvids,
            accounts=True,
            snapshots=False,
            videos=True,
        )
        return len(pulse_rows)

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        raw_extra = row["extra_metrics"]
        try:
            extra_metrics = json.loads(raw_extra) if raw_extra else {}
            if not isinstance(extra_metrics, dict):
                extra_metrics = {}
        except (ValueError, TypeError):
            extra_metrics = {}
        return {
            "id": row["id"],
            "uid": row["uid"],
            "collected_at": row["collected_at"],
            "collected_at_ts": row["collected_at_ts"],
            "follower_count": row["follower_count"],
            "following_count": row["following_count"],
            "online_viewers_total": row["online_viewers_total"],
            "video_count": row["video_count"],
            "videos_succeeded": row["videos_succeeded"],
            "extra_metrics": extra_metrics,
            "status": row["status"],
            "error_message": row["error_message"],
            "duration_ms": row["duration_ms"],
        }

    def get_snapshots(
        self, uid: str, since_hours: Optional[int] = 24, limit: int = 1000
    ) -> list[dict[str, Any]]:
        params: list[Any] = [uid]
        where = "WHERE uid = ?"
        if since_hours is not None and since_hours > 0:
            cutoff = int(time.time()) - since_hours * 3600
            where += " AND collected_at_ts >= ?"
            params.append(cutoff)
        params.append(limit)

        with self.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM account_snapshots
                {where}
                ORDER BY collected_at_ts DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        # Return chronologically ascending for charting
        return [self._row_to_snapshot(r) for r in reversed(rows)]

    @staticmethod
    def _trim_downsampled_indices(
        selected: set[int],
        mandatory: set[int],
        secondary: set[int],
        max_points: int,
        tail_start: int,
    ) -> list[int]:
        """Trim non-essential indices so len(result) <= max_points while always preserving mandatory indices."""
        ordered = sorted(selected)
        if len(ordered) <= max_points:
            return ordered

        essential = mandatory | secondary
        removable_head = [idx for idx in ordered if idx not in essential and idx < tail_start]
        removable_tail = [idx for idx in ordered if idx not in essential and idx >= tail_start]
        removable_secondary = [idx for idx in ordered if idx in secondary and idx not in mandatory]

        to_drop: set[int] = set()
        for bucket in (removable_head, removable_tail, removable_secondary):
            excess = len(ordered) - len(to_drop) - max_points
            if excess <= 0:
                break
            if not bucket:
                continue
            if excess >= len(bucket):
                to_drop.update(bucket)
            else:
                step = len(bucket) / excess
                for k in range(excess):
                    pos = min(len(bucket) - 1, int(k * step))
                    while pos < len(bucket) and bucket[pos] in to_drop:
                        pos += 1
                    if pos < len(bucket):
                        to_drop.add(bucket[pos])

        return [idx for idx in ordered if idx not in to_drop]

    @classmethod
    def _downsample_account_snapshots(
        cls, rows: list[dict[str, Any]], max_points: int = 480
    ) -> list[dict[str, Any]]:
        """Downsample overview chart snapshots chronologically while preserving endpoints, extrema, and live tail."""
        total = len(rows)
        if total <= max_points or max_points < 8:
            return rows

        tail_keep = min(48, total // 5, max(2, max_points // 4))
        head_count = total - tail_keep
        target_head = max(4, max_points - tail_keep - 10)
        stride = head_count / target_head

        mandatory: set[int] = {0, total - 1}
        secondary: set[int] = set()
        first_f_idx: Optional[int] = None
        last_f_idx: Optional[int] = None
        min_f_idx: Optional[int] = None
        max_f_idx: Optional[int] = None
        min_f = float("inf")
        max_f = float("-inf")

        first_o_idx: Optional[int] = None
        last_o_idx: Optional[int] = None
        min_o_idx: Optional[int] = None
        max_o_idx: Optional[int] = None
        min_o = float("inf")
        max_o = float("-inf")

        for i, row in enumerate(rows):
            f_raw = row.get("follower_count")
            if f_raw is not None:
                f_val = int(f_raw)
                if first_f_idx is None:
                    first_f_idx = i
                last_f_idx = i
                if f_val < min_f:
                    min_f = f_val
                    min_f_idx = i
                if f_val > max_f:
                    max_f = f_val
                    max_f_idx = i

            o_raw = row.get("online_viewers_total")
            if o_raw is not None:
                o_val = int(o_raw)
                if first_o_idx is None:
                    first_o_idx = i
                last_o_idx = i
                if o_val < min_o:
                    min_o = o_val
                    min_o_idx = i
                if o_val > max_o:
                    max_o = o_val
                    max_o_idx = i

        for idx in (min_f_idx, max_f_idx, min_o_idx, max_o_idx):
            if idx is not None:
                mandatory.add(idx)
        for idx in (first_f_idx, last_f_idx, first_o_idx, last_o_idx):
            if idx is not None:
                secondary.add(idx)

        must_keep: set[int] = set(mandatory) | set(secondary)
        for k in range(target_head):
            must_keep.add(min(head_count - 1, round(k * stride)))
        for i in range(max(0, head_count), total):
            must_keep.add(i)

        kept = cls._trim_downsampled_indices(must_keep, mandatory, secondary, max_points, head_count)
        return [rows[idx] for idx in kept]

    @classmethod
    def _downsample_account_snapshots_from_series(
        cls,
        series: _UidSnapSeries,
        start_idx: int,
        end_idx: int,
        max_points: Optional[int] = 480,
    ) -> list[dict[str, Any]]:
        """Build (and optionally downsample) chart snapshot dicts directly from compact arrays."""
        total = end_idx - start_idx
        if total <= 0:
            return []
        ts_arr = series.ts_arr
        fc_arr = series.fc_arr
        ov_arr = series.ov_arr
        iso_list = series.iso_list
        none_i64 = _NONE_I64

        if max_points is None or max_points <= 0 or total <= max_points or max_points < 8:
            return [
                {
                    "collected_at": iso_list[idx],
                    "collected_at_ts": ts_arr[idx],
                    "follower_count": None if fc_arr[idx] == none_i64 else fc_arr[idx],
                    "online_viewers_total": None if ov_arr[idx] == none_i64 else ov_arr[idx],
                }
                for idx in range(start_idx, end_idx)
            ]

        tail_keep = min(48, total // 5, max(2, max_points // 4))
        head_count = total - tail_keep
        target_head = max(4, max_points - tail_keep - 10)
        stride = head_count / target_head

        mandatory: set[int] = {0, total - 1}
        secondary: set[int] = set()
        first_f_idx: Optional[int] = None
        last_f_idx: Optional[int] = None
        min_f_idx: Optional[int] = None
        max_f_idx: Optional[int] = None
        min_f = float("inf")
        max_f = float("-inf")

        first_o_idx: Optional[int] = None
        last_o_idx: Optional[int] = None
        min_o_idx: Optional[int] = None
        max_o_idx: Optional[int] = None
        min_o = float("inf")
        max_o = float("-inf")

        for i in range(total):
            abs_i = start_idx + i
            f_val = fc_arr[abs_i]
            if f_val != none_i64:
                if first_f_idx is None:
                    first_f_idx = i
                last_f_idx = i
                if f_val < min_f:
                    min_f = f_val
                    min_f_idx = i
                if f_val > max_f:
                    max_f = f_val
                    max_f_idx = i

            o_val = ov_arr[abs_i]
            if o_val != none_i64:
                if first_o_idx is None:
                    first_o_idx = i
                last_o_idx = i
                if o_val < min_o:
                    min_o = o_val
                    min_o_idx = i
                if o_val > max_o:
                    max_o = o_val
                    max_o_idx = i

        for idx in (min_f_idx, max_f_idx, min_o_idx, max_o_idx):
            if idx is not None:
                mandatory.add(idx)
        for idx in (first_f_idx, last_f_idx, first_o_idx, last_o_idx):
            if idx is not None:
                secondary.add(idx)

        must_keep: set[int] = set(mandatory) | set(secondary)
        for k in range(target_head):
            must_keep.add(min(head_count - 1, round(k * stride)))
        for i in range(max(0, head_count), total):
            must_keep.add(i)

        kept = cls._trim_downsampled_indices(must_keep, mandatory, secondary, max_points, head_count)
        return [
            {
                "collected_at": iso_list[start_idx + rel_i],
                "collected_at_ts": ts_arr[start_idx + rel_i],
                "follower_count": (
                    None if fc_arr[start_idx + rel_i] == none_i64 else fc_arr[start_idx + rel_i]
                ),
                "online_viewers_total": (
                    None if ov_arr[start_idx + rel_i] == none_i64 else ov_arr[start_idx + rel_i]
                ),
            }
            for rel_i in kept
        ]

    def get_chart_snapshots(
        self,
        uid: str,
        since_hours: Optional[int] = 24,
        limit: int = 50000,
        max_points: Optional[int] = 480,
    ) -> tuple[list[dict[str, Any]], bool, int]:
        """Fetch lightweight chart-only snapshot points from in-memory series with downsampling."""
        cutoff = (
            int(time.time()) - since_hours * 3600
            if since_hours is not None and since_hours > 0 else None
        )
        series = self._get_uid_snap_series(uid, since_ts=cutoff)
        end_idx = len(series.ts_arr)
        if end_idx == 0:
            return ([], False, 0)

        start_idx = bisect.bisect_left(series.ts_arr, cutoff) if cutoff is not None else 0

        if end_idx - start_idx > limit:
            start_idx = end_idx - limit
            truncated = True
        else:
            truncated = (end_idx - start_idx) >= limit

        total_in_window = end_idx - start_idx
        items = self._downsample_account_snapshots_from_series(
            series, start_idx, end_idx, max_points=max_points
        )
        downsampled = len(items) < total_in_window or truncated
        return (items, downsampled, total_in_window)

    def get_multi_window_chart_snapshots(
        self,
        uid: str,
        hours_list: list[int],
        *,
        limit: int = 50000,
        max_points: Optional[int] = 480,
    ) -> dict[str, dict[str, Any]]:
        """Fetch multiple chart time-windows in one in-memory pass."""
        clean_hours = sorted({max(0, int(h)) for h in hours_list})
        if not clean_hours:
            return {}

        series = self._get_uid_snap_series(uid)
        end_idx = len(series.ts_arr)
        now_ts = int(time.time())
        root_start = max(0, end_idx - limit)
        truncated_root = (end_idx - root_start) >= limit
        oldest_ts = series.ts_arr[root_start] if end_idx > root_start else 0
        max_window = max(clean_hours)

        result: dict[str, dict[str, Any]] = {}
        for h in clean_hours:
            if h == 0:
                start_idx = root_start
                window_truncated = truncated_root
            else:
                cutoff = now_ts - h * 3600
                start_idx = bisect.bisect_left(series.ts_arr, cutoff, root_start, end_idx)
                window_truncated = truncated_root and (
                    h == max_window or (end_idx > root_start and oldest_ts >= cutoff)
                )

            total_in_window = end_idx - start_idx
            snaps = self._downsample_account_snapshots_from_series(
                series, start_idx, end_idx, max_points=max_points
            )
            downsampled = len(snaps) < total_in_window or window_truncated
            result[str(h)] = {
                "hours": h,
                "snapshots": snaps,
                "downsampled": downsampled,
                "total_in_window": total_in_window,
            }
        return result

    def get_recent_snapshots(self, uid: str, limit: int = 30) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM account_snapshots
                WHERE uid = ?
                ORDER BY collected_at_ts DESC, id DESC
                LIMIT ?
                """,
                (uid, limit),
            ).fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    def get_latest_two_snapshots(self, uid: str) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return None, None
        series = self._cached_snap_series(clean_uid, self.get_uid_snap_version(clean_uid))
        if series is not None:
            l0, l1 = series.latest_two
            return (dict(l0) if l0 is not None else None, dict(l1) if l1 is not None else None)
        # A status or post-crawl SSE update should never load months of history
        # for an account whose chart isn't already resident.
        latest = self.get_recent_snapshots(clean_uid, limit=2)
        return (latest[0] if latest else None, latest[1] if len(latest) > 1 else None)

    def count_snapshots(self, uid: str) -> int:
        return len(self._get_uid_snap_series(uid).ts_arr)

    @staticmethod
    def _compute_day_follower_change(
        day_counts: list[int], prev_day_counts: list[int]
    ) -> Optional[int]:
        """Compute net follower change for one calendar day using prior day close as baseline when available."""
        if not day_counts:
            return None
        end_count = day_counts[-1]
        if prev_day_counts:
            return end_count - prev_day_counts[-1]
        if len(day_counts) >= 2:
            return end_count - day_counts[0]
        return None

    @staticmethod
    def _compute_yesterday_same_time_change(
        yesterday_points: list[tuple[int, int]],
        today_points: list[tuple[int, int]],
        day_before_counts: list[int],
        tolerance_sec: int = 3600,
    ) -> tuple[Optional[int], str]:
        """Compute yesterday's cumulative follower change up to today's latest snapshot time of day."""
        if not yesterday_points or not today_points:
            return None, ""
        target_ts = today_points[-1][0] - 86400
        best_idx = -1
        best_dist = tolerance_sec + 1
        for idx, (ts, _count) in enumerate(yesterday_points):
            dist = abs(ts - target_ts)
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        if best_idx < 0 or best_dist > tolerance_sec:
            return None, ""

        matched_ts, matched_count = yesterday_points[best_idx]
        if day_before_counts:
            baseline = day_before_counts[-1]
        elif best_idx > 0:
            baseline = yesterday_points[0][1]
        else:
            return None, ""

        matched_time_str = datetime.fromtimestamp(matched_ts, tz=timezone.utc).astimezone(
            BJT_TZ
        ).strftime("%H:%M")
        return matched_count - baseline, matched_time_str

    def get_follower_daily_changes(
        self, uid: str, now_ts: Optional[int] = None
    ) -> dict[str, Any]:
        """Return yesterday and today follower count changes by Beijing Time (UTC+8) natural days."""
        now_dt = (
            datetime.fromtimestamp(now_ts, tz=timezone.utc)
            if now_ts is not None
            else datetime.now(timezone.utc)
        ).astimezone(BJT_TZ)
        today_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_start = today_start - timedelta(days=1)
        day_before_start = today_start - timedelta(days=2)
        tomorrow_start = today_start + timedelta(days=1)

        yesterday_date = yesterday_start.strftime("%Y-%m-%d")
        today_date = today_start.strftime("%Y-%m-%d")
        if not uid:
            return {
                "yesterday": None,
                "yesterday_same_time": None,
                "yesterday_same_time_at": "",
                "today": None,
                "yesterday_date": yesterday_date,
                "today_date": today_date,
                "timezone": "Asia/Shanghai",
            }

        now_epoch = int(now_ts) if now_ts is not None else int(now_dt.timestamp())
        t_day_before = int(day_before_start.timestamp())
        t_yesterday = int(yesterday_start.timestamp())
        t_today = int(today_start.timestamp())
        t_tomorrow = int(tomorrow_start.timestamp())
        t_today_end = min(t_tomorrow, now_epoch + 1)
        tolerance_sec = 3600

        series = self._get_uid_snap_series(uid, since_ts=t_day_before)
        ts_arr = series.ts_arr
        id_arr = series.id_arr
        fc_arr = series.fc_arr
        none_i64 = _NONE_I64

        def _fetch_edge(
            start_ts: int, end_ts: int, *, latest: bool
        ) -> Optional[tuple[int, int, int]]:
            lo = bisect.bisect_left(ts_arr, start_ts)
            hi = bisect.bisect_left(ts_arr, end_ts)
            if lo >= hi:
                return None
            if latest:
                for idx in range(hi - 1, lo - 1, -1):
                    fc = fc_arr[idx]
                    if fc != none_i64:
                        return (id_arr[idx], ts_arr[idx], fc)
            else:
                for idx in range(lo, hi):
                    fc = fc_arr[idx]
                    if fc != none_i64:
                        return (id_arr[idx], ts_arr[idx], fc)
            return None

        day_before_last = _fetch_edge(t_day_before, t_yesterday, latest=True)
        yesterday_last = _fetch_edge(t_yesterday, t_today, latest=True)
        yesterday_first = (
            _fetch_edge(t_yesterday, t_today, latest=False)
            if (yesterday_last is not None and day_before_last is None)
            else None
        )
        today_last = _fetch_edge(t_today, t_today_end, latest=True)
        today_first = (
            _fetch_edge(t_today, t_today_end, latest=False)
            if (today_last is not None and yesterday_last is None)
            else None
        )

        yesterday_same_time: Optional[int] = None
        yesterday_same_time_at = ""
        if yesterday_last is not None and today_last is not None:
            target_ts = today_last[1] - 86400
            win_lo = max(t_yesterday, target_ts - tolerance_sec)
            win_hi = min(t_today - 1, target_ts + tolerance_sec)
            if win_lo <= win_hi:
                before_row: Optional[tuple[int, int, int]] = None
                if target_ts >= win_lo:
                    b_end = min(win_hi, target_ts)
                    lo = bisect.bisect_left(ts_arr, win_lo)
                    hi = bisect.bisect_right(ts_arr, b_end)
                    b_idx = -1
                    for idx in range(hi - 1, lo - 1, -1):
                        if fc_arr[idx] != none_i64:
                            b_idx = idx
                            break
                    if b_idx >= 0:
                        b_ts = ts_arr[b_idx]
                        # Among rows at the exact same timestamp b_ts, pick smallest id (ORDER BY id ASC)
                        best_idx = b_idx
                        k = b_idx - 1
                        while k >= lo and ts_arr[k] == b_ts:
                            if fc_arr[k] != none_i64:
                                best_idx = k
                            k -= 1
                        before_row = (id_arr[best_idx], ts_arr[best_idx], fc_arr[best_idx])

                after_row: Optional[tuple[int, int, int]] = None
                if target_ts <= win_hi:
                    a_start = max(win_lo, target_ts)
                    lo = bisect.bisect_left(ts_arr, a_start)
                    hi = bisect.bisect_right(ts_arr, win_hi)
                    for idx in range(lo, hi):
                        if fc_arr[idx] != none_i64:
                            after_row = (id_arr[idx], ts_arr[idx], fc_arr[idx])
                            break

                matched_row: Optional[tuple[int, int, int]] = None
                if before_row is not None and after_row is not None:
                    dist_before = abs(before_row[1] - target_ts)
                    dist_after = abs(after_row[1] - target_ts)
                    matched_row = before_row if dist_before <= dist_after else after_row
                else:
                    matched_row = before_row if before_row is not None else after_row

                if matched_row is not None:
                    matched_id, matched_ts, matched_count = matched_row
                    baseline: Optional[int] = None
                    if day_before_last is not None:
                        baseline = day_before_last[2]
                    elif yesterday_first is not None and matched_id != yesterday_first[0]:
                        baseline = yesterday_first[2]
                    if baseline is not None:
                        yesterday_same_time = matched_count - baseline
                        yesterday_same_time_at = datetime.fromtimestamp(
                            matched_ts, tz=timezone.utc
                        ).astimezone(BJT_TZ).strftime("%H:%M")

        yesterday_change: Optional[int] = None
        if yesterday_last is not None:
            y_end = yesterday_last[2]
            if day_before_last is not None:
                yesterday_change = y_end - day_before_last[2]
            elif yesterday_first is not None and yesterday_first[0] != yesterday_last[0]:
                yesterday_change = y_end - yesterday_first[2]

        today_change: Optional[int] = None
        if today_last is not None:
            t_end = today_last[2]
            if yesterday_last is not None:
                today_change = t_end - yesterday_last[2]
            elif today_first is not None and today_first[0] != today_last[0]:
                today_change = t_end - today_first[2]

        return {
            "yesterday": yesterday_change,
            "yesterday_same_time": yesterday_same_time,
            "yesterday_same_time_at": yesterday_same_time_at,
            "today": today_change,
            "yesterday_date": yesterday_date,
            "today_date": today_date,
            "timezone": "Asia/Shanghai",
        }

    @classmethod
    def _downsample_video_history(
        cls, rows: list[dict[str, Any]], max_points: int = 320
    ) -> list[dict[str, Any]]:
        """Downsample video history chronologically while preserving endpoints and extrema."""
        total = len(rows)
        if total <= max_points or max_points < 8:
            return rows

        tail_keep = min(32, total // 4, max(2, max_points // 4))
        head_count = total - tail_keep
        target_head = max(4, max_points - tail_keep - 8)
        stride = head_count / target_head

        mandatory: set[int] = {0, total - 1}
        secondary: set[int] = set()
        min_online_idx = 0
        max_online_idx = 0
        min_online = float("inf")
        max_online = float("-inf")
        first_play_idx: Optional[int] = None
        last_play_idx: Optional[int] = None
        min_play_idx: Optional[int] = None
        max_play_idx: Optional[int] = None
        min_play = float("inf")
        max_play = float("-inf")
        first_like_idx: Optional[int] = None
        last_like_idx: Optional[int] = None
        min_like_idx: Optional[int] = None
        max_like_idx: Optional[int] = None
        min_like = float("inf")
        max_like = float("-inf")

        for i, row in enumerate(rows):
            online = row.get("online_count")
            if online is not None:
                o_val = int(online)
                if o_val < min_online:
                    min_online = o_val
                    min_online_idx = i
                if o_val > max_online:
                    max_online = o_val
                    max_online_idx = i

            play = row.get("play_count")
            if play is not None:
                p_val = int(play)
                if first_play_idx is None:
                    first_play_idx = i
                last_play_idx = i
                if p_val < min_play:
                    min_play = p_val
                    min_play_idx = i
                if p_val > max_play:
                    max_play = p_val
                    max_play_idx = i

            like = row.get("like_count")
            if like is not None:
                l_val = int(like)
                if first_like_idx is None:
                    first_like_idx = i
                last_like_idx = i
                if l_val < min_like:
                    min_like = l_val
                    min_like_idx = i
                if l_val > max_like:
                    max_like = l_val
                    max_like_idx = i

        mandatory.add(min_online_idx)
        mandatory.add(max_online_idx)
        for idx in (min_play_idx, max_play_idx, min_like_idx, max_like_idx):
            if idx is not None:
                mandatory.add(idx)
        for idx in (first_play_idx, last_play_idx, first_like_idx, last_like_idx):
            if idx is not None:
                secondary.add(idx)

        must_keep: set[int] = set(mandatory) | set(secondary)
        for k in range(target_head):
            must_keep.add(min(head_count - 1, round(k * stride)))
        for i in range(max(0, head_count), total):
            must_keep.add(i)

        kept = cls._trim_downsampled_indices(must_keep, mandatory, secondary, max_points, head_count)
        return [rows[idx] for idx in kept]

    @classmethod
    def _downsample_video_history_tuples(
        cls,
        rows: list[tuple[int, int, str, Optional[int], Optional[int]]],
        max_points: int = 320,
    ) -> list[tuple[int, int, str, Optional[int], Optional[int]]]:
        """Downsample chronological tuple rows before dict construction to cut CPU & RAM allocation."""
        total = len(rows)
        if total <= max_points or max_points < 8:
            return rows

        tail_keep = min(32, total // 4, max(2, max_points // 4))
        head_count = total - tail_keep
        target_head = max(4, max_points - tail_keep - 8)
        stride = head_count / target_head

        mandatory: set[int] = {0, total - 1}
        secondary: set[int] = set()
        min_online_idx = 0
        max_online_idx = 0
        min_online = float("inf")
        max_online = float("-inf")
        first_play_idx: Optional[int] = None
        last_play_idx: Optional[int] = None
        min_play_idx: Optional[int] = None
        max_play_idx: Optional[int] = None
        min_play = float("inf")
        max_play = float("-inf")
        first_like_idx: Optional[int] = None
        last_like_idx: Optional[int] = None
        min_like_idx: Optional[int] = None
        max_like_idx: Optional[int] = None
        min_like = float("inf")
        max_like = float("-inf")

        for i, row in enumerate(rows):
            online = row[1]
            if online is not None:
                o_val = int(online)
                if o_val < min_online:
                    min_online = o_val
                    min_online_idx = i
                if o_val > max_online:
                    max_online = o_val
                    max_online_idx = i

            play = row[3]
            if play is not None:
                p_val = int(play)
                if first_play_idx is None:
                    first_play_idx = i
                last_play_idx = i
                if p_val < min_play:
                    min_play = p_val
                    min_play_idx = i
                if p_val > max_play:
                    max_play = p_val
                    max_play_idx = i

            like = row[4]
            if like is not None:
                l_val = int(like)
                if first_like_idx is None:
                    first_like_idx = i
                last_like_idx = i
                if l_val < min_like:
                    min_like = l_val
                    min_like_idx = i
                if l_val > max_like:
                    max_like = l_val
                    max_like_idx = i

        mandatory.add(min_online_idx)
        mandatory.add(max_online_idx)
        for idx in (min_play_idx, max_play_idx, min_like_idx, max_like_idx):
            if idx is not None:
                mandatory.add(idx)
        for idx in (first_play_idx, last_play_idx, first_like_idx, last_like_idx):
            if idx is not None:
                secondary.add(idx)

        must_keep: set[int] = set(mandatory) | set(secondary)
        for k in range(target_head):
            must_keep.add(min(head_count - 1, round(k * stride)))
        for i in range(max(0, head_count), total):
            must_keep.add(i)

        kept = cls._trim_downsampled_indices(must_keep, mandatory, secondary, max_points, head_count)
        return [rows[idx] for idx in kept]

    def get_video_history_with_meta(
        self,
        bvid: str,
        limit: Optional[int] = 100,
        since_hours: Optional[int] = None,
        max_points: Optional[int] = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch merged video history using covering indexes on snapshot and pulse tables."""
        cutoff: Optional[int] = None
        if since_hours is not None and since_hours > 0:
            cutoff = int(time.time()) - since_hours * 3600

        params = (bvid,) if cutoff is None else (bvid, cutoff)
        where = "WHERE bvid = ?" + ("" if cutoff is None else " AND collected_at_ts >= ?")
        # Merge the two covering-index cursors lazily. Read at most limit + 2
        # rows in total, not limit from each source plus a third list of copies.
        # Stable merge gives pulses priority on timestamp ties, as before.
        with self.read_connection() as conn:
            snaps = conn.cursor()
            pulses = conn.cursor()
            snaps.row_factory = pulses.row_factory = None
            try:
                snaps.execute(
                    f"""
                    SELECT COALESCE(collected_at_ts, 0), online_count, online_raw, play_count, like_count
                    FROM video_online_snapshots {where}
                    ORDER BY collected_at_ts DESC, snapshot_id DESC
                    """,
                    params,
                )
                pulses.execute(
                    f"""
                    SELECT collected_at_ts, online_count, online_raw, play_count, like_count
                    FROM video_pulse_snapshots {where}
                    ORDER BY collected_at_ts DESC, id DESC
                    """,
                    params,
                )
                rows = merge(pulses, snaps, key=itemgetter(0), reverse=True)
                merged_desc = list(islice(rows, None if limit is None else max(0, limit)))
            finally:
                snaps.close()
                pulses.close()

        raw_total = len(merged_desc)
        merged_desc.reverse()
        truncated = limit is not None and raw_total >= limit
        if max_points is not None and max_points > 0 and raw_total > max_points:
            retained = self._downsample_video_history_tuples(merged_desc, max_points=max_points)
            downsampled = len(retained) < raw_total or truncated
        else:
            retained = merged_desc
            downsampled = truncated

        # Construct dicts and format ISO timestamps only for the final retained points
        local_tz = datetime.now(timezone.utc).astimezone().tzinfo
        items: list[dict[str, Any]] = [
            {
                "collected_at_ts": row[0],
                "collected_at": (
                    datetime.fromtimestamp(row[0], tz=local_tz).isoformat()
                    if row[0] > 0
                    else ""
                ),
                "online_count": row[1],
                "online_raw": row[2],
                "play_count": row[3],
                "like_count": row[4],
            }
            for row in retained
        ]

        return items, downsampled

    def get_video_history(
        self,
        bvid: str,
        limit: Optional[int] = 100,
        since_hours: Optional[int] = None,
        max_points: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        items, _ = self.get_video_history_with_meta(
            bvid,
            limit=limit,
            since_hours=since_hours,
            max_points=max_points,
        )
        return items

    @staticmethod
    def _nice_play_threshold(value: float, *, floor_val: int = 1000) -> int:
        steps = (
            1000,
            2000,
            3000,
            5000,
            8000,
            10000,
            15000,
            20000,
            30000,
            50000,
            70000,
            100000,
            150000,
            200000,
            300000,
            500000,
            1000000,
            2000000,
        )
        val = max(float(floor_val), float(value or 0.0))
        chosen = steps[0]
        for step in steps:
            if step <= val * 1.12:
                chosen = step
            else:
                break
        return max(floor_val, chosen)

    @staticmethod
    def _query_video_checkpoint_metrics(
        conn: sqlite3.Connection,
        bvid: str,
        pubdate: int,
        target_ts: int,
        now_ts: int,
        tolerance_sec: int,
        *,
        fallback_play: Optional[int] = None,
        fallback_online: int = 0,
    ) -> tuple[Optional[int], int]:
        """Resolve (play_count_at_target, max_online_up_to_target) using covering indexes."""
        window_end = min(now_ts, target_ts + 600)
        snap_max = conn.execute(
            """
            SELECT MAX(online_count)
            FROM video_online_snapshots
            WHERE bvid = ? AND collected_at_ts >= ? AND collected_at_ts <= ?
            """,
            (bvid, pubdate, window_end),
        ).fetchone()
        pulse_max = conn.execute(
            """
            SELECT MAX(online_count)
            FROM video_pulse_snapshots
            WHERE bvid = ? AND collected_at_ts >= ? AND collected_at_ts <= ?
            """,
            (bvid, pubdate, window_end),
        ).fetchone()
        max_onl = max(
            0,
            int(snap_max[0]) if snap_max and snap_max[0] is not None else 0,
            int(pulse_max[0]) if pulse_max and pulse_max[0] is not None else 0,
        )
        if target_ts >= now_ts - 600:
            max_onl = max(max_onl, max(0, int(fallback_online or 0)))

        # If checkpoint is still in the future, return live play fallback when requested
        if now_ts < target_ts:
            if fallback_play is not None:
                return max(0, int(fallback_play)), max_onl
            return None, max_onl

        def _pick_bound(is_pre: bool) -> Optional[tuple[int, int]]:
            op = "<=" if is_pre else ">="
            order = "DESC" if is_pre else "ASC"
            s_row = conn.execute(
                f"""
                SELECT collected_at_ts, play_count
                FROM video_online_snapshots
                WHERE bvid = ? AND play_count IS NOT NULL AND collected_at_ts {op} ?
                ORDER BY collected_at_ts {order}, play_count DESC
                LIMIT 1
                """,
                (bvid, target_ts),
            ).fetchone()
            p_row = conn.execute(
                f"""
                SELECT collected_at_ts, play_count
                FROM video_pulse_snapshots
                WHERE bvid = ? AND play_count IS NOT NULL AND collected_at_ts {op} ?
                ORDER BY collected_at_ts {order}, play_count DESC
                LIMIT 1
                """,
                (bvid, target_ts),
            ).fetchone()
            cands = []
            for row in (s_row, p_row):
                if row is not None and row[0] is not None and row[1] is not None:
                    cands.append((int(row[0]), max(0, int(row[1]))))
            if not cands:
                return None
            return (
                max(cands, key=lambda x: (x[0], x[1]))
                if is_pre
                else min(cands, key=lambda x: (x[0], -x[1]))
            )

        pre = _pick_bound(True)
        post = _pick_bound(False)

        pre_ok = (
            pre is not None
            and pre[0] >= pubdate
            and (target_ts - pre[0]) <= tolerance_sec
        )
        post_ok = (
            post is not None
            and (post[0] - target_ts) <= tolerance_sec
        )

        play_val: Optional[int] = None
        if pre_ok and post_ok:
            assert pre is not None and post is not None
            if pre[0] == post[0]:
                play_val = max(pre[1], post[1])
            else:
                ratio = (target_ts - pre[0]) / (post[0] - pre[0])
                interp = int(round(pre[1] + max(0, post[1] - pre[1]) * ratio))
                play_val = max(pre[1], interp)
        elif pre_ok:
            assert pre is not None
            play_val = pre[1]
        elif post_ok:
            assert post is not None
            play_val = post[1]
        elif fallback_play is not None and abs(now_ts - target_ts) <= max(tolerance_sec, 1800):
            play_val = max(0, int(fallback_play))

        return play_val, max_onl

    @staticmethod
    def _compress_flat_runs(raw_pts: list[tuple[int, int]]) -> list[list[int]]:
        """Lossless flat-run compression preserving exact pre/post bounds for any tol_sec >= 1800."""
        pts: list[list[int]] = []
        n_p = len(raw_pts)
        for idx, (off, val) in enumerate(raw_pts):
            if not pts:
                pts.append([off, val])
                continue
            prev_off, prev_val = pts[-1]
            is_last = idx == n_p - 1
            next_same = (not is_last) and (raw_pts[idx + 1][1] == val)
            if (
                val == prev_val
                and next_same
                and (raw_pts[idx + 1][0] - prev_off) <= LAUNCH_PROFILE_MAX_GAP_SEC
            ):
                continue
            pts.append([off, val])
        return pts

    @classmethod
    def _build_launch_profile_from_series(
        cls,
        pubdate: int,
        merged: list[tuple[Any, ...]],
        *,
        _horizon_sec: Optional[int] = None,
    ) -> dict[str, Any]:
        """Compress a video's settled [0..72h+pad] series into a lossless compact v2 launch profile."""
        horizon_sec = _horizon_sec if _horizon_sec is not None else LAUNCH_PROFILE_HORIZON_HOURS * 3600
        max_onl_end = pubdate + horizon_sec + 600
        online_steps: list[list[int]] = []
        max_onl = 0
        raw_play_pts: list[tuple[int, int]] = []
        raw_like_pts: list[tuple[int, int]] = []
        raw_onl_off_pts: list[tuple[int, int]] = []
        onl_pts: list[tuple[int, int]] = []

        for row in merged:
            ts = row[0]
            play = row[1]
            onl = row[2]
            like = row[3] if len(row) >= 4 else None
            if ts < pubdate:
                continue
            off = ts - pubdate
            o_val = max(0, int(onl or 0))
            onl_pts.append((ts, o_val))
            if raw_onl_off_pts and raw_onl_off_pts[-1][0] == off:
                if o_val > raw_onl_off_pts[-1][1]:
                    raw_onl_off_pts[-1] = (off, o_val)
            else:
                raw_onl_off_pts.append((off, o_val))
            if ts <= max_onl_end and o_val > max_onl:
                max_onl = o_val
                if online_steps and online_steps[-1][0] == off:
                    online_steps[-1][1] = max_onl
                else:
                    online_steps.append([off, max_onl])
            if play is not None:
                p_val = max(0, int(play))
                if raw_play_pts and raw_play_pts[-1][0] == off:
                    if p_val > raw_play_pts[-1][1]:
                        raw_play_pts[-1] = (off, p_val)
                else:
                    raw_play_pts.append((off, p_val))
            if like is not None:
                l_val = max(0, int(like))
                if raw_like_pts and raw_like_pts[-1][0] == off:
                    if l_val > raw_like_pts[-1][1]:
                        raw_like_pts[-1] = (off, l_val)
                else:
                    raw_like_pts.append((off, l_val))

        play_pts = cls._compress_flat_runs(raw_play_pts)
        like_pts = cls._compress_flat_runs(raw_like_pts)

        # Compact sampled online points: keep first, last, >=600s cadence, or >=max(2, 15%) jump
        sampled_online_pts: list[list[int]] = []
        n_o = len(raw_onl_off_pts)
        for idx, (off, o_val) in enumerate(raw_onl_off_pts):
            if not sampled_online_pts or idx == n_o - 1:
                sampled_online_pts.append([off, o_val])
                continue
            last_off, last_onl = sampled_online_pts[-1]
            if (off - last_off) >= 600 or abs(o_val - last_onl) >= max(2, int(last_onl * 0.15)):
                sampled_online_pts.append([off, o_val])

        # Precompute exact nearest-online values at fixed curve checkpoints [6, 12, 24, 48, 72]h
        cp_onlines: dict[str, Optional[int]] = {}
        onl_ts_list = [pt[0] for pt in onl_pts]
        for h in (6, 12, 24, 48, 72):
            target_ts = pubdate + h * 3600
            tol = 3600 if h <= 12 else (7200 if h <= 48 else 10800)
            if not onl_pts:
                cp_onlines[str(h)] = None
                continue
            pos = bisect.bisect_right(onl_ts_list, target_ts) - 1
            cands = []
            if pos >= 0:
                cands.append(onl_pts[pos])
            if pos + 1 < len(onl_pts):
                cands.append(onl_pts[pos + 1])
            best = min(cands, key=lambda x: abs(x[0] - target_ts)) if cands else None
            cp_onlines[str(h)] = best[1] if (best is not None and abs(best[0] - target_ts) <= tol) else None

        return {
            "v": 2,
            "o": online_steps,
            "p": play_pts,
            "c": cp_onlines,
            "l": like_pts,
            "os": sampled_online_pts,
        }

    @classmethod
    def _fetch_early_series_tuples(
        cls,
        conn: sqlite3.Connection,
        bvid: str,
        pubdate: int,
        end_ts: int,
    ) -> list[tuple[int, Optional[int], int, Optional[int]]]:
        # Both branches are already ordered by their covering indexes (which include like_count).
        # SQLite merges them, with the snapshot branch first for equal timestamps.
        cur = conn.cursor()
        cur.row_factory = None
        return cur.execute(
            """
            SELECT collected_at_ts, play_count, online_count, like_count
            FROM video_online_snapshots
            WHERE bvid = ?1 AND collected_at_ts BETWEEN ?2 AND ?3
            UNION ALL
            SELECT collected_at_ts, play_count, online_count, like_count
            FROM video_pulse_snapshots
            WHERE bvid = ?1 AND collected_at_ts BETWEEN ?2 AND ?3
            ORDER BY collected_at_ts ASC
            """,
            (bvid, pubdate, end_ts),
        ).fetchall()

    @staticmethod
    def _eval_launch_profile_checkpoint(
        profile: dict[str, Any],
        pubdate: int,
        target_ts: int,
        now_ts: int,
        tolerance_sec: int,
        *,
        fallback_play: Optional[int] = None,
        fallback_online: int = 0,
    ) -> tuple[Optional[int], int]:
        """Evaluate (play_count_at_target, max_online_up_to_target) from a settled launch profile."""
        window_end_off = min(now_ts, target_ts + 600) - pubdate
        online_steps: list[list[int]] = profile.get("o") or []
        max_onl = 0
        if online_steps and window_end_off >= 0:
            lo, hi = 0, len(online_steps) - 1
            best = -1
            while lo <= hi:
                mid = (lo + hi) // 2
                if online_steps[mid][0] <= window_end_off:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best >= 0:
                max_onl = int(online_steps[best][1])
        if target_ts >= now_ts - 600:
            max_onl = max(max_onl, max(0, int(fallback_online or 0)))

        if now_ts < target_ts:
            if fallback_play is not None:
                return max(0, int(fallback_play)), max_onl
            return None, max_onl

        target_off = target_ts - pubdate
        pre, post = _ProfilePlays.from_profile(profile).bounds(target_off)

        pre_ok = pre is not None and pre[0] >= 0 and (target_off - pre[0]) <= tolerance_sec
        post_ok = post is not None and (post[0] - target_off) <= tolerance_sec

        play_val: Optional[int] = None
        if pre_ok and post_ok:
            assert pre is not None and post is not None
            if pre[0] == post[0]:
                play_val = max(pre[1], post[1])
            else:
                ratio = (target_off - pre[0]) / (post[0] - pre[0])
                interp = int(round(pre[1] + max(0, post[1] - pre[1]) * ratio))
                play_val = max(pre[1], interp)
        elif pre_ok:
            assert pre is not None
            play_val = pre[1]
        elif post_ok:
            assert post is not None
            play_val = post[1]
        elif fallback_play is not None and abs(now_ts - target_ts) <= max(tolerance_sec, 1800):
            play_val = max(0, int(fallback_play))

        return play_val, max_onl

    @staticmethod
    def _interp_profile_series(
        series: _ProfilePlays,
        target_off: int,
        tolerance_sec: int,
    ) -> Optional[int]:
        if target_off <= 0:
            return 0
        if not series.offsets:
            return None
        pre, post = series.bounds(target_off)
        pre_ok = pre is not None and pre[0] >= 0 and (target_off - pre[0]) <= tolerance_sec
        post_ok = post is not None and (post[0] - target_off) <= tolerance_sec
        if pre_ok and post_ok:
            assert pre is not None and post is not None
            if pre[0] == post[0]:
                return max(pre[1], post[1])
            ratio = (target_off - pre[0]) / (post[0] - pre[0])
            interp = int(round(pre[1] + max(0, post[1] - pre[1]) * ratio))
            return max(pre[1], interp)
        if pre_ok:
            assert pre is not None
            return pre[1]
        if post_ok:
            assert post is not None
            return post[1]
        return None

    @staticmethod
    def _cur_online_from_sampled(
        os_pts: list[list[int]],
        target_off: int,
        tol_sec: int,
    ) -> Optional[int]:
        if not os_pts:
            return None
        lo_off = target_off - 900
        hi_off = target_off + 600
        lo, hi = 0, len(os_pts)
        while lo < hi:
            mid = (lo + hi) // 2
            if os_pts[mid][0] < lo_off:
                lo = mid + 1
            else:
                hi = mid
        vals: list[int] = []
        idx = lo
        while idx < len(os_pts) and os_pts[idx][0] <= hi_off:
            vals.append(int(os_pts[idx][1]))
            idx += 1
        if vals:
            return int(round(statistics.median(vals)))
        # Fall back to nearest sampled point within tolerance
        cands: list[tuple[int, int]] = []
        if lo - 1 >= 0:
            cands.append((os_pts[lo - 1][0], int(os_pts[lo - 1][1])))
        if lo < len(os_pts):
            cands.append((os_pts[lo][0], int(os_pts[lo][1])))
        if not cands:
            return None
        best = min(cands, key=lambda x: abs(x[0] - target_off))
        if abs(best[0] - target_off) <= max(1800, tol_sec):
            return best[1]
        return None

    @classmethod
    def _eval_launch_profile_features(
        cls,
        profile: dict[str, Any],
        pubdate: int,
        eval_hours: float,
        now_ts: int,
        tolerance_sec: int,
        *,
        fallback_play: Optional[int] = None,
        fallback_online: int = 0,
        fallback_like: Optional[int] = None,
    ) -> dict[str, Any]:
        """Evaluate full launch telemetry & forecast features from a v1/v2 launch profile."""
        target_off = int(round(eval_hours * 3600))
        target_ts = pubdate + target_off
        reached = now_ts >= target_ts - 900
        actual_h = eval_hours if reached else max(0.0, (now_ts - pubdate) / 3600.0)
        eff_off = target_off if reached else max(0, now_ts - pubdate)

        play_h, max_online_h = cls._eval_launch_profile_checkpoint(
            profile,
            pubdate,
            target_ts,
            now_ts,
            tolerance_sec,
            fallback_play=fallback_play,
            fallback_online=fallback_online,
        )

        plays = _ProfilePlays.from_profile(profile, "p")
        raw_l = profile.get("l")
        if isinstance(raw_l, _ProfilePlays):
            likes: Optional[_ProfilePlays] = raw_l if len(raw_l.offsets) > 0 else None
        elif raw_l:
            packed_l = _ProfilePlays(raw_l)
            likes = packed_l if len(packed_l.offsets) > 0 else None
        else:
            likes = None

        # Current online near checkpoint (or live tip when unreached)
        os_pts: list[list[int]] = profile.get("os") or []
        cur_online_h: Optional[int] = None
        if now_ts < target_ts:
            sampled_live = cls._cur_online_from_sampled(os_pts, eff_off, max(1800, tolerance_sec))
            if sampled_live is not None:
                cur_online_h = max(sampled_live, max(0, int(fallback_online or 0))) if fallback_online else sampled_live
            else:
                cur_online_h = max(0, int(fallback_online or 0))
        else:
            if os_pts:
                cur_online_h = cls._cur_online_from_sampled(os_pts, target_off, tolerance_sec)
            else:
                cp_onlines: dict[str, Optional[int]] = profile.get("c") or {}
                best_cp: Optional[tuple[float, int]] = None
                cp_tol_h = max(0.75, eval_hours * 0.2)
                for k_str, val in cp_onlines.items():
                    if val is None:
                        continue
                    try:
                        kh = float(k_str)
                    except (ValueError, TypeError):
                        continue
                    dist = abs(kh - eval_hours)
                    if dist <= cp_tol_h and (best_cp is None or dist < best_cp[0]):
                        best_cp = (dist, max(0, int(val)))
                if best_cp is not None:
                    cur_online_h = best_cp[1]
            if cur_online_h is None and abs(now_ts - target_ts) <= 900:
                cur_online_h = max(0, int(fallback_online or 0))

        # Checkpoint likes
        like_h: Optional[int] = None
        if now_ts < target_ts:
            if fallback_like is not None:
                like_h = max(0, int(fallback_like))
            elif likes is not None:
                like_h = cls._interp_profile_series(likes, eff_off, max(1800, tolerance_sec))
        else:
            if likes is not None:
                like_h = cls._interp_profile_series(likes, target_off, tolerance_sec)
            if like_h is None and fallback_like is not None and abs(now_ts - target_ts) <= max(tolerance_sec, 1800):
                like_h = max(0, int(fallback_like))

        # 1h private-domain baseline
        play_1h: Optional[int] = None
        max_online_1h: Optional[int] = None
        like_1h: Optional[int] = None
        if actual_h >= 0.95 and now_ts >= pubdate + 2700:
            if reached and abs(eval_hours - 1.0) <= 0.05:
                play_1h = play_h
                max_online_1h = max_online_h if (play_h is not None or max_online_h > 0) else None
                like_1h = like_h
            else:
                p1, o1 = cls._eval_launch_profile_checkpoint(
                    profile, pubdate, pubdate + 3600, now_ts, 1800
                )
                play_1h = p1
                max_online_1h = o1 if (p1 is not None or o1 > 0) else None
                if likes is not None:
                    like_1h = cls._interp_profile_series(likes, 3600, 1800)

        # Recent velocity (plays/hour over calibrated velocity_window)
        recent_vel_h: Optional[float] = None
        if play_h is not None:
            win = velocity_window(max(0.25, actual_h))
            prev_off = max(0, int(round(eff_off - win * 3600)))
            p_prev = (
                0
                if prev_off <= 0
                else cls._interp_profile_series(plays, prev_off, max(1800, tolerance_sec))
            )
            if p_prev is not None:
                recent_vel_h = round(max(0.0, float(play_h - p_prev)) / win, 1)
            elif plays.offsets:
                pre, post = plays.bounds(eff_off)
                span_limit = max(7200, tolerance_sec * 2)
                if pre is not None and post is not None and post[0] > pre[0] and (post[0] - pre[0]) <= span_limit:
                    recent_vel_h = round(
                        max(0.0, float(post[1] - pre[1])) * 3600.0 / float(post[0] - pre[0]), 1
                    )
                elif pre is not None and eff_off > pre[0] and (eff_off - pre[0]) <= span_limit and play_h >= pre[1]:
                    recent_vel_h = round(
                        max(0.0, float(play_h - pre[1])) * 3600.0 / float(eff_off - pre[0]), 1
                    )

        # 1-4h marginal like-rate retention vs 0-1h like rate
        mlr_1_4h_retention: Optional[float] = None
        if (
            actual_h >= 1.25
            and play_1h is not None
            and like_1h is not None
            and play_1h >= 10
            and likes is not None
        ):
            hb = min(actual_h, 4.0)
            hb_off = int(round(hb * 3600))
            if abs(hb - actual_h) <= 0.05:
                pb, lb = play_h, like_h
            else:
                pb = cls._interp_profile_series(plays, hb_off, 1800)
                lb = cls._interp_profile_series(likes, hb_off, 1800)
            lr1 = float(like_1h) / max(10.0, float(play_1h))
            if pb is not None and lb is not None and (pb - play_1h) >= 20 and lr1 >= 0.005:
                mlr_1_4h_retention = round(
                    max(0.0, float(lb - like_1h)) / float(pb - play_1h) / lr1, 3
                )

        play_72h: Optional[int] = None
        if now_ts >= pubdate + 72 * 3600 - 3600:
            play_72h = cls._interp_profile_series(plays, 72 * 3600, 10800)

        return {
            "play_h": play_h,
            "max_online_h": max_online_h,
            "cur_online_h": cur_online_h,
            "like_h": like_h,
            "play_1h": play_1h,
            "max_online_1h": max_online_1h,
            "like_1h": like_1h,
            "recent_vel_h": recent_vel_h,
            "mlr_1_4h_retention": mlr_1_4h_retention,
            "play_72h": play_72h,
        }

    @classmethod
    def _query_video_checkpoint_features(
        cls,
        conn: sqlite3.Connection,
        bvid: str,
        pubdate: int,
        eval_hours: float,
        now_ts: int,
        tolerance_sec: int,
        *,
        fallback_play: Optional[int] = None,
        fallback_online: int = 0,
        fallback_like: Optional[int] = None,
    ) -> dict[str, Any]:
        """Evaluate full launch telemetry & forecast features via a single covering-index series scan."""
        target_off = int(round(eval_hours * 3600))
        target_ts = pubdate + target_off
        end_ts = min(now_ts, max(target_ts, pubdate + 4 * 3600) + max(tolerance_sec, 1800))
        series = cls._fetch_early_series_tuples(conn, bvid, pubdate, end_ts)
        ephemeral = cls._build_launch_profile_from_series(
            pubdate,
            series,
            _horizon_sec=max(LAUNCH_PROFILE_HORIZON_HOURS * 3600, target_off + 600),
        )
        return cls._eval_launch_profile_features(
            ephemeral,
            pubdate,
            eval_hours,
            now_ts,
            tolerance_sec,
            fallback_play=fallback_play,
            fallback_online=fallback_online,
            fallback_like=fallback_like,
        )

    @staticmethod
    def _eval_launch_profile_curve(
        profile: dict[str, Any],
        pubdate: int,
        checkpoints: list[int],
        now_ts: int,
    ) -> list[dict[str, Any]]:
        """Evaluate fixed curve checkpoints [6, 12, 24, 48, 72]h from a settled launch profile."""
        plays = _ProfilePlays.from_profile(profile)
        cp_onlines: dict[str, Optional[int]] = profile.get("c") or {}
        if not plays.offsets:
            return []

        def _interp(target_off: int, tol_sec: int) -> Optional[int]:
            pre, post = plays.bounds(target_off, monotone=True)
            pre_ok = pre is not None and (target_off - pre[0]) <= tol_sec
            post_ok = post is not None and (post[0] - target_off) <= tol_sec
            if pre_ok and post_ok:
                assert pre is not None and post is not None
                if pre[0] == post[0]:
                    return max(pre[1], post[1])
                ratio = (target_off - pre[0]) / (post[0] - pre[0])
                return int(round(pre[1] + max(0, post[1] - pre[1]) * ratio))
            if pre_ok:
                assert pre is not None
                return pre[1]
            if post_ok:
                assert post is not None
                return post[1]
            return None

        sampled: list[dict[str, Any]] = []
        for h in checkpoints:
            target_off = h * 3600
            if pubdate + target_off > now_ts + 900:
                break
            tol = 3600 if h <= 12 else (7200 if h <= 48 else 10800)
            p_val = _interp(target_off, tol)
            if p_val is not None:
                sampled.append({"hour": int(h), "play": p_val, "online": cp_onlines.get(str(h))})
        return sampled

    def _load_launch_profiles_batch(
        self,
        conn: sqlite3.Connection,
        candidates: list[tuple[str, int]],
    ) -> dict[str, dict[str, Any]]:
        """Load cached settled launch profiles from memory LRU and SQLite in a single batch."""
        result: dict[str, dict[str, Any]] = {}
        missing: list[tuple[str, int]] = []
        with self._launch_profile_lock:
            for bvid, pubdate in candidates:
                cached = self._launch_profile_cache.get(bvid)
                if cached is not None and cached[0] == pubdate:
                    self._launch_profile_cache.move_to_end(bvid)
                    result[bvid] = cached[1]
                else:
                    missing.append((bvid, pubdate))

        if not missing:
            return result

        expected_pub = {bvid: pubdate for bvid, pubdate in missing}
        missing_bvids = list(expected_pub.keys())
        loaded_from_db: list[tuple[str, int, dict[str, Any]]] = []
        cur = conn.cursor()
        cur.row_factory = None
        for i in range(0, len(missing_bvids), _SQLITE_CHUNK_SIZE):
            chunk = missing_bvids[i : i + _SQLITE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            rows = cur.execute(
                f"""
                SELECT bvid, pubdate, profile_json
                FROM video_launch_profiles
                WHERE bvid IN ({placeholders})
                """,
                chunk,
            )
            for r_bvid, r_pub, r_json in rows:
                if int(r_pub or 0) != expected_pub.get(r_bvid):
                    continue
                try:
                    parsed = json.loads(r_json)
                    if isinstance(parsed, dict) and parsed.get("v") in (1, 2):
                        packed = dict(parsed)
                        packed["p"] = _ProfilePlays.from_profile(parsed, "p")
                        if "l" in parsed and parsed["l"] is not None:
                            packed["l"] = _ProfilePlays.from_profile(parsed, "l")
                        result[r_bvid] = packed
                        loaded_from_db.append((r_bvid, int(r_pub), packed))
                except (ValueError, TypeError, OverflowError):
                    continue

        if loaded_from_db:
            with self._launch_profile_lock:
                for bvid, pubdate, parsed in loaded_from_db:
                    self._launch_profile_cache[bvid] = (pubdate, parsed)
                    self._launch_profile_cache.move_to_end(bvid)
                while len(self._launch_profile_cache) > LAUNCH_PROFILE_LRU_MAX:
                    self._launch_profile_cache.popitem(last=False)
        return result

    def _persist_launch_profiles(
        self,
        profiles: list[tuple[str, int, dict[str, Any]]],
    ) -> None:
        """Persist settled launch profiles into SQLite and memory LRU without busting read caches."""
        if not profiles:
            return
        now_ts = int(time.time())
        rows = [
            (
                bvid,
                int(pubdate),
                LAUNCH_PROFILE_HORIZON_HOURS,
                json.dumps(prof, separators=(",", ":")),
                now_ts,
            )
            for bvid, pubdate, prof in profiles
        ]
        packed: list[tuple[str, int, dict[str, Any]]] = []
        for bvid, pubdate, prof in profiles:
            p_copy = dict(prof)
            p_copy["p"] = _ProfilePlays.from_profile(prof, "p")
            if "l" in prof and prof["l"] is not None:
                p_copy["l"] = _ProfilePlays.from_profile(prof, "l")
            packed.append((bvid, int(pubdate), p_copy))
        with self._launch_profile_lock:
            for bvid, pubdate, prof in packed:
                self._launch_profile_cache[bvid] = (pubdate, prof)
                self._launch_profile_cache.move_to_end(bvid)
            while len(self._launch_profile_cache) > LAUNCH_PROFILE_LRU_MAX:
                self._launch_profile_cache.popitem(last=False)
        try:
            with self.connection(_bump_version=False) as conn:
                conn.executemany(
                    """
                    INSERT INTO video_launch_profiles (
                        bvid, pubdate, horizon_hours, profile_json, updated_at_ts
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(bvid) DO UPDATE SET
                        pubdate = excluded.pubdate,
                        horizon_hours = excluded.horizon_hours,
                        profile_json = excluded.profile_json,
                        updated_at_ts = excluded.updated_at_ts
                    """,
                    rows,
                )
        except sqlite3.Error:
            pass

    def warm_launch_profiles_batch(
        self,
        *,
        batch_size: int = 20,
        peer_days: int = 90,
        now_ts: Optional[int] = None,
    ) -> int:
        """Lazily build and persist settled launch profiles for recent videos in small I/O-friendly batches."""
        now_epoch = int(now_ts if now_ts is not None else time.time())
        settle_cutoff = now_epoch - (LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC)
        recent_cutoff = max(0, now_epoch - max(1, int(peer_days)) * 86400)
        limit = max(1, int(batch_size))

        built: list[tuple[str, int, dict[str, Any]]] = []
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT v.bvid, v.pubdate
                FROM videos v
                LEFT JOIN video_launch_profiles p
                  ON p.bvid = v.bvid AND p.pubdate = v.pubdate
                WHERE (p.bvid IS NULL OR p.profile_json NOT LIKE '{"v":2,%')
                  AND v.pubdate >= ?
                  AND v.pubdate <= ?
                ORDER BY v.pubdate DESC
                LIMIT ?
                """,
                (recent_cutoff, settle_cutoff, limit),
            ).fetchall()
            for r in rows:
                v_bvid = str(r["bvid"])
                v_pub = int(r["pubdate"] or 0)
                if v_pub <= 0:
                    continue
                end_ts = v_pub + LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC
                series = self._fetch_early_series_tuples(conn, v_bvid, v_pub, end_ts)
                prof = self._build_launch_profile_from_series(v_pub, series)
                built.append((v_bvid, v_pub, prof))

        if built:
            self._persist_launch_profiles(built)
        return len(built)

    def get_video_launch_benchmark(
        self,
        bvid: str,
        hours: Optional[float] = None,
        max_peers: int = 60,
        peer_days: int = 90,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Compare a video's early launch metrics against same-account peers tracked from birth."""
        now_epoch = int(now_ts if now_ts is not None else time.time())
        resolved_peer_days = max(0, int(peer_days))
        settle_cutoff = now_epoch - (LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC)
        new_profiles_to_persist: list[tuple[str, int, dict[str, Any]]] = []

        with self.read_connection() as conn:
            target_row = conn.execute(
                """
                SELECT bvid, uid, title, pubdate, duration, play_count,
                       play_count_7d, play_count_7d_ts, play_count_7d_locked,
                       like_count, coin_count, reply_count, last_online_count
                FROM videos
                WHERE bvid = ?
                LIMIT 1
                """,
                (bvid,),
            ).fetchone()
            if target_row is None:
                return None

            uid = str(target_row["uid"])
            self._remember_bvid_uid(bvid, uid)
            acc_row = conn.execute(
                "SELECT account_name FROM monitored_accounts WHERE uid = ? LIMIT 1",
                (uid,),
            ).fetchone()
            account_name = str(acc_row["account_name"]) if acc_row and acc_row["account_name"] else uid

            monitoring_started_ts, snap_min_ts, stored_min_ts = (
                self._read_monitoring_started_ts(conn, uid)
            )
            persist_mon_start_ts: Optional[int] = (
                snap_min_ts
                if snap_min_ts is not None
                and (stored_min_ts is None or snap_min_ts < stored_min_ts)
                else None
            )

            target_pub = int(target_row["pubdate"] or 0)
            target_age_hours = (
                max(0.0, (now_epoch - target_pub) / 3600.0) if target_pub > 0 else 0.0
            )
            if hours is None:
                if 0 < target_pub and target_age_hours < 48.0:
                    resolved_hours = round(max(0.5, target_age_hours), 1)
                    mode = "same_age"
                else:
                    resolved_hours = 24.0
                    mode = "preset"
            else:
                resolved_hours = round(max(0.5, min(168.0, float(hours))), 1)
                mode = (
                    "same_age"
                    if 0 < target_pub
                    and target_age_hours < 72.0
                    and abs(resolved_hours - round(max(0.5, target_age_hours), 1)) <= 0.15
                    else "preset"
                )

            tol_sec = 1800 if resolved_hours <= 3.0 else (3600 if resolved_hours <= 12.0 else 7200)
            birth_cutoff_ts = max(0, monitoring_started_ts - 3600) if monitoring_started_ts > 0 else 0
            recent_cutoff_ts = (
                max(0, now_epoch - resolved_peer_days * 86400)
                if resolved_peer_days > 0
                else 0
            )
            peer_pub_cutoff_ts = max(birth_cutoff_ts, recent_cutoff_ts)
            peer_pub_max_ts = now_epoch - max(0, int(round(resolved_hours * 3600)) - 900)
            can_use_profiles = resolved_hours <= float(LAUNCH_PROFILE_HORIZON_HOURS)

            peer_rows = conn.execute(
                """
                SELECT bvid, uid, title, pubdate, duration, play_count,
                       play_count_7d, play_count_7d_ts, play_count_7d_locked,
                       like_count, coin_count, reply_count, last_online_count
                FROM videos
                WHERE uid = ?
                  AND bvid != ?
                  AND pubdate >= ?
                  AND pubdate <= ?
                ORDER BY pubdate DESC
                LIMIT ?
                """,
                (uid, bvid, peer_pub_cutoff_ts, peer_pub_max_ts, max(10, int(max_peers) * 2)),
            ).fetchall()

            profile_map: dict[str, dict[str, Any]] = {}
            if can_use_profiles:
                settled_candidates: list[tuple[str, int]] = []
                if target_pub > 0 and target_pub <= settle_cutoff:
                    settled_candidates.append((bvid, target_pub))
                for row in peer_rows:
                    v_pub = int(row["pubdate"] or 0)
                    if v_pub > 0 and v_pub <= settle_cutoff:
                        settled_candidates.append((str(row["bvid"]), v_pub))
                if settled_candidates:
                    profile_map = self._load_launch_profiles_batch(conn, settled_candidates)

            def _build_entry(
                row: sqlite3.Row, *, is_target: bool
            ) -> Optional[tuple[dict[str, Any], dict[str, Any]]]:
                v_bvid = str(row["bvid"])
                v_pub = int(row["pubdate"] or 0)
                if v_pub <= 0:
                    return None
                v_age_h = max(0.0, (now_epoch - v_pub) / 3600.0)
                v_target_ts = v_pub + int(round(resolved_hours * 3600))
                reached = now_epoch >= v_target_ts - 900

                # Historical peers must have been tracked since birth and reached the checkpoint
                if not is_target:
                    if birth_cutoff_ts > 0 and v_pub < birth_cutoff_ts:
                        return None
                    if not reached:
                        return None

                fb_play = int(row["play_count"] or 0) if is_target else None
                fb_onl = int(row["last_online_count"] or 0)
                fb_like = (
                    int(row["like_count"])
                    if (is_target and row["like_count"] is not None and int(row["like_count"]) > 0)
                    else None
                )

                if can_use_profiles and v_pub <= settle_cutoff:
                    prof = profile_map.get(v_bvid)
                    if prof is None:
                        end_ts = v_pub + LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC
                        series = self._fetch_early_series_tuples(conn, v_bvid, v_pub, end_ts)
                        prof = self._build_launch_profile_from_series(v_pub, series)
                        profile_map[v_bvid] = prof
                        new_profiles_to_persist.append((v_bvid, v_pub, prof))
                    feats = self._eval_launch_profile_features(
                        prof,
                        v_pub,
                        resolved_hours,
                        now_epoch,
                        tol_sec,
                        fallback_play=fb_play,
                        fallback_online=fb_onl,
                        fallback_like=fb_like,
                    )
                else:
                    feats = self._query_video_checkpoint_features(
                        conn,
                        v_bvid,
                        v_pub,
                        resolved_hours,
                        now_epoch,
                        tol_sec,
                        fallback_play=fb_play,
                        fallback_online=fb_onl,
                        fallback_like=fb_like,
                    )
                play_val = feats["play_h"]
                max_onl = feats["max_online_h"]
                if play_val is None:
                    return None

                cur_play = max(0, int(row["play_count"] or 0))
                p7d_view, _ = _resolve_video_play_count_7d_view(
                    pubdate=v_pub,
                    play_count=cur_play,
                    stored_play_7d=row["play_count_7d"],
                    stored_play_7d_ts=int(row["play_count_7d_ts"] or 0),
                    stored_locked=int(row["play_count_7d_locked"] or 0),
                    now_ts=now_epoch,
                )
                final_play = max(cur_play, int(p7d_view)) if p7d_view is not None else cur_play
                like_cnt = max(0, int(row["like_count"] or 0))
                coin_cnt = max(0, int(row["coin_count"] or 0))
                reply_cnt = max(0, int(row["reply_count"] or 0))
                like_rate = min(100.0, round(like_cnt * 100.0 / cur_play, 2)) if cur_play > 0 else 0.0

                actual_h = resolved_hours if reached else round(v_age_h, 1)
                play_1h = feats["play_1h"]
                max_online_1h = feats["max_online_1h"]
                cur_online = feats["cur_online_h"]
                cp_like = feats["like_h"]
                cp_like_rate = (
                    min(100.0, round(cp_like * 100.0 / play_val, 2))
                    if (cp_like is not None and play_val >= 20)
                    else None
                )
                play_mult_vs_1h = (
                    round(play_val / play_1h, 2)
                    if (actual_h >= 1.1 and play_1h is not None and play_1h >= 10)
                    else None
                )
                online_mult_vs_1h = (
                    round(max_onl / max_online_1h, 2)
                    if (actual_h >= 1.1 and max_online_1h is not None and max_online_1h >= 1)
                    else None
                )
                recent_vel = feats["recent_vel_h"]
                vel_retention_vs_1h = (
                    round(recent_vel / play_1h, 3)
                    if (actual_h >= 1.1 and recent_vel is not None and play_1h is not None and play_1h >= 10)
                    else None
                )
                mlr_ret = feats["mlr_1_4h_retention"]

                entry = {
                    "bvid": v_bvid,
                    "title": str(row["title"] or v_bvid),
                    "pubdate": v_pub,
                    "duration": max(0, int(row["duration"] or 0)),
                    "age_hours": round(v_age_h, 1),
                    "checkpoint_play": play_val,
                    "checkpoint_max_online": max_onl,
                    "checkpoint_actual_hours": actual_h,
                    "final_play": final_play,
                    "play_count_7d": p7d_view,
                    "like_count": like_cnt,
                    "coin_count": coin_cnt,
                    "reply_count": reply_cnt,
                    "like_rate": like_rate,
                    "play_1h": play_1h,
                    "max_online_1h": max_online_1h,
                    "cur_online": cur_online,
                    "checkpoint_like": cp_like,
                    "checkpoint_like_rate": cp_like_rate,
                    "play_mult_vs_1h": play_mult_vs_1h,
                    "online_mult_vs_1h": online_mult_vs_1h,
                    "recent_vel_per_hour": recent_vel,
                    "vel_retention_vs_1h": vel_retention_vs_1h,
                    "mlr_1_4h_retention": mlr_ret,
                    "tier": "target" if is_target else "low",
                    "is_target": is_target,
                    "reached_checkpoint": reached,
                }
                feat_bundle = {
                    **feats,
                    "pubdate": v_pub,
                    "age_hours": v_age_h,
                    "final_play": final_play,
                }
                return entry, feat_bundle

            target_has_birth = bool(
                target_pub > 0
                and (birth_cutoff_ts == 0 or target_pub >= birth_cutoff_ts)
            )
            target_built = (
                _build_entry(target_row, is_target=True)
                if target_has_birth
                else None
            )
            target_entry = target_built[0] if target_built is not None else None
            target_feat_bundle = target_built[1] if target_built is not None else None

            peers: list[dict[str, Any]] = []
            peer_bundles: list[tuple[sqlite3.Row, dict[str, Any], dict[str, Any]]] = []
            for row in peer_rows:
                built = _build_entry(row, is_target=False)
                if built is not None:
                    p_entry, p_feat = built
                    peers.append(p_entry)
                    peer_bundles.append((row, p_entry, p_feat))
                    if len(peers) >= max_peers:
                        break

            # Determine honest evaluation age for stage & forecast (unreached-checkpoint protection)
            if target_entry is not None and not target_entry["reached_checkpoint"]:
                h_eval = round(max(0.5, min(resolved_hours, target_age_hours)), 1)
                tol_eval = 1800 if h_eval <= 3.0 else (3600 if h_eval <= 12.0 else 7200)
                eval_can_use_profiles = h_eval <= float(LAUNCH_PROFILE_HORIZON_HOURS)
                if eval_can_use_profiles and not profile_map:
                    eval_settled = [
                        (str(r["bvid"]), int(r["pubdate"] or 0))
                        for r, _, _ in peer_bundles
                        if 0 < int(r["pubdate"] or 0) <= settle_cutoff
                    ]
                    if eval_settled:
                        profile_map = self._load_launch_profiles_batch(conn, eval_settled)
                forecast_peer_feats: list[dict[str, Any]] = []
                for p_row, p_entry, _ in peer_bundles:
                    v_pub = int(p_row["pubdate"] or 0)
                    v_age_h = max(0.0, (now_epoch - v_pub) / 3600.0)
                    if v_age_h < 71.5:
                        continue
                    v_bvid = str(p_row["bvid"])
                    if eval_can_use_profiles and v_pub <= settle_cutoff:
                        prof = profile_map.get(v_bvid)
                        if prof is None:
                            end_ts = v_pub + LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC
                            series = self._fetch_early_series_tuples(conn, v_bvid, v_pub, end_ts)
                            prof = self._build_launch_profile_from_series(v_pub, series)
                            profile_map[v_bvid] = prof
                            new_profiles_to_persist.append((v_bvid, v_pub, prof))
                        pf = self._eval_launch_profile_features(
                            prof, v_pub, h_eval, now_epoch, tol_eval
                        )
                    else:
                        pf = self._query_video_checkpoint_features(
                            conn, v_bvid, v_pub, h_eval, now_epoch, tol_eval
                        )
                    if pf["play_h"] is None or pf["play_h"] <= 0:
                        continue
                    p72_val = pf.get("play_72h")
                    if p72_val is None or p72_val < pf["play_h"]:
                        p72_val = max(pf["play_h"], p_entry["final_play"])
                    forecast_peer_feats.append(
                        {
                            **pf,
                            "pubdate": v_pub,
                            "play_72h": p72_val,
                            "final_play": p_entry["final_play"],
                        }
                    )
            else:
                h_eval = resolved_hours
                forecast_peer_feats = []
                if target_entry is not None:
                    for _, p_entry, p_feat in peer_bundles:
                        if p_feat["age_hours"] < 71.5:
                            continue
                        ph_val = p_feat.get("play_h")
                        if ph_val is None or ph_val <= 0:
                            continue
                        p72_val = p_feat.get("play_72h")
                        if p72_val is None or p72_val < ph_val:
                            p72_val = max(ph_val, p_entry["final_play"])
                        forecast_peer_feats.append(
                            {
                                **p_feat,
                                "play_72h": p72_val,
                            }
                        )

        if new_profiles_to_persist:
            self._persist_launch_profiles(new_profiles_to_persist)
        if persist_mon_start_ts is not None:
            try:
                now_iso = datetime.now(timezone.utc).astimezone().isoformat()
                with self.connection(_bump_version=False) as wconn:
                    self._record_monitoring_started_ts(wconn, uid, persist_mon_start_ts, now_iso)
            except sqlite3.Error:
                pass

        # Adaptive tier thresholds based on mature peers (or all peers if few mature ones)
        mature_plays = sorted(p["final_play"] for p in peers if p["age_hours"] >= 48.0)
        ref_plays = mature_plays if len(mature_plays) >= 4 else sorted(p["final_play"] for p in peers)

        if ref_plays:
            n_ref = len(ref_plays)
            p75 = ref_plays[min(n_ref - 1, int(round((n_ref - 1) * 0.75)))]
            p35 = ref_plays[min(n_ref - 1, int(round((n_ref - 1) * 0.35)))]
            hit_play = self._nice_play_threshold(p75, floor_val=5000)
            mid_play = self._nice_play_threshold(p35, floor_val=2000)
            if mid_play >= hit_play:
                mid_play = max(1000, self._nice_play_threshold(hit_play * 0.4, floor_val=1000))
                if mid_play >= hit_play:
                    mid_play = max(1000, hit_play // 2)
        else:
            hit_play = 50000
            mid_play = 15000

        hit_count = 0
        mid_count = 0
        low_count = 0
        hit_peers: list[dict[str, Any]] = []
        for p in peers:
            if p["final_play"] >= hit_play:
                p["tier"] = "hit"
                hit_count += 1
                hit_peers.append(p)
            elif p["final_play"] >= mid_play:
                p["tier"] = "mid"
                mid_count += 1
            else:
                p["tier"] = "low"
                low_count += 1

        hit_zone_min_play: Optional[int] = None
        hit_zone_min_online: Optional[int] = None
        hit_zone_min_play_mult: Optional[float] = None
        hit_zone_min_online_mult: Optional[float] = None
        hit_zone_min_like_rate: Optional[float] = None
        if len(hit_peers) >= 2:
            hp_plays = sorted(p["checkpoint_play"] for p in hit_peers)
            hp_onls = sorted(p["checkpoint_max_online"] for p in hit_peers)
            # If >= 6 hits, trim the single lowest outlier to keep threshold box crisp
            idx = 1 if len(hit_peers) >= 6 else 0
            hit_zone_min_play = hp_plays[idx]
            hit_zone_min_online = hp_onls[idx]

        def _hit_zone_min_float(vals: list[float]) -> Optional[float]:
            if len(vals) < 2:
                return None
            s = sorted(vals)
            return s[1 if len(s) >= 6 else 0]

        hit_zone_min_play_mult = _hit_zone_min_float(
            [p["play_mult_vs_1h"] for p in hit_peers if p["play_mult_vs_1h"] is not None]
        )
        hit_zone_min_online_mult = _hit_zone_min_float(
            [p["online_mult_vs_1h"] for p in hit_peers if p["online_mult_vs_1h"] is not None]
        )
        hit_zone_min_like_rate = _hit_zone_min_float(
            [p["checkpoint_like_rate"] for p in hit_peers if p["checkpoint_like_rate"] is not None]
        )

        play_percentile: Optional[float] = None
        online_percentile: Optional[float] = None
        if target_entry is not None and peers:
            le_play = sum(1 for p in peers if p["checkpoint_play"] <= target_entry["checkpoint_play"])
            le_onl = sum(1 for p in peers if p["checkpoint_max_online"] <= target_entry["checkpoint_max_online"])
            play_percentile = round(le_play * 100.0 / len(peers), 1)
            online_percentile = round(le_onl * 100.0 / len(peers), 1)

        stage = resolve_launch_stage(h_eval)
        forecast: Optional[dict[str, Any]] = None
        if target_entry is not None and target_feat_bundle is not None:
            forecast = forecast_launch_72h(
                target_feat_bundle,
                forecast_peer_feats,
                eval_hours=h_eval,
                hit_play=hit_play,
                target_age_hours=target_age_hours,
                actual_final_play=target_entry["final_play"],
            )

        return {
            "bvid": bvid,
            "uid": uid,
            "account_name": account_name,
            "hours": resolved_hours,
            "mode": mode,
            "peer_days": resolved_peer_days,
            "target_pubdate": target_pub,
            "target_age_hours": round(target_age_hours, 1),
            "target_has_birth_tracking": target_has_birth and target_entry is not None,
            "target_reached_checkpoint": bool(target_entry and target_entry["reached_checkpoint"]),
            "monitoring_started_ts": monitoring_started_ts,
            "stage": stage,
            "forecast": forecast,
            "thresholds": {
                "hit_play": hit_play,
                "mid_play": mid_play,
                "hit_zone_min_play": hit_zone_min_play,
                "hit_zone_min_online": hit_zone_min_online,
                "hit_zone_min_play_mult": hit_zone_min_play_mult,
                "hit_zone_min_online_mult": hit_zone_min_online_mult,
                "hit_zone_min_like_rate": hit_zone_min_like_rate,
            },
            "target": target_entry,
            "peers": peers,
            "peer_count": len(peers),
            "summary": {
                "hit_count": hit_count,
                "mid_count": mid_count,
                "low_count": low_count,
                "play_percentile": play_percentile,
                "online_percentile": online_percentile,
            },
        }

    @staticmethod
    def _sample_fixed_checkpoints(
        points: list[tuple[int, Optional[int], int]],
        pubdate: int,
        checkpoints: list[int],
        now_ts: int,
        *,
        current_play: Optional[int] = None,
        current_online: int = 0,
        include_live_tip: bool = False,
    ) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
        """Sample (hour, play, online) strictly at fixed checkpoints [6, 12, 24, 48, 72] plus optional live tip."""
        play_pts: list[tuple[int, int]] = []
        onl_pts: list[tuple[int, int]] = []
        running_play = 0
        for row in points:
            ts, play, onl = row[0], row[1], row[2]
            if ts < pubdate - 300:
                continue
            onl_pts.append((ts, max(0, int(onl))))
            if play is not None:
                val = max(running_play, max(0, int(play)))
                running_play = val
                play_pts.append((ts, val))

        def _interp_play(target_ts: int, tol_sec: int) -> Optional[int]:
            if not play_pts:
                return None
            lo, hi = 0, len(play_pts) - 1
            pre_idx = -1
            while lo <= hi:
                mid = (lo + hi) // 2
                if play_pts[mid][0] <= target_ts:
                    pre_idx = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            post_idx = pre_idx + 1 if pre_idx + 1 < len(play_pts) else -1
            pre = play_pts[pre_idx] if pre_idx >= 0 else None
            post = play_pts[post_idx] if post_idx >= 0 else None
            pre_ok = pre is not None and (target_ts - pre[0]) <= tol_sec
            post_ok = post is not None and (post[0] - target_ts) <= tol_sec

            if pre_ok and post_ok:
                assert pre is not None and post is not None
                if pre[0] == post[0]:
                    return max(pre[1], post[1])
                ratio = (target_ts - pre[0]) / (post[0] - pre[0])
                return int(round(pre[1] + max(0, post[1] - pre[1]) * ratio))
            if pre_ok:
                assert pre is not None
                return pre[1]
            if post_ok:
                assert post is not None
                return post[1]
            return None

        def _nearest_online(target_ts: int, tol_sec: int) -> Optional[int]:
            if not onl_pts:
                return None
            lo, hi = 0, len(onl_pts) - 1
            best_idx = -1
            while lo <= hi:
                mid = (lo + hi) // 2
                if onl_pts[mid][0] <= target_ts:
                    best_idx = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            cands = []
            if best_idx >= 0:
                cands.append(onl_pts[best_idx])
            if best_idx + 1 < len(onl_pts):
                cands.append(onl_pts[best_idx + 1])
            best = min(cands, key=lambda x: abs(x[0] - target_ts)) if cands else None
            if best is not None and abs(best[0] - target_ts) <= tol_sec:
                return best[1]
            return None

        sampled: list[dict[str, Any]] = []
        for h in checkpoints:
            target_ts = pubdate + h * 3600
            if target_ts > now_ts + 900:
                break
            tol = 3600 if h <= 12 else (7200 if h <= 48 else 10800)
            p_val = _interp_play(target_ts, tol)
            if p_val is None and include_live_tip and current_play is not None and abs(now_ts - target_ts) <= tol:
                p_val = max(0, int(current_play))
            if p_val is not None:
                o_val = _nearest_online(target_ts, tol)
                sampled.append({"hour": int(h), "play": p_val, "online": o_val})

        live_tip: Optional[dict[str, Any]] = None
        if include_live_tip and current_play is not None:
            age_h = max(0.0, (now_ts - pubdate) / 3600.0)
            max_cp = checkpoints[-1] if checkpoints else 72
            if 0.05 <= age_h < max_cp:
                already_near_cp = any(abs(pt["hour"] - age_h) <= 0.35 for pt in sampled)
                if not already_near_cp:
                    last_p = sampled[-1]["play"] if sampled else 0
                    live_tip = {
                        "hour": round(age_h, 1),
                        "play": max(last_p, max(0, int(current_play))),
                        "online": max(0, int(current_online or 0)),
                    }
        return sampled, live_tip

    def get_video_launch_curve(
        self,
        bvid: str,
        horizon_hours: int = 72,
        max_peers: int = 60,
        peer_days: int = 90,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Build fixed-checkpoint [6, 12, 24, 48, 72]h play scatter data vs recent-90-day peers."""
        now_epoch = int(now_ts if now_ts is not None else time.time())
        resolved_peer_days = max(0, int(peer_days))
        resolved_horizon = max(
            6, min(LAUNCH_PROFILE_HORIZON_HOURS, int(horizon_hours or LAUNCH_PROFILE_HORIZON_HOURS))
        )
        checkpoints = [h for h in (6, 12, 24, 48, 72) if h <= resolved_horizon] or [6]
        horizon = resolved_horizon
        settle_cutoff = now_epoch - (LAUNCH_PROFILE_HORIZON_HOURS * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC)
        new_profiles_to_persist: list[tuple[str, int, dict[str, Any]]] = []

        with self.read_connection() as conn:
            target_row = conn.execute(
                """
                SELECT bvid, uid, title, pubdate, duration, play_count,
                       play_count_7d, play_count_7d_ts, play_count_7d_locked,
                       like_count, coin_count, reply_count, last_online_count
                FROM videos
                WHERE bvid = ?
                LIMIT 1
                """,
                (bvid,),
            ).fetchone()
            if target_row is None:
                return None

            uid = str(target_row["uid"])
            self._remember_bvid_uid(bvid, uid)
            acc_row = conn.execute(
                "SELECT account_name FROM monitored_accounts WHERE uid = ? LIMIT 1",
                (uid,),
            ).fetchone()
            account_name = str(acc_row["account_name"]) if acc_row and acc_row["account_name"] else uid

            monitoring_started_ts, snap_min_ts, stored_min_ts = (
                self._read_monitoring_started_ts(conn, uid)
            )
            persist_mon_start_ts: Optional[int] = (
                snap_min_ts
                if snap_min_ts is not None
                and (stored_min_ts is None or snap_min_ts < stored_min_ts)
                else None
            )

            target_pub = int(target_row["pubdate"] or 0)
            target_age_hours = (
                max(0.0, (now_epoch - target_pub) / 3600.0) if target_pub > 0 else 0.0
            )
            birth_cutoff_ts = max(0, monitoring_started_ts - 3600) if monitoring_started_ts > 0 else 0
            recent_cutoff_ts = (
                max(0, now_epoch - resolved_peer_days * 86400)
                if resolved_peer_days > 0
                else 0
            )
            peer_pub_cutoff_ts = max(birth_cutoff_ts, recent_cutoff_ts)
            peer_pub_max_ts = now_epoch - int(5.5 * 3600)

            peer_rows = conn.execute(
                """
                SELECT bvid, title, pubdate, duration, play_count,
                       play_count_7d, play_count_7d_ts, play_count_7d_locked,
                       like_count
                FROM videos
                WHERE uid = ?
                  AND bvid != ?
                  AND pubdate >= ?
                  AND pubdate <= ?
                ORDER BY pubdate DESC
                LIMIT ?
                """,
                (uid, bvid, peer_pub_cutoff_ts, peer_pub_max_ts, max(10, int(max_peers) * 2)),
            ).fetchall()

            settled_candidates: list[tuple[str, int]] = []
            if target_pub > 0 and target_pub <= settle_cutoff:
                settled_candidates.append((bvid, target_pub))
            for row in peer_rows:
                v_pub = int(row["pubdate"] or 0)
                if v_pub > 0 and v_pub <= settle_cutoff:
                    settled_candidates.append((str(row["bvid"]), v_pub))
            profile_map = (
                self._load_launch_profiles_batch(conn, settled_candidates)
                if settled_candidates
                else {}
            )

            target_has_birth = bool(
                target_pub > 0 and (birth_cutoff_ts == 0 or target_pub >= birth_cutoff_ts)
            )
            target_points: list[dict[str, Any]] = []
            target_live_point: Optional[dict[str, Any]] = None
            if target_has_birth:
                if target_pub <= settle_cutoff:
                    t_prof = profile_map.get(bvid)
                    if t_prof is None:
                        end_ts = (
                            target_pub
                            + LAUNCH_PROFILE_HORIZON_HOURS * 3600
                            + LAUNCH_PROFILE_SETTLE_PAD_SEC
                        )
                        t_raw = self._fetch_early_series_tuples(conn, bvid, target_pub, end_ts)
                        t_prof = self._build_launch_profile_from_series(target_pub, t_raw)
                        profile_map[bvid] = t_prof
                        new_profiles_to_persist.append((bvid, target_pub, t_prof))
                    target_points = self._eval_launch_profile_curve(
                        t_prof, target_pub, checkpoints, now_epoch
                    )
                else:
                    end_ts = min(now_epoch, target_pub + horizon * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC)
                    t_raw = self._fetch_early_series_tuples(conn, bvid, target_pub, end_ts)
                    target_points, target_live_point = self._sample_fixed_checkpoints(
                        t_raw,
                        target_pub,
                        checkpoints,
                        now_epoch,
                        current_play=int(target_row["play_count"] or 0),
                        current_online=int(target_row["last_online_count"] or 0),
                        include_live_tip=True,
                    )

            peer_series: list[dict[str, Any]] = []
            for row in peer_rows:
                v_bvid = str(row["bvid"])
                v_pub = int(row["pubdate"] or 0)
                if v_pub <= 0:
                    continue
                v_age_h = max(0.0, (now_epoch - v_pub) / 3600.0)
                if v_age_h < 5.5:
                    continue
                if v_pub <= settle_cutoff:
                    p_prof = profile_map.get(v_bvid)
                    if p_prof is None:
                        end_ts = (
                            v_pub
                            + LAUNCH_PROFILE_HORIZON_HOURS * 3600
                            + LAUNCH_PROFILE_SETTLE_PAD_SEC
                        )
                        raw = self._fetch_early_series_tuples(conn, v_bvid, v_pub, end_ts)
                        p_prof = self._build_launch_profile_from_series(v_pub, raw)
                        profile_map[v_bvid] = p_prof
                        new_profiles_to_persist.append((v_bvid, v_pub, p_prof))
                    pts = self._eval_launch_profile_curve(
                        p_prof, v_pub, checkpoints, now_epoch
                    )
                else:
                    end_ts = min(now_epoch, v_pub + horizon * 3600 + LAUNCH_PROFILE_SETTLE_PAD_SEC)
                    raw = self._fetch_early_series_tuples(conn, v_bvid, v_pub, end_ts)
                    if not raw:
                        continue
                    pts, _ = self._sample_fixed_checkpoints(
                        raw, v_pub, checkpoints, now_epoch, include_live_tip=False
                    )
                if not pts:
                    continue
                cur_play = max(0, int(row["play_count"] or 0))
                p7d_view, _ = _resolve_video_play_count_7d_view(
                    pubdate=v_pub,
                    play_count=cur_play,
                    stored_play_7d=row["play_count_7d"],
                    stored_play_7d_ts=int(row["play_count_7d_ts"] or 0),
                    stored_locked=int(row["play_count_7d_locked"] or 0),
                    now_ts=now_epoch,
                )
                final_play = max(cur_play, int(p7d_view)) if p7d_view is not None else cur_play
                like_cnt = max(0, int(row["like_count"] or 0))
                like_rate = min(100.0, round(like_cnt * 100.0 / cur_play, 2)) if cur_play > 0 else 0.0
                peer_series.append(
                    {
                        "bvid": v_bvid,
                        "title": str(row["title"] or v_bvid),
                        "pubdate": v_pub,
                        "duration": max(0, int(row["duration"] or 0)),
                        "age_hours": round(v_age_h, 1),
                        "final_play": final_play,
                        "play_count_7d": p7d_view,
                        "like_rate": like_rate,
                        "tier": "low",
                        "points": pts,
                    }
                )
                if len(peer_series) >= max_peers:
                    break

        if new_profiles_to_persist:
            self._persist_launch_profiles(new_profiles_to_persist)
        if persist_mon_start_ts is not None:
            try:
                now_iso = datetime.now(timezone.utc).astimezone().isoformat()
                with self.connection(_bump_version=False) as wconn:
                    self._record_monitoring_started_ts(wconn, uid, persist_mon_start_ts, now_iso)
            except sqlite3.Error:
                pass

        # Adaptive tier thresholds (hit / mid / low)
        mature_plays = sorted(p["final_play"] for p in peer_series if p["age_hours"] >= 48.0)
        ref_plays = (
            mature_plays
            if len(mature_plays) >= 4
            else sorted(p["final_play"] for p in peer_series)
        )
        if ref_plays:
            n_ref = len(ref_plays)
            p75_ref = ref_plays[min(n_ref - 1, int(round((n_ref - 1) * 0.75)))]
            p35_ref = ref_plays[min(n_ref - 1, int(round((n_ref - 1) * 0.35)))]
            hit_play = self._nice_play_threshold(p75_ref, floor_val=5000)
            mid_play = self._nice_play_threshold(p35_ref, floor_val=2000)
            if mid_play >= hit_play:
                mid_play = max(1000, self._nice_play_threshold(hit_play * 0.4, floor_val=1000))
                if mid_play >= hit_play:
                    mid_play = max(1000, hit_play // 2)
        else:
            hit_play = 50000
            mid_play = 15000

        hit_count = 0
        mid_count = 0
        low_count = 0
        for p in peer_series:
            if p["final_play"] >= hit_play:
                p["tier"] = "hit"
                hit_count += 1
            elif p["final_play"] >= mid_play:
                p["tier"] = "mid"
                mid_count += 1
            else:
                p["tier"] = "low"
                low_count += 1

        # Per-checkpoint medians across peers for subtle column benchmark ticks
        checkpoint_medians: dict[str, Optional[int]] = {}
        for h in checkpoints:
            vals = sorted(
                pt["play"]
                for p in peer_series
                for pt in p["points"]
                if pt["hour"] == h
            )
            if vals:
                mid_i = len(vals) // 2
                med = (
                    vals[mid_i]
                    if len(vals) % 2 == 1
                    else int(round((vals[mid_i - 1] + vals[mid_i]) / 2))
                )
                checkpoint_medians[str(h)] = med
            else:
                checkpoint_medians[str(h)] = None

        target_cur_play = max(0, int(target_row["play_count"] or 0))
        target_p7d_view, _ = _resolve_video_play_count_7d_view(
            pubdate=target_pub,
            play_count=target_cur_play,
            stored_play_7d=target_row["play_count_7d"],
            stored_play_7d_ts=int(target_row["play_count_7d_ts"] or 0),
            stored_locked=int(target_row["play_count_7d_locked"] or 0),
            now_ts=now_epoch,
        )
        target_final_play = (
            max(target_cur_play, int(target_p7d_view))
            if target_p7d_view is not None
            else target_cur_play
        )
        target_like_cnt = max(0, int(target_row["like_count"] or 0))
        target_like_rate = (
            min(100.0, round(target_like_cnt * 100.0 / target_cur_play, 2))
            if target_cur_play > 0
            else 0.0
        )

        return {
            "bvid": bvid,
            "uid": uid,
            "account_name": account_name,
            "checkpoints": checkpoints,
            "horizon_hours": horizon,
            "peer_days": resolved_peer_days,
            "target_pubdate": target_pub,
            "target_age_hours": round(target_age_hours, 1),
            "target_duration": max(0, int(target_row["duration"] or 0)),
            "target_final_play": target_final_play,
            "target_like_rate": target_like_rate,
            "target_has_birth_tracking": target_has_birth
            and (len(target_points) >= 1 or target_live_point is not None),
            "monitoring_started_ts": monitoring_started_ts,
            "thresholds": {
                "hit_play": hit_play,
                "mid_play": mid_play,
            },
            "summary": {
                "hit_count": hit_count,
                "mid_count": mid_count,
                "low_count": low_count,
            },
            "checkpoint_medians": checkpoint_medians,
            "peer_count": len(peer_series),
            "target_title": str(target_row["title"] or bvid),
            "target_points": target_points,
            "target_live_point": target_live_point,
            "peer_series": peer_series,
        }

    def prune_old_snapshots(self, retention_days: Optional[int] = None) -> dict[str, int]:
        """Delete account and pulse snapshots older than retention_days while keeping newest 2 account snapshots per UID."""
        deleted_count = 0
        deleted_pulse = 0
        with self.connection(_scoped=True, _bump_version=False) as conn:
            if retention_days is None:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = 'snapshot_retention_days'"
                ).fetchone()
                raw_val = (
                    row["value"]
                    if row is not None
                    else DEFAULT_SETTINGS.get("snapshot_retention_days", "90")
                )
                resolved_days = _parse_retention_days(raw_val, default=90)
            else:
                resolved_days = max(0, int(retention_days))

            if resolved_days <= 0:
                return {"deleted_snapshots": 0, "retention_days": 0}

            cutoff_ts = int(time.time()) - resolved_days * 86400
            now_iso = datetime.now(timezone.utc).astimezone().isoformat()
            for uid, oldest_ts in self._snapshot_origins(conn):
                if oldest_ts >= cutoff_ts:
                    continue
                self._record_monitoring_started_ts(conn, uid, oldest_ts, now_iso)
                # Both the deletion range and the two protected IDs use the
                # existing UID/time index. Ties are resolved by the newest id.
                cur = conn.execute(
                    """
                    DELETE FROM account_snapshots
                    WHERE uid = ? AND collected_at_ts < ?
                      AND id NOT IN (
                          SELECT id FROM account_snapshots WHERE uid = ?
                          ORDER BY collected_at_ts DESC, id DESC LIMIT 2
                      )
                    """,
                    (uid, cutoff_ts, uid),
                )
                deleted_count += max(0, cur.rowcount)

            p_cur = conn.execute(
                "DELETE FROM video_pulse_snapshots WHERE collected_at_ts < ?",
                (cutoff_ts,),
            )
            deleted_pulse = max(0, p_cur.rowcount)

            # This connection holds the writer lock. Keep automatic planner
            # maintenance bounded even on older SQLite builds. Full ANALYZE
            # is reserved for explicit optimize() calls.
            conn.execute("PRAGMA analysis_limit=400")
            conn.execute("PRAGMA optimize")
        if deleted_count > 0 or deleted_pulse > 0:
            self._mark_global_dirty()
        return {"deleted_snapshots": deleted_count, "retention_days": resolved_days}

    def optimize(self) -> None:
        """Run SQLite query planner maintenance."""
        with self.connection(_bump_version=False) as conn:
            conn.execute("ANALYZE;")
            conn.execute("PRAGMA optimize;")


class _LazyDatabase:
    """Lazy proxy that defers default Database() creation until first attribute access."""

    def __init__(self) -> None:
        object.__setattr__(self, "_instance", None)
        object.__setattr__(self, "_lock", threading.Lock())

    def _get_instance(self) -> Database:
        inst = object.__getattribute__(self, "_instance")
        if inst is None:
            with object.__getattribute__(self, "_lock"):
                inst = object.__getattribute__(self, "_instance")
                if inst is None:
                    inst = Database()
                    object.__setattr__(self, "_instance", inst)
        return inst

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get_instance(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._get_instance(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._get_instance(), name)

    def __repr__(self) -> str:
        inst = object.__getattribute__(self, "_instance")
        if inst is None:
            return "<_LazyDatabase uninitialized>"
        return repr(inst)


db: Database = _LazyDatabase()  # type: ignore[assignment]
