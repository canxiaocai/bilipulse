from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import time
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.auth import AdminVerifyRateLimiter
from app.bilibili.client import (
    BilibiliAPIError,
    BilibiliClient,
    _extract_cids_from_pages,
    _safe_nonneg_int,
    parse_cookie_header,
    parse_online_count,
    parse_video_identifier,
)
from app.bilibili.collectors import AllVideosOnlineCollector, CrawlContext
from app.bilibili.zones import (
    _DYNAMIC_V2_PRIMARY,
    _DYNAMIC_V2_SUB,
    merge_channel_kv,
    resolve_video_zone,
)
from app.config import STATIC_DIR
from app.database import (
    BJT_TZ,
    SEVEN_DAY_WINDOW_SECONDS,
    Database,
    _compute_play_count_7d_update,
    _compute_play_rate_update,
    _resolve_video_play_count_7d_view,
)
from app.earnings import DEFAULT_CAMPAIGN_ID, compute_campaign_earnings, get_campaign
from app.events import LiveEventBus
from app.main import create_app


def test_earnings_hamilton_allocation_dedup_and_freeze_guard(tmp_path: Path, monkeypatch):
    camp = get_campaign(DEFAULT_CAMPAIGN_ID)
    assert camp is not None

    # Exact largest-remainder allocation sum == estimated_payout (3 videos @ 3334 plays)
    vids3 = [
        {
            "bvid": f"BV1ham{i:06d}",
            "title": f"v{i}",
            "pubdate": camp.start_ts + 1000 + i,
            "play_count": 3334,
            "like_count": 100,
            "reply_count": 0,
            "tags": [camp.tag],
            "tags_synced_at": "2026-12-01T00:00:00+08:00",
        }
        for i in range(3)
    ]
    # Also include duplicate bvid with lower play_count to verify dedup
    vids3_dup = vids3 + [{**vids3[0], "play_count": 100}]
    res = compute_campaign_earnings(camp, vids3_dup, uid="1", now_ts=camp.start_ts + 86400)
    assert res["summary"]["qualified_video_count"] == 3
    alloc_sum = round(sum(v["allocated_estimated_payout"] for v in res["videos"]), 2)
    assert alloc_sum == res["summary"]["estimated_payout"]

    # Freeze immutability in DB (overwrite=False preserves first freeze, overwrite=True updates)
    db = Database(db_path=tmp_path / "freeze.db")
    f1 = db.save_earnings_frozen_snapshot("100", camp.id, {"v": 1})
    f2 = db.save_earnings_frozen_snapshot("100", camp.id, {"v": 2}, overwrite=False)
    assert f1 == f2
    assert db.get_earnings_frozen_snapshot("100", camp.id)["v"] == 1
    db.save_earnings_frozen_snapshot("100", camp.id, {"v": 3}, overwrite=True)
    assert db.get_earnings_frozen_snapshot("100", camp.id)["v"] == 3

    # Router refuses to permanently freeze an ended campaign when unsynced videos remain
    monkeypatch.setenv("BILI_ADMIN_PASSWORD", "pw-freeze")
    monkeypatch.setenv("BILI_EARNINGS_UID", "100")
    db.create_account("100", account_name="Owner", enabled=True, set_active=True)
    db.upsert_videos(
        "100",
        [
            {
                "bvid": "BV1unsynced1",
                "aid": 1,
                "title": "Unsynced",
                "pubdate": camp.start_ts + 3600,
                "play_count": 5000,
            }
        ],
    )
    app = create_app(database=db, enable_scheduler=False)
    monkeypatch.setattr("app.routers.earnings.time.time", lambda: camp.effective_stats_end_ts + 3600)
    with TestClient(app) as client:
        assert client.post("/api/admin/verify", json={"password": "pw-freeze"}).status_code == 200
        # Delete the prior manual frozen snapshot so router computes fresh
        with db.connection() as conn:
            conn.execute("DELETE FROM earnings_frozen_snapshots WHERE uid = '100'")
        r = client.get("/api/earnings?uid=100&sync_missing=false")
        assert r.status_code == 200
        body = r.json()
        assert body["summary"]["tags_unsynced_count"] == 1
        assert body["period"]["frozen"] is False
        assert db.get_earnings_frozen_snapshot("100", camp.id) is None
    db.close()


