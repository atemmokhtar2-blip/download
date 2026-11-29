"""Authenticated Telegram Mini App API for the XELVOR admin center."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Query, UploadFile, File, Form
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from config.settings import BOT_TOKEN
from database.admin_audit import get_admin_audit, log_admin_action
from database.cache import get_cache_count, get_cache_hits
from database.downloads import (
    get_downloads_24h, get_downloads_today, get_downloads_week,
    get_platform_analytics, get_total_data_bytes, get_total_downloads,
)
from database.users import (
    ban_user, count_users, get_banned_users_count, get_new_users_today,
    get_users_page, get_user, search_users, unban_user,
)
from middlewares.auth import is_admin
from services.rbac import has_perm

logger = logging.getLogger(__name__)
router = APIRouter()
WEBAPP_DIR = Path(__file__).resolve().parent.parent / "webapp"
INIT_DATA_MAX_AGE_SECONDS = 60 * 60 * 24


def validate_telegram_init_data(init_data: str, bot_token: str, *, now: int | None = None) -> dict:
    """Validate Telegram WebApp initData using Telegram's HMAC-SHA256 scheme."""
    if not init_data or not bot_token:
        raise ValueError("Missing Telegram init data or bot token")
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    values: dict[str, str] = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("Duplicate init data field")
        values[key] = value
    received_hash = values.pop("hash", "")
    if len(received_hash) != 64:
        raise ValueError("Invalid init data hash")
    data_check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise ValueError("Invalid init data signature")
    try:
        auth_date = int(values.get("auth_date", "0"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid auth date") from exc
    current = int(time.time()) if now is None else int(now)
    if auth_date <= 0 or auth_date > current + 60 or current - auth_date > INIT_DATA_MAX_AGE_SECONDS:
        raise ValueError("Expired init data")
    try:
        user = json.loads(values["user"])
    except (KeyError, json.JSONDecodeError) as exc:
        raise ValueError("Missing Telegram user") from exc
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise ValueError("Invalid Telegram user")
    return user


def require_admin(authorization: str | None = Header(default=None, alias="Authorization"), origin: str | None = Header(default=None, alias="Origin")) -> dict:
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Telegram bot authentication is not configured")
    configured_url = __import__("os").getenv("ADMIN_WEBAPP_URL", "").strip()
    if origin and configured_url:
        configured = urlsplit(configured_url)
        expected_origin = f"{configured.scheme}://{configured.netloc}"
        if origin.rstrip("/") != expected_origin.rstrip("/"):
            raise HTTPException(status_code=403, detail="Origin is not allowed")
    if not authorization or not authorization.startswith("tma "):
        raise HTTPException(status_code=401, detail="Telegram authentication required")
    try:
        user = validate_telegram_init_data(authorization[4:].strip(), BOT_TOKEN)
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Invalid or expired Telegram session")
    user_id = user["id"]
    if not is_admin(user_id) or not has_perm(user_id, "admin.view"):
        raise HTTPException(status_code=403, detail="Admin access denied")
    user["_id"] = user_id
    return user


def require_permission(permission: str):
    def dependency(user: dict = Depends(require_admin)) -> dict:
        if not has_perm(user["_id"], permission):
            raise HTTPException(status_code=403, detail="Insufficient admin permissions")
        return user
    return dependency


class BanRequest(BaseModel):
    reason: str = Field(default="", max_length=300)


@router.get("/mini-admin", include_in_schema=False)
def mini_admin_page():
    page = WEBAPP_DIR / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=503, detail="Mini App frontend is unavailable")
    return FileResponse(page, media_type="text/html; charset=utf-8")


@router.get("/api/mini-admin/me")
def mini_admin_me(user: dict = Depends(require_admin)):
    return {
        "id": user["_id"],
        "first_name": str(user.get("first_name", ""))[:80],
        "username": str(user.get("username", ""))[:80],
        "permissions": {
            "users": has_perm(user["_id"], "admin.users"),
            "support": has_perm(user["_id"], "admin.support"),
            "engine": has_perm(user["_id"], "admin.engine"),
            "maintenance": has_perm(user["_id"], "admin.maintenance"),
            "network": has_perm(user["_id"], "admin.network"),
            "owner": is_owner(user["_id"]),
        },
    }


@router.get("/api/mini-admin/dashboard")
def mini_admin_dashboard(user: dict = Depends(require_admin)):
    from database.users import get_total_users

    return {
        "metrics": {
            "users": int(get_total_users()),
            "new_users_today": int(get_new_users_today()),
            "banned_users": int(get_banned_users_count()),
            "downloads_today": int(get_downloads_today()),
            "downloads_24h": int(get_downloads_24h()),
            "downloads_week": int(get_downloads_week()),
            "downloads_total": int(get_total_downloads()),
            "data_bytes": int(get_total_data_bytes()),
            "cache_items": int(get_cache_count()),
            "cache_hits": int(get_cache_hits()),
        },
        "platforms": get_platform_analytics(7),
        "audit": get_admin_audit(10),
        "health": "available",
    }


@router.get("/api/mini-admin/users")
def mini_admin_users(
    q: str = Query(default="", max_length=80),
    status: str = Query(default="all", pattern="^(all|active|banned)$"),
    offset: int = Query(default=0, ge=0, le=1000000),
    limit: int = Query(default=20, ge=1, le=50),
    user: dict = Depends(require_admin),
):
    if q.strip():
        rows = search_users(q.strip())
        if status == "active":
            rows = [row for row in rows if not row.get("is_banned")]
        elif status == "banned":
            rows = [row for row in rows if row.get("is_banned")]
        total = len(rows)
        safe_rows = [{
            "user_id": int(row["user_id"]),
            "username": row.get("username") or "",
            "first_name": row.get("first_name") or "",
            "last_name": row.get("last_name") or "",
            "is_banned": bool(row.get("is_banned")),
            "language": row.get("language") or "",
            "join_date": row.get("join_date"),
            "last_seen": row.get("last_seen"),
            "downloads": int(row.get("downloads") or 0),
        } for row in rows[offset:offset + limit]]
        return {"items": safe_rows, "total": total, "offset": offset, "limit": limit}
    return {
        "items": get_users_page(offset=offset, limit=limit, status=None if status == "all" else status),
        "total": count_users(None if status == "all" else status),
        "offset": offset,
        "limit": limit,
    }


@router.post("/api/mini-admin/users/{target_id}/ban")
def mini_admin_ban(target_id: int, payload: BanRequest, user: dict = Depends(require_permission("admin.users"))):
    _enforce_mutation_cooldown(user["_id"], "ban")
    if target_id <= 0 or target_id == user["_id"]:
        raise HTTPException(status_code=400, detail="Invalid target user")
    if not get_user(target_id):
        raise HTTPException(status_code=404, detail="User not found")
    if is_admin(target_id):
        raise HTTPException(status_code=403, detail="Administrator accounts cannot be banned here")
    ban_user(target_id, payload.reason)
    log_admin_action(user["_id"], "mini_app_ban_user", target_id, payload.reason)
    return {"ok": True, "user_id": target_id, "is_banned": True}


@router.post("/api/mini-admin/users/{target_id}/unban")
def mini_admin_unban(target_id: int, user: dict = Depends(require_permission("admin.users"))):
    _enforce_mutation_cooldown(user["_id"], "unban")
    if target_id <= 0:
        raise HTTPException(status_code=400, detail="Invalid target user")
    if not get_user(target_id):
        raise HTTPException(status_code=404, detail="User not found")
    unban_user(target_id)
    log_admin_action(user["_id"], "mini_app_unban_user", target_id, "Telegram Mini App")
    return {"ok": True, "user_id": target_id, "is_banned": False}


# ---------------------------------------------------------------------------
# Full admin/owner Mini App API — parity with the legacy Telegram panels.
# Every mutation is authenticated here, re-authorized on every request, and
# recorded in the append-only admin audit trail.
# ---------------------------------------------------------------------------
import asyncio
import secrets
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from middlewares.auth import is_owner

_mutation_last: dict[tuple[int, str], float] = {}


def _enforce_mutation_cooldown(user_id: int, action: str, seconds: float = 1.0) -> None:
    now = time.monotonic()
    key = (int(user_id), action)
    previous = _mutation_last.get(key, 0.0)
    if now - previous < seconds:
        raise HTTPException(status_code=429, detail="Please wait before repeating this action")
    _mutation_last[key] = now


_broadcast_challenges: dict[int, tuple[str, float, str]] = {}
_last_broadcast_at: dict[int, float] = {}


def require_owner(user: dict = Depends(require_admin)) -> dict:
    if not is_owner(user["_id"]):
        try:
            log_admin_action(user["_id"], "mini_app_owner_denied", detail="owner-only API")
        except Exception:
            pass
        raise HTTPException(status_code=403, detail="Owner access required")
    return user


class SupportReplyRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1900)


