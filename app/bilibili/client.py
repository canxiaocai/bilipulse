import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import ssl
import threading
import time
import urllib.parse
from collections import OrderedDict
from functools import reduce
from typing import Any, Optional

import httpx

from app.bilibili.zones import has_known_v2_tid, merge_channel_kv, resolve_video_zone

logger = logging.getLogger(__name__)

SHORT_VIDEO_HOSTS = frozenset({"b23.tv", "www.b23.tv", "bili2233.cn", "www.bili2233.cn"})
_BVID_RE = re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])", re.IGNORECASE)
_AVID_RE = re.compile(r"(?<![0-9A-Za-z])av(\d{1,15})(?![0-9A-Za-z])", re.IGNORECASE)
_CANDIDATE_URL_RE = re.compile(
    r"(?:https?://[^\s<>'\"）)】，,。]+|(?:www\.)?(?:bilibili\.com|b23\.tv|bili2233\.cn)/[^\s<>'\"）)】，,。]+)",
    re.IGNORECASE,
)


def _is_bilibili_domain(host: str) -> bool:
    clean = (host or "").strip().lower().rstrip(".")
    return clean == "bilibili.com" or clean.endswith(".bilibili.com")


def _is_allowed_short_host(host: str) -> bool:
    return (host or "").strip().lower().rstrip(".") in SHORT_VIDEO_HOSTS


def parse_video_identifier(raw_input: str) -> dict[str, Any]:
    """Extract a Bilibili video bvid, aid, or allowed short link from raw user input."""
    text = str(raw_input or "").strip()
    if not text:
        return {}

    for url_match in _CANDIDATE_URL_RE.finditer(text):
        candidate = url_match.group(0).rstrip(".,;:!?\"'()[]{}<>）)】")
        normalized = candidate if re.match(r"^https?://", candidate, re.IGNORECASE) else f"https://{candidate}"
        try:
            parsed = urllib.parse.urlparse(normalized)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        if _is_bilibili_domain(host):
            path_bv = _BVID_RE.search(parsed.path or "")
            if path_bv:
                return {"bvid": "BV" + path_bv.group(1)[2:]}
            qs = urllib.parse.parse_qs(parsed.query)
            for raw_bv in qs.get("bvid", []):
                m = _BVID_RE.search(raw_bv)
                if m:
                    return {"bvid": "BV" + m.group(1)[2:]}
            path_av = _AVID_RE.search(parsed.path or "")
            if path_av:
                aid_val = _safe_nonneg_int(path_av.group(1))
                if aid_val > 0:
                    return {"aid": aid_val}
            for raw_aid in qs.get("aid", []):
                aid_val = _safe_nonneg_int(raw_aid)
                if aid_val > 0:
                    return {"aid": aid_val}
        elif _is_allowed_short_host(host):
            path_bv = _BVID_RE.search(parsed.path or "")
            if path_bv:
                return {"bvid": "BV" + path_bv.group(1)[2:]}
            path_av = _AVID_RE.search(parsed.path or "")
            if path_av:
                aid_val = _safe_nonneg_int(path_av.group(1))
                if aid_val > 0:
                    return {"aid": aid_val}
            clean_path = (parsed.path or "").strip()
            if clean_path and clean_path != "/":
                return {"short_url": f"https://{host}{clean_path}"}

    stripped_text = _CANDIDATE_URL_RE.sub(" ", text)

    bvid_match = _BVID_RE.search(stripped_text)
    if bvid_match:
        raw_bvid = bvid_match.group(1)
        return {"bvid": "BV" + raw_bvid[2:]}

    avid_match = _AVID_RE.search(stripped_text)
    if avid_match:
        aid_val = _safe_nonneg_int(avid_match.group(1))
        if aid_val > 0:
            return {"aid": aid_val}

    return {}

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _safe_nonneg_int(raw: Any) -> int:
    """Parse non-negative integer counts safely, returning 0 for invalid values."""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, float) and not math.isfinite(raw):
        return 0
    try:
        return max(0, int(raw))
    except (ValueError, TypeError, OverflowError):
        return 0


def _extract_cids_from_pages(pages: Any) -> list[dict[str, Any]]:
    """Extract normalized (cid, page, part) dicts from a Bilibili pages list."""
    if not isinstance(pages, list):
        return []
    result: list[dict[str, Any]] = []
    for idx, p in enumerate(pages):
        if not isinstance(p, dict):
            continue
        cid_val = _safe_nonneg_int(p.get("cid"))
        if cid_val <= 0:
            continue
        page_val = _safe_nonneg_int(p.get("page"))
        if page_val <= 0:
            page_val = idx + 1
        result.append(
            {
                "cid": cid_val,
                "page": page_val,
                "part": str(p.get("part") or ""),
            }
        )
    return result


def parse_online_count(raw: Any) -> int:
    """Parse Bilibili online viewer text like '11', '100+', '1.2万+' into an integer."""
    if raw is None or isinstance(raw, bool):
        return 0
    text = str(raw).strip()
    if not text or text == "-":
        return 0
    text = text.rstrip("+").strip()
    try:
        if text.endswith("万"):
            val = float(text[:-1]) * 10_000
        elif text.endswith("亿"):
            val = float(text[:-1]) * 100_000_000
        else:
            val = float(text)
        if not math.isfinite(val):
            return 0
        return max(0, int(round(val)))
    except (ValueError, OverflowError):
        return 0