def test_database_velocity_7d_downsampling_causality_and_caches(tmp_path: Path):
    # 1) Play-rate velocity conservation across short-interval increments
    play, rate, ts, fast_u, hot_u, streak, base_play = 1000, 0.0, 1000, 0, 0, 0, 1000
    for step in range(1, 6):
        now_t = 1000 + step * 120
        play, rate, ts, fast_u, hot_u, streak, base_play = _compute_play_rate_update(
            old_play=play,
            new_play=1000 + step * 10,
            old_play_ts=ts,
            now_ts=now_t,
            old_rate=rate,
            old_fast_until=fast_u,
            old_hot_until=hot_u,
            old_zero_streak=streak,
            old_base_play=base_play,
        )
    assert play == 1050
    assert rate == 300.0
    assert fast_u > 1000 and hot_u > 1000

    # 2) 7-day play count view does NOT prematurely claim "locked" at 10h gap while still settleable
    pub = 1_700_000_000
    target = pub + SEVEN_DAY_WINDOW_SECONDS
    pre_ts = target - 10 * 3600
    view_early = _resolve_video_play_count_7d_view(
        pubdate=pub,
        play_count=50000,
        stored_play_7d=50000,
        stored_play_7d_ts=pre_ts,
        stored_locked=0,
        now_ts=target + 3600,
    )
    assert view_early[1] != "locked"

    # 3) Downsampler hard length bound <= max_points even at default max_points=320
    stride_set = {min(967, round(k * (968 / 280))) for k in range(280)}
    free = [i for i in range(1, 967) if i not in stride_set]
    i_min_o, i_max_o, i_fp, i_min_p, i_max_p, i_fl, i_min_l, i_max_l, i_lp, i_ll = (
        free[0], free[1], free[2], free[3], free[4], free[5], free[6], free[7], free[-2], free[-1]
    )
    rows = []
    for i in range(1000):
        o = 0 if i == i_min_o else (999 if i == i_max_o else 50)
        p = None if (i < i_fp or i > i_lp) else (10 if i == i_min_p else (99999 if i == i_max_p else 500))
        l = None if (i < i_fl or i > i_ll) else (5 if i == i_min_l else (8888 if i == i_max_l else 100))
        rows.append({"collected_at_ts": 1_700_000_000 + i * 60, "online_count": o, "play_count": p, "like_count": l})
    ds = Database._downsample_video_history(rows, max_points=320)
    assert len(ds) <= 320
    assert ds[0] == rows[0] and ds[-1] == rows[-1]
    assert max(r["online_count"] for r in ds) == 999
    assert min(r["online_count"] for r in ds) == 0

    # 4) Launch profile parity on same-second tie + late backfill invalidation
    db = Database(db_path=tmp_path / "invariants.db")
    now_ts = int(time.time())
    uid = "1001"
    db.create_account(uid, account_name="T", enabled=True, set_active=True)
    vpub = now_ts - 5 * 86400
    db.upsert_videos(uid, [{"bvid": "BV1tie000001", "aid": 1, "title": "tie", "pubdate": vpub, "duration": 60, "play_count": 2000}])
    t24 = vpub + 24 * 3600
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO account_snapshots (uid, collected_at, collected_at_ts, follower_count, online_viewers_total, video_count, videos_succeeded, status) VALUES (?, '2026-11-01T00:00:00+08:00', ?, 100, 10, 1, 1, 'success')",
            (uid, t24),
        )
        sid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO video_online_snapshots (snapshot_id, bvid, collected_at_ts, online_count, online_raw, play_count, like_count) VALUES (?, 'BV1tie000001', ?, 10, '11', 1000, 50)",
            (sid, t24),
        )
        conn.execute(
            "INSERT INTO video_pulse_snapshots (uid, bvid, collected_at, collected_at_ts, online_count, online_raw, play_count, like_count) VALUES (?, 'BV1tie000001', '2026-11-01T00:00:00+08:00', ?, 12, '13', 1200, 60)",
            (uid, t24),
        )
    db.warm_launch_profiles_batch(batch_size=10, peer_days=90, now_ts=now_ts)
    with db.read_connection() as conn:
        direct = db._query_video_checkpoint_metrics(conn, "BV1tie000001", vpub, t24, now_ts, 7200)
        prof = db._load_launch_profiles_batch(conn, [("BV1tie000001", vpub)])["BV1tie000001"]
        from_prof = db._eval_launch_profile_checkpoint(prof, vpub, t24, now_ts, 7200)
    assert direct == from_prof == (1200, 12)

    # 5) get_follower_daily_changes respects now_ts upper bound (no future leak)
    uid2 = "2002"
    db.create_account(uid2, account_name="Daily", enabled=True, set_active=False)
    t_noon = int(datetime(2026, 12, 6, 12, 0, 0, tzinfo=BJT_TZ).timestamp())
    t_late = int(datetime(2026, 12, 6, 23, 50, 0, tzinfo=BJT_TZ).timestamp())
    t_yest = int(datetime(2026, 12, 5, 23, 50, 0, tzinfo=BJT_TZ).timestamp())
    with db.connection() as conn:
        for ts_val, fc in [(t_yest, 1000), (t_noon, 1050), (t_late, 1500)]:
            conn.execute(
                "INSERT INTO account_snapshots (uid, collected_at, collected_at_ts, follower_count, online_viewers_total, video_count, videos_succeeded, status) VALUES (?, '2026-12-06T00:00:00+08:00', ?, ?, 0, 0, 0, 'success')",
                (uid2, ts_val, fc),
            )
    assert db.get_follower_daily_changes(uid2, now_ts=t_noon)["today"] == 50

    # 6) Intra-batch duplicate play_count monotonicity & partial-stats preservation
    db.upsert_videos(uid, [{"bvid": "BV1mono00001", "aid": 2, "title": "m", "pubdate": vpub, "play_count": 50, "like_count": 100, "coin_count": 200}])
    db.upsert_videos(uid, [{"bvid": "BV1mono00001", "aid": 2, "title": "m", "pubdate": vpub, "like_count": 150}])
    v_partial = {v["bvid"]: v for v in db.get_videos(uid)}["BV1mono00001"]
    assert v_partial["like_count"] == 150 and v_partial["coin_count"] == 200

    db.update_video_stats_batch([
        {"bvid": "BV1mono00001", "play_count": 500, "like_count": 150, "coin_count": 200},
        {"bvid": "BV1mono00001", "play_count": 100, "like_count": 150, "coin_count": 200},
    ])
    v_mono = {v["bvid"]: v for v in db.get_videos(uid)}["BV1mono00001"]
    assert v_mono["play_count"] == 500

    # 7) _bvid_versions LRU eviction never rolls back version tuple
    v0 = db.get_bvid_version("BV_LRU_CHECK")
    db._mark_uid_dirty(uid, bvids=["BV_LRU_CHECK"])
    v1 = db.get_bvid_version("BV_LRU_CHECK")
    db._mark_uid_dirty(uid, bvids=[f"BV_FILL_{i}" for i in range(16385)])
    v2 = db.get_bvid_version("BV_LRU_CHECK")
    assert v1 != v0 and v2 != v0 and v2[0] > v0[0]

    # 8) delete_stale_videos pops _bvid_uid_map & delete_account deletes earnings_frozen_snapshots
    db.save_earnings_frozen_snapshot(uid, "2026-p1", {"summary": {"total_play": 999}})
    db.delete_stale_videos(uid, set(), allow_empty=True)
    assert db.get_video_uid_cached("BV1tie000001") is None
    db.delete_account(uid, delete_data=True)
    assert db.get_earnings_frozen_snapshot(uid, "2026-p1") is None
    assert db.get_dashboard_videos(uid2, top_limit=0)[0] == []
    db.close()


