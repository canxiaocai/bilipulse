"""Run the production browser modules with in-memory storage and network doubles."""

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "static"


def run_node(script: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for browser module tests")
    result = subprocess.run(
        [node, "--experimental-vm-modules", "--input-type=module", "-"],
        input=r"""
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
const source = (file) => readFileSync(file, "utf8");
async function loadApp(context) {
  const modules = new Map();
  function link(specifier) {
    const file = specifier.split("?")[0];
    if (!modules.has(file)) {
      const js = source(file).replace(/\binit\(\);\s*$/, "export {state, LEADERBOARD_SPECS, expandLeaderboard, loadDashboard, scheduleVideoHistoryPrefetch, fetchDashboardPayload};");
      modules.set(file, new vm.SourceTextModule(js, {context, identifier: file}));
    }
    return modules.get(file);
  }
  const app = link("./app.js");
  await app.link(link);
  await app.evaluate();
  return app;
}
""" + script,
        cwd=STATIC,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_leaderboard_expansion_and_background_refresh_keep_both_top_lists():
    run_node(r"""
const requests = [], previews = new Map();
const db = {
  transaction() {
    const tx = {objectStore: () => ({put: ({k, v}) => previews.set(k, structuredClone(v))})};
    queueMicrotask(() => tx.oncomplete());
    return tx;
  },
};
const context = vm.createContext({
  URLSearchParams, AbortController, DOMException,
  indexedDB: {open() {
    const request = {result: db};
    queueMicrotask(() => request.onsuccess());
    return request;
  }},
  document: { getElementById: () => null, querySelectorAll: () => [] },
  async fetch(path) {
    const url = new URL(path, "https://example.test");
    requests.push(url);
    const board = url.pathname === "/api/videos";
    const n = Number(url.searchParams.get(board ? "top_limit" : "video_limit")) || 5050;
    const videos = ["online", "plays"].flatMap(board =>
      Array.from({length: n}, (_, i) => ({bvid: board + i})));
    const data = board
      ? {uid: "42", videos, total_videos: 10100}
      : {settings: {uid: "42"}, accounts: [{uid: "42"}], top_videos: videos, total_videos: 10100};
    return {ok: true, headers: {get: () => null}, text: async () => JSON.stringify(data)};
  },
});
const app = await loadApp(context);
const {state, LEADERBOARD_SPECS: [online, plays], expandLeaderboard, loadDashboard} = app.namespace;
state.activeUid = "42";
assert.ok(await loadDashboard({silent: true}));
assert.equal(state.videos.length, 100);
await expandLeaderboard(online);
assert.equal(requests.at(-1).searchParams.get("top_limit"), "100");
assert.equal(state.totalVideos, 10100);
assert.equal(state.videos.length, 200);
assert.equal(state.allVideosLoaded, false);
await expandLeaderboard(plays);
assert.equal(requests.length, 2, "the other board already has its top 100");
for (let i = 0; i < 2; ++i) {
  assert.ok(await loadDashboard({silent: true}));
  assert.equal(requests.at(-1).searchParams.get("video_limit"), "100");
  assert.equal(state.videos.length, 200);
}
state.onlineLimit = 5000;
await expandLeaderboard(online);
assert.equal(requests.at(-1).searchParams.has("top_limit"), false);
assert.equal(state.allVideosLoaded, true);
assert.ok(await loadDashboard({silent: true}));
assert.equal(requests.at(-1).searchParams.has("video_limit"), false);
assert.equal(state.videos.length, 10100);
const saved = previews.get("dash:42").top_videos;
assert.equal(saved.length, 100);
assert.deepEqual(saved.map(v => v.bvid), ["online", "plays"].flatMap(board =>
  Array.from({length: 50}, (_, i) => board + i)));
assert.doesNotMatch(source("app.js"), /\/api\/(dashboard\/batch|snapshots\/multi)/);
""")


def test_video_prefetch_requires_sustained_intent_and_no_detail_request():
    run_node(r"""
let timer;
const requests = [];
const context = vm.createContext({
  URLSearchParams, AbortController, DOMException,
  document: {hidden: false},
  setTimeout(callback, delay) { timer = {callback, delay}; return 1; },
  clearTimeout() { timer = null; },
  async fetch(path) {
    requests.push(path);
    return {ok: true, headers: {get: () => null}, text: async () => '{"history":[]}'};
  },
});
const {state, scheduleVideoHistoryPrefetch} = (await loadApp(context)).namespace;
state.activeUid = "42";
let hovered = true;
const row = {matches: () => hovered};
scheduleVideoHistoryPrefetch("BV1", row);
assert.ok(timer.delay >= 150);
hovered = false;
timer.callback();
assert.equal(requests.length, 0, "left before debounce");
hovered = true;
scheduleVideoHistoryPrefetch("BV1", row);
state.videoDetailPrefetch = {bvid: "BV1"};
timer.callback();
assert.equal(requests.length, 0, "matching detail request in flight");
state.videoDetailPrefetch = null;
scheduleVideoHistoryPrefetch("BV1", row);
timer.callback();
assert.equal(requests.length, 1);
assert.match(requests[0], /^\/api\/videos\/BV1\/history\?/);
""")


def test_boot_validator_is_bound_to_a_complete_default_dashboard():
    run_node(r"""
const values = new Map();
const localStorage = {
  getItem: key => values.get(key) ?? null,
  setItem: (key, value) => values.set(key, value),
  removeItem: key => values.delete(key),
};
const context = vm.createContext({localStorage});
const store = new vm.SourceTextModule(source("cache-store.js"), {context});
await store.link(() => {});
await store.evaluate();
const {writeBootSnapshot, readBootSnapshot, setCachedEtagEntry} = store.namespace;
const url = "/api/dashboard?hours=24&max_points=480&include_accounts=true&uid=42&video_limit=50&include_snapshot_total=false";
const paths = [];
const {fetchDashboardPayload} = (await loadApp(vm.createContext({
  URLSearchParams,
  async fetch(path) {
    paths.push(path);
    return {ok: true, headers: new Map(), text: async () => "{}"};
  },
}))).namespace;
await fetchDashboardPayload({uid: "42", hours: 24});
assert.equal(paths.at(-1), url);
await fetchDashboardPayload({uid: "42", hours: 24, includeAccounts: false});
assert.equal(paths.at(-1), url.replace("include_accounts=true", "include_accounts=false"));
for (const hours of [0, 168, 720]) {
  await fetchDashboardPayload({uid: "42", hours});
  assert.equal(paths.at(-1), url.replace("hours=24", "hours=" + hours).replace("&include_snapshot_total=false", ""));
}
const data = {
  settings: {uid: "42"}, accounts: [{uid: "42"}],
  top_videos: Array.from({length: 100}, (_, i) => ({bvid: "BV" + i})),
};
setCachedEtagEntry(url, "original", data);
writeBootSnapshot("42", data);
assert.equal(readBootSnapshot("42").dashboard.top_videos.length, 100);
assert.equal(readBootSnapshot("42").validator.etag, "original");
writeBootSnapshot("42", {...data, top_videos: Array(200).fill({})});
assert.equal(readBootSnapshot("42").validator.etag, "original");
values.set("bilipulse_active_uid", "42");
values.set("bilipulse_boot_etag_v1", JSON.stringify({url, etag: "unpaired"}));
const head = source("index.html").match(/<script>([\s\S]*?)<\/script>/)[1];
function requestHeaders() {
  let headers, requestUrl;
  vm.runInNewContext(head, {
    localStorage, URLSearchParams, document: {getElementById: () => null}, window: {}, navigator: {},
    fetch: async (path, init) => {
      requestUrl = path;
      headers = init.headers;
      return {status: 304, headers: new Map()};
    },
  });
  assert.equal(requestUrl, url, "the early bootstrap and app must use the same ETag cache key");
  return headers;
}
assert.equal(requestHeaders()["If-None-Match"], "original");
writeBootSnapshot("42", {...data, top_videos: data.top_videos.slice(0, 60)});
assert.equal(requestHeaders()["If-None-Match"], undefined, "no ETag reuse for a modified copy");
""")


def test_service_worker_uses_public_shell_without_background_dashboard():
    run_node(r"""
const events = {}, network = [], records = new Map();
const self = {
  location: {origin: "https://example.test"}, skipWaiting: () => {},
  addEventListener: (name, listener) => { events[name] = listener; },
};
const cache = {
  addAll: async files => { assert.ok(files.every(file => file.startsWith("/static/"))); },
  match: async key => records.get(key),
  put: async (key, value) => records.set(key, value),
};
let body = source("index.html");
vm.runInNewContext(source("sw.js"), {
  self, URL, caches: {open: async () => cache},
  fetch: async (url, opts) => {
    network.push([url, opts]);
    return {ok: true, clone() {return this;}, text: async () => body};
  },
});
function install() {
  let task;
  events.install({waitUntil: promise => {task = promise;}});
  return task;
}
await install();
assert.match(network[0][0], /^\/static\/index\.html\?v=/);
assert.equal(network[0][1].credentials, "omit");
function navigate(path) {
  let result;
  events.fetch({
    request: {url: self.location.origin + path, method: "GET"},
    respondWith: promise => {result = promise;},
  });
  return result;
}
assert.ok(await navigate("/"));
assert.ok(await navigate("/index.html"));
assert.equal(navigate("/api/events"), undefined);
assert.equal(network.length, 1, "cached navigation does not request a personalized page");
records.clear();
await navigate("/");
assert.equal(network.length, 2);
assert.equal(records.size, 0, "network fallback is never cached");
body = '<script id="bili-inline-bootstrap" type="application/json">{"uid":"42"}</script>';
await assert.rejects(install(), /public app shell/);
assert.equal(records.size, 0);
""")


def test_launch_benchmark_chart_adapts_to_container_width_and_height():
    run_node(r"""
let roCallback = null;
let rafQueue = [];
const context = vm.createContext({
  ResizeObserver: class {
    constructor(cb) { roCallback = cb; }
    observe() {}
    disconnect() {}
  },
  requestAnimationFrame(cb) { rafQueue.push(cb); return rafQueue.length; },
  cancelAnimationFrame() {},
  matchMedia: () => ({ matches: false }),
});
const modules = new Map();
function link(specifier) {
  const file = specifier.split("?")[0];
  if (!modules.has(file)) {
    modules.set(file, new vm.SourceTextModule(source(file), { context, identifier: file }));
  }
  return modules.get(file);
}
const charts = link("./charts.js");
await charts.link(link);
await charts.evaluate();
const { renderLaunchBenchmarkChart } = charts.namespace;

const container = {
  isConnected: true,
  clientWidth: 780,
  clientHeight: 540,
  innerHTML: "",
  getBoundingClientRect() { return { width: this.clientWidth, height: this.clientHeight }; },
  querySelector() { return null; },
};

const payload = {
  hours: 9.5,
  thresholds: { hit_zone_min_play: 5200, hit_zone_min_online: 31 },
  target: {
    bvid: "BVtarget", title: "当前视频", is_target: true, tier: "target",
    reached_checkpoint: true, age_hours: 9.5, checkpoint_actual_hours: 9.5,
    checkpoint_play: 8400, checkpoint_max_online: 56, final_play: 8400, like_rate: 7.2,
  },
  peers: [
    { bvid: "BV1", title: "爆款样例", tier: "hit", reached_checkpoint: true, checkpoint_play: 16000, checkpoint_max_online: 88, final_play: 130000, age_hours: 200 },
  ],
};

renderLaunchBenchmarkChart(container, payload);
assert.match(container.innerHTML, /viewBox="0 0 780 540"/, "SVG viewBox must fit both container width and height");
assert.match(container.innerHTML, /width="100%" height="100%"/, "SVG must fill its canvas wrapper");

// Height-only resize (e.g., insight rail height changes across checkpoints) must trigger a redraw
container.clientHeight = 430;
roCallback();
while (rafQueue.length) rafQueue.shift()();
assert.match(container.innerHTML, /viewBox="0 0 780 430"/, "ResizeObserver must redraw on container height changes");
""")


def test_right_leaderboard_sorts_by_latest_pubdate_while_preserving_play_metrics():
    run_node(r"""
const context = vm.createContext({
  URLSearchParams, AbortController, DOMException,
  document: { getElementById: () => null, querySelectorAll: () => [] },
});
const {LEADERBOARD_SPECS: [online, latest]} = (await loadApp(context)).namespace;
const videos = [
  { bvid: "BVoldHit", pubdate: 1700000000, play_count: 500000, last_online_count: 80 },
  { bvid: "BVnewestLow", pubdate: 1766500000, play_count: 1200, last_online_count: 5 },
  { bvid: "BVmidTieLow", pubdate: 1750000000, play_count: 90000, last_online_count: 10 },
  { bvid: "BVmidTieHigh", pubdate: 1750000000, play_count: 3000, last_online_count: 40 },
];
const sortLatest = [...videos].sort((a, b) => {
  const diff = latest.getSortPrimary(b) - latest.getSortPrimary(a);
  return diff !== 0 ? diff : latest.getSortSecondary(b) - latest.getSortSecondary(a);
});
assert.deepEqual(
  sortLatest.map((v) => v.bvid),
  ["BVnewestLow", "BVmidTieHigh", "BVmidTieLow", "BVoldHit"],
);
assert.equal(latest.getPrimary(videos[0]), 500000);
assert.equal(latest.getPrimary(videos[1]), 1200);
assert.match(latest.formatPubdate(videos[1]), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
assert.equal(latest.formatSubMeta(videos[1]), "5 人正在看");
assert.deepEqual({...latest.formatSubMetaParts(videos[1])}, {
  num: "5",
  suffix: " 人正在看",
  numClass: "rank-sub-num-online",
});
assert.equal(online.getSortPrimary(videos[0]), 80);
""")
