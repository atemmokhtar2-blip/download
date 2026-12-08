"""Per-instance switches read from the Factory (signed, cached, fail-closed).

Each factory-created copy may have switches an owner turned on for THAT copy
only. The Factory holds them; this service reads them over the signed
endpoint, caches the answer briefly, and treats every failure as "nothing is
on".

Nothing in the bot can change behaviour unless the Factory explicitly answers
with a switch set for this instance: missing configuration, a short secret, a
malformed request id, a timeout, a non-200, an unparsable body or a wrong shape
all read as {} — exactly today's behaviour.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

SWITCHES_PATH = "/api/instance-switches"
MIN_SECRET_LENGTH = 32
MAX_SWITCH_VALUE_LENGTH = 200
CACHE_TTL_SECONDS = 60.0
REQUEST_TIMEOUT_SECONDS = 2.5

SWITCH_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)

#: What every consumer must read as "off".
NO_SWITCHES: dict = {}

_cache: dict[str, tuple[float, dict]] = {}


def _base_url() -> str:
    return os.getenv("FACTORY_BASE_URL", "").strip().rstrip("/")


def _service_secret() -> str:
    return os.getenv("FACTORY_SERVICE_SECRET", "")


def sign_switch_read(secret: str, timestamp: str, method: str = "GET",
                     path: str = SWITCHES_PATH, body: str = "") -> str:
    """HMAC-SHA256 over ts, method, path and body — the Factory's scheme."""
    message = (timestamp + "\n" + method.upper() + "\n" + path + "\n" + body).encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _clean_switches(raw) -> dict:
    """Keep only well-formed string switches; anything else means "off"."""
    if not isinstance(raw, dict):
        return NO_SWITCHES
    clean = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not SWITCH_KEY_PATTERN.match(key):
            continue
        if not isinstance(value, str):
            continue
        trimmed = value.strip()
        if not trimmed or len(trimmed) > MAX_SWITCH_VALUE_LENGTH:
            continue
        clean[key] = trimmed
    return clean or NO_SWITCHES


def _http_get(url: str, headers: dict, timeout: float):
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(64 * 1024)
    except urllib.error.HTTPError as exc:  # a real answer, just not a good one
        return exc.code, b""
    except Exception as exc:  # timeouts, DNS, TLS, connection resets
        logger.warning("factory_switch_read_failed error_type=%s", type(exc).__name__)
        return 0, b""


#: The transport used when a caller does not pass one. Tests replace it.
_fetch = _http_get


def read_switches(request_id: str, *, fetch=None, now=None) -> dict:
    """Read this instance's switches once. Never raises; failure means {}."""
    base_url = _base_url()
    secret = _service_secret()
    if not base_url or len(secret) < MIN_SECRET_LENGTH:
        return NO_SWITCHES
    request_id = (request_id or "").strip()
    if not UUID_PATTERN.match(request_id):
        return NO_SWITCHES
    timestamp = str(int((now or time.time()) * 1000))
    signature = sign_switch_read(secret, timestamp)
    url = f"{base_url}{SWITCHES_PATH}?request_id={urllib.parse.quote(request_id)}"
    headers = {
        "x-factory-timestamp": timestamp,
        "x-factory-signature": signature,
        "accept": "application/json",
    }
    status, body = (fetch or _fetch)(url, headers, REQUEST_TIMEOUT_SECONDS)
    if status != 200:
        return NO_SWITCHES
    try:
        payload = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
    except Exception:
        return NO_SWITCHES
    if not isinstance(payload, dict):
        return NO_SWITCHES
    return _clean_switches(payload.get("switches"))


def switches_for_request(request_id: str) -> dict:
    """Cached read. One instance's answer is never reused for another."""
    request_id = (request_id or "").strip().lower()
    if not UUID_PATTERN.match(request_id):
        return NO_SWITCHES
    cached = _cache.get(request_id)
    if cached and (time.time() - cached[0]) < CACHE_TTL_SECONDS:
        return cached[1]
    switches = read_switches(request_id)
    _cache[request_id] = (time.time(), switches)
    return switches


def switch_enabled(name: str, request_id: str) -> bool:
    return switches_for_request(request_id).get(name) == "on"


def reset_cache() -> None:
    _cache.clear()


def _request_id_for_instance(instance_id) -> str:
    """The provisioning request id this copy was created with (or "")."""
    try:
        from database import pg
        row = pg.fetchone(
            "SELECT request_id FROM factory_provision_requests "
            "WHERE instance_id = ? ORDER BY created_at DESC LIMIT 1",
            (instance_id,),
        )
    except Exception as exc:
        logger.debug("instance_request_id_lookup_failed error_type=%s", type(exc).__name__)
        return ""
    if not row:
        return ""
    return str(row.get("request_id") or "")


async def switch_enabled_for_instance(name: str, instance_id) -> bool:
    """Async helper for handlers: instance row -> request id -> switch."""
    if not instance_id:
        return False
    request_id = _request_id_for_instance(instance_id)
    if not request_id:
        return False
    return switch_enabled(name, request_id)
