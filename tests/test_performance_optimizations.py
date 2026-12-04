from pathlib import Path
import re
import shutil
import subprocess
import time

from fastapi.testclient import TestClient

from app.config import STATIC_DIR
from app.database import Database
from app.main import create_app


def _seed_multi_account_db(db: Database, now_ts: int) -> tuple[str, str]:
    uid_a = "100001"
    uid_b = "200002"
    db.create_account(uid_a, account_name="频道甲", enabled=True, set_active=True)
    db.create_account(uid_b, account_name="频道乙", enabled=True, set_active=False)

    db.upsert_videos(
        uid_a,
        [
            {
                "bvid": "BV1perfA1",
                "aid": 101,
                "title": "加速测试视频 A1",
                "pic": "http://i0.hdslb.com/bfs/archive/sample.jpg",
                "pubdate": now_ts - 10 * 3600,
                "duration": 180,
                "play_count": 12000,
                "like_count": 900,
                "cids": [{"cid": 1011, "page": 1, "part": "P1"}],
            },
            {
                "bvid": "BV1perfPeer",
                "aid": 102,
                "title": "同龄对标视频",
                "pic": "http://i1.hdslb.com/bfs/archive/peer.jpg",
                "pubdate": now_ts - 5 * 86400,
                "duration": 160,
                "play_count": 88000,
                "like_count": 4200,
                "cids": [{"cid": 1021, "page": 1, "part": "P1"}],
            },
        ],
    )
    db.upsert_videos(
        uid_b,
        [
            {
                "bvid": "BV1perfB1",
                "aid": 201,
                "title": "加速测试视频 B1",
                "pic": "http://i2.hdslb.com/bfs/archive/sampleb.jpg",
                "pubdate": now_ts - 24 * 3600,
                "duration": 210,
                "play_count": 5600,
                "like_count": 320,
                "cids": [{"cid": 2011, "page": 1, "part": "P1"}],
            }
        ],
    )

    with db.connection() as conn:
        for offset_h, followers, online in [
            (240, 10000, 10),
            (100, 10500, 20),
            (12, 11000, 35),
            (1, 11200, 48),
        ]:
            ts = now_ts - offset_h * 3600
            conn.execute(
                """
                INSERT INTO account_snapshots (
                    uid, collected_at, collected_at_ts, follower_count, online_viewers_total,
                    video_count, videos_succeeded, status
                ) VALUES (?, '2026-11-29T00:00:00+08:00', ?, ?, ?, 2, 2, 'success')
                """,
                (uid_a, ts, followers, online),
            )
            snap_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            conn.execute(
                """
                INSERT INTO video_online_snapshots (
                    snapshot_id, bvid, collected_at_ts, online_count, online_raw, play_count, like_count
                ) VALUES (?, 'BV1perfA1', ?, ?, ?, ?, ?)
                """,
                (snap_id, ts, online, str(online + 1), 10000 + (240 - offset_h) * 8, 800),
            )

        conn.execute(
            """
            INSERT INTO account_snapshots (
                uid, collected_at, collected_at_ts, follower_count, online_viewers_total,
                video_count, videos_succeeded, status
            ) VALUES (?, '2026-11-29T00:00:00+08:00', ?, 5000, 15, 1, 1, 'success')
            """,
            (uid_b, now_ts - 600),
        )
    return uid_a, uid_b


def test_etag_304_and_static_service_worker_headers(tmp_path: Path):
    db = Database(db_path=tmp_path / "perf_etag.db")
    now_ts = int(time.time())
    uid_a, _ = _seed_multi_account_db(db, now_ts)
    app = create_app(database=db, enable_scheduler=False)

    with TestClient(app) as client:
        # 1. Index HTML supports ETag + 304
        idx1 = client.get("/")
        assert idx1.status_code == 200
        assert "etag" in idx1.headers
        assert "modulepreload" in idx1.text
        idx2 = client.get("/", headers={"If-None-Match": idx1.headers["etag"]})
        assert idx2.status_code == 304

        # 2. Service Worker is served at root scope with Service-Worker-Allowed: /
        sw = client.get("/sw.js")
        assert sw.status_code == 200
        assert sw.headers.get("service-worker-allowed") == "/"
        assert "CACHE_VERSION" in sw.text

        # 3. Versioned static assets get immutable Cache-Control
        st_ver = client.get("/static/cache-store.js?v=20261130a")
        assert st_ver.status_code == 200
        assert "immutable" in (st_ver.headers.get("cache-control") or "")

        # 4. /api/dashboard & /api/accounts keep Cache-Control: no-store AND support ETag / 304
        dash1 = client.get(f"/api/dashboard?uid={uid_a}&hours=24&max_points=480&video_limit=50")
        assert dash1.status_code == 200
        assert dash1.headers.get("cache-control") == "no-store"
        dash_etag = dash1.headers.get("etag")
        assert dash_etag
        dash2 = client.get(
            f"/api/dashboard?uid={uid_a}&hours=24&max_points=480&video_limit=50",
            headers={"If-None-Match": dash_etag},
        )
        assert dash2.status_code == 304
        assert dash2.headers.get("cache-control") == "no-store"

        acc1 = client.get("/api/accounts")
        assert acc1.status_code == 200
        assert acc1.headers.get("cache-control") == "no-store"
        acc_etag = acc1.headers.get("etag")
        assert acc_etag
        acc2 = client.get("/api/accounts", headers={"If-None-Match": acc_etag})
        assert acc2.status_code == 304