class RoleGrantRequest(BaseModel):
    user_id: int = Field(gt=0)
    role: str = Field(min_length=1, max_length=40)


class CodeCreateRequest(BaseModel):
    plan: str = Field(pattern="^(basic|pro)$")
    runtime_days: int = Field(ge=1, le=365)
    max_uses: int = Field(ge=1, le=50)
    valid_days: int = Field(default=1, ge=1, le=365)
    valid_hours: int | None = Field(default=None, ge=1, le=8760)
    targeted_user_id: int | None = Field(default=None, gt=0)
    note: str = Field(default="", max_length=200)


class BroadcastDraftRequest(BaseModel):
    message: str = Field(min_length=1, max_length=3500)


class BroadcastSendRequest(BroadcastDraftRequest):
    challenge: str = Field(min_length=20, max_length=100)


def _safe_admin_rows(rows):
    return [{k: (str(v)[:300] if isinstance(v, str) else v)
             for k, v in dict(row).items()
             if not any(part in k.lower() for part in ("token", "secret", "code"))}
            for row in rows]


@router.get("/api/mini-admin/health")
def mini_admin_health(user: dict = Depends(require_admin)):
    from services.runtime_diagnostics import collect_runtime_diagnostics
    checks = collect_runtime_diagnostics()
    return {"checks": checks,
            "summary": {"failed": sum(x["status"] == "fail" for x in checks),
                        "warnings": sum(x["status"] == "warn" for x in checks)}}


@router.get("/api/mini-admin/audit")
def mini_admin_audit(limit: int = Query(default=50, ge=1, le=100),
                     user: dict = Depends(require_admin)):
    return {"items": _safe_admin_rows(get_admin_audit(limit))}


