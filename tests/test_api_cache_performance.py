import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.database import Database
from app.main import create_app
from app.routers import dashboard


def test_video_json_lru_accounts_for_eviction_replacement_and_expiry():
    cache = dashboard._VideoJSONCache(max_entries=3, max_bytes=6)

    def read(key, version=1, ttl=60):
        return cache.get(key, ttl, lambda _: version)

    cache.put("a", 1, b"aaa", "a")
    cache.put("b", 1, b"bb", "b")
    assert read("a") == (b"aaa", "a")
    cache.put("c", 1, b"ccc", "c")
    assert read("b") is None  # Byte budget evicts the least recently used entry.
    cache.put("oversized", 1, b"1234567", "large")
    assert read("oversized") is None
    assert read("a") and read("c")

    cache.put("c", 1, b"c", "new")
    cache.put("d", 1, b"dd", "d")
    assert read("a") and read("c") == (b"c", "new") and read("d")
    assert read("a", version=2) is None
    assert read("d", ttl=0) is None
    cache.put("e", 1, b"eeeee", "e")
    assert read("c") and read("e")  # Removed entries no longer count against the budget.
    cache.put("e", 1, b"e", "e")
    cache.put("f", 1, b"f", "f")
    cache.put("g", 1, b"g", "g")
    assert read("c") is None  # Entry limit still applies to tiny responses.


def test_detail_reuses_serialized_history_and_benchmark(tmp_path: Path):
    db = Database(db_path=tmp_path / "detail.db")
    db.create_account("123")
    db.upsert_videos("123", [{"bvid": "BVcache", "aid": 1, "title": '对标 "测试"'}])
    db.insert_video_pulse(
        "123", [{"bvid": "BVcache", "online_count": 7, "online_raw": '值 "}'}]
    )
    app = create_app(database=db, enable_scheduler=False)
    base = "/api/videos/BVcache"
    detail_url = base + "/detail?benchmark_hours=24"
    with TestClient(app) as client:
        history = client.get(base + "/history?hours=24&max_points=720").json()
        benchmark = client.get(base + "/launch-benchmark?hours=24").json()
        assert history["history"][0]["online_count"] == 7
        assert benchmark["bvid"] == "BVcache"
        expected = json.dumps(
            {**history, "benchmark": benchmark}, ensure_ascii=False, separators=(",", ":")
        ).encode()
        with patch.object(dashboard, "_serialize_json_bytes", side_effect=AssertionError):
            detail = client.get(detail_url)
            assert detail.content == expected
            assert client.get(
                detail_url, headers={"If-None-Match": detail.headers["etag"]}
            ).status_code == 304
            no_bench = client.get(base + "/detail?include_benchmark=false")
            assert no_bench.json() == {**history, "benchmark": None}

        db.insert_video_pulse("123", [{"bvid": "BVcache", "online_count": 50}])
        updated = client.get(detail_url, headers={"If-None-Match": detail.headers["etag"]})
        assert updated.status_code == 200
        assert updated.json()["history"][-1]["online_count"] == 50
        with patch.object(db, "get_video_history_with_meta", wraps=db.get_video_history_with_meta) as load:
            for _ in range(2):
                missing = client.get("/api/videos/BVmissing/detail").json()
                assert missing["history"] == [] and missing["benchmark"] is None
            assert load.call_count == 2  # Unknown IDs do not fill the cache.


def test_lightweight_video_top_limit_is_a_per_board_cap(tmp_path: Path):
    db = Database(db_path=tmp_path / "leaderboards.db")
    app = create_app(database=db, enable_scheduler=False)
    url = "/api/videos?uid=123&lightweight=true"
    with TestClient(app) as client:
        assert client.get(url + "&top_limit=1").json() == {"uid": "", "videos": [], "total_videos": 0}
        db.create_account("123")
        db.upsert_videos(
            "123",
            [
                {
                    "bvid": f"BV{i}",
                    "aid": i,
                    "title": str(i),
                    "pubdate": 1700000000 + i * 3600,
                    "play_count": (6 - i) * 100,
                }
                for i in range(1, 6)
            ],
        )
        db.insert_video_pulse(
            "123", [{"bvid": f"BV{i}", "online_count": 6 - i} for i in range(1, 6)]
        )
        first = client.get(url + "&top_limit=1")
        assert first.json()["total_videos"] == 5
        assert [v["bvid"] for v in first.json()["videos"]] == ["BV1", "BV5"]
        second = client.get(url + "&top_limit=2").json()
        assert [v["bvid"] for v in second["videos"]] == ["BV1", "BV2", "BV5", "BV4"]
        assert len(client.get(url + "&top_limit=3").json()["videos"]) == 5
        assert client.get(
            url + "&top_limit=1", headers={"If-None-Match": first.headers["etag"]}
        ).status_code == 304
        legacy = client.get(url).json()
        assert set(legacy) == {"uid", "videos"} and len(legacy["videos"]) == 5
        assert "cids" not in legacy["videos"][0]
        full = client.get("/api/videos?uid=123&top_limit=1").json()
        assert set(full) == {"uid", "videos"} and len(full["videos"]) == 5
        assert "cids" in full["videos"][0]
        for invalid in (0, 5001):
            assert client.get(url + f"&top_limit={invalid}").status_code == 422

        db.insert_video_pulse("123", [{"bvid": "BV5", "online_count": 99}])
        changed = client.get(url + "&top_limit=1", headers={"If-None-Match": first.headers["etag"]})
        assert changed.status_code == 200
        assert [v["bvid"] for v in changed.json()["videos"]] == ["BV5"]
