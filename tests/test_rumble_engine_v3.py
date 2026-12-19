"""Rumble engine v3 — the Cloudflare wall gets a plain answer.

Measured 2026-12-12 from the server: rumble.com/<video>.html and
rumble.com/embedJS/u3/?request=video answer HTTP 403 with Cloudflare's
"Just a moment..." challenge, with requests and with browser TLS
impersonation (chrome / chrome124 / safari). The old resolver returned None,
so the bot answered with the generic "analysis failed" for a perfectly public
video.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio

import services.light_scrapers as ls
from services.engines.direct import RumbleEngine


RUMBLE_URL = "https://rumble.com/v7bbpwo-vatican-insider-reveals-53-miles-of-vatican-secret-archives-conceal-the-ali.html"


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self, status):
        self.headers = {}
        self._status = status

    def get(self, url, timeout=None, **kwargs):
        if self._status != 200:
            return _Resp(status=self._status, text="<title>Just a moment...</title>")
        return _Resp(payload={"ua": {"mp4": {"360": {"url": "https://cdn.rumble.example/360.mp4"}}}})


def test_cloudflare_challenge_is_reported_as_blocked(monkeypatch):
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=20, allow_redirects=True: _Session(403).get(url))
    out = ls.resolve_rumble(RUMBLE_URL)
    assert out["error_reason"] == "rumble_blocked"
    assert out["user_message_key"] == "rumble_blocked"
    assert out["qualities"] == []


def test_engine_returns_the_blocked_verdict_instead_of_an_empty_card(monkeypatch):
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=20, allow_redirects=True: _Session(403).get(url))
    result = asyncio.run(RumbleEngine().analyze(RUMBLE_URL))
    assert result["error_reason"] == "rumble_blocked"
    assert result["media_type"] == "unknown"


def test_blocked_copy_exists_in_both_languages():
    from handlers.download import _friendly_error
    from locales import TRANSLATIONS

    text = _friendly_error("ar", {"user_message_key": "rumble_blocked"})
    assert text and text != "rumble_blocked" and "رامبل" in text
    assert TRANSLATIONS["en"].get("rumble_blocked")
