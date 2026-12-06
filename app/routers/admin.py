import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from app.auth import (
    clear_admin_session_cookie,
    get_admin_auth_info,
    get_admin_status_payload,
    refresh_admin_session_cookie_if_needed,
    revoke_session_token,
    set_admin_session_cookie,
    verify_admin_password,
)
from app.config import ADMIN_SESSION_COOKIE_NAME
from app.models import AdminAuthStatus, AdminVerifyRequest

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/status", response_model=AdminAuthStatus)
async def get_admin_status(request: Request, response: Response) -> AdminAuthStatus:
    db = request.app.state.db
    payload = await asyncio.to_thread(get_admin_status_payload, request)
    if payload["enabled"] and payload["authenticated"]:
        await asyncio.to_thread(refresh_admin_session_cookie_if_needed, request, response, db)
    return AdminAuthStatus(**payload)


@router.post("/verify")
async def verify_admin(
    request: Request, response: Response, body: AdminVerifyRequest
) -> dict[str, Any]:
    db = request.app.state.db
    limiter = request.app.state.admin_rate_limiter
    info = await asyncio.to_thread(get_admin_auth_info, db)

    if not info["enabled"]:
        payload = await asyncio.to_thread(get_admin_status_payload, request)
        return {
            "ok": True,
            **payload,
        }

    limiter.acquire_attempt(request)
    verified = False
    try:
        verified = await asyncio.to_thread(verify_admin_password, db, body.password)
    finally:
        limiter.release_attempt(request, failed=not verified)

    if not verified:
        raise HTTPException(status_code=401, detail="管理员密码错误，请重试")

    await asyncio.to_thread(
        set_admin_session_cookie, response, db, request, remember=body.remember
    )
    return {
        "ok": True,
        "enabled": True,
        "authenticated": True,
        "source": info["source"],
    }


@router.post("/logout")
async def logout_admin(request: Request, response: Response) -> dict[str, Any]:
    db = request.app.state.db
    token = request.cookies.get(ADMIN_SESSION_COOKIE_NAME, "")
    if token:
        await asyncio.to_thread(revoke_session_token, db, token)
    clear_admin_session_cookie(response, request)
    payload = await asyncio.to_thread(
        lambda: get_admin_status_payload(request, force_unauthenticated=True)
    )
    return {
        "ok": True,
        **payload,
    }
