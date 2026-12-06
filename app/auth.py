from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, Optional

from fastapi import HTTPException, Request, Response

from app.config import (
    ADMIN_SESSION_COOKIE_NAME,
    get_admin_session_ttl_seconds,
    get_env_admin_password,
    get_trust_proxy,
)

if TYPE_CHECKING:
    from app.database import Database

PBKDF2_ITERATIONS = 200_000
_SECRET_INIT_LOCK = threading.Lock()
_REVOCATION_LOCK = threading.Lock()
_MAX_REVOKED_TOKENS = 512


def hash_password(password: str) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password_hash(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    parts = (stored_hash or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected_digest = bytes.fromhex(parts[3])
    except ValueError:
        return False
    if iterations < 10_000:
        return False
    actual_digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )
    return hmac.compare_digest(actual_digest, expected_digest)


def get_admin_auth_info(db: Database) -> dict[str, Any]:
    """Resolve active admin password state (`env`, `db`, or `none`) and password fingerprint."""
    env_pw = get_env_admin_password()
    if env_pw:
        fp = hashlib.sha256(f"env:{env_pw}".encode("utf-8")).hexdigest()[:16]
        return {
            "enabled": True,
            "source": "env",
            "fingerprint": fp,
            "env_password": env_pw,
            "db_hash": "",
        }

    db_hash = db.get_setting("admin_password_hash", "").strip()
    if db_hash:
        fp = hashlib.sha256(f"db:{db_hash}".encode("utf-8")).hexdigest()[:16]
        return {
            "enabled": True,
            "source": "db",
            "fingerprint": fp,
            "env_password": "",
            "db_hash": db_hash,
        }

    return {
        "enabled": False,
        "source": "none",
        "fingerprint": "",
        "env_password": "",
        "db_hash": "",
    }


def verify_admin_password(db: Database, candidate: str) -> bool:
    """Verify candidate password against env or DB admin password."""
    info = get_admin_auth_info(db)
    if not info["enabled"]:
        return True
    if not candidate:
        return False
    if info["source"] == "env":
        return hmac.compare_digest(candidate, info["env_password"])
    return verify_password_hash(candidate, info["db_hash"])


def get_or_create_session_secret(db: Database) -> str:
    """Return persistent per-database HMAC secret for signing admin session cookies."""
    secret = db.get_setting("admin_session_secret", "").strip()
    if len(secret) >= 32:
        return secret
    with _SECRET_INIT_LOCK:
        secret = db.get_setting("admin_session_secret", "").strip()
        if len(secret) >= 32:
            return secret
        secret = secrets.token_hex(32)
        db.update_settings({"admin_session_secret": secret})
        return secret


def _token_revocation_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]


def _load_revoked_tokens(db: Database, now_ts: int) -> dict[str, int]:
    raw = db.get_setting("admin_revoked_tokens", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, int] = {}
    for k, v in parsed.items():
        try:
            exp = int(v)
        except (ValueError, TypeError):
            continue
        if isinstance(k, str) and k and exp > now_ts:
            result[k] = exp
    return result


def revoke_session_token(db: Database, token: str) -> None:
    """Persist server-side revocation for a logged-out admin session token until its expiry."""
    if not token:
        return
    parts = token.split(".")
    if len(parts) not in (3, 4):
        return
    try:
        exp_ts = int(parts[0])
    except ValueError:
        return
    now_ts = int(time.time())
    if exp_ts <= now_ts:
        return
    tid = _token_revocation_id(token)
    with _REVOCATION_LOCK:
        revoked = _load_revoked_tokens(db, now_ts)
        revoked[tid] = exp_ts
        if len(revoked) > _MAX_REVOKED_TOKENS:
            # Keep newest/longest-lived revocations
            trimmed = sorted(revoked.items(), key=lambda kv: kv[1], reverse=True)[:_MAX_REVOKED_TOKENS]
            revoked = dict(trimmed)
        db.update_settings({"admin_revoked_tokens": json.dumps(revoked, separators=(",", ":"))})


def _is_token_revoked(db: Database, token: str, now_ts: int) -> bool:
    if not token:
        return False
    tid = _token_revocation_id(token)
    revoked = _load_revoked_tokens(db, now_ts)
    return revoked.get(tid, 0) > now_ts


def _sign_session_payload(
    secret: str,
    exp_ts: int,
    nonce: str,
    fingerprint: str,
    mode: Optional[str] = None,
) -> str:
    if mode is not None:
        message = f"{exp_ts}.{nonce}.{mode}.{fingerprint}".encode("utf-8")
    else:
        message = f"{exp_ts}.{nonce}.{fingerprint}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def create_session_token(
    db: Database,
    ttl_seconds: Optional[int] = None,
    *,
    remember: bool = True,
) -> str:
    """Create a signed admin session token bound to the current password fingerprint."""
    info = get_admin_auth_info(db)
    ttl = (
        ttl_seconds
        if ttl_seconds is not None
        else get_admin_session_ttl_seconds(remember=remember)
    )
    exp_ts = int(time.time()) + max(60, int(ttl))
    nonce = secrets.token_hex(8)
    mode = "r" if remember else "s"
    secret = get_or_create_session_secret(db)
    sig = _sign_session_payload(secret, exp_ts, nonce, info["fingerprint"], mode=mode)
    return f"{exp_ts}.{nonce}.{mode}.{sig}"


