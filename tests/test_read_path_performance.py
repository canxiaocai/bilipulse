import asyncio
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import main
from app.database import Database
from app.scheduler import SchedulerManager


def test_index_seeks_and_retention_with_out_of_order_and_tied_rows(tmp_path: Path):
    db = Database(tmp_path / "retention.db")
    now = int(time.time())
    old = now - 60 * 86400
    # Include a removed account: retained data is not limited to monitored_accounts.
    db.create_account("10")
    with db.connection() as conn:
        conn.executemany(
            "INSERT INTO account_snapshots(uid, collected_at, collected_at_ts) VALUES (?, '', ?)",
            [("10", now), ("10", old), ("10", old), ("7", old), ("7", old), ("7", old)],
        )
        conn.executemany(
            "INSERT INTO account_snapshots(uid, collected_at, collected_at_ts) VALUES ('2', '', ?)",
            [(now - i,) for i in range(4000)],
        )
        conn.executemany(
            """INSERT INTO video_pulse_snapshots
               (uid, bvid, collected_at, collected_at_ts, online_count) VALUES ('7', 'BV', '', ?, 2)""",
            [(old,), (now,)],
        )
        expected = dict(conn.execute("SELECT uid, MIN(collected_at_ts) FROM account_snapshots GROUP BY uid"))
        # Abort if a refactor regresses to scanning the entire index.
        conn.set_progress_handler(lambda: 1, 1000)
        try:
            assert dict(db._snapshot_origins(conn)) == expected
        finally:
            conn.set_progress_handler(None, 0)

    assert db.prune_old_snapshots(30)["deleted_snapshots"] == 2
    assert db.prune_old_snapshots(30)["deleted_snapshots"] == 0
    assert [r["id"] for r in db.get_recent_snapshots("10")] == [1, 3]
    assert [r["id"] for r in db.get_recent_snapshots("7")] == [6, 5]
    assert db.get_setting("monitoring_started_ts_7") == str(old)
    assert [x["collected_at_ts"] for x in db.get_video_history("BV")] == [now]
    db.close()


def test_cold_status_uses_two_rows_and_concurrent_chart_loads_coalesce(tmp_path: Path):
    db = Database(tmp_path / "series.db")
    with db.connection() as conn:
        conn.executemany(
            """INSERT INTO account_snapshots(uid, collected_at, collected_at_ts, follower_count)
               VALUES ('123', '', ?, ?)""",
            [(2, 21), (1, None), (2, 22)],
        )
    gate = Barrier(6)

    def get_chart(_):
        gate.wait(timeout=5)
        return db.get_chart_snapshots("123", since_hours=None)[0]

    with patch.object(db, "_load_uid_snap_series", wraps=db._load_uid_snap_series) as load:
        assert [r["follower_count"] for r in db.get_latest_two_snapshots("123")] == [22, 21]
        load.assert_not_called()
        with ThreadPoolExecutor(max_workers=6) as workers:
            charts = list(workers.map(get_chart, range(6)))
        load.assert_called_once()
        assert all([r["follower_count"] for r in chart] == [None, 21, 22] for chart in charts)
    db.close()


def test_history_merge_ties_limits_and_stored_profile_revisions(tmp_path: Path):
    db = Database(tmp_path / "profile.db")
    with db.connection() as conn:
        for n in (1, 2):
            conn.execute(
                "INSERT INTO account_snapshots(uid, collected_at, collected_at_ts) VALUES ('1', '', 99)"
            )
            conn.execute(
                """INSERT INTO video_online_snapshots
                   (snapshot_id, bvid, collected_at_ts, online_count) VALUES (?, 'BV', 99, ?)""",
                (n, n),
            )
            conn.execute(
                """INSERT INTO video_pulse_snapshots
                   (uid, bvid, collected_at, collected_at_ts, online_count) VALUES ('1', 'BV', '', 99, ?)""",
                (n + 2,),
            )
    assert [r["online_count"] for r in db.get_video_history("BV", limit=3)] == [2, 3, 4]
    assert [r["online_count"] for r in db.get_video_history("BV", limit=None)] == [1, 2, 3, 4]
    with db.read_connection() as conn:
        assert [p[2] for p in db._fetch_early_series_tuples(conn, "BV", 1, 100)] == [1, 2, 3, 4]

    pub = 100
    raw = db._build_launch_profile_from_series(
        pub, [(pub + h * 3600, v, 1) for h, v in [(6, 150), (12, 110), (24, 200)]]
    )
    db._persist_launch_profiles([("BV", pub, raw)])
    for reload in (False, True):
        if reload:
            db._evict_launch_profiles(["BV"])
        with db.read_connection() as conn:
            assert json.loads(conn.execute("SELECT profile_json FROM video_launch_profiles").fetchone()[0]) == raw
            profile = db._load_launch_profiles_batch(conn, [("BV", pub)])["BV"]
        # Curves are monotone but a raw single checkpoint must reflect downward corrections.
        curve = db._eval_launch_profile_curve(profile, pub, [6, 12, 24], pub + 86400)
        assert [r["play"] for r in curve] == [150, 150, 200]
        assert db._eval_launch_profile_checkpoint(profile, pub, pub + 43200, pub + 86400, 3600)[0] == 110
    db.close()


