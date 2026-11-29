from pathlib import Path
import time

from fastapi.testclient import TestClient

from app.database import Database
from app.main import create_app


def _seed_launch_benchmark_db(db: Database, now_ts: int) -> str:
    uid = "3690980052044072"
    db.create_account(uid, account_name="凉小郁", enabled=True, set_active=True)

    # Monitoring started 10 days ago
    mon_start = now_ts - 10 * 86400
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO account_snapshots (
                uid, collected_at, collected_at_ts, follower_count, online_viewers_total,
                video_count, videos_succeeded, status
            ) VALUES (?, '2026-11-19T00:00:00+08:00', ?, 20000, 100, 5, 5, 'success')
            """,
            (uid, mon_start),
        )
        snap_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    # Videos: 1 old pre-monitoring, 4 peers (2 hits, 1 mid, 1 low), 1 new 7.5h video
    videos = [
        {
            "bvid": "BV1legacy",
            "aid": 1,
            "title": "早于监控起始的视频",
            "pubdate": mon_start - 5 * 86400,
            "duration": 100,
            "play_count": 500000,
            "like_count": 20000,
        },
        {
            "bvid": "BV1hit1",
            "aid": 2,
            "title": "爆款一号",
            "pubdate": now_ts - 6 * 86400,
            "duration": 102,
            "play_count": 280000,
            "like_count": 8000,
        },
        {
            "bvid": "BV1hit2",
            "aid": 3,
            "title": "爆款二号",
            "pubdate": now_ts - 5 * 86400,
            "duration": 98,
            "play_count": 110000,
            "like_count": 5000,
        },
        {
            "bvid": "BV1mid1",
            "aid": 4,
            "title": "中热一号",
            "pubdate": now_ts - 4 * 86400,
            "duration": 105,
            "play_count": 32000,
            "like_count": 2100,
        },
        {
            "bvid": "BV1low1",
            "aid": 5,
            "title": "平淡一号",
            "pubdate": now_ts - 3 * 86400,
            "duration": 88,
            "play_count": 6500,
            "like_count": 700,
        },
        {
            "bvid": "BV1new",
            "aid": 6,
            "title": "今日新稿",
            "pubdate": now_ts - int(7.5 * 3600),
            "duration": 157,
            "play_count": 3100,
            "like_count": 470,
        },
    ]
    db.upsert_videos(uid, videos)

    # Seed snapshots for peers (at 7h, 8h, and 24h after each video's pubdate) & new video (at 3h, 7.5h)
    with db.connection() as conn:
        peer_series = {
            "BV1hit1": (now_ts - 6 * 86400, [(7, 11000, 50), (8, 13000, 62), (24, 30000, 80)]),
            "BV1hit2": (now_ts - 5 * 86400, [(7, 14000, 75), (8, 16000, 88), (24, 42000, 103)]),
            "BV1mid1": (now_ts - 4 * 86400, [(7, 4500, 30), (8, 5500, 34), (24, 14000, 34)]),
            "BV1low1": (now_ts - 3 * 86400, [(7, 2200, 12), (8, 2800, 15), (24, 4800, 15)]),
            "BV1new": (now_ts - int(7.5 * 3600), [(3, 1800, 12), (7.5, 3100, 29)]),
        }
        for bvid, (pub, pts) in peer_series.items():
            for h, play, onl in pts:
                ts = pub + int(round(h * 3600))
                conn.execute(
                    """
                    INSERT INTO video_online_snapshots (
                        snapshot_id, bvid, collected_at_ts, online_count, online_raw, play_count, like_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (snap_id, bvid, ts, onl, str(onl + 1), play, int(play * 0.1)),
                )
    return uid


