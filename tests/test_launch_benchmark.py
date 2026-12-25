from pathlib import Path
import json
import time

from fastapi.testclient import TestClient

from app.database import Database
from app.launch_forecast import forecast_launch_72h, resolve_launch_stage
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


def test_launch_profile_exact_parity_and_warming(tmp_path: Path):
    db = Database(db_path=tmp_path / "profile_parity.db")
    now_ts = int(time.time())
    uid = _seed_launch_benchmark_db(db, now_ts)

    # Also add pulse snapshots with flat runs to exercise lossless compression
    with db.connection() as conn:
        pub_hit1 = now_ts - 6 * 86400
        for mins in (60, 70, 80, 90, 120, 420, 480):
            conn.execute(
                """
                INSERT INTO video_pulse_snapshots (
                    uid, bvid, collected_at, collected_at_ts, online_count, online_raw, play_count, like_count
                ) VALUES (?, 'BV1hit1', '2026-11-23T00:00:00+08:00', ?, ?, ?, ?, ?)
                """,
                (uid, pub_hit1 + mins * 60, 18 if mins < 400 else 55, "19", 3000 if mins <= 120 else 11000, 300),
            )

    # Verify unused idx_video_pulse_uid_ts is not present
    with db.read_connection() as conn:
        idx_names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_video_pulse_uid_ts" not in idx_names

    # Warm settled profiles in batch (BV1low1 is exactly 72h old < 75h settle pad; BV1new is 7.5h)
    warmed = db.warm_launch_profiles_batch(batch_size=10, peer_days=90, now_ts=now_ts)
    assert warmed == 4  # BV1legacy + BV1hit1 + BV1hit2 + BV1mid1
    assert db.warm_launch_profiles_batch(batch_size=10, peer_days=90, now_ts=now_ts) == 0

    with db.read_connection() as conn:
        profile_bvids = {
            r[0]
            for r in conn.execute("SELECT bvid FROM video_launch_profiles").fetchall()
        }
        assert {"BV1legacy", "BV1hit1", "BV1hit2", "BV1mid1"}.issubset(profile_bvids)
        assert "BV1new" not in profile_bvids

        # Verify bit-exact parity between profile evaluation and direct SQL queries across many hours
        for check_h in (1.5, 6.0, 7.5, 12.0, 24.0, 48.0, 72.0):
            tol = 1800 if check_h <= 3.0 else (3600 if check_h <= 12.0 else 7200)
            for bvid, pub in [
                ("BV1hit1", now_ts - 6 * 86400),
                ("BV1hit2", now_ts - 5 * 86400),
                ("BV1mid1", now_ts - 4 * 86400),
            ]:
                target_ts = pub + int(round(check_h * 3600))
                direct_res = db._query_video_checkpoint_metrics(
                    conn, bvid, pub, target_ts, now_ts, tol
                )
                prof = db._load_launch_profiles_batch(conn, [(bvid, pub)])[bvid]
                prof_res = db._eval_launch_profile_checkpoint(
                    prof, pub, target_ts, now_ts, tol
                )
                assert prof_res == direct_res, f"Mismatch for {bvid} @ {check_h}h: {prof_res} != {direct_res}"

    # Verify deleting stale videos also cleans up video_launch_profiles
    db.delete_stale_videos(uid, {"BV1new", "BV1hit1", "BV1hit2", "BV1low1", "BV1legacy"})
    with db.read_connection() as conn:
        remaining = {
            r[0]
            for r in conn.execute("SELECT bvid FROM video_launch_profiles").fetchall()
        }
        assert "BV1mid1" not in remaining
    db.close()