@router.get("/api/mini-admin/security")
def mini_admin_security(user: dict = Depends(require_permission("admin.view"))):
    from services.callback_audit import audit_callbacks
    from config.settings import OWNER_ID, ADMIN_IDS
    from database.users import _ALLOWED_USER_FIELDS
    report = audit_callbacks()
    try:
        stats = __import__("database.admin_audit", fromlist=["get_admin_audit_stats"]).get_admin_audit_stats()
    except Exception:
        stats = {"total": 0, "actions": {}}
    checks = [
        {"label": "Owner ID configured", "ok": bool(OWNER_ID)},
        {"label": "SQL field allowlist", "ok": bool(_ALLOWED_USER_FIELDS)},
        {"label": "HTML escaping available", "ok": True},
        {"label": "Admin list configured", "ok": bool(ADMIN_IDS)},
        {"label": "Telegram token configured", "ok": bool(BOT_TOKEN)},
        {"label": "Admin audit storage", "ok": stats is not None},
    ]
    return {"checks": checks, "callbacks": report, "audit": stats}


@router.get("/api/mini-admin/engines")
def mini_admin_engines(user: dict = Depends(require_admin)):
    from services.engines import list_engines
    from services.engine_maintenance import get_ytdlp_version
    return {"engines": list_engines(), "ytdlp_version": get_ytdlp_version()}


@router.post("/api/mini-admin/engines/update")
async def mini_admin_update_engine(user: dict = Depends(require_permission("admin.engine"))):
    from services.engine_maintenance import update_ytdlp
    result = await asyncio.to_thread(update_ytdlp)
    # pip output may contain environment details; return bounded diagnostics only.
    safe = {"ok": bool(result.get("ok")), "before": result.get("before"),
            "after": result.get("after"),
            "stderr": str(result.get("stderr") or "")[-1200:]}
    log_admin_action(user["_id"], "mini_app_update_ytdlp",
                     detail=f"ok={safe['ok']} before={safe['before']} after={safe['after']}")
    return safe


@router.get("/api/mini-admin/maintenance")
def mini_admin_maintenance(user: dict = Depends(require_admin)):
    from utils.maintenance import is_maintenance_mode
    return {"enabled": is_maintenance_mode()}


@router.post("/api/mini-admin/maintenance")
def mini_admin_set_maintenance(enabled: bool,
        user: dict = Depends(require_permission("admin.maintenance"))):
    _enforce_mutation_cooldown(user["_id"], "maintenance_toggle")
    from utils.maintenance import set_maintenance_mode
    set_maintenance_mode(enabled)
    log_admin_action(user["_id"], "mini_app_maintenance", detail=f"enabled={enabled}")
    return {"ok": True, "enabled": enabled}


@router.get("/api/mini-admin/support")
def mini_admin_support(status: str = Query(default="open", pattern="^(all|open|answered|closed)$"),
                       limit: int = Query(default=30, ge=1, le=100),
                       user: dict = Depends(require_permission("admin.support"))):
    from database import support
    return {"items": _safe_admin_rows(support.list_tickets(None if status == "all" else status, limit)),
            "counts": {s: support.count_tickets(s) for s in ("open", "answered", "closed")}}


@router.get("/api/mini-admin/support/{ticket_id}")
def mini_admin_support_detail(ticket_id: int,
        user: dict = Depends(require_permission("admin.support"))):
    from database import support
    ticket = support.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return {"ticket": _safe_admin_rows([ticket])[0],
            "messages": _safe_admin_rows(support.get_messages(ticket_id, 50))}


@router.post("/api/mini-admin/support/{ticket_id}/reply")
async def mini_admin_support_reply(ticket_id: int, payload: SupportReplyRequest,
        user: dict = Depends(require_permission("admin.support"))):
    from database import support
    ticket = support.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    _enforce_mutation_cooldown(user["_id"], "support_reply", 0.5)
    support.add_admin_reply(ticket_id, payload.message)
    log_admin_action(user["_id"], "mini_app_support_reply", int(ticket["user_id"]),
                     detail=f"ticket={ticket.get('ticket_no','')}")
    # Best-effort user notification through Telegram Bot API; never log URL/token.
    try:
        await asyncio.to_thread(_telegram_send_message, int(ticket["user_id"]),
                                "🛟 رد جديد من فريق الدعم:\n\n" + payload.message)
    except Exception:
        logger.warning("Mini App support notification failed ticket_id=%s", ticket_id)
    return {"ok": True}


@router.post("/api/mini-admin/support/{ticket_id}/close")
def mini_admin_support_close(ticket_id: int,
        user: dict = Depends(require_permission("admin.support"))):
    from database import support
    if not support.get_ticket(ticket_id):
        raise HTTPException(status_code=404, detail="Ticket not found")
    support.close_ticket(ticket_id)
    log_admin_action(user["_id"], "mini_app_support_close", ticket_id, "ticket closed")
    return {"ok": True, "status": "closed"}


@router.post("/api/mini-admin/support/{ticket_id}/reopen")
def mini_admin_support_reopen(ticket_id: int,
        user: dict = Depends(require_permission("admin.support"))):
    from database import support
    if not support.get_ticket(ticket_id):
        raise HTTPException(status_code=404, detail="Ticket not found")
    support.reopen_ticket(ticket_id)
    log_admin_action(user["_id"], "mini_app_support_reopen", ticket_id, "ticket reopened")
    return {"ok": True, "status": "open"}