def test_startup_prunes_before_warming_only_the_default_chart(tmp_path: Path):
    db = Database(tmp_path / "startup.db")
    db.create_account("123")
    db.create_account("456")
    mgr = SchedulerManager(db, None)
    with patch.object(mgr, "_safe_warm_launch_profiles", new_callable=AsyncMock) as profiles:
        asyncio.run(mgr._startup_maintenance())
    profiles.assert_awaited_once()
    assert list(db._uid_snap_series_cache) == [db.resolve_dashboard_uid()]
    assert db._uid_snap_series_cache[db.resolve_dashboard_uid()].since_ts is not None
    db.close()


def test_recent_dashboard_promotes_to_complete_history_without_losing_totals(tmp_path: Path):
    db = Database(tmp_path / "recent.db")
    db.create_account("1")
    now = int(time.time())
    with db.connection() as conn:
        conn.executemany(
            """INSERT INTO account_snapshots(uid, collected_at, collected_at_ts, follower_count)
               VALUES ('1', '', ?, ?)""",
            [(now - 12 * 86400, 1), (now - 86400 * 5, 2), (now - 60, 3)],
        )
    app = main.create_app(database=db, enable_scheduler=False)
    url = "/api/dashboard?hours=24&max_points=480&video_limit=50"
    with TestClient(app) as client:
        with patch.object(db, "count_snapshots", side_effect=AssertionError):
            light = client.get(url + "&include_snapshot_total=false")
            payload = light.json()
            assert "total_snapshots" not in payload
            assert payload["previous"]["follower_count"] == 2
            assert len(payload["snapshots"]) == 1
            assert len(db._uid_snap_series_cache["1"].ts_arr) == 1
            page = client.get("/")
            inline = re.search(r'id="bili-inline-bootstrap" type="application/json">(.*?)</script>', page.text)
            assert json.loads(inline.group(1))["etag"] == light.headers["etag"]

        wider = client.get("/api/snapshots?hours=168").json()
        assert wider["total_in_window"] == 2
        full = client.get(url, headers={"If-None-Match": light.headers["etag"]})
        assert full.status_code == 200
        assert full.json() == {**payload, "total_snapshots": 3}
        assert db._uid_snap_series_cache["1"].since_ts is None
        assert len(db.get_chart_snapshots("1", since_hours=None)[0]) == 3
        assert "total_snapshots" not in client.get(url + "&include_snapshot_total=false").json()


def test_empty_recent_window_preserves_latest_pair_on_backfills(tmp_path: Path):
    db = Database(tmp_path / "inactive.db")
    now = int(time.time())

    def insert(days):
        db.insert_snapshot(
            uid="1", follower_count=days, following_count=0, online_viewers_total=0,
            video_count=0, videos_succeeded=0, extra_metrics={}, status="success",
            error_message=None, duration_ms=1, video_online_items=[],
            collected_at=datetime.fromtimestamp(now - days * 86400, tz=timezone.utc),
        )

    insert(8)
    assert db.get_chart_snapshots("1", since_hours=24)[0] == []
    insert(10)
    assert [r["follower_count"] for r in db.get_latest_two_snapshots("1")] == [8, 10]
    assert db.get_chart_snapshots("1", since_hours=24)[0] == []
    insert(0)
    assert [r["follower_count"] for r in db.get_latest_two_snapshots("1")] == [0, 8]
    assert db.count_snapshots("1") == 3
    db.close()


def test_html_cache_varies_by_cookie_representation_and_event_revision(tmp_path: Path):
    db = Database(tmp_path / "pages.db")
    db.create_account("123")
    app = main.create_app(database=db, enable_scheduler=False)
    with TestClient(app) as client, patch.object(
        main, "_escape_script_json_bytes", wraps=main._escape_script_json_bytes
    ) as escape:
        client.headers["Accept-Encoding"] = "gzip"
        first = client.get("/")
        assert first.headers["content-encoding"] == "gzip"
        assert client.get("/").content == first.content
        escape.assert_called_once()
        etag = first.headers["etag"]
        assert client.get("/", headers={"If-None-Match": etag}).status_code == 304
        plain = client.get("/", headers={"Accept-Encoding": "identity"})
        assert plain.content == first.content and "content-encoding" not in plain.headers
        for requested in ("777", "888"):
            client.cookies.set("bilipulse_uid", requested)
            response = client.get("/", headers={"If-None-Match": etag})
            assert response.status_code == 200
            etag = response.headers["etag"]
            inline = re.search(r'id="bili-inline-bootstrap" type="application/json">(.*?)</script>', response.text)
            data = json.loads(inline.group(1))
            assert (data["requested_uid"], data["uid"]) == (requested, "123")
        app.state.event_bus.publish("refresh")
        assert client.get("/", headers={"If-None-Match": etag}).status_code == 200
        assert "immutable" in client.get("/static/styles.css?v=1").headers["cache-control"]
        assert "immutable" not in client.get("/static/styles.css").headers["cache-control"]
        assert "content-encoding" not in client.get("/api/health").headers