def parse_verified_session_token(db: Database, token: str) -> Optional[dict[str, Any]]:
    """Validate an admin session token and return its metadata (exp_ts, remaining, remember)."""
    if not token:
        return None
    parts = token.split(".")
    if len(parts) == 3:
        exp_str, nonce, sig = parts
        mode: Optional[str] = None
        remember = True
    elif len(parts) == 4:
        exp_str, nonce, mode, sig = parts
        if mode not in ("r", "s"):
            return None
        remember = mode == "r"
    else:
        return None

    try:
        exp_ts = int(exp_str)
    except ValueError:
        return None
    now_ts = int(time.time())
    if exp_ts <= now_ts or not nonce or not sig:
        return None

    info = get_admin_auth_info(db)
    if not info["enabled"]:
        return {
            "exp_ts": exp_ts,
            "remaining": exp_ts - now_ts,
            "remember": remember,
            "legacy": mode is None,
        }

    secret = db.get_setting("admin_session_secret", "").strip()
    if not secret:
        return None
    expected_sig = _sign_session_payload(secret, exp_ts, nonce, info["fingerprint"], mode=mode)
    if not hmac.compare_digest(sig, expected_sig):
        return None
    if _is_token_revoked(db, token, now_ts):
        return None
    return {
        "exp_ts": exp_ts,
        "remaining": exp_ts - now_ts,
        "remember": remember,
        "legacy": mode is None,
    }


def verify_session_token(db: Database, token: str) -> bool:
    """Validate signature, expiration, and password fingerprint of an admin session token."""
    return parse_verified_session_token(db, token) is not None


def is_request_authenticated(request: Request) -> bool:
    """Return True if admin protection is disabled or request carries a valid admin cookie."""
    db: Database = request.app.state.db
    info = get_admin_auth_info(db)
    if not info["enabled"]:
        return True
    token = request.cookies.get(ADMIN_SESSION_COOKIE_NAME, "")
    return verify_session_token(db, token)


def get_admin_status_payload(
    request: Request,
    *,
    force_unauthenticated: bool = False,
) -> dict[str, Any]:
    """Build public admin auth status dictionary for API responses."""
    db: Database = request.app.state.db
    info = get_admin_auth_info(db)
    if not info["enabled"]:
        authenticated = True
    elif force_unauthenticated:
        authenticated = False
    else:
        token = request.cookies.get(ADMIN_SESSION_COOKIE_NAME, "")
        authenticated = verify_session_token(db, token)
    return {
        "enabled": info["enabled"],
        "authenticated": authenticated,
        "source": info["source"],
    }


def require_admin(request: Request) -> None:
    """FastAPI dependency enforcing admin verification when an admin password is configured."""
    if not is_request_authenticated(request):
        raise HTTPException(
            status_code=401,
            detail="需要管理员密码验证后才能执行此操作",
        )


def _request_is_https(request: Optional[Request]) -> bool:
    if request is None:
        return False
    forwarded_proto = ""
    if get_trust_proxy():
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded_proto == "https"