def test_launch_benchmark_same_age_and_presets(tmp_path: Path):
    db = Database(db_path=tmp_path / "bench.db")
    now_ts = int(time.time())
    _seed_launch_benchmark_db(db, now_ts)

    # 1. Auto same-age alignment for 7.5h new video
    res = db.get_video_launch_benchmark("BV1new", hours=None, now_ts=now_ts)
    assert res is not None
    assert res["mode"] == "same_age"
    assert res["hours"] == 7.5
    assert res["target_has_birth_tracking"] is True
    assert res["target_reached_checkpoint"] is True
    assert res["target"]["checkpoint_play"] == 3100
    assert res["target"]["checkpoint_max_online"] == 29
    # Legacy video before monitoring start must be excluded from peers
    peer_map = {p["bvid"]: p for p in res["peers"]}
    assert "BV1legacy" not in peer_map
    assert set(peer_map.keys()) == {"BV1hit1", "BV1hit2", "BV1mid1", "BV1low1"}
    # Linear interpolation between 7h (11000) and 8h (13000) => 12000 at 7.5h
    assert peer_map["BV1hit1"]["checkpoint_play"] == 12000
    assert peer_map["BV1hit1"]["checkpoint_max_online"] == 50
    assert peer_map["BV1hit2"]["checkpoint_play"] == 15000
    # Hit threshold zone should be computed from the 2 hit peers
    assert res["thresholds"]["hit_zone_min_play"] is not None
    assert res["thresholds"]["hit_zone_min_online"] is not None
    assert res["summary"]["play_percentile"] == 25.0

    # 2. Explicit 24h preset on 7.5h video: target stays visible with reached_checkpoint=False
    res_24 = db.get_video_launch_benchmark("BV1new", hours=24.0, now_ts=now_ts)
    assert res_24 is not None
    assert res_24["mode"] == "preset"
    assert res_24["hours"] == 24.0
    assert res_24["target_reached_checkpoint"] is False
    assert res_24["target"]["checkpoint_actual_hours"] == 7.5
    assert res_24["target"]["checkpoint_play"] == 3100
    peer_map_24 = {p["bvid"]: p for p in res_24["peers"]}
    assert peer_map_24["BV1hit1"]["checkpoint_play"] == 30000
    assert peer_map_24["BV1hit2"]["checkpoint_play"] == 42000

    # 3. Pre-monitoring legacy video: target_has_birth_tracking=False, peers still returned at 24h
    res_legacy = db.get_video_launch_benchmark("BV1legacy", hours=None, now_ts=now_ts)
    assert res_legacy is not None
    assert res_legacy["target_has_birth_tracking"] is False
    assert res_legacy["target"] is None
    assert res_legacy["hours"] == 24.0
    assert res_legacy["peer_count"] == 4

    # 4. Unknown video returns None
    assert db.get_video_launch_benchmark("BV1doesnotexist", now_ts=now_ts) is None


def test_launch_benchmark_api_endpoint(tmp_path: Path):
    db = Database(db_path=tmp_path / "bench_api.db")
    now_ts = int(time.time())
    _seed_launch_benchmark_db(db, now_ts)

    app = create_app(database=db, enable_scheduler=False)
    with TestClient(app) as client:
        r = client.get("/api/videos/BV1new/launch-benchmark")
        assert r.status_code == 200
        data = r.json()
        assert data["bvid"] == "BV1new"
        assert data["mode"] == "same_age"
        assert data["target"]["bvid"] == "BV1new"
        assert data["peer_count"] == 4

        r2 = client.get("/api/videos/BV1new/launch-benchmark?hours=24")
        assert r2.status_code == 200
        data2 = r2.json()
        assert data2["hours"] == 24.0
        assert data2["target_reached_checkpoint"] is False

        r404 = client.get("/api/videos/BV1unknown/launch-benchmark")
        assert r404.status_code == 404