def test_scoped_cache_invalidation_and_read_pool(tmp_path: Path):
    db = Database(db_path=tmp_path / "scoped_cache.db", read_pool_size=2, read_cache_kb=4000)
    now_ts = int(time.time())
    uid_a = _seed_launch_benchmark_db(db, now_ts)
    uid_b = "999999"
    db.create_account(uid_b, account_name="其他账号", enabled=True, set_active=False)
    db.upsert_videos(
        uid_b,
        [
            {
                "bvid": "BV1other1",
                "aid": 99,
                "title": "其他账号视频",
                "pubdate": now_ts - 3600,
                "duration": 60,
                "play_count": 500,
                "like_count": 50,
            }
        ],
    )

    # Verify persistent read connection pool reuses connection
    with db.read_connection() as c1:
        id1 = id(c1)
    with db.read_connection() as c2:
        id2 = id(c2)
    assert id1 == id2

    hist_calls = 0
    bench_calls = 0
    orig_hist = db.get_video_history_with_meta
    orig_bench = db.get_video_launch_benchmark

    def _counted_hist(*args, **kwargs):
        nonlocal hist_calls
        hist_calls += 1
        return orig_hist(*args, **kwargs)

    def _counted_bench(*args, **kwargs):
        nonlocal bench_calls
        bench_calls += 1
        return orig_bench(*args, **kwargs)

    db.get_video_history_with_meta = _counted_hist  # type: ignore[method-assign]
    db.get_video_launch_benchmark = _counted_bench  # type: ignore[method-assign]

    app = create_app(database=db, enable_scheduler=False)
    with TestClient(app) as client:
        # 1. Cold fetches populate caches
        r1 = client.get("/api/videos/BV1new/history?hours=24&max_points=320")
        assert r1.status_code == 200
        b1 = client.get("/api/videos/BV1new/launch-benchmark?hours=24")
        assert b1.status_code == 200
        assert hist_calls == 1
        assert bench_calls == 1

        # 2. Unrelated account crawl + event_bus tick must NOT bust BV1new's history or benchmark caches
        app.state.event_bus.publish("crawl_started", uid=uid_b)
        db.insert_snapshot(
            uid=uid_b,
            follower_count=1234,
            following_count=10,
            online_viewers_total=5,
            video_count=1,
            videos_succeeded=1,
            extra_metrics={},
            status="success",
            error_message=None,
            duration_ms=100,
            video_online_items=[
                {"bvid": "BV1other1", "online_count": 5, "online_raw": "6", "play_count": 600, "like_count": 60}
            ],
        )
        db.insert_video_pulse(
            uid=uid_b,
            video_online_items=[
                {"bvid": "BV1other1", "online_count": 6, "online_raw": "7", "play_count": 610, "like_count": 61}
            ],
        )
        app.state.event_bus.publish("snapshot", uid=uid_b)

        r2 = client.get("/api/videos/BV1new/history?hours=24&max_points=320")
        b2 = client.get("/api/videos/BV1new/launch-benchmark?hours=24")
        assert r2.status_code == 200
        assert b2.status_code == 200
        assert hist_calls == 1, "Unrelated account crawl must not invalidate BV1new history cache"
        assert bench_calls == 1, "Unrelated account crawl must not invalidate BV1new benchmark cache"

        # 3. Updating BV1new itself MUST immediately invalidate its history & benchmark caches
        db.insert_video_pulse(
            uid=uid_a,
            video_online_items=[
                {"bvid": "BV1new", "online_count": 42, "online_raw": "43", "play_count": 3500, "like_count": 500}
            ],
        )
        r3 = client.get("/api/videos/BV1new/history?hours=24&max_points=320")
        b3 = client.get("/api/videos/BV1new/launch-benchmark?hours=24")
        assert r3.status_code == 200
        assert b3.status_code == 200
        assert hist_calls == 2
        assert bench_calls == 2
        assert r3.json()["history"][-1]["online_count"] == 42


