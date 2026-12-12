import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.bilibili import collectors
from app.database import Database


NOW = 1_800_000_000
UID = "7101"


def _seed(db: Database) -> None:
    db.create_account(UID, enabled=True, set_active=True)
    cutoff = NOW - collectors.FAST_NEW_PUB_WINDOW_SEC
    old = NOW - 30 * 86400
    rows = [
        ("at_cutoff", UID, cutoff, 0, 0, 0),
        ("outside", UID, cutoff - 1, 0, 0, 0),
        ("future", UID, NOW + 1, 0, 0, 0),
        ("unknown", UID, 0, 0, 0, 0),
        ("online", UID, old, 3, 0, 0),
        ("rate", UID, old, 0, 80.0, 0),
        ("sticky", UID, old, 0, 0, NOW + 1),
        ("expired", UID, old, 2, 79.99, NOW),
        ("other_account", "7102", NOW, 9, 100.0, NOW + 60),
    ]
    rows.extend((f"cold_{i}", UID, old, 0, 0, 0) for i in range(100))
    with db.connection() as conn:
        conn.executemany(
            """
            INSERT INTO videos (bvid, uid, pubdate, last_online_count, play_rate_per_hour,
                                fast_until_ts, aid, title, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, '', '')
            """,
            rows,
        )


def test_pulse_sql_matches_full_scan_and_preserves_order_at_boundaries(tmp_path: Path):
    db = Database(tmp_path / "pulse.db")
    _seed(db)
    full = db.get_crawl_videos(UID)
    for now in (NOW, NOW + 0.5, NOW + 1, 1):
        candidates = collectors._load_fast_pulse_videos(db, UID, now)
        tiers, _ = collectors.summarize_video_tiers(full, now)
        assert candidates == [v for v in full if tiers[v["bvid"]] == collectors.TIER_FAST]
        assert "unknown" not in {v["bvid"] for v in candidates}
        if now == NOW:
            assert {v["bvid"] for v in candidates} == {
                "at_cutoff", "future", "online", "rate", "sticky",
            }
        actual = collectors.select_fast_pulse_videos(candidates, now, max_videos=4)
        expected = collectors.select_fast_pulse_videos(full, now, max_videos=4, tier_by_bvid=tiers)
        assert actual == expected
        expected_stats = collectors.select_stats_refresh_bvids(
            full, {v["bvid"] for v in expected}, now, quota=4, tiers_filter={collectors.TIER_FAST}
        )
        assert collectors.select_stats_refresh_bvids(
            candidates, set(), now, quota=4, tiers_filter={collectors.TIER_FAST}
        ) == expected_stats


@pytest.mark.parametrize("online_budget", [0, 1])
def test_pulse_skips_cold_rows_and_keeps_independent_stats_budget(tmp_path: Path, online_budget: int):
    db = Database(tmp_path / "pulse.db")
    _seed(db)
    recent = datetime.fromtimestamp(NOW - 10, tz=timezone.utc).isoformat()
    with db.connection() as conn:
        conn.execute("UPDATE videos SET online_backoff_until_ts = ? WHERE bvid = 'online'", (NOW + 1,))
        conn.execute("UPDATE videos SET last_checked_at = ? WHERE bvid = 'future'", (recent,))
        conn.execute("UPDATE videos SET stats_backoff_until_ts = ? WHERE bvid = 'rate'", (NOW + 1,))

    fetch = AsyncMock(return_value=([], [], [], {}, [], False))
    with (
        patch.object(collectors.time, "time", return_value=NOW),
        patch.object(collectors, "BilibiliClient", return_value=AsyncMock()),
        patch.object(collectors, "_fetch_video_batch", fetch),
        patch.object(collectors, "classify_video_tier", wraps=collectors.classify_video_tier) as classify,
        patch.object(collectors, "_get_showcase_bvids", side_effect=AssertionError),
        patch.object(collectors, "_get_newest_floor_bvids", side_effect=AssertionError),
        patch.object(db, "get_crawl_videos", side_effect=AssertionError),
    ):
        asyncio.run(collectors.CrawlService(db).run_fast_pulse(max_videos=online_budget, stats_quota=2))
    assert classify.call_count == 5
    fetch.assert_awaited_once()
    kwargs = fetch.await_args.kwargs
    assert kwargs["online_set"] == ({"rate"} if online_budget else set())
    assert kwargs["stat_set"] == {"online", "future"}
    assert [v["bvid"] for v in kwargs["work_videos"]] == ["rate"][:online_budget] + ["online", "future"]


def test_full_crawl_reuses_tiers_and_legacy_loaders_keep_working(tmp_path: Path):
    db = Database(tmp_path / "pulse.db")
    _seed(db)
    rows = db.get_crawl_videos(UID)
    for method in ("get_crawl_videos", "get_videos"):
        legacy = SimpleNamespace(**{method: lambda uid: rows})
        assert collectors._load_fast_pulse_videos(legacy, UID, NOW) is rows

    ctx = collectors.CrawlContext(
        uid=UID,
        db=db,
        client=AsyncMock(),
        settings={
            f"last_video_sync_ts_{UID}": str(NOW),
            f"video_sync_rule_{UID}": collectors.VIDEO_SYNC_RULE,
        },
    )
    with (
        patch.object(collectors.time, "time", return_value=NOW),
        patch.object(collectors, "_fetch_video_batch", AsyncMock(return_value=([], [], [], {}, [], False))),
        patch.object(collectors, "summarize_video_tiers", wraps=collectors.summarize_video_tiers) as summarize,
        patch.object(collectors, "_get_showcase_bvids", wraps=collectors._get_showcase_bvids) as showcase,
    ):
        asyncio.run(collectors.AllVideosOnlineCollector().collect(ctx))
    summarize.assert_called_once()
    showcase.assert_called_once()
    assert ctx.extra_metrics["tier_counts"]["t0"] == 5
    assert sum(ctx.extra_metrics["tier_counts"].values()) == len(rows)