def test_launch_benchmark_defaults_to_recent_90_days_peers(tmp_path: Path):
    db = Database(db_path=tmp_path / "bench_90d.db")
    now_ts = int(time.time())
    uid = "10086"
    db.create_account(uid, account_name="高产测试号", enabled=True, set_active=True)

    # Monitoring started 150 days ago
    mon_start = now_ts - 150 * 86400
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO account_snapshots (
                uid, collected_at, collected_at_ts, follower_count, online_viewers_total,
                video_count, videos_succeeded, status
            ) VALUES (?, '2026-07-01T00:00:00+08:00', ?, 50000, 100, 3, 3, 'success')
            """,
            (uid, mon_start),
        )
        snap_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    old_pub = now_ts - 120 * 86400
    recent_pub = now_ts - 10 * 86400
    new_pub = now_ts - 8 * 3600
    db.upsert_videos(
        uid,
        [
            {"bvid": "BV1old120d", "aid": 1, "title": "120天前老稿", "pubdate": old_pub, "duration": 90, "play_count": 50000},
            {"bvid": "BV1rec10d", "aid": 2, "title": "10天前近稿", "pubdate": recent_pub, "duration": 90, "play_count": 30000},
            {"bvid": "BV1target8h", "aid": 3, "title": "8小时新稿", "pubdate": new_pub, "duration": 90, "play_count": 4000},
        ],
    )
    with db.connection() as conn:
        for bvid, pub, play, onl in [
            ("BV1old120d", old_pub, 8000, 40),
            ("BV1rec10d", recent_pub, 6000, 30),
            ("BV1target8h", new_pub, 4000, 20),
        ]:
            conn.execute(
                """
                INSERT INTO video_online_snapshots (
                    snapshot_id, bvid, collected_at_ts, online_count, online_raw, play_count, like_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (snap_id, bvid, pub + 8 * 3600, onl, str(onl + 1), play, int(play * 0.1)),
            )

    # Default (90 days) excludes the 120-day-old peer
    res_90 = db.get_video_launch_benchmark("BV1target8h", hours=8.0, now_ts=now_ts)
    assert res_90 is not None
    assert res_90["peer_days"] == 90
    assert [p["bvid"] for p in res_90["peers"]] == ["BV1rec10d"]

    # Explicit peer_days=0 includes all tracked-from-birth peers
    res_all = db.get_video_launch_benchmark("BV1target8h", hours=8.0, peer_days=0, now_ts=now_ts)
    assert res_all is not None
    assert res_all["peer_days"] == 0
    assert {p["bvid"] for p in res_all["peers"]} == {"BV1rec10d", "BV1old120d"}


def test_launch_curve_db_and_api(tmp_path: Path):
    db = Database(db_path=tmp_path / "curve.db")
    now_ts = int(time.time())
    _seed_launch_benchmark_db(db, now_ts)

    res = db.get_video_launch_curve("BV1new", horizon_hours=72, now_ts=now_ts)
    assert res is not None
    assert res["checkpoints"] == [6, 12, 24, 48, 72]
    assert res["peer_days"] == 90
    assert res["peer_count"] == 4
    assert res["target_has_birth_tracking"] is True
    # 7.5h new video has a live tip between 6h and 12h
    assert res["target_live_point"] is not None
    assert res["target_live_point"]["hour"] == 7.5
    assert res["target_live_point"]["play"] == 3100
    # Each peer returns fixed-checkpoint (6/12/24/48/72h) play counts + tier classification
    peer_map = {p["bvid"]: p for p in res["peer_series"]}
    assert set(peer_map.keys()) == {"BV1hit1", "BV1hit2", "BV1mid1", "BV1low1"}
    assert peer_map["BV1hit1"]["tier"] == "hit"
    pts_hit1 = {pt["hour"]: pt["play"] for pt in peer_map["BV1hit1"]["points"]}
    assert pts_hit1[24] == 30000
    assert res["checkpoint_medians"]["24"] is not None
    assert res["summary"]["hit_count"] >= 1
    assert res["thresholds"]["hit_play"] > res["thresholds"]["mid_play"]

    # Legacy pre-monitoring video still returns peer_series with target_has_birth_tracking=False
    res_legacy = db.get_video_launch_curve("BV1legacy", horizon_hours=72, now_ts=now_ts)
    assert res_legacy is not None
    assert res_legacy["target_has_birth_tracking"] is False
    assert res_legacy["target_points"] == []
    assert res_legacy["target_live_point"] is None
    assert len(res_legacy["peer_series"]) >= 4

    # API test
    app = create_app(database=db, enable_scheduler=False)
    with TestClient(app) as client:
        r = client.get("/api/videos/BV1new/launch-curve?horizon_hours=72")
        assert r.status_code == 200
        body = r.json()
        assert body["bvid"] == "BV1new"
        assert body["checkpoints"] == [6, 12, 24, 48, 72]
        assert body["peer_count"] == 4
        assert len(body["peer_series"]) == 4

        r404 = client.get("/api/videos/BV1missing/launch-curve")
        assert r404.status_code == 404