def set_admin_session_cookie(
    response: Response,
    db: Database,
    request: Request,
    *,
    remember: bool = True,
) -> None:
    """Attach an HttpOnly signed session cookie after successful admin verification."""
    ttl = get_admin_session_ttl_seconds(remember=remember)
    token = create_session_token(db, ttl_seconds=ttl, remember=remember)
    is_https = _request_is_https(request)
    response.set_cookie(
        key=ADMIN_SESSION_COOKIE_NAME,
        value=token,
        max_age=ttl,
        expires=ttl,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def refresh_admin_session_cookie_if_needed(
    request: Request, response: Response, db: Database
) -> bool:
    """Slide-renew a valid admin session cookie when remaining lifetime drops below 75% of TTL."""
    info = get_admin_auth_info(db)
    if not info["enabled"]:
        return False
    token = request.cookies.get(ADMIN_SESSION_COOKIE_NAME, "")
    parsed = parse_verified_session_token(db, token)
    if parsed is None:
        return False
    remember = bool(parsed["remember"])
    target_ttl = get_admin_session_ttl_seconds(remember=remember)
    if parsed["legacy"] or parsed["remaining"] < int(target_ttl * 0.75):
        set_admin_session_cookie(response, db, request, remember=remember)
        return True
    return False


def clear_admin_session_cookie(response: Response, request: Optional[Request] = None) -> None:
    """Remove the admin session cookie with matching security attributes."""
    response.delete_cookie(
        key=ADMIN_SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_request_is_https(request),
    )


_INTERNAL_PROXY_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_internal_proxy_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(addr in net for net in _INTERNAL_PROXY_NETS)


def _extract_trusted_client_ip(request: Request) -> str:
    if get_trust_proxy():
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            try:
                ipaddress.ip_address(real_ip)
                return real_ip
            except ValueError:
                pass
        raw_xff = request.headers.get("x-forwarded-for", "")
        if raw_xff:
            parts = [p.strip() for p in raw_xff.split(",") if p.strip()]
            # Pick rightmost non-internal-proxy IP so attacker-prepended leftmost values are ignored
            for candidate in reversed(parts):
                try:
                    addr = ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                if not _is_internal_proxy_ip(addr):
                    return candidate
            # Fallback when all forwarded hops are private/internal (e.g., local test or intranet)
            for candidate in reversed(parts):
                try:
                    ipaddress.ip_address(candidate)
                    return candidate
                except ValueError:
                    continue
            if parts:
                return parts[0]
    return request.client.host if request.client else "unknown"


class AdminVerifyRateLimiter:
    """Thread-safe in-memory per-IP rate limiter for admin password verification attempts."""

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: int = 60,
        max_keys: int = 2048,
    ) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_keys = max(1, max_keys)
        self._failures: dict[str, list[float]] = {}
        self._in_flight: dict[str, int] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _client_key(request: Request) -> str:
        return _extract_trusted_client_ip(request)

    def _prune_expired(self, cutoff: float) -> None:
        expired_keys: list[str] = []
        for k, timestamps in self._failures.items():
            valid = [ts for ts in timestamps if ts > cutoff]
            if valid:
                self._failures[k] = valid
            else:
                expired_keys.append(k)
        for k in expired_keys:
            self._failures.pop(k, None)

    def check_allowed(self, request: Request) -> None:
        key = self._client_key(request)
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            recent = [ts for ts in self._failures.get(key, []) if ts > cutoff]
            if recent:
                self._failures[key] = recent
            else:
                self._failures.pop(key, None)
            if len(recent) + self._in_flight.get(key, 0) >= self.max_failures:
                raise HTTPException(
                    status_code=429,
                    detail="密码错误次数过多，请 60 秒后再试",
                )

    def acquire_attempt(self, request: Request) -> None:
        """Atomically reserve an in-flight verification slot to prevent concurrent PBKDF2 burst bypasses."""
        key = self._client_key(request)
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            recent = [ts for ts in self._failures.get(key, []) if ts > cutoff]
            if recent:
                self._failures[key] = recent
            else:
                self._failures.pop(key, None)
            in_flight = self._in_flight.get(key, 0)
            if len(recent) + in_flight >= self.max_failures:
                raise HTTPException(
                    status_code=429,
                    detail="密码错误次数过多，请 60 秒后再试",
                )
            self._in_flight[key] = in_flight + 1

    def release_attempt(self, request: Request, *, failed: bool) -> None:
        """Release a reserved verification slot and record failure or reset on success."""
        key = self._client_key(request)
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            remaining = self._in_flight.get(key, 0) - 1
            if remaining > 0:
                self._in_flight[key] = remaining
            else:
                self._in_flight.pop(key, None)
            if failed:
                self._record_failure_locked(key, now, cutoff)
            else:
                self._failures.pop(key, None)

    def _record_failure_locked(self, key: str, now: float, cutoff: float) -> None:
        recent = [ts for ts in self._failures.get(key, []) if ts > cutoff]
        if len(self._failures) >= self.max_keys:
            self._prune_expired(cutoff)
            target_cap = self.max_keys if key in self._failures else self.max_keys - 1
            while len(self._failures) > target_cap and self._failures:
                oldest_key = min(
                    self._failures,
                    key=lambda k: (
                        (self._failures[k][-1] if self._failures[k] else float("-inf")),
                    )
                    if k != key
                    else (float("inf"),),
                )
                if oldest_key == key:
                    break
                self._failures.pop(oldest_key, None)
        recent.append(now)
        self._failures[key] = recent

    def record_failure(self, request: Request) -> None:
        key = self._client_key(request)
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            self._record_failure_locked(key, now, cutoff)

    def reset(self, request: Request) -> None:
        key = self._client_key(request)
        with self._lock:
            self._failures.pop(key, None)


class PublicLookupRateLimiter:
    """Thread-safe bounded per-IP sliding-window rate limiter for unauthenticated lookup endpoints."""

    def __init__(
        self,
        max_requests: int = 30,
        window_seconds: int = 60,
        max_keys: int = 2048,
    ) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(1, int(window_seconds))
        self.max_keys = max(1, int(max_keys))
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def check_and_record(self, request: Request) -> None:
        key = _extract_trusted_client_ip(request)
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            recent = [ts for ts in self._hits.get(key, []) if ts > cutoff]
            if len(recent) >= self.max_requests:
                self._hits[key] = recent
                raise HTTPException(
                    status_code=429,
                    detail="查询过于频繁，请稍后再试",
                )
            if len(self._hits) >= self.max_keys and key not in self._hits:
                expired = [k for k, v in self._hits.items() if not any(ts > cutoff for ts in v)]
                for k in expired:
                    self._hits.pop(k, None)
                while len(self._hits) >= self.max_keys and self._hits:
                    oldest_key = min(
                        self._hits,
                        key=lambda k: self._hits[k][-1] if self._hits[k] else float("-inf"),
                    )
                    self._hits.pop(oldest_key, None)
            recent.append(now)
            self._hits[key] = recent