def _seed_rich_launch_db(db: Database, now_ts: int) -> str:
    """Seed an account with multi-checkpoint (0.5h..72h) telemetry including likes & online series."""
    uid = "888001"
    db.create_account(uid, account_name="预测验证号", enabled=True, set_active=True)
    mon_start = now_ts - 20 * 86400
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO account_snapshots (
                uid, collected_at, collected_at_ts, follower_count, online_viewers_total,
                video_count, videos_succeeded, status
            ) VALUES (?, '2026-11-10T00:00:00+08:00', ?, 50000, 120, 6, 6, 'success')
            """,
            (uid, mon_start),
        )
        snap_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    # 4 mature peers (2 hits, 1 mid, 1 low) + 1 mature backtest video + 1 young 6h target + 1 baby 0.2h video + 1 legacy
    vids = [
        ("BV1richHit1", 101, "爆款A", now_ts - 10 * 86400, 220000, 22000, 80),
        ("BV1richHit2", 102, "爆款B", now_ts - 9 * 86400, 165000, 15500, 70),
        ("BV1richMid1", 103, "中热A", now_ts - 8 * 86400, 45000, 3200, 20),
        ("BV1richLow1", 104, "普通A", now_ts - 7 * 86400, 12000, 700, 5),
        ("BV1richMat", 105, "已成熟回测稿", now_ts - 5 * 86400, 115000, 10500, 40),
        ("BV1richNew6", 106, "6h成长稿", now_ts - 6 * 3600, 16000, 1760, 72),
        ("BV1richBaby", 107, "12分钟新稿", now_ts - int(0.2 * 3600), 420, 48, 18),
        ("BV1richOld", 108, "监控前老稿", mon_start - 3 * 86400, 200000, 15000, 10),
    ]
    db.upsert_videos(
        uid,
        [
            {
                "bvid": b,
                "aid": aid,
                "title": t,
                "pubdate": pub,
                "duration": 120,
                "play_count": p,
                "like_count": lk,
            }
            for b, aid, t, pub, p, lk, _ in vids
        ],
    )

    # Hour-level curves: (hour, play, online, like)
    curves = {
        "BV1richHit1": [
            (0.5, 1200, 25, 132),
            (1.0, 2600, 40, 260),
            (2.0, 5800, 62, 612),
            (3.0, 10500, 95, 1129),
            (4.0, 16600, 130, 1800),
            (6.0, 32000, 160, 3360),
            (12.0, 78000, 120, 7800),
            (24.0, 130000, 90, 12800),
            (48.0, 162000, 50, 16000),
            (72.0, 175000, 30, 17400),
        ],
        "BV1richHit2": [
            (0.5, 1000, 22, 100),
            (1.0, 2200, 36, 220),
            (2.0, 4800, 54, 490),
            (3.0, 8800, 80, 920),
            (4.0, 14200, 105, 1480),
            (6.0, 26000, 128, 2650),
            (12.0, 62000, 96, 6100),
            (24.0, 102000, 70, 9900),
            (48.0, 126000, 38, 12000),
            (72.0, 136000, 24, 12800),
        ],
        "BV1richMid1": [
            (0.5, 900, 20, 72),
            (1.0, 1800, 30, 144),
            (2.0, 3100, 28, 230),
            (3.0, 4600, 32, 330),
            (4.0, 6300, 35, 440),
            (6.0, 10200, 36, 700),
            (12.0, 20500, 26, 1400),
            (24.0, 32000, 18, 2200),
            (48.0, 40000, 11, 2800),
            (72.0, 44000, 8, 3100),
        ],
        "BV1richLow1": [
            (0.5, 700, 16, 42),
            (1.0, 1300, 22, 78),
            (2.0, 1900, 15, 105),
            (3.0, 2500, 12, 132),
            (4.0, 3100, 10, 158),
            (6.0, 4300, 9, 215),
            (12.0, 6900, 6, 360),
            (24.0, 9300, 4, 510),
            (48.0, 11000, 3, 620),
            (72.0, 11800, 2, 680),
        ],
        "BV1richMat": [
            (0.5, 1100, 24, 115),
            (1.0, 2400, 38, 240),
            (2.0, 5200, 56, 540),
            (3.0, 9400, 82, 990),
            (4.0, 15000, 110, 1580),
            (6.0, 28000, 135, 2900),
            (12.0, 60000, 92, 5900),
            (24.0, 96000, 64, 9200),
            (48.0, 114000, 35, 10800),
            (72.0, 122000, 20, 11300),
        ],
        # Exact MLR check on BV1richNew6:
        # 0-1h: play=1000, like=100 -> lr1 = 0.10
        # 1-4h: play=4000 (+3000), like=460 (+360) -> mlr(1-4h) = 0.12 -> retention = 1.20
        "BV1richNew6": [
            (0.5, 480, 15, 50),
            (1.0, 1000, 24, 100),
            (2.0, 2000, 30, 220),
            (3.0, 3000, 40, 340),
            (4.0, 4000, 48, 460),
            (5.0, 10000, 64, 1100),
            (6.0, 16000, 72, 1760),
        ],
        "BV1richBaby": [
            (0.1, 180, 14, 20),
            (0.2, 420, 18, 48),
        ],
    }
    pub_map = {b: pub for b, _, _, pub, _, _, _ in vids}
    with db.connection() as conn:
        for bvid, pts in curves.items():
            pub = pub_map[bvid]
            for h, play, onl, lk in pts:
                ts = pub + int(round(h * 3600))
                conn.execute(
                    """
                    INSERT INTO video_online_snapshots (
                        snapshot_id, bvid, collected_at_ts, online_count, online_raw, play_count, like_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (snap_id, bvid, ts, onl, str(onl + 1), play, lk),
                )
    return uid