def test_multi_window_snapshots_batch_dashboard_and_video_detail(tmp_path: Path):
    db = Database(db_path=tmp_path / "perf_batch.db")
    now_ts = int(time.time())
    uid_a, uid_b = _seed_multi_account_db(db, now_ts)
    app = create_app(database=db, enable_scheduler=False)

    with TestClient(app) as client:
        # 1. /api/snapshots/multi returns all requested windows in one scan
        multi = client.get(f"/api/snapshots/multi?uid={uid_a}&hours=24,168,0&max_points=480")
        assert multi.status_code == 200
        assert multi.headers.get("cache-control") == "no-store"
        mdata = multi.json()
        assert mdata["uid"] == uid_a
        assert set(mdata["windows"].keys()) == {"0", "24", "168"}
        assert len(mdata["windows"]["24"]["snapshots"]) == 2
        assert len(mdata["windows"]["168"]["snapshots"]) == 3
        assert len(mdata["windows"]["0"]["snapshots"]) == 4

        # ETag 304 works on /api/snapshots/multi
        multi_304 = client.get(
            f"/api/snapshots/multi?uid={uid_a}&hours=24,168,0&max_points=480",
            headers={"If-None-Match": multi.headers["etag"]},
        )
        assert multi_304.status_code == 304

        # 2. /api/dashboard/batch returns multiple accounts in 1 RTT
        batch = client.get(f"/api/dashboard/batch?uids={uid_a},{uid_b}&hours=24&max_points=320&video_limit=50")
        assert batch.status_code == 200
        bdata = batch.json()
        assert set(bdata["dashboards"].keys()) == {uid_a, uid_b}
        assert bdata["dashboards"][uid_a]["settings"]["uid"] == uid_a
        assert bdata["dashboards"][uid_b]["settings"]["uid"] == uid_b
        assert bdata["dashboards"][uid_b]["latest"]["follower_count"] == 5000

        # 3. /api/videos/{bvid}/detail combines history + launch benchmark in 1 RTT
        detail = client.get("/api/videos/BV1perfA1/detail?hours=0&max_points=320&include_benchmark=true")
        assert detail.status_code == 200
        ddata = detail.json()
        assert ddata["bvid"] == "BV1perfA1"
        assert len(ddata["history"]) == 4
        assert ddata["benchmark"] is not None
        assert ddata["benchmark"]["bvid"] == "BV1perfA1"


def test_frontend_es_modules_parse_cleanly_and_versions_match():
    """Guard against ESM SyntaxErrors (e.g. duplicate top-level functions) and mismatched cache tags."""
    es_modules = [
        STATIC_DIR / "app.js",
        STATIC_DIR / "charts.js",
        STATIC_DIR / "motion.js",
        STATIC_DIR / "cache-store.js",
        STATIC_DIR / "demo-data.js",
    ]
    top_decl_re = re.compile(r"^(?:export\s+)?(?:async\s+)?(?:function|class)\s+([A-Za-z_$][\w$]*)\b")
    for mod_path in es_modules:
        seen: dict[str, int] = {}
        for lineno, line in enumerate(mod_path.read_text(encoding="utf-8").splitlines(), start=1):
            match = top_decl_re.match(line)
            if match:
                name = match.group(1)
                assert name not in seen, (
                    f"Duplicate top-level declaration '{name}' in {mod_path.name} "
                    f"(lines {seen[name]} and {lineno})"
                )
                seen[name] = lineno

    # Verify all ?v=... cache-busting query versions and SW cache names stay synchronized
    version_files = [
        STATIC_DIR / "index.html",
        STATIC_DIR / "app.js",
        STATIC_DIR / "charts.js",
        STATIC_DIR / "sw.js",
    ]
    found_versions: set[str] = set()
    for path in version_files:
        text = path.read_text(encoding="utf-8")
        found_versions.update(re.findall(r"\?v=([0-9a-zA-Z_-]+)", text))
    assert len(found_versions) == 1, f"Mismatched static asset versions: {sorted(found_versions)}"
    active_ver = next(iter(found_versions))
    sw_text = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    assert f"bilipulse-shell-v{active_ver}" in sw_text
    assert f"bilipulse-assets-v{active_ver}" in sw_text

    # When Node.js is available, perform strict ES Module parsing via vm.SourceTextModule
    node_bin = shutil.which("node")
    if node_bin:
        mod_list = [str(p) for p in es_modules]
        check_js = (
            "const fs=require('fs'),vm=require('vm');"
            "for(const f of JSON.parse(process.argv[1])){"
            "new vm.SourceTextModule(fs.readFileSync(f,'utf8'),{identifier:f});"
            "}"
        )
        res = subprocess.run(
            [node_bin, "--experimental-vm-modules", "-e", check_js, __import__("json").dumps(mod_list)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"ESM parse failed:\n{res.stderr}"
        sw_res = subprocess.run(
            [node_bin, "--check", str(STATIC_DIR / "sw.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert sw_res.returncode == 0, f"sw.js syntax check failed:\n{sw_res.stderr}"