@router.get("/api/mini-admin/owner/overview")
def mini_admin_owner_overview(user: dict = Depends(require_owner)):
    from services import referral
    from database.bot_settings import list_extra_admins
    return {"network": referral.get_network_overview(),
            "instances": _safe_admin_rows(referral.list_all_instances(100)),
            "staff_count": len(list_extra_admins())}


@router.get("/api/mini-admin/owner/referrals")
def mini_admin_owner_referrals(user: dict = Depends(require_owner)):
    from services import referral
    return {"overview": referral.get_network_overview(),
            "top": _safe_admin_rows(referral.get_top_referrers(30)),
            "target": referral.get_effective_target()}


@router.post("/api/mini-admin/owner/referrals/target")
def mini_admin_owner_referral_target(target: int = Query(gt=0, le=100000),
        confirm: bool = Query(default=False), user: dict = Depends(require_owner)):
    if not confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    from services import referral
    old = referral.get_effective_target()
    referral.set_target_override(target)
    log_admin_action(user["_id"], "mini_app_referral_target",
                     detail=f"old={old} new={target}")
    return {"ok": True, "previous": old, "target": target}


@router.get("/api/mini-admin/owner/instances")
def mini_admin_owner_instances(user: dict = Depends(require_owner)):
    from services import referral
    # Enrich the owner list with non-secret details; get_instance selects no
    # token/ciphertext columns, and the serializer strips sensitive keys again.
    items = []
    for row in referral.list_all_instances(100):
        detail = referral.get_instance(int(row["id"])) or {}
        items.append({**row, **detail, "days_left": referral.instance_days_left(detail)})
    return {"items": _safe_admin_rows(items)}


@router.get("/api/mini-admin/owner/codes")
def mini_admin_owner_codes(status: str = Query(default="all",
        pattern="^(all|active|exhausted|expired|revoked)$"),
        limit: int = Query(default=30, ge=1, le=100),
        user: dict = Depends(require_owner)):
    from services import redemption
    return {"counts": redemption.code_status_counts(),
            "items": _safe_admin_rows(redemption.list_codes(limit, None if status == "all" else status))}


@router.get("/api/mini-admin/owner/codes/{code_id}")
def mini_admin_owner_code_detail(code_id: int,
        user: dict = Depends(require_owner)):
    from services import redemption
    code = redemption.get_code(code_id)
    if not code:
        raise HTTPException(status_code=404, detail="Code not found")
    # Full code value is intentionally never returned by a read endpoint.
    safe = {k: v for k, v in code.items() if k not in {"code", "token", "encrypted_token"}}
    return {"code": safe, "uses": _safe_admin_rows(redemption.code_uses(code_id, 50)),
            "audit": _safe_admin_rows(redemption.code_audit_trail(code_id, 50))}


@router.post("/api/mini-admin/owner/codes")
def mini_admin_owner_create_code(payload: CodeCreateRequest,
        user: dict = Depends(require_owner)):
    from services import redemption
    _enforce_mutation_cooldown(user["_id"], "code_create", 2.0)
    result = redemption.create_code(
        plan=payload.plan, runtime_days=payload.runtime_days,
        max_uses=payload.max_uses, valid_days=payload.valid_days,
        valid_hours=payload.valid_hours, targeted_user_id=payload.targeted_user_id,
        note=payload.note, created_by=user["_id"])
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason", "Code creation failed"))
    log_admin_action(user["_id"], "mini_app_code_create",
                     int(result.get("code_id") or 0), detail=f"plan={payload.plan}")
    # Creation returns the full code exactly once, to the authenticated owner.
    return {"ok": True, "code": result.get("code"), "code_id": result.get("code_id")}


@router.post("/api/mini-admin/owner/codes/{code_id}/revoke")
def mini_admin_owner_revoke_code(code_id: int,
        user: dict = Depends(require_owner)):
    _enforce_mutation_cooldown(user["_id"], "code_revoke")
    from services import redemption
    code = redemption.get_code(code_id)
    if not code:
        raise HTTPException(status_code=404, detail="Code not found")
    ok, reason = redemption.revoke_code(code_id, by_owner=user["_id"])
    if not ok:
        raise HTTPException(status_code=409, detail=str(reason))
    log_admin_action(user["_id"], "mini_app_code_revoke", code_id, "owner revoked code")
    return {"ok": True}


@router.get("/api/mini-admin/owner/staff")
def mini_admin_owner_staff(user: dict = Depends(require_owner)):
    from database.bot_settings import list_extra_admins
    from services.rbac import ROLE_DEFS, GRANTABLE_ROLES
    return {"items": list_extra_admins(),
            "roles": [{"id": key, "label": value["label"], "description": value["desc"]}
                      for key, value in ROLE_DEFS.items() if key in GRANTABLE_ROLES]}