def test_launch_profile_v2_creation_v1_compat_and_upgrade(tmp_path: Path):
    db = Database(db_path=tmp_path / "profile_v2.db")
    now_ts = int(time.time())
    _seed_rich_launch_db(db, now_ts)

    pub = now_ts - 10 * 86400
    # 1. 3-tuple compatibility: produces v:2 first key, raw JSON-serializable lists, empty l, non-empty os
    raw_3 = db._build_launch_profile_from_series(
        pub,
        [(pub + 3600, 1000, 20), (pub + 7200, 2500, 35), (pub + 10800, 2500, 36)],
    )
    assert list(raw_3.keys())[0] == "v"
    assert raw_3["v"] == 2
    assert raw_3["l"] == []
    assert len(raw_3["os"]) >= 2
    assert json.loads(json.dumps(raw_3, separators=(",", ":"))) == raw_3

    # 2. 4-tuple creation: compresses l with flat-run rule and samples os cleanly
    raw_4 = db._build_launch_profile_from_series(
        pub,
        [
            (pub + 3600, 1000, 20, 100),
            (pub + 3900, 1000, 20, 100),
            (pub + 4200, 1000, 20, 100),
            (pub + 4500, 1200, 30, 125),
        ],
    )
    assert raw_4["v"] == 2
    assert raw_4["p"] == [[3600, 1000], [4200, 1000], [4500, 1200]]
    assert raw_4["l"] == [[3600, 100], [4200, 100], [4500, 125]]
    assert raw_4["os"][0] == [3600, 20]
    assert raw_4["os"][-1] == [4500, 30]

    # 3. Insert legacy v1 profile for BV1richHit1 and verify live HTTP/DB read does NOT rewrite it
    v1_payload = {
        "v": 1,
        "o": [[3600, 40], [10800, 95], [21600, 160]],
        "p": [[3600, 2600], [10800, 10500], [21600, 32000], [86400, 130000], [259200, 175000]],
        "c": {"6": 160, "12": 120, "24": 90, "48": 50, "72": 30},
    }
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO video_launch_profiles (bvid, pubdate, horizon_hours, profile_json, updated_at_ts)
            VALUES (?, ?, 72, ?, ?)
            """,
            ("BV1richHit1", pub, json.dumps(v1_payload, separators=(",", ":")), now_ts - 100),
        )

    res = db.get_video_launch_benchmark("BV1richNew6", hours=6.0, now_ts=now_ts)
    assert res is not None
    hit1_peer = next(p for p in res["peers"] if p["bvid"] == "BV1richHit1")
    assert hit1_peer["checkpoint_play"] == 32000
    assert hit1_peer["checkpoint_like"] is None
    assert hit1_peer["checkpoint_like_rate"] is None
    assert hit1_peer["cur_online"] == 160  # fallback from v1 "c" map at 6h

    # Verify v1 row in SQLite was NOT synchronously rewritten during live read
    with db.read_connection() as conn:
        stored_json = conn.execute(
            "SELECT profile_json FROM video_launch_profiles WHERE bvid = 'BV1richHit1'"
        ).fetchone()[0]
    assert stored_json.startswith('{"v":1,')

    # 4. warm_launch_profiles_batch upgrades v1 -> v2 and returns 0 on second pass
    upgraded = db.warm_launch_profiles_batch(batch_size=20, peer_days=90, now_ts=now_ts)
    assert upgraded >= 1
    with db.read_connection() as conn:
        upgraded_json = conn.execute(
            "SELECT profile_json FROM video_launch_profiles WHERE bvid = 'BV1richHit1'"
        ).fetchone()[0]
    assert upgraded_json.startswith('{"v":2,')
    assert db.warm_launch_profiles_batch(batch_size=20, peer_days=90, now_ts=now_ts) == 0
    db.close()


def test_launch_benchmark_momentum_mlr_and_hit_zone_thresholds(tmp_path: Path):
    db = Database(db_path=tmp_path / "momentum.db")
    now_ts = int(time.time())
    _seed_rich_launch_db(db, now_ts)

    # 1h checkpoint: baseline metrics populated, post-1h multipliers & MLR are None
    res_1h = db.get_video_launch_benchmark("BV1richNew6", hours=1.0, now_ts=now_ts)
    assert res_1h is not None
    assert res_1h["stage"]["code"] == "gate1_probe"
    t1 = res_1h["target"]
    assert t1["checkpoint_play"] == 1000
    assert t1["play_1h"] == 1000
    assert t1["max_online_1h"] == 24
    assert t1["checkpoint_like"] == 100
    assert t1["checkpoint_like_rate"] == 10.0
    assert t1["play_mult_vs_1h"] is None
    assert t1["online_mult_vs_1h"] is None
    assert t1["mlr_1_4h_retention"] is None

    # 3h checkpoint: momentum ratios and 1-3h marginal like-rate retention
    res_3h = db.get_video_launch_benchmark("BV1richNew6", hours=3.0, now_ts=now_ts)
    assert res_3h is not None
    assert res_3h["stage"]["code"] == "gate2_push"
    t3 = res_3h["target"]
    assert t3["checkpoint_play"] == 3000
    assert t3["play_1h"] == 1000
    assert t3["max_online_1h"] == 24
    assert t3["cur_online"] == 40
    assert t3["play_mult_vs_1h"] == 3.0
    assert t3["online_mult_vs_1h"] == round(40 / 24, 2)
    assert t3["recent_vel_per_hour"] == 1000.0
    assert t3["vel_retention_vs_1h"] == 1.0
    # 0-1h lr = 100/1000 = 0.10; 1-3h mlr = (340-100)/(3000-1000) = 0.12 => retention 1.2
    assert t3["mlr_1_4h_retention"] == 1.2

    # 6h checkpoint: 1-4h retention locked to [1h..4h] window + momentum hit-zone thresholds
    res_6h = db.get_video_launch_benchmark("BV1richNew6", hours=6.0, now_ts=now_ts)
    assert res_6h is not None
    t6 = res_6h["target"]
    assert t6["play_mult_vs_1h"] == 16.0
    assert t6["online_mult_vs_1h"] == 3.0
    assert t6["mlr_1_4h_retention"] == 1.2
    assert t6["recent_vel_per_hour"] == 6000.0
    assert res_6h["thresholds"]["hit_zone_min_play_mult"] is not None
    assert res_6h["thresholds"]["hit_zone_min_online_mult"] is not None
    assert res_6h["thresholds"]["hit_zone_min_like_rate"] is not None
    db.close()


def test_stage_and_forecast_invariants_across_all_horizons_and_edge_cases(tmp_path: Path):
    # 1. Stage boundary verification
    assert resolve_launch_stage(0.5)["code"] == "private_base"
    assert resolve_launch_stage(0.9)["code"] == "private_base"
    assert resolve_launch_stage(1.0)["code"] == "gate1_probe"
    assert resolve_launch_stage(2.9)["code"] == "gate1_probe"
    assert resolve_launch_stage(3.0)["code"] == "gate2_push"
    assert resolve_launch_stage(7.9)["code"] == "gate2_push"
    assert resolve_launch_stage(8.0)["code"] == "gate3_breakout"
    assert resolve_launch_stage(23.9)["code"] == "gate3_breakout"
    assert resolve_launch_stage(24.0)["code"] == "settled"
    assert resolve_launch_stage(72.0)["code"] == "settled"

    db = Database(db_path=tmp_path / "forecast_inv.db")
    now_ts = int(time.time())
    _seed_rich_launch_db(db, now_ts)

    # 2. Mature video across all stages: backtest for <72h, settled exact readout at 72h
    for h in (0.5, 1.0, 3.0, 6.0, 24.0, 72.0):
        res = db.get_video_launch_benchmark("BV1richMat", hours=h, now_ts=now_ts)
        assert res is not None
        fc = res["forecast"]
        assert fc is not None
        cp_play = res["target"]["checkpoint_play"]
        assert fc["pred_p25"] >= cp_play
        assert fc["pred_p25"] <= fc["pred_p50"] <= fc["pred_p75"]
        assert 0.0 <= fc["hit_probability"] <= 100.0
        assert fc["hit_play_threshold"] == res["thresholds"]["hit_play"]
        assert fc["confidence_level"] in ("low", "medium", "high", "very_high")
        assert 2 <= len(fc["signals"]) <= 4
        if h < 72.0:
            assert fc["is_backtest"] is True
            assert fc["is_settled"] is False
            assert fc["actual_final_play"] == res["target"]["final_play"]
            assert fc["peer_train_count"] == 4
        else:
            assert fc["is_settled"] is True
            assert fc["is_backtest"] is False
            expected_settled = max(cp_play, res["target"]["final_play"])
            assert fc["pred_p25"] == fc["pred_p50"] == fc["pred_p75"] == expected_settled
            assert fc["confidence_score"] == 100
            assert fc["confidence_level"] == "very_high"
            assert fc["confidence_label"] == "已满72h结算"
            assert fc["hit_probability"] == (100.0 if expected_settled >= fc["hit_play_threshold"] else 0.0)

    # 3. Unreached-checkpoint protection: 6h video viewing 24h preset keeps scatter at 24h
    #    while stage & forecast evaluate honestly at h_eval = 6.0h!
    res_unreached = db.get_video_launch_benchmark("BV1richNew6", hours=24.0, now_ts=now_ts)
    assert res_unreached is not None
    assert res_unreached["hours"] == 24.0
    assert res_unreached["target_reached_checkpoint"] is False
    peer_hit1_24 = next(p for p in res_unreached["peers"] if p["bvid"] == "BV1richHit1")
    assert peer_hit1_24["checkpoint_play"] == 130000  # scatter stays at 24h preset
    assert res_unreached["stage"]["eval_hours"] == 6.0
    assert res_unreached["stage"]["code"] == "gate2_push"
    fc_u = res_unreached["forecast"]
    assert fc_u is not None
    assert fc_u["eval_hours"] == 6.0
    assert fc_u["is_backtest"] is False
    assert fc_u["is_settled"] is False
    assert fc_u["pred_p25"] >= res_unreached["target"]["checkpoint_play"]
    assert fc_u["pred_p25"] <= fc_u["pred_p50"] <= fc_u["pred_p75"]
    # Compare with direct 6h request: forecast must match since h_eval is 6.0h in both!
    res_6h = db.get_video_launch_benchmark("BV1richNew6", hours=6.0, now_ts=now_ts)
    assert res_6h is not None and res_6h["forecast"] is not None
    assert fc_u["pred_p50"] == res_6h["forecast"]["pred_p50"]
    assert fc_u["hit_probability"] == res_6h["forecast"]["hit_probability"]

    # 4. Very young video (<0.5h): clamps eval_hours=0.5 and caps confidence <= 30 ("low")
    res_baby = db.get_video_launch_benchmark("BV1richBaby", hours=None, now_ts=now_ts)
    assert res_baby is not None
    assert res_baby["stage"]["code"] == "private_base"
    fc_baby = res_baby["forecast"]
    assert fc_baby is not None
    assert fc_baby["eval_hours"] == 0.5
    assert fc_baby["confidence_score"] <= 30
    assert fc_baby["confidence_level"] == "low"
    assert fc_baby["confidence_label"] == "早期参考"

    # 5. Legacy pre-monitoring video: target=None => forecast=None, stage still valid
    res_old = db.get_video_launch_benchmark("BV1richOld", hours=None, now_ts=now_ts)
    assert res_old is not None
    assert res_old["target"] is None
    assert res_old["forecast"] is None
    assert res_old["stage"]["code"] == "settled"
    db.close()


def test_forecast_engine_direct_edge_cases():
    base_feat = {
        "pubdate": 1764000000,
        "play_h": 8000,
        "max_online_h": 65,
        "cur_online_h": 50,
        "recent_vel_h": 1800.0,
        "play_1h": 2000,
        "max_online_1h": 35,
        "like_h": None,
        "like_1h": None,
        "mlr_1_4h_retention": None,
    }
    # 1. Cold-start (0 peers) + missing likes => no ZeroDivisionError, like signals suppressed
    fc_cold = forecast_launch_72h(
        base_feat,
        [],
        eval_hours=4.0,
        hit_play=50000,
        target_age_hours=4.0,
        actual_final_play=8000,
    )
    assert fc_cold["peer_train_count"] == 0
    assert fc_cold["pred_p25"] >= 8000
    assert fc_cold["pred_p25"] <= fc_cold["pred_p50"] <= fc_cold["pred_p75"]
    assert 0.0 <= fc_cold["hit_probability"] <= 100.0
    sig_keys = {s["key"] for s in fc_cold["signals"]}
    assert "like_rate" not in sig_keys
    assert "mlr_retention" not in sig_keys

    # 2. Small-peer shrinkage (1 and 2 peers)
    peer1 = {**base_feat, "play_h": 6000, "play_72h": 48000}
    peer2 = {**base_feat, "play_h": 12000, "play_72h": 110000}
    for peers in ([peer1], [peer1, peer2]):
        fc_small = forecast_launch_72h(
            base_feat,
            peers,
            eval_hours=4.0,
            hit_play=50000,
            target_age_hours=4.0,
            actual_final_play=8000,
        )
        assert fc_small["peer_train_count"] == len(peers)
        assert fc_small["pred_p25"] >= 8000
        assert fc_small["pred_p25"] <= fc_small["pred_p50"] <= fc_small["pred_p75"]
        assert 0.0 <= fc_small["hit_probability"] <= 100.0

    # 3. Already >= hit_play => exact hit_probability == 100.0
    fc_already_hit = forecast_launch_72h(
        {**base_feat, "play_h": 60000},
        [peer1, peer2],
        eval_hours=6.0,
        hit_play=50000,
        target_age_hours=6.0,
        actual_final_play=60000,
    )
    assert fc_already_hit["hit_probability"] == 100.0
    assert fc_already_hit["pred_p25"] >= 60000

    # 4. Collinear online attribution safety:
    #    - online terms (f_onl_g, f_onl_hld, f_onl_brk) merge into a single "online" signal
    #    - 0 current viewers at 6h must never show a spurious upward "online_breakout" signal
    #    - genuine >=1.0x breakout surfaces the "× 首小时" ratio concisely in the merged signal
    fc_zero_onl = forecast_launch_72h(
        {
            **base_feat,
            "play_h": 2000,
            "max_online_h": 12,
            "cur_online_h": 0,
            "max_online_1h": 10,
            "recent_vel_h": 80.0,
        },
        [peer1, peer2],
        eval_hours=6.0,
        hit_play=50000,
        target_age_hours=6.0,
        actual_final_play=2000,
    )
    zero_sigs = {s["key"]: s for s in fc_zero_onl["signals"]}
    assert "online_breakout" not in zero_sigs
    assert "online" in zero_sigs
    assert zero_sigs["online"]["direction"] == "down"

    fc_breakout = forecast_launch_72h(
        {
            **base_feat,
            "play_h": 12000,
            "max_online_h": 95,
            "cur_online_h": 90,
            "max_online_1h": 35,
            "recent_vel_h": 3200.0,
        },
        [peer1, peer2],
        eval_hours=6.0,
        hit_play=50000,
        target_age_hours=6.0,
        actual_final_play=12000,
    )
    brk_sigs = {s["key"]: s for s in fc_breakout["signals"]}
    assert "online_breakout" not in brk_sigs
    assert "online" in brk_sigs
    assert brk_sigs["online"]["direction"] == "up"
    assert "首小时" in brk_sigs["online"]["detail"]





