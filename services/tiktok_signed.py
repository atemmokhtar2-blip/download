"""Optional signed-request tier for TikTok.

TikTok's web API answers an unsigned request with HTTP 200 and an empty body,
and it needs three things together: a real msToken, X-Bogus, and the
webmssdk `_signature`. The last one can only be produced by running TikTok's
own JavaScript, so this module does not pretend to compute it. Instead it is a
thin, optional adapter around a signer that somebody deploys:

  * TIKTOK_SIGNED_ENDPOINT - an HTTP signer. POST {"url": "<post url>"} and it
    answers with JSON: either a TikTok itemStruct (the `itemStruct` / `item`
    object of /api/item/detail/) or a media dict with play_url/images.
  * TIKTOK_SIGNED_CMD - a local command (e.g. node signer.js). The post URL is
    appended as the last argument, and it must print that same JSON on stdout.

With neither set, `available()` is False and the TikTok engine behaves exactly
as it does without this module: the ladder answers, at no extra cost.

Whatever the signer does, it is capped by the caller: the engine gives it a
hard slice of the resolve budget and ignores it when the ordinary ladder has
already answered. A bad day for TikTok's SDK costs nothing but a log line.
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 2.0
_MAX_BODY = 2_000_000


def endpoint() -> str:
    return (os.environ.get("TIKTOK_SIGNED_ENDPOINT") or "").strip()


def command() -> str:
    return (os.environ.get("TIKTOK_SIGNED_CMD") or "").strip()


def available() -> bool:
    """True only when a signer is actually configured."""
    return bool(endpoint() or command())


def _parse(payload: str) -> Optional[dict]:
    try:
        data = json.loads(payload)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for key in ("itemStruct", "item", "itemInfo", "data"):
        blob = data.get(key)
        if isinstance(blob, dict):
            if "itemStruct" in blob and isinstance(blob["itemStruct"], dict):
                return blob["itemStruct"]
            if "item" in blob and isinstance(blob["item"], dict):
                return blob["item"]
            data = blob
            break
    return data


def fetch(url: str, timeout: float = DEFAULT_TIMEOUT) -> Optional[dict]:
    """Ask the configured signer for this post. Returns a raw dict or None.

    Never raises: a signer that is missing, slow, broken or answers garbage is
    a log line, not a failure of the resolve.
    """
    if not available():
        return None
    if endpoint():
        try:
            import requests

            resp = requests.post(endpoint(), json={"url": url}, timeout=timeout)
            if getattr(resp, "status_code", 0) != 200:
                logger.info("signed tier: endpoint status %s", getattr(resp, "status_code", "?"))
                return None
            body = (resp.text or "")[:_MAX_BODY]
            parsed = _parse(body)
            if parsed is None:
                logger.info("signed tier: endpoint returned non-JSON")
            return parsed
        except Exception as exc:
            logger.info("signed tier: endpoint failed: %s", exc)
            return None
    if command():
        try:
            argv = shlex.split(command()) + [url]
            completed = subprocess.run(
                argv, capture_output=True, timeout=timeout, check=False,
            )
            if completed.returncode != 0:
                logger.info("signed tier: command exit %s", completed.returncode)
                return None
            body = (completed.stdout or b"")[:_MAX_BODY].decode("utf-8", "ignore")
            parsed = _parse(body)
            if parsed is None:
                logger.info("signed tier: command returned non-JSON")
            return parsed
        except subprocess.TimeoutExpired:
            logger.info("signed tier: command timed out after %ss", timeout)
            return None
        except Exception as exc:
            logger.info("signed tier: command failed: %s", exc)
            return None
    return None