def parse_duration_seconds(raw: Any) -> int:
    """Parse Bilibili video duration ('MM:SS', 'HH:MM:SS', or numeric seconds) into seconds."""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        if isinstance(raw, float) and not math.isfinite(raw):
            return 0
        try:
            return max(0, int(raw))
        except (ValueError, OverflowError):
            return 0
    text = str(raw).strip()
    if not text or text == "-":
        return 0
    if ":" in text:
        parts = text.split(":")
        if len(parts) not in (2, 3):
            return 0
        try:
            nums = [int(p.strip()) for p in parts]
        except ValueError:
            return 0
        if any(p.strip() == "" or n < 0 for p, n in zip(parts, nums)):
            return 0
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    try:
        val = float(text)
        if not math.isfinite(val):
            return 0
        return max(0, int(val))
    except (ValueError, OverflowError):
        return 0


def parse_cookie_header(cookie_str: str) -> dict[str, str]:
    """Parse raw Cookie header string into a dict, rejecting empty keys and control chars."""
    cookies: dict[str, str] = {}
    if not cookie_str:
        return cookies
    for part in cookie_str.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip()
        val = v.strip()
        if not key:
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in key) or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val
        ):
            continue
        cookies[key] = val
    return cookies


class BilibiliAPIError(RuntimeError):
    """Raised when Bilibili API returns a non-zero business error or HTTP error."""

    def __init__(self, message: str, code: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code


class BilibiliClient:
    """Async Bilibili HTTP client supporting optional cookies, buvid3/bili_ticket, and WBI signing."""

    SESSION_TOKEN_TTL: int = 21600
    WBI_KEYS_TTL: int = 3600
    V2_ZONE_REFRESH_TTL: int = 86400
    V2_ZONE_REFRESH_FAIL_BACKOFF: int = 60
    MAX_PAGES_SAFETY_CAP: int = 200
    MAX_CREDENTIAL_CACHE_SIZE: int = 64
    _CREDENTIAL_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
    _CACHE_LOCK: threading.Lock = threading.Lock()
    _CACHE_EPOCH: int = 0
    _DEFAULT_SSL_CONTEXT: Optional[ssl.SSLContext] = None
    _LAST_ZONE_REFRESH_AT: float = 0.0
    _INITIAL_STATE_RE = re.compile(
        r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\});\s*\(function",
        re.DOTALL,
    )

    @classmethod
    def _get_ssl_context(cls) -> ssl.SSLContext:
        """Return a process-wide cached SSLContext to avoid reparsing system CA certs on every client init."""
        ctx = cls._DEFAULT_SSL_CONTEXT
        if ctx is not None:
            return ctx
        with cls._CACHE_LOCK:
            if cls._DEFAULT_SSL_CONTEXT is None:
                cls._DEFAULT_SSL_CONTEXT = ssl.create_default_context()
            return cls._DEFAULT_SSL_CONTEXT

    def __init__(self, cookie: str = "", timeout: float = 15.0) -> None:
        self.raw_cookie = cookie.strip()
        self._cookie_key = hashlib.sha256(self.raw_cookie.encode("utf-8")).hexdigest()
        self.timeout = timeout
        self._wbi_keys: Optional[tuple[str, str]] = None
        self._wbi_fetched_at: float = 0.0
        self._wbi_gen: tuple[int, int] = self._current_wbi_gen()
        self._session_bootstrapped = False
        self._token_lock: Optional[asyncio.Lock] = None
        self._wbi_lock: Optional[asyncio.Lock] = None
        self._cookies = parse_cookie_header(self.raw_cookie)
        cookie_jar = httpx.Cookies()
        for k, v in self._cookies.items():
            cookie_jar.set(k, v, domain=".bilibili.com")
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": DEFAULT_UA,
                "Referer": "https://www.bilibili.com/",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            cookies=cookie_jar,
            timeout=timeout,
            verify=self._get_ssl_context(),
            limits=httpx.Limits(
                max_connections=16,
                max_keepalive_connections=8,
                keepalive_expiry=60.0,
            ),
            follow_redirects=True,
        )

    def _get_token_lock(self) -> asyncio.Lock:
        if self._token_lock is None:
            self._token_lock = asyncio.Lock()
        return self._token_lock

    def _get_wbi_lock(self) -> asyncio.Lock:
        if self._wbi_lock is None:
            self._wbi_lock = asyncio.Lock()
        return self._wbi_lock

    def _current_wbi_gen(self) -> tuple[int, int]:
        with self._CACHE_LOCK:
            entry = self._CREDENTIAL_CACHE.get(self._cookie_key)
            gen = int(entry.get("wbi_gen", 0)) if entry is not None else 0
            return (type(self)._CACHE_EPOCH, gen)

    @classmethod
    def clear_credential_cache(cls) -> None:
        """Reset all in-memory cached session tokens and WBI keys."""
        with cls._CACHE_LOCK:
            cls._CREDENTIAL_CACHE.clear()
            cls._CACHE_EPOCH += 1

    @classmethod
    def _get_or_create_cache_entry_locked(cls, cookie_key: str) -> dict[str, Any]:
        entry = cls._CREDENTIAL_CACHE.get(cookie_key)
        if entry is not None:
            cls._CREDENTIAL_CACHE.move_to_end(cookie_key)
            return entry
        entry = {}
        cls._CREDENTIAL_CACHE[cookie_key] = entry
        while len(cls._CREDENTIAL_CACHE) > cls.MAX_CREDENTIAL_CACHE_SIZE:
            cls._CREDENTIAL_CACHE.popitem(last=False)
        return entry

    @classmethod
    def _get_or_create_cache_entry(cls, cookie_key: str) -> dict[str, Any]:
        with cls._CACHE_LOCK:
            return cls._get_or_create_cache_entry_locked(cookie_key)

    def _invalidate_wbi_keys(self) -> None:
        self._wbi_keys = None
        self._wbi_fetched_at = 0.0
        with self._CACHE_LOCK:
            entry = self._get_or_create_cache_entry_locked(self._cookie_key)
            entry.pop("wbi_keys", None)
            entry.pop("wbi_fetched_at", None)
            new_gen = int(entry.get("wbi_gen", 0)) + 1
            entry["wbi_gen"] = new_gen
            self._wbi_gen = (type(self)._CACHE_EPOCH, new_gen)

    async def __aenter__(self) -> "BilibiliClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    async def ensure_session_tokens(self) -> None:
        """Fetch buvid3/buvid4/bili_ticket if missing so Bilibili endpoints trust the session."""
        if self._session_bootstrapped:
            return

        async with self._get_token_lock():
            if self._session_bootstrapped:
                return

            need_buvid3 = "buvid3" not in self._cookies
            need_ticket = "bili_ticket" not in self._cookies
            if not need_buvid3 and not need_ticket:
                self._session_bootstrapped = True
                return

            now = time.time()
            cached_tokens: dict[str, str] = {}
            cached_token_ts: dict[str, float] = {}
            with self._CACHE_LOCK:
                entry = self._CREDENTIAL_CACHE.get(self._cookie_key)
                if entry is not None:
                    raw_cached = entry.get("session_tokens")
                    fallback_at = float(entry.get("session_fetched_at", 0.0) or 0.0)
                    raw_ts_map = entry.get("session_token_ts") or {}
                    if isinstance(raw_cached, dict) and raw_cached:
                        for name, val in raw_cached.items():
                            tok_at = float(raw_ts_map.get(name, fallback_at) or 0.0)
                            if val and (now - tok_at) < self.SESSION_TOKEN_TTL:
                                cached_tokens[name] = val
                                cached_token_ts[name] = tok_at
                        if cached_tokens:
                            self._CREDENTIAL_CACHE.move_to_end(self._cookie_key)

            if cached_tokens:
                for name, val in cached_tokens.items():
                    if val and name not in self._cookies:
                        self._client.cookies.set(name, val, domain=".bilibili.com")
                need_buvid3 = need_buvid3 and ("buvid3" not in cached_tokens)
                need_ticket = need_ticket and ("bili_ticket" not in cached_tokens)
                if not need_buvid3 and not need_ticket:
                    self._session_bootstrapped = True
                    return

            fetched_tokens: dict[str, str] = {}

            if need_buvid3:
                try:
                    resp = await self._client.get("https://api.bilibili.com/x/frontend/finger/spi")
                    if resp.status_code == 200:
                        raw_json = resp.json()
                        data = (raw_json.get("data") if isinstance(raw_json, dict) else None) or {}
                        if isinstance(data, dict):
                            if data.get("b_3"):
                                b3 = str(data["b_3"])
                                self._client.cookies.set("buvid3", b3, domain=".bilibili.com")
                                fetched_tokens["buvid3"] = b3
                            if data.get("b_4"):
                                b4 = str(data["b_4"])
                                self._client.cookies.set("buvid4", b4, domain=".bilibili.com")
                                fetched_tokens["buvid4"] = b4
                except Exception as exc:
                    logger.debug("Failed to fetch spi buvid3: %s", exc)

            if need_ticket:
                try:
                    ts = int(time.time())
                    hexsign = hmac.new(b"XgwSnGZ1p", f"ts{ts}".encode(), hashlib.sha256).hexdigest()
                    resp = await self._client.post(
                        "https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket",
                        params={
                            "key_id": "ec02",
                            "hexsign": hexsign,
                            "context[ts]": str(ts),
                            "csrf": self._cookies.get("bili_jct", ""),
                        },
                    )
                    if resp.status_code == 200:
                        raw_json = resp.json()
                        inner = (raw_json.get("data") if isinstance(raw_json, dict) else None) or {}
                        ticket = inner.get("ticket") if isinstance(inner, dict) else None
                        if ticket:
                            ticket_str = str(ticket)
                            ts_str = str(ts)
                            self._client.cookies.set("bili_ticket", ticket_str, domain=".bilibili.com")
                            self._client.cookies.set("b_nut", ts_str, domain=".bilibili.com")
                            fetched_tokens["bili_ticket"] = ticket_str
                            fetched_tokens["b_nut"] = ts_str
                except Exception as exc:
                    logger.debug("Failed to fetch bili_ticket: %s", exc)

            if fetched_tokens:
                now_save = time.time()
                with self._CACHE_LOCK:
                    cache_entry = self._get_or_create_cache_entry_locked(self._cookie_key)
                    merged_tokens: dict[str, str] = {}
                    merged_ts: dict[str, float] = {}
                    existing_tokens = cache_entry.get("session_tokens")
                    existing_fallback_at = float(cache_entry.get("session_fetched_at", 0.0) or 0.0)
                    existing_ts_map = cache_entry.get("session_token_ts") or {}
                    if isinstance(existing_tokens, dict):
                        for name, val in existing_tokens.items():
                            tok_at = float(existing_ts_map.get(name, existing_fallback_at) or 0.0)
                            if val and (now_save - tok_at) < self.SESSION_TOKEN_TTL:
                                merged_tokens[name] = val
                                merged_ts[name] = tok_at
                    for name, val in cached_tokens.items():
                        tok_at = cached_token_ts.get(name, 0.0)
                        if (
                            name not in merged_tokens
                            and val
                            and (now_save - tok_at) < self.SESSION_TOKEN_TTL
                        ):
                            merged_tokens[name] = val
                            merged_ts[name] = tok_at
                    for name, val in fetched_tokens.items():
                        merged_tokens[name] = val
                        merged_ts[name] = now_save
                    cache_entry["session_tokens"] = merged_tokens
                    cache_entry["session_token_ts"] = merged_ts
                    cache_entry["session_fetched_at"] = (
                        min(merged_ts.values()) if merged_ts else now_save
                    )

            have_buvid3 = (not need_buvid3) or ("buvid3" in fetched_tokens)
            have_ticket = (not need_ticket) or ("bili_ticket" in fetched_tokens)
            if have_buvid3 or have_ticket:
                self._session_bootstrapped = True

    async def _get_wbi_keys(self) -> tuple[str, str]:
        now = time.time()
        current_gen = self._current_wbi_gen()
        if (
            self._wbi_keys
            and self._wbi_gen == current_gen
            and (now - self._wbi_fetched_at) < self.WBI_KEYS_TTL
        ):
            return self._wbi_keys

        async with self._get_wbi_lock():
            now = time.time()
            current_gen = self._current_wbi_gen()
            if self._wbi_gen != current_gen:
                self._wbi_keys = None
                self._wbi_fetched_at = 0.0
                self._wbi_gen = current_gen
            elif self._wbi_keys and (now - self._wbi_fetched_at) < self.WBI_KEYS_TTL:
                return self._wbi_keys

            with self._CACHE_LOCK:
                entry = self._CREDENTIAL_CACHE.get(self._cookie_key)
                if entry is not None:
                    cached_keys = entry.get("wbi_keys")
                    cached_at = float(entry.get("wbi_fetched_at", 0.0) or 0.0)
                    entry_gen = (type(self)._CACHE_EPOCH, int(entry.get("wbi_gen", 0)))
                    if (
                        isinstance(cached_keys, tuple)
                        and len(cached_keys) == 2
                        and len(cached_keys[0]) + len(cached_keys[1]) >= 64
                        and (now - cached_at) < self.WBI_KEYS_TTL
                    ):
                        self._CREDENTIAL_CACHE.move_to_end(self._cookie_key)
                        self._wbi_keys = cached_keys
                        self._wbi_fetched_at = cached_at
                        self._wbi_gen = entry_gen
                        return self._wbi_keys

            resp = await self._client.get("https://api.bilibili.com/x/web-interface/nav")
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise BilibiliAPIError("Malformed JSON payload from /x/web-interface/nav")
            inner_data = payload.get("data")
            wbi_img = (inner_data.get("wbi_img") if isinstance(inner_data, dict) else None) or {}
            img_url = str(wbi_img.get("img_url") or "") if isinstance(wbi_img, dict) else ""
            sub_url = str(wbi_img.get("sub_url") or "") if isinstance(wbi_img, dict) else ""
            if not img_url or not sub_url:
                raise BilibiliAPIError("Unable to retrieve WBI keys from /x/web-interface/nav")

            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
            if len(img_key) + len(sub_key) < 64:
                raise BilibiliAPIError(
                    f"Malformed WBI keys from /x/web-interface/nav (length={len(img_key) + len(sub_key)})"
                )
            keys = (img_key, sub_key)
            fetched_now = time.time()
            with self._CACHE_LOCK:
                cache_entry = self._get_or_create_cache_entry_locked(self._cookie_key)
                cache_entry["wbi_keys"] = keys
                cache_entry["wbi_fetched_at"] = fetched_now
                self._wbi_gen = (type(self)._CACHE_EPOCH, int(cache_entry.get("wbi_gen", 0)))
            self._wbi_keys = keys
            self._wbi_fetched_at = fetched_now
            return self._wbi_keys

    @staticmethod
    def sign_wbi_params(params: dict[str, Any], img_key: str, sub_key: str) -> str:
        """Compute WBI signature and return the exact encoded query string."""
        raw_key = f"{img_key}{sub_key}"
        if len(raw_key) < 64:
            raise BilibiliAPIError(f"Invalid WBI key length ({len(raw_key)} < 64)")
        mixin_key = reduce(lambda acc, i: acc + raw_key[i], MIXIN_KEY_ENC_TAB, "")[:32]
        signed = {**params, "wts": round(time.time())}
        filtered = {
            str(k): "".join(ch for ch in str(v) if ch not in "!'()*")
            for k, v in sorted(signed.items())
        }
        query = "&".join(
            f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
            for k, v in filtered.items()
        )
        w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        return f"{query}&w_rid={w_rid}"

    async def _request_json(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        referer: Optional[str] = None,
        retries: int = 2,
    ) -> dict[str, Any]:
        retries = max(0, int(retries))
        headers = {}
        if referer:
            headers["Referer"] = referer

        last_exc: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                resp = await self._client.get(url, params=params, headers=headers)
                if resp.status_code == 412:
                    raise BilibiliAPIError(f"HTTP 412 from {url}", code=412)
                if resp.status_code == 429:
                    if attempt < retries:
                        await asyncio.sleep(1.5 * (2 ** attempt))
                        continue
                    raise BilibiliAPIError(f"HTTP 429 from {url}", code=429)
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, dict):
                    raise BilibiliAPIError(f"Unexpected non-object JSON payload from {url}")
                code = data.get("code")
                if "/wbi/" in url and code in (-403, -412):
                    self._invalidate_wbi_keys()
                if code == -799 and attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                return data
            except BilibiliAPIError:
                raise
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if 400 <= status < 500 and status not in (408, 429):
                    raise
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                raise
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def get_relation_stat(self, uid: str) -> dict[str, Any]:
        """Get follower and following counts for the target UID."""
        data = await self._request_json(
            "https://api.bilibili.com/x/relation/stat",
            params={"vmid": uid},
            referer=f"https://space.bilibili.com/{uid}",
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"relation/stat error {data.get('code')}: {data.get('message')}",
                code=data.get("code"),
            )
        info = data.get("data")
        if not isinstance(info, dict):
            info = {}
        return {
            "follower": _safe_nonneg_int(info.get("follower")),
            "following": _safe_nonneg_int(info.get("following")),
        }

    async def get_account_card(self, uid: str) -> dict[str, Any]:
        """Get account profile name, avatar, and follower count."""
        data = await self._request_json(
            "https://api.bilibili.com/x/web-interface/card",
            params={"mid": uid},
            referer=f"https://space.bilibili.com/{uid}",
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"web-interface/card error {data.get('code')}: {data.get('message')}",
                code=data.get("code"),
            )
        payload = data.get("data")
        if not isinstance(payload, dict):
            payload = {}
        card = payload.get("card")
        if not isinstance(card, dict):
            card = {}
        return {
            "name": str(card.get("name") or ""),
            "face": str(card.get("face") or ""),
            "follower": _safe_nonneg_int(payload.get("follower")),
            "archive_count": _safe_nonneg_int(payload.get("archive_count")),
        }

    async def _fetch_video_view_data(
        self, bvid: Optional[str] = None, aid: Optional[int] = None
    ) -> dict[str, Any]:
        """Fetch raw data payload from /x/web-interface/view for a video by bvid or aid."""
        clean_bvid = str(bvid or "").strip()
        clean_aid = _safe_nonneg_int(aid)
        if clean_bvid:
            params: dict[str, Any] = {"bvid": clean_bvid}
            label = clean_bvid
            referer = f"https://www.bilibili.com/video/{clean_bvid}"
        elif clean_aid > 0:
            params = {"aid": clean_aid}
            label = f"av{clean_aid}"
            referer = f"https://www.bilibili.com/video/av{clean_aid}"
        else:
            raise ValueError("Either bvid or aid must be provided")

        data = await self._request_json(
            "https://api.bilibili.com/x/web-interface/view",
            params=params,
            referer=referer,
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"web-interface/view error {data.get('code')} for {label}: {data.get('message')}",
                code=data.get("code"),
            )
        return data.get("data") or {}

    async def resolve_short_url(self, short_url: str, max_hops: int = 5) -> dict[str, Any]:
        """Safely resolve a Bilibili short link (b23.tv / bili2233.cn) to a video bvid or aid."""
        current_url = str(short_url or "").strip()
        parsed = urllib.parse.urlparse(current_url)
        if parsed.scheme not in ("http", "https") or not _is_allowed_short_host(parsed.hostname or ""):
            raise BilibiliAPIError("不支持的短链接域名", code=400)
        if parsed.scheme == "http":
            current_url = urllib.parse.urlunparse(parsed._replace(scheme="https"))

        for _ in range(max(1, max_hops)):
            resp = await self._client.get(current_url, follow_redirects=False)
            location = resp.headers.get("location")
            if resp.status_code in (301, 302, 303, 307, 308) and location:
                next_url = urllib.parse.urljoin(current_url, location.strip())
                next_parsed = urllib.parse.urlparse(next_url)
                next_host = next_parsed.hostname or ""
                if next_parsed.scheme not in ("http", "https") or not (
                    _is_allowed_short_host(next_host) or _is_bilibili_domain(next_host)
                ):
                    raise BilibiliAPIError("短链接未指向有效的 B站视频地址", code=400)
                if next_parsed.scheme == "http":
                    next_url = urllib.parse.urlunparse(next_parsed._replace(scheme="https"))
                extracted = parse_video_identifier(next_url)
                if extracted.get("bvid") or extracted.get("aid"):
                    return extracted
                current_url = next_url
                continue
            break

        raise BilibiliAPIError("未能从该短链接中解析出 B站视频 BV 号", code=400)

    async def get_video_zone_info(
        self,
        *,
        bvid: Optional[str] = None,
        aid: Optional[int] = None,
    ) -> dict[str, Any]:
        """One-off lookup of any Bilibili video's partition and metadata via /x/web-interface/view."""
        await self.ensure_session_tokens()
        payload = await self._fetch_video_view_data(bvid=bvid, aid=aid)
        resolved_bvid = str(payload.get("bvid") or bvid or "").strip()
        resolved_aid = _safe_nonneg_int(payload.get("aid") or aid)
        tid = _safe_nonneg_int(payload.get("tid"))
        tid_v2 = _safe_nonneg_int(payload.get("tid_v2"))
        tname = str(payload.get("tname") or "").strip()
        tname_v2 = str(payload.get("tname_v2") or "").strip()

        if tid_v2 > 0 and not has_known_v2_tid(tid_v2) and resolved_bvid:
            await self.refresh_v2_zones_if_needed(resolved_bvid)

        zone = resolve_video_zone(
            tid=tid,
            tid_v2=tid_v2,
            tname=tname,
            tname_v2=tname_v2,
        )
        legacy_zone = (
            resolve_video_zone(tid=tid, tid_v2=0, tname=tname)
            if tid > 0
            else {"zone_primary": "", "zone_sub": "", "zone_version": ""}
        )

        owner = payload.get("owner") or {}
        stat = payload.get("stat") or {}
        raw_pic = str(payload.get("pic") or "").strip()
        if raw_pic.startswith("http://"):
            raw_pic = "https://" + raw_pic[len("http://"):]
        raw_owner_face = str(owner.get("face") or "").strip()
        if raw_owner_face.startswith("http://"):
            raw_owner_face = "https://" + raw_owner_face[len("http://"):]
        video_url = (
            f"https://www.bilibili.com/video/{resolved_bvid}"
            if resolved_bvid
            else (f"https://www.bilibili.com/video/av{resolved_aid}" if resolved_aid > 0 else "")
        )

        return {
            "bvid": resolved_bvid,
            "aid": resolved_aid,
            "url": video_url,
            "title": str(payload.get("title") or "").strip(),
            "pic": raw_pic,
            "pubdate": _safe_nonneg_int(payload.get("pubdate")),
            "duration": _safe_nonneg_int(payload.get("duration")),
            "owner_mid": str(owner.get("mid") or "").strip(),
            "owner_name": str(owner.get("name") or "").strip(),
            "owner_face": raw_owner_face,
            "play_count": _safe_nonneg_int(stat.get("view")),
            "like_count": _safe_nonneg_int(stat.get("like")),
            "coin_count": _safe_nonneg_int(stat.get("coin")),
            "favorite_count": _safe_nonneg_int(stat.get("favorite")),
            "danmaku_count": _safe_nonneg_int(stat.get("danmaku")),
            "tid": tid,
            "tname": tname,
            "tid_v2": tid_v2,
            "tname_v2": tname_v2,
            "zone_primary": zone["zone_primary"],
            "zone_sub": zone["zone_sub"],
            "zone_version": zone["zone_version"],
            "legacy_zone_primary": legacy_zone["zone_primary"],
            "legacy_zone_sub": legacy_zone["zone_sub"],
        }

    async def get_video_owner_mid(self, bvid: str) -> Optional[str]:
        """Fetch the primary UP主 mid for a video via /x/web-interface/view."""
        payload = await self._fetch_video_view_data(bvid)
        owner = payload.get("owner") or {}
        owner_mid = owner.get("mid")
        if owner_mid is None or str(owner_mid).strip() == "":
            return None
        return str(owner_mid).strip()

    async def refresh_v2_zones_if_needed(self, bvid: str) -> int:
        """Best-effort refresh of Bilibili V2 channelKv partition map (throttled to once per 24h)."""
        now = time.time()
        with self._CACHE_LOCK:
            if (now - type(self)._LAST_ZONE_REFRESH_AT) < self.V2_ZONE_REFRESH_TTL:
                return 0
            # Optimistically mark attempt time to prevent concurrent stampede
            type(self)._LAST_ZONE_REFRESH_AT = now
        succeeded = False
        try:
            resp = await self._client.get(
                f"https://www.bilibili.com/video/{bvid}/",
                headers={"Referer": "https://www.bilibili.com/"},
            )
            if resp.status_code != 200:
                return 0
            match = self._INITIAL_STATE_RE.search(resp.text)
            if not match:
                return 0
            state = json.loads(match.group(1))
            channel_kv = state.get("channelKv") if isinstance(state, dict) else None
            if isinstance(channel_kv, list):
                succeeded = True
                return merge_channel_kv(channel_kv)
        except Exception as exc:
            logger.debug("Failed to refresh Bilibili V2 channelKv from %s: %s", bvid, exc)
        finally:
            if not succeeded:
                with self._CACHE_LOCK:
                    type(self)._LAST_ZONE_REFRESH_AT = (
                        time.time() - self.V2_ZONE_REFRESH_TTL + self.V2_ZONE_REFRESH_FAIL_BACKOFF
                    )
        return 0

    async def _fetch_video_detail_data(
        self, bvid: Optional[str] = None, aid: Optional[int] = None
    ) -> dict[str, Any]:
        """Fetch raw data payload from /x/web-interface/view/detail (includes View + Tags)."""
        clean_bvid = str(bvid or "").strip()
        clean_aid = _safe_nonneg_int(aid)
        if clean_bvid:
            params: dict[str, Any] = {"bvid": clean_bvid}
            label = clean_bvid
            referer = f"https://www.bilibili.com/video/{clean_bvid}"
        elif clean_aid > 0:
            params = {"aid": clean_aid}
            label = f"av{clean_aid}"
            referer = f"https://www.bilibili.com/video/av{clean_aid}"
        else:
            raise ValueError("Either bvid or aid must be provided")

        data = await self._request_json(
            "https://api.bilibili.com/x/web-interface/view/detail",
            params=params,
            referer=referer,
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"web-interface/view/detail error {data.get('code')} for {label}: {data.get('message')}",
                code=data.get("code"),
            )
        return data.get("data") or {}

    async def get_video_tags(self, bvid: str) -> list[str]:
        """Fetch deduplicated tag/topic names for a video via /x/tag/archive/tags."""
        clean_bvid = str(bvid or "").strip()
        if not clean_bvid:
            return []
        data = await self._request_json(
            "https://api.bilibili.com/x/tag/archive/tags",
            params={"bvid": clean_bvid},
            referer=f"https://www.bilibili.com/video/{clean_bvid}",
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"tag/archive/tags error {data.get('code')} for {clean_bvid}: {data.get('message')}",
                code=data.get("code"),
            )
        raw_tags = data.get("data") or []
        tags: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_tags, list):
            for item in raw_tags:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("tag_name") or "").strip()
                if name and name not in seen:
                    seen.add(name)
                    tags.append(name)
        return tags

    async def get_video_stat_with_tags(self, bvid: str) -> dict[str, Any]:
        """Fetch play, like, coin, reply, partition IDs, CIDs, and tags/topics in one request."""
        try:
            detail = await self._fetch_video_detail_data(bvid=bvid)
            payload = detail.get("View") if isinstance(detail, dict) else None
            if not isinstance(payload, dict):
                payload = {}
            has_tags_field = isinstance(detail, dict) and "Tags" in detail
            raw_tags = detail.get("Tags") if isinstance(detail, dict) else None
            tags_ok = has_tags_field and (isinstance(raw_tags, list) or raw_tags is None)
            tags: list[str] = []
            seen: set[str] = set()
            if isinstance(raw_tags, list):
                for item in raw_tags:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("tag_name") or "").strip()
                    if name and name not in seen:
                        seen.add(name)
                        tags.append(name)
        except BilibiliAPIError as exc:
            if exc.code in (412, 429, -799):
                raise
            stat_only = await self.get_video_stat(bvid)
            try:
                stat_only["tags"] = await self.get_video_tags(bvid)
                stat_only["tags_ok"] = True
            except BilibiliAPIError as tag_exc:
                if tag_exc.code in (412, 429, -799):
                    raise
                stat_only["tags_ok"] = False
            except Exception:
                stat_only["tags_ok"] = False
            return stat_only
        except Exception:
            stat_only = await self.get_video_stat(bvid)
            try:
                stat_only["tags"] = await self.get_video_tags(bvid)
                stat_only["tags_ok"] = True
            except BilibiliAPIError as tag_exc:
                if tag_exc.code in (412, 429, -799):
                    raise
                stat_only["tags_ok"] = False
            except Exception:
                stat_only["tags_ok"] = False
            return stat_only

        stat = payload.get("stat")
        if not isinstance(stat, dict):
            stat = {}
        tid = _safe_nonneg_int(payload.get("tid"))
        tid_v2 = _safe_nonneg_int(payload.get("tid_v2"))
        result: dict[str, Any] = {
            "play_count": _safe_nonneg_int(stat.get("view")),
            "like_count": _safe_nonneg_int(stat.get("like")),
            "coin_count": _safe_nonneg_int(stat.get("coin")),
            "reply_count": _safe_nonneg_int(stat.get("reply")),
            "tags": tags,
            "tags_ok": tags_ok,
        }
        if tid > 0:
            result["tid"] = tid
        if tid_v2 > 0:
            result["tid_v2"] = tid_v2
        cids = _extract_cids_from_pages(payload.get("pages"))
        if cids:
            result["cids"] = cids
        if tid_v2 > 0 and not has_known_v2_tid(tid_v2):
            await self.refresh_v2_zones_if_needed(bvid)
        return result

    async def get_video_stat(self, bvid: str) -> dict[str, Any]:
        """Fetch play, like, coin, reply, partition IDs (and CIDs if present) via /x/web-interface/view."""
        payload = await self._fetch_video_view_data(bvid)
        stat = payload.get("stat") or {}
        tid = _safe_nonneg_int(payload.get("tid"))
        tid_v2 = _safe_nonneg_int(payload.get("tid_v2"))
        result: dict[str, Any] = {
            "play_count": _safe_nonneg_int(stat.get("view")),
            "like_count": _safe_nonneg_int(stat.get("like")),
            "coin_count": _safe_nonneg_int(stat.get("coin")),
        }
        if "reply" in stat:
            result["reply_count"] = _safe_nonneg_int(stat.get("reply"))
        if tid > 0:
            result["tid"] = tid
        if tid_v2 > 0:
            result["tid_v2"] = tid_v2
        cids = _extract_cids_from_pages(payload.get("pages"))
        if cids:
            result["cids"] = cids
        if tid_v2 > 0 and not has_known_v2_tid(tid_v2):
            await self.refresh_v2_zones_if_needed(bvid)
        return result

    async def _get_videos_page_series_raw(
        self, uid: str, pn: int = 1, ps: int = 100
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Fetch one page from /x/series/recArchivesByKeywords, filtered to UP-owned videos."""
        await self.ensure_session_tokens()
        data = await self._request_json(
            "https://api.bilibili.com/x/series/recArchivesByKeywords",
            params={"mid": uid, "keywords": "", "ps": ps, "pn": pn},
            referer=f"https://space.bilibili.com/{uid}",
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"recArchivesByKeywords error {data.get('code')}: {data.get('message')}",
                code=data.get("code"),
            )
        inner = data.get("data")
        if not isinstance(inner, dict):
            inner = {}
        page_info = inner.get("page")
        total = _safe_nonneg_int(page_info.get("total") if isinstance(page_info, dict) else 0)
        raw_archives = inner.get("archives")
        archives = raw_archives if isinstance(raw_archives, list) else []
        target_uid = str(uid).strip()
        videos: list[dict[str, Any]] = []
        for item in archives:
            if not isinstance(item, dict) or not item.get("bvid"):
                continue
            raw_up_mid = item.get("upMid")
            if raw_up_mid is not None and str(raw_up_mid).strip() != "":
                up_mid = str(raw_up_mid).strip()
                if up_mid != target_uid:
                    continue
            else:
                up_mid = target_uid

            stat = item.get("stat")
            view_val = stat.get("view") if isinstance(stat, dict) else 0
            videos.append(
                {
                    "bvid": str(item["bvid"]),
                    "aid": _safe_nonneg_int(item.get("aid")),
                    "title": str(item.get("title") or ""),
                    "pic": str(item.get("pic") or ""),
                    "pubdate": _safe_nonneg_int(item.get("pubdate")),
                    "duration": _safe_nonneg_int(item.get("duration")),
                    "play_count": _safe_nonneg_int(view_val),
                    "up_mid": up_mid,
                }
            )
        return videos, len(archives), total

    async def get_videos_page_series(
        self, uid: str, pn: int = 1, ps: int = 100
    ) -> tuple[list[dict[str, Any]], int]:
        """Fetch uploaded videos using /x/series/recArchivesByKeywords (works without login)."""
        videos, _, total = await self._get_videos_page_series_raw(uid, pn=pn, ps=ps)
        return videos, total

    async def _get_videos_page_wbi_raw(
        self, uid: str, pn: int = 1, ps: int = 50
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Fetch one page from /x/space/wbi/arc/search, filtered to UP-owned videos."""
        await self.ensure_session_tokens()
        data: dict[str, Any] = {}
        for attempt in range(2):
            img_key, sub_key = await self._get_wbi_keys()
            query = self.sign_wbi_params(
                {"mid": uid, "ps": ps, "pn": pn, "order": "pubdate", "tid": 0, "keyword": ""},
                img_key,
                sub_key,
            )
            url = f"https://api.bilibili.com/x/space/wbi/arc/search?{query}"
            data = await self._request_json(url, referer=f"https://space.bilibili.com/{uid}/video")
            if data.get("code") in (-403, -412) and attempt == 0:
                self._invalidate_wbi_keys()
                continue
            break
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"space/wbi/arc/search error {data.get('code')}: {data.get('message')}",
                code=data.get("code"),
            )
        inner = data.get("data")
        if not isinstance(inner, dict):
            inner = {}
        page_info = inner.get("page")
        total = _safe_nonneg_int(page_info.get("count") if isinstance(page_info, dict) else 0)
        list_info = inner.get("list")
        raw_vlist = list_info.get("vlist") if isinstance(list_info, dict) else []
        vlist = raw_vlist if isinstance(raw_vlist, list) else []
        target_uid = str(uid).strip()
        videos: list[dict[str, Any]] = []
        for item in vlist:
            if not isinstance(item, dict) or not item.get("bvid"):
                continue
            raw_mid = item.get("mid")
            if raw_mid is not None and str(raw_mid).strip() != "":
                up_mid = str(raw_mid).strip()
                if up_mid != target_uid:
                    continue
            else:
                up_mid = target_uid

            owner_verified = True
            if _safe_nonneg_int(item.get("is_union_video")) == 1:
                try:
                    owner_mid = await self.get_video_owner_mid(item["bvid"])
                except Exception as exc:
                    logger.warning(
                        "Failed to verify owner mid via view API for %s: %s",
                        item.get("bvid"),
                        exc,
                    )
                    owner_mid = None
                if owner_mid is not None:
                    if owner_mid != target_uid:
                        continue
                    up_mid = owner_mid
                else:
                    owner_verified = False

            play_val = item.get("play", 0)
            raw_duration = item.get("length")
            if raw_duration is None or raw_duration == "":
                raw_duration = item.get("duration", 0)
            videos.append(
                {
                    "bvid": str(item["bvid"]),
                    "aid": _safe_nonneg_int(item.get("aid")),
                    "title": str(item.get("title") or ""),
                    "pic": str(item.get("pic") or ""),
                    "pubdate": _safe_nonneg_int(item.get("pubdate")),
                    "duration": parse_duration_seconds(raw_duration),
                    "play_count": _safe_nonneg_int(play_val),
                    "tid": _safe_nonneg_int(item.get("typeid")),
                    "up_mid": up_mid,
                    "owner_verified": owner_verified,
                }
            )
        return videos, len(vlist), total

    async def get_videos_page_wbi(
        self, uid: str, pn: int = 1, ps: int = 50
    ) -> tuple[list[dict[str, Any]], int]:
        """Fetch uploaded videos via WBI /x/space/wbi/arc/search (fallback / cookie-backed)."""
        videos, _, total = await self._get_videos_page_wbi_raw(uid, pn=pn, ps=ps)
        return videos, total

    async def get_all_videos(
        self, uid: str, max_pages: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Fetch published UP-owned videos for the given UID (all pages, or up to max_pages)."""
        all_videos: dict[str, dict[str, Any]] = {}
        pn = 1
        ps = 100
        use_wbi = False

        while pn <= self.MAX_PAGES_SAFETY_CAP:
            if not use_wbi:
                try:
                    page_items, raw_count, total = await self._get_videos_page_series_raw(
                        uid, pn=pn, ps=ps
                    )
                except (BilibiliAPIError, httpx.HTTPError):
                    if pn == 1:
                        use_wbi = True
                        ps = 50
                        page_items, raw_count, total = await self._get_videos_page_wbi_raw(
                            uid, pn=pn, ps=ps
                        )
                    else:
                        raise
            else:
                page_items, raw_count, total = await self._get_videos_page_wbi_raw(
                    uid, pn=pn, ps=ps
                )

            if raw_count == 0:
                break
            for item in page_items:
                all_videos[item["bvid"]] = item

            if max_pages is not None and max_pages > 0 and pn >= max_pages:
                break
            if (total > 0 and pn * ps >= total) or (total <= 0 and raw_count < ps):
                break
            if pn >= self.MAX_PAGES_SAFETY_CAP:
                logger.warning(
                    "Hit MAX_PAGES_SAFETY_CAP (%d) while paginating videos for UID %s",
                    self.MAX_PAGES_SAFETY_CAP,
                    uid,
                )
                break
            pn += 1
            await asyncio.sleep(0.25)

        return list(all_videos.values())

    async def get_video_cids(self, bvid: str) -> list[dict[str, Any]]:
        """Fetch part CIDs for a video via /x/player/pagelist."""
        data = await self._request_json(
            "https://api.bilibili.com/x/player/pagelist",
            params={"bvid": bvid},
            referer=f"https://www.bilibili.com/video/{bvid}",
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"pagelist error {data.get('code')} for {bvid}: {data.get('message')}",
                code=data.get("code"),
            )
        return _extract_cids_from_pages(data.get("data"))

    async def get_video_online_total(self, bvid: str, cid: int) -> tuple[int, str]:
        """Get current concurrent viewer count for a single (bvid, cid)."""
        data = await self._request_json(
            "https://api.bilibili.com/x/player/online/total",
            params={"bvid": bvid, "cid": cid},
            referer=f"https://www.bilibili.com/video/{bvid}",
        )
        if data.get("code") != 0:
            raise BilibiliAPIError(
                f"online/total error {data.get('code')} for {bvid}/{cid}: {data.get('message')}",
                code=data.get("code"),
            )
        inner = data.get("data")
        raw_val = inner.get("total") if isinstance(inner, dict) else None
        raw_total = "" if raw_val is None else str(raw_val)
        return parse_online_count(raw_total), raw_total