def test_client_collectors_and_zones_invariants(tmp_path: Path):
    # WBI short key raises BilibiliAPIError instead of IndexError
    client = BilibiliClient()
    try:
        client.sign_wbi_params({"mid": 1}, "short", "key")
        assert False, "Expected BilibiliAPIError"
    except BilibiliAPIError:
        pass

    # Numeric, cookie & identifier parsers
    assert parse_online_count("-5") == 0
    assert parse_online_count("inf") == 0
    assert _safe_nonneg_int(float("inf")) == 0
    assert _safe_nonneg_int(True) == 0
    assert _extract_cids_from_pages([{"cid": 123, "page": None}]) == [{"cid": 123, "page": 1, "part": ""}]
    parsed_ck = parse_cookie_header("=abc; SESSDATA=xyz; Bad\r\nKey=1")
    assert "" not in parsed_ck and parsed_ck == {"SESSDATA": "xyz"}
    assert parse_video_identifier("https://evil.com/av12345") == {}
    assert parse_video_identifier("Share av123 https://b23.tv/realVideo") == {"short_url": "https://b23.tv/realVideo"}

    # Zone resolution consistency + bool/inf safety + disjoint dynamic merge
    z_lookup = resolve_video_zone(tid=201, tid_v2=9999, tname="科学科普", tname_v2="新分区")
    z_db = resolve_video_zone(tid=201, tid_v2=9999)
    assert z_lookup == z_db
    assert z_lookup["zone_primary"] == "知识"
    assert resolve_video_zone(tid=True) == {"zone_primary": "", "zone_sub": "", "zone_version": ""}
    assert resolve_video_zone(tid=float("inf")) == {"zone_primary": "", "zone_sub": "", "zone_version": ""}
    try:
        merge_channel_kv([{"tid": 1001, "name": "影视", "sub": [{"tid": 1001, "name": "冲突子区"}]}])
        assert 1001 not in _DYNAMIC_V2_SUB
    finally:
        _DYNAMIC_V2_PRIMARY.pop(1001, None)
        _DYNAMIC_V2_SUB.pop(1001, None)

    # Collector: anomalous empty upstream response does NOT wipe cached videos when reported_count > 0
    db = Database(db_path=tmp_path / "coll.db")
    uid = "777001"
    db.create_account(uid, account_name="Safe", enabled=True, set_active=True)
    db.upsert_videos(uid, [{"bvid": "BV1keep00001", "aid": 1, "title": "Keep", "pubdate": int(time.time()) - 3600, "play_count": 1000, "cids": [{"cid": 11, "page": 1, "part": "P1"}]}])
    mock_client = AsyncMock()
    mock_client.get_all_videos.return_value = []
    mock_client.get_video_online_total.side_effect = BilibiliAPIError("blocked", code=412)
    ctx = CrawlContext(
        uid=uid,
        client=mock_client,
        db=db,
        settings=db.get_all_settings(),
        force_sync_videos=True,
        extra_metrics={"archive_count_reported": 10},
    )
    asyncio.run(AllVideosOnlineCollector().collect(ctx))
    assert len(db.get_videos(uid)) == 1
    assert ctx.online_viewers_total is None  # total 412 failure must NOT fabricate 0
    db.close()