@router.post("/api/mini-admin/owner/staff")
def mini_admin_owner_grant_staff(payload: RoleGrantRequest,
        user: dict = Depends(require_owner)):
    from database.bot_settings import add_extra_admin
    from services.rbac import GRANTABLE_ROLES
    if payload.role not in GRANTABLE_ROLES:
        raise HTTPException(status_code=400, detail="Role cannot be granted")
    if payload.user_id == user["_id"] or is_admin(payload.user_id):
        raise HTTPException(status_code=409, detail="Environment admins and owner are immutable")
    _enforce_mutation_cooldown(user["_id"], "staff_grant")
    add_extra_admin(payload.user_id, payload.role, granted_by=user["_id"])
    log_admin_action(user["_id"], "mini_app_staff_grant", payload.user_id,
                     detail=f"role={payload.role}")
    return {"ok": True}


@router.delete("/api/mini-admin/owner/staff/{target_id}")
def mini_admin_owner_revoke_staff(target_id: int,
        user: dict = Depends(require_owner)):
    from database.bot_settings import remove_extra_admin
    if target_id <= 0 or target_id == user["_id"] or is_admin(target_id):
        raise HTTPException(status_code=409, detail="Target is immutable")
    _enforce_mutation_cooldown(user["_id"], "staff_revoke")
    remove_extra_admin(target_id)
    log_admin_action(user["_id"], "mini_app_staff_revoke", target_id, "owner revoked staff")
    return {"ok": True}


@router.get("/api/mini-admin/owner/subscription")
def mini_admin_owner_subscription(user: dict = Depends(require_owner)):
    from database import subscription
    return {"enabled": subscription.subscription_enabled(),
            "channels": _safe_admin_rows(subscription.list_channels(0))}


@router.post("/api/mini-admin/owner/subscription/toggle")
def mini_admin_owner_subscription_toggle(enabled: bool = Query(...),
        user: dict = Depends(require_owner)):
    from database import subscription
    _enforce_mutation_cooldown(user["_id"], "subscription_toggle")
    subscription.set_subscription_enabled(enabled)
    log_admin_action(user["_id"], "mini_app_subscription_toggle",
                     detail=f"enabled={enabled}")
    return {"ok": True, "enabled": enabled}


@router.post("/api/mini-admin/owner/subscription/channels")
def mini_admin_owner_add_channel(channel_ref: str = Query(min_length=2, max_length=120),
        title: str = Query(default="", max_length=120),
        invite_link: str = Query(default="", max_length=300),
        user: dict = Depends(require_owner)):
    from database import subscription
    if not (channel_ref.startswith("@") or channel_ref.lstrip("-").isdigit()):
        raise HTTPException(status_code=400, detail="Use a public @username or numeric channel ID")
    # Match the legacy owner workflow: never persist a channel until Telegram
    # confirms that the bot can inspect membership (bot must be admin/creator).
    chat_ref = int(channel_ref) if channel_ref.lstrip("-").isdigit() else channel_ref
    chat = _telegram_api_call("getChat", {"chat_id": chat_ref})
    member = _telegram_api_call("getChatMember", {"chat_id": chat_ref, "user_id": _bot_identity_id()})
    if not chat.get("ok") or not member.get("ok"):
        raise HTTPException(status_code=400, detail="Telegram cannot access this channel; verify the channel ID and bot membership")
    bot_status = (member.get("result") or {}).get("status")
    if bot_status not in ("administrator", "creator"):
        raise HTTPException(status_code=409, detail="Promote the bot to channel administrator before adding it")
    result = chat.get("result") or {}
    verified_title = str(result.get("title") or title)[:120]
    verified_invite = invite_link or str(result.get("invite_link") or "")
    if not verified_invite and result.get("username"):
        verified_invite = "https://t.me/" + str(result["username"])
    if not verified_invite:
        link_result = _telegram_api_call("createChatInviteLink", {"chat_id": chat_ref, "name": "mandatory-subscription"})
        if link_result.get("ok"):
            verified_invite = str((link_result.get("result") or {}).get("invite_link") or "")
    _enforce_mutation_cooldown(user["_id"], "channel_add")
    channel_id = subscription.add_channel(0, channel_ref, verified_title, verified_invite, user["_id"])
    if not subscription.subscription_enabled():
        subscription.set_subscription_enabled(True)
    log_admin_action(user["_id"], "mini_app_subscription_channel_add", channel_id,
                     detail=f"channel={channel_ref[:100]} title={verified_title[:80]}")
    return {"ok": True, "channel_id": channel_id, "title": verified_title, "invite_link": verified_invite}


@router.delete("/api/mini-admin/owner/subscription/channels/{channel_id}")
def mini_admin_owner_delete_channel(channel_id: int,
        user: dict = Depends(require_owner)):
    from database import subscription
    channel = subscription.get_channel(channel_id)
    if not channel or int(channel.get("instance_id") or 0) != 0:
        raise HTTPException(status_code=404, detail="Main-bot channel not found")
    _enforce_mutation_cooldown(user["_id"], "channel_delete")
    subscription.remove_channel(channel_id)
    log_admin_action(user["_id"], "mini_app_subscription_channel_remove", channel_id)
    return {"ok": True}


@router.post("/api/mini-admin/broadcast/preview")
def mini_admin_broadcast_preview(payload: BroadcastDraftRequest,
        user: dict = Depends(require_owner)):
    from database.users import get_all_user_ids
    recipients = len(get_all_user_ids())
    challenge = secrets.token_urlsafe(24)
    _broadcast_challenges[user["_id"]] = (challenge, time.time() + 180, payload.message)
    return {"challenge": challenge, "recipients": recipients,
            "message_preview": payload.message[:900], "expires_in": 180}



