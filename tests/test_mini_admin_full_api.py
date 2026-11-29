from fastapi import HTTPException

import services.mini_admin as mini_admin


def test_owner_dependency_rechecks_owner_identity(monkeypatch):
    monkeypatch.setattr(mini_admin, "is_owner", lambda uid: uid == 900001)
    assert mini_admin.require_owner({"_id": 900001})["_id"] == 900001
    try:
        mini_admin.require_owner({"_id": 900002})
    except HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("non-owner must be denied")


def test_full_admin_routes_are_registered():
    paths = {route.path for route in mini_admin.router.routes}
    expected = {
        "/api/mini-admin/health",
        "/api/mini-admin/audit",
        "/api/mini-admin/security",
        "/api/mini-admin/engines",
        "/api/mini-admin/engines/update",
        "/api/mini-admin/maintenance",
        "/api/mini-admin/support",
        "/api/mini-admin/owner/overview",
        "/api/mini-admin/owner/referrals",
        "/api/mini-admin/owner/instances",
        "/api/mini-admin/owner/codes",
        "/api/mini-admin/owner/staff",
        "/api/mini-admin/owner/subscription",
        "/api/mini-admin/broadcast/preview",
        "/api/mini-admin/broadcast/send",\n        "/api/mini-admin/broadcast/media",\n        "/api/mini-admin/owner/users/export",
    }
    assert expected.issubset(paths)


def test_code_creation_payload_rejects_out_of_range_values():
    try:
        mini_admin.CodeCreateRequest(
            plan="pro", runtime_days=366, max_uses=1, valid_days=7
        )
    except Exception:
        pass
    else:
        raise AssertionError("runtime_days above the service limit must be rejected")


def test_broadcast_confirmation_requires_challenge():
    try:
        mini_admin.BroadcastSendRequest(message="Hello")
    except Exception:
        pass
    else:
        raise AssertionError("broadcast send must require a preview challenge")


def test_admin_row_serializer_never_exposes_codes_or_tokens():
    row = {"id": 1, "code": "BASIC-SECRET-CODE", "bot_token": "secret",
           "encrypted_token": "ciphertext", "token_hash": "hash", "status": "active"}
    safe = mini_admin._safe_admin_rows([row])[0]
    assert safe == {"id": 1, "status": "active"}


def test_cross_origin_mini_app_request_is_rejected(monkeypatch):
    monkeypatch.setattr(mini_admin, "BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_WEBAPP_URL", "https://example.com/mini-admin")
    try:
        mini_admin.require_admin(authorization=None, origin="https://attacker.example")
    except HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("foreign browser origins must be rejected")