def test_auth_revocation_rate_limit_sse_privacy_and_router_caches(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BILI_TRUST_PROXY", "true")
    db = Database(db_path=tmp_path / "auth_router.db")
    db.create_account("111", account_name="A", enabled=True, set_active=True)
    db.update_settings({"cookie": "SESSDATA=super_secret_admin_cookie"})
    app = create_app(database=db, enable_scheduler=False)

    with TestClient(app) as client:
        # 1) Non-ASCII digit UID rejected with 400
        assert client.post("/api/accounts", json={"uid": "²³"}).status_code == 400
        assert client.put("/api/settings", json={"uid": "١٢٣"}).status_code == 400

        # 2) Set admin password -> login -> logout revokes stolen cookie
        assert client.put("/api/settings", json={"admin_password": "secret123"}).status_code == 200
        r_login = client.post("/api/admin/verify", json={"password": "secret123"})
        assert r_login.status_code == 200
        stolen = r_login.cookies.get("bilipulse_admin_session")
        assert stolen
        assert client.post("/api/admin/logout").status_code == 200
        assert client.get("/api/settings", cookies={"bilipulse_admin_session": stolen}).status_code == 401

        # 3) Spoofed leftmost X-Forwarded-For cannot bypass rate limiter
        for _ in range(5):
            r_fail = client.post(
                "/api/admin/verify",
                json={"password": "wrong"},
                headers={"X-Forwarded-For": f"1.2.3.{_ + 1}, 198.51.100.55, 10.0.0.1"},
            )
            assert r_fail.status_code == 401
        r_block = client.post(
            "/api/admin/verify",
            json={"password": "secret123"},
            headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.55, 10.0.0.1"},
        )
        assert r_block.status_code == 429

        # 4) In-flight acquire_attempt prevents concurrent burst bypass
        lim = AdminVerifyRateLimiter(max_failures=2, window_seconds=60)
        from starlette.requests import Request as StarletteRequest

        req = StarletteRequest({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})
        lim.acquire_attempt(req)
        lim.acquire_attempt(req)
        try:
            lim.acquire_attempt(req)
            assert False, "Expected 429"
        except Exception as exc:
            assert getattr(exc, "status_code", None) == 429
        lim.release_attempt(req, failed=False)
        lim.release_attempt(req, failed=False)

        # 5) Public /api/video-zone/lookup does NOT receive global private cookie when unauthenticated
        captured_cookies: list[str] = []

        class _FakeClient:
            def __init__(self, cookie: str = "", **kwargs):
                captured_cookies.append(cookie)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def get_video_zone_info(self, bvid=None, aid=None):
                return {"bvid": "BV1ab411c7mD", "aid": 1, "url": "https://www.bilibili.com/video/BV1ab411c7mD", "title": "ok"}

        with patch("app.routers.video_zone.BilibiliClient", _FakeClient):
            r_pub = client.get("/api/video-zone/lookup", params={"q": "BV1ab411c7mD"})
            assert r_pub.status_code == 200
            assert captured_cookies == [""]

        # 6) Fallback /api/snapshots cache invalidated as soon as new account is created
        r_admin = client.post(
            "/api/admin/verify",
            json={"password": "secret123"},
            headers={"X-Forwarded-For": "198.51.100.77, 10.0.0.1"},
        )
        assert r_admin.status_code == 200
        r_pre = client.get("/api/snapshots?uid=999999&hours=0")
        assert r_pre.status_code == 200 and r_pre.json()["uid"] == "111"
        assert client.post("/api/accounts", json={"uid": "999999", "enabled": False, "set_active": False}).status_code == 200
        r_post = client.get("/api/snapshots?uid=999999&hours=0")
        assert r_post.status_code == 200 and r_post.json()["uid"] == "999999"

        # 7) RFC 9110 If-None-Match: * returns 304 on /, /api/accounts, /api/dashboard
        assert client.get("/", headers={"If-None-Match": "*"}).status_code == 304
        assert client.get("/api/accounts", headers={"If-None-Match": "*"}).status_code == 304
        assert client.get("/api/dashboard?uid=111", headers={"If-None-Match": "*"}).status_code == 304

    # 8) LiveEventBus core keys immutable & admin_only flag attached
    bus = LiveEventBus()
    ev = bus.publish("earnings_synced", uid="100", admin_only=True, rev=9999, ts="spoof")
    assert ev["rev"] == 2 and ev["kind"] == "earnings_synced" and ev["ts"] != "spoof" and ev["_admin_only"] is True
    db.close()


def test_frontend_invariants_static_and_node_runtime():
    sw_text = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    assert 'url.pathname === "/" || url.pathname === "/index.html"' in sw_text
    assert "/static/demo-data.js?v=" in sw_text

    html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    # Early bootstrap appends uid BEFORE video_limit matching app.js fetchDashboardPayload
    uid_pos = html_text.index('params.set("uid", savedUid)')
    vlim_pos = html_text.index('params.set("video_limit", "50")')
    assert uid_pos < vlim_pos

    node_bin = shutil.which("node")
    if node_bin:
        # Verify charts.js Infinity safety & app.js safeUrl SVG href restriction in Node
        charts_src = (STATIC_DIR / "charts.js").read_text(encoding="utf-8")
        assert "Number.isFinite(rawMax)" in charts_src
        app_src = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
        assert "allowDataSvg = false" in app_src
        res = subprocess.run(
            [
                node_bin,
                "--input-type=module",
                "-e",
                (
                    "const safeUrl = (url, { allowDataSvg = false } = {}) => {"
                    "  const raw = String(url || '').trim();"
                    "  if (!raw) return '';"
                    "  if (allowDataSvg && raw.startsWith('data:image/svg+xml')) return raw;"
                    "  try { const u = new URL(raw, 'https://example.com'); "
                    "    if (u.protocol === 'http:' || u.protocol === 'https:') return u.href; "
                    "  } catch {} return ''; };"
                    "if (safeUrl('data:image/svg+xml,<svg/>') !== '') process.exit(1);"
                    "if (!safeUrl('data:image/svg+xml,<svg/>', { allowDataSvg: true })) process.exit(2);"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