def _telegram_api_call(method: str, params: dict) -> dict:
    if not BOT_TOKEN:
        return {"ok": False}
    body = urlencode(params).encode()
    request = Request(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", data=body,
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(request, timeout=12) as response:
            return json.loads(response.read(65536).decode("utf-8"))
    except Exception:
        # Never log or return Telegram's exception text: it can contain a token URL.
        return {"ok": False}


def _bot_identity_id() -> int:
    result = _telegram_api_call("getMe", {})
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail="Bot identity check failed")
    return int(result["result"]["id"])


def _telegram_send_message(chat_id: int, message: str) -> bool:
    if not BOT_TOKEN:
        return False
    body = urlencode({"chat_id": str(chat_id), "text": message, "disable_web_page_preview": "true"}).encode()
    req = Request(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", data=body,
                  headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(req, timeout=12) as response:
            data = json.loads(response.read(65536).decode("utf-8"))
        return bool(data.get("ok"))
    except Exception:
        return False


@router.post("/api/mini-admin/broadcast/send")
async def mini_admin_broadcast_send(payload: BroadcastSendRequest,
        user: dict = Depends(require_owner)):
    from database.users import get_all_user_ids
    from database.broadcast import log_broadcast
    now = time.time()
    if now - _last_broadcast_at.get(user["_id"], 0) < 60:
        raise HTTPException(status_code=429, detail="Wait before sending another broadcast")
    pending = _broadcast_challenges.get(user["_id"])
    if not pending or pending[0] != payload.challenge or pending[1] < now or pending[2] != payload.message:
        raise HTTPException(status_code=409, detail="Broadcast confirmation expired; preview again")
    _broadcast_challenges.pop(user["_id"], None)
    _last_broadcast_at[user["_id"]] = now
    recipients = get_all_user_ids()
    success = failed = 0
    for target_id in recipients:
        if await asyncio.to_thread(_telegram_send_message, int(target_id), payload.message):
            success += 1
        else:
            failed += 1
        await asyncio.sleep(0.04)
    log_broadcast(user["_id"], payload.message, len(recipients), success, failed)
    log_admin_action(user["_id"], "mini_app_broadcast", detail=f"total={len(recipients)} success={success} failed={failed}")
    return {"ok": True, "total": len(recipients), "success": success, "failed": failed}


@router.get("/api/mini-admin/broadcast/history")
def mini_admin_broadcast_history(user: dict = Depends(require_owner)):
    from database.broadcast import get_broadcast_history
    return {"items": _safe_admin_rows(get_broadcast_history(30))}


class ConfirmRequest(BaseModel):
    confirm: bool = False


@router.post("/api/mini-admin/owner/instances/{instance_id}/stop")
async def mini_admin_owner_stop_instance(instance_id: int, payload: ConfirmRequest,
        user: dict = Depends(require_owner)):
    _enforce_mutation_cooldown(user["_id"], "instance_stop")
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    from services import referral
    from services.instance_manager import stop_instance
    inst = referral.get_instance(instance_id)
    if not inst:
        raise HTTPException(status_code=404, detail="Instance not found")
    await stop_instance(instance_id)
    referral.set_instance_status(instance_id, "disabled")
    referral.log_activation(inst.get("owner_id"), instance_id, "instance_disabled_by_owner", "Mini App")
    log_admin_action(user["_id"], "mini_app_instance_stop", instance_id,
                     detail=f"owner={inst.get('owner_id')}")
    return {"ok": True, "status": "disabled"}


@router.post("/api/mini-admin/owner/instances/{instance_id}/start")
async def mini_admin_owner_start_instance(instance_id: int, payload: ConfirmRequest,
        user: dict = Depends(require_owner)):
    _enforce_mutation_cooldown(user["_id"], "instance_start")
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    from services import referral
    from services.instance_manager import spawn_instance
    inst = referral.get_instance(instance_id)
    if not inst:
        raise HTTPException(status_code=404, detail="Instance not found")
    ok = await spawn_instance(inst)
    fresh = referral.get_instance(instance_id) or {}
    status = "expired" if fresh.get("status") == "expired" else ("active" if ok else "error")
    referral.set_instance_status(instance_id, status)
    referral.log_activation(inst.get("owner_id"), instance_id, "instance_started_by_owner",
                            f"ok={ok} status={status}")
    log_admin_action(user["_id"], "mini_app_instance_start", instance_id,
                     detail=f"ok={ok} status={status}")
    return {"ok": bool(ok), "status": status}


@router.post("/api/mini-admin/owner/instances/{instance_id}/extend")
async def mini_admin_owner_extend_instance(instance_id: int, payload: ConfirmRequest,
        user: dict = Depends(require_owner)):
    _enforce_mutation_cooldown(user["_id"], "instance_extend")
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    from services import referral
    from services.instance_manager import spawn_instance
    inst = referral.get_instance(instance_id)
    if not inst:
        raise HTTPException(status_code=404, detail="Instance not found")
    expiry = referral.extend_instance(instance_id)
    restarted = False
    if inst.get("status") in ("expired", "disabled", "error"):
        restarted = await spawn_instance(referral.get_instance(instance_id) or inst)
        referral.set_instance_status(instance_id, "active" if restarted else "error")
    referral.log_activation(inst.get("owner_id"), instance_id, "instance_renewed_by_owner",
                            f"expires_at={expiry} restarted={restarted}")
    log_admin_action(user["_id"], "mini_app_instance_extend", instance_id,
                     detail=f"expires={expiry} restarted={restarted}")
    return {"ok": True, "expires_at": str(expiry), "restarted": restarted}


@router.post("/api/mini-admin/owner/instances/{instance_id}/switch-plan")
async def mini_admin_owner_switch_instance_plan(instance_id: int, payload: ConfirmRequest,
        user: dict = Depends(require_owner)):
    _enforce_mutation_cooldown(user["_id"], "instance_plan")
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    from services import referral
    inst = referral.get_instance(instance_id)
    if not inst:
        raise HTTPException(status_code=404, detail="Instance not found")
    plan = "basic" if (inst.get("plan") or "basic") == "pro" else "pro"
    expiry = referral.set_instance_plan(instance_id, plan)
    log_admin_action(user["_id"], "mini_app_instance_plan", instance_id,
                     detail=f"plan={plan} expires={expiry}")
    return {"ok": True, "plan": plan, "expires_at": str(expiry)}


@router.delete("/api/mini-admin/owner/instances/{instance_id}")
async def mini_admin_owner_delete_instance(instance_id: int, confirm: bool = Query(default=False),
        user: dict = Depends(require_owner)):
    _enforce_mutation_cooldown(user["_id"], "instance_delete", 3.0)
    if not confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    from services import referral
    from services.instance_manager import stop_instance
    inst = referral.get_instance(instance_id)
    if not inst:
        raise HTTPException(status_code=404, detail="Instance not found")
    try:
        await stop_instance(instance_id)
    except Exception:
        logger.warning("Instance stop failed before owner deletion instance_id=%s", instance_id)
    counts = referral.delete_instance_hard(instance_id)
    log_admin_action(user["_id"], "mini_app_instance_delete", instance_id,
                     detail=f"owner={inst.get('owner_id')} counts={counts}")
    return {"ok": True, "deleted": counts}


@router.post("/api/mini-admin/owner/cleanup")
def mini_admin_owner_cleanup(payload: ConfirmRequest,
        user: dict = Depends(require_owner)):
    _enforce_mutation_cooldown(user["_id"], "cleanup", 3.0)
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    import os
    from config.settings import TEMP_DIR
    now = time.time()
    removed = freed = 0
    for name in os.listdir(TEMP_DIR):
        path = os.path.join(TEMP_DIR, name)
        try:
            if os.path.isfile(path) and now - os.path.getmtime(path) > 3600:
                freed += os.path.getsize(path)
                os.remove(path)
                removed += 1
        except OSError:
            continue
    log_admin_action(user["_id"], "mini_app_owner_cleanup",
                     detail=f"removed={removed} freed={freed}")
    return {"ok": True, "removed": removed, "freed_bytes": freed}


@router.get("/api/mini-admin/users/{target_id}")
def mini_admin_user_detail(target_id: int,
        user: dict = Depends(require_admin)):
    from database.downloads import get_user_download_stats
    from database.users import get_user
    row = get_user(target_id)
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    allowed = ("user_id", "username", "first_name", "last_name", "language",
               "join_date", "last_seen", "is_banned", "ban_reason", "downloads")
    profile = {k: row.get(k) for k in allowed}
    return {"user": profile, "downloads": get_user_download_stats(target_id)}


@router.get("/api/mini-admin/analytics")
def mini_admin_analytics(days: int = Query(default=30, ge=1, le=90),
        user: dict = Depends(require_admin)):
    from database.downloads import (get_downloads_by_platform, get_top_user_today,
                                     get_total_data_bytes, get_top_users_by_size)
    from database.users import get_top_users, get_active_today, get_active_24h
    return {"platforms": get_platform_analytics(days),
            "top_downloaders": _safe_admin_rows(get_top_users(20)),
            "top_data_users": _safe_admin_rows(get_top_users_by_size(20)),
            "top_today": get_top_user_today(),
            "active_today": get_active_today(), "active_24h": get_active_24h(),
            "total_data_bytes": get_total_data_bytes(),
            "platform_totals": get_downloads_by_platform()}


@router.get("/api/mini-admin/owner/reports")
def mini_admin_owner_reports(user: dict = Depends(require_owner)):
    from database.users import get_ghost_users
    from database.downloads import get_suspicious_users, get_top_users_by_size
    from services import referral
    return {"suspicious_users": _safe_admin_rows(get_suspicious_users(50)),
            "ghost_users": _safe_admin_rows(get_ghost_users(50)),
            "heavy_users": _safe_admin_rows(get_top_users_by_size(30)),
            "top_referrers": _safe_admin_rows(referral.get_top_referrers(30))}


@router.post("/api/mini-admin/owner/announce-update")
async def mini_admin_announce_update(payload: BroadcastDraftRequest,
        user: dict = Depends(require_owner)):
    # Same owner-only boundary as the original admin_announce_update callback.
    from database.users import get_all_user_ids
    from database.broadcast import log_broadcast
    now = time.time()
    if now - _last_broadcast_at.get(user["_id"], 0) < 60:
        raise HTTPException(status_code=429, detail="Wait before sending another broadcast")
    _last_broadcast_at[user["_id"]] = now
    recipients = get_all_user_ids()
    message = "🆕 <b>تحديث جديد لبوت XELVOR</b>\n\n" + payload.message
    success = failed = 0
    for target_id in recipients:
        if await asyncio.to_thread(_telegram_send_message, int(target_id), message):
            success += 1
        else:
            failed += 1
        await asyncio.sleep(0.04)
    log_broadcast(user["_id"], message, len(recipients), success, failed)
    log_admin_action(user["_id"], "mini_app_update_announcement",
                     detail=f"total={len(recipients)} success={success} failed={failed}")
    return {"ok": True, "total": len(recipients), "success": success, "failed": failed}


@router.get("/api/mini-admin/owner/subscription/test")
def mini_admin_owner_subscription_test(user: dict = Depends(require_owner)):
    from database import subscription
    from config.settings import OWNER_ID
    bot_id = _bot_identity_id()
    checks = []
    for channel in subscription.list_channels(0, enabled_only=True):
        ref = str(channel.get("channel_ref") or "")
        chat_ref = int(ref) if ref.lstrip("-").isdigit() else ref
        bot_member = _telegram_api_call("getChatMember", {"chat_id": chat_ref, "user_id": bot_id})
        owner_member = _telegram_api_call("getChatMember", {"chat_id": chat_ref, "user_id": int(OWNER_ID)})
        bot_status = (bot_member.get("result") or {}).get("status") if bot_member.get("ok") else "error"
        owner_status = (owner_member.get("result") or {}).get("status") if owner_member.get("ok") else "error"
        checks.append({"channel": ref, "bot_status": bot_status, "owner_status": owner_status,
                       "ok": bot_status in ("administrator", "creator")})
    log_admin_action(user["_id"], "mini_app_subscription_test",
                     detail=f"channels={len(checks)} healthy={sum(bool(x['ok']) for x in checks)}")
    return {"enabled": subscription.subscription_enabled(), "checks": checks}


@router.get("/api/mini-admin/owner/users/export")
def mini_admin_owner_export_users(user: dict = Depends(require_owner)):
    import csv
    import io
    from database.users import export_users_csv_rows
    rows = export_users_csv_rows()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["user_id", "username", "first_name", "last_name", "join_date",
                     "last_seen", "is_banned", "ban_reason", "downloads"])
    fields = ("user_id", "username", "first_name", "last_name", "join_date",
              "last_seen", "is_banned", "ban_reason", "downloads")
    for row in rows:
        writer.writerow([row.get(key, "") for key in fields])
    log_admin_action(user["_id"], "mini_app_export_users", detail=f"rows={len(rows)}")
    return Response(content="\ufeff" + buffer.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=xelvor-users.csv"})


@router.post("/api/mini-admin/broadcast/media")
async def mini_admin_broadcast_media(
        files: list[UploadFile] = File(...),
        caption: str = Form(default=""),
        confirm: bool = Form(default=False),
        user: dict = Depends(require_owner)):
    if not confirm:
        raise HTTPException(status_code=400, detail="Explicit broadcast confirmation required")
    _enforce_mutation_cooldown(user["_id"], "broadcast_media", 60.0)
    if not files or len(files) > 10:
        raise HTTPException(status_code=400, detail="Upload between 1 and 10 media files")
    if len(caption) > 1000:
        raise HTTPException(status_code=400, detail="Caption is too long")
    prepared = []
    for upload in files:
        content_type = (upload.content_type or "").lower()
        if not (content_type.startswith("image/") or content_type.startswith("video/")
                or content_type in ("application/pdf", "application/zip", "application/octet-stream")
                or content_type.startswith("audio/")):
            raise HTTPException(status_code=415, detail="Unsupported media type")
        data = await upload.read(20 * 1024 * 1024 + 1)
        if not data or len(data) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Each media file must be at most 20 MB")
        prepared.append((upload.filename or "media", content_type, data))
    from database.users import get_all_user_ids
    from database.broadcast import log_broadcast
    from telegram import Bot, InputFile
    recipients = get_all_user_ids()
    bot = Bot(token=BOT_TOKEN)
    success = failed = 0
    await bot.initialize()
    try:
        for target_id in recipients:
            try:
                for index, (filename, content_type, data) in enumerate(prepared):
                    media = InputFile(data, filename=filename)
                    text_caption = caption if index == 0 and caption else None
                    if content_type.startswith("image/"):
                        await bot.send_photo(chat_id=int(target_id), photo=media, caption=text_caption)
                    elif content_type.startswith("video/"):
                        await bot.send_video(chat_id=int(target_id), video=media, caption=text_caption)
                    elif content_type.startswith("audio/"):
                        await bot.send_audio(chat_id=int(target_id), audio=media, caption=text_caption)
                    else:
                        await bot.send_document(chat_id=int(target_id), document=media, caption=text_caption)
                    await asyncio.sleep(0.04)
                success += 1
            except Exception:
                failed += 1
    finally:
        await bot.shutdown()
    log_broadcast(user["_id"], (caption or "[media broadcast]")[:500],
                  len(recipients), success, failed)
    log_admin_action(user["_id"], "mini_app_media_broadcast",
                     detail=f"files={len(prepared)} total={len(recipients)} success={success} failed={failed}")
    return {"ok": True, "total": len(recipients), "success": success, "failed": failed,
            "files": len(prepared)}
