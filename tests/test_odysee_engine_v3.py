"""Odysee engine v3 — a refused CDN stream gets a plain answer.

Measured 2026-12-12 from the server: the LBRY JSON-RPC get() call still returns
a streaming_url, but the odycdn CDN refuses it — 401 "this content cannot be
accessed at the moment" for a plain request and 429 "Try again later" with a
Referer. The old engine handed that URL to the bot as if it were downloadable,
so the user waited for a download that could never start.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio

import services.light_scrapers as ls
from services.engines.direct import OdyseeEngine


ODYSEE_URL = "https://odysee.com/@JasonGandy:0/how-to-generate-videos-with-google-ai:8"


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def close(self):
        return None


class _Session:
    def __init__(self, cdn_status):
        self.headers = {}
        self._cdn_status = cdn_status

    def get(self, url, headers=None, timeout=None, stream=False, **kwargs):
        if "odycdn" in url:
            return _Resp(status=self._cdn_status, text="this content cannot be accessed at the moment")
        return _Resp(status=200, text="<html></html>")

    def post(self, url, json=None, headers=None, timeout=None, **kwargs):
        return _Resp(payload={"result": {"streaming_url": "https://player.odycdn.com/v6/streams/abc/def.mp4"}})


def test_refused_cdn_stream_is_reported_as_blocked(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(401))
    out = ls.resolve_odysee(ODYSEE_URL)
    assert out["error_reason"] == "odysee_blocked"
    assert out["user_message_key"] == "odysee_blocked"
    assert out["qualities"] == []


def test_rate_limited_cdn_is_reported_as_blocked(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(429))
    out = ls.resolve_odysee(ODYSEE_URL)
    assert out["error_reason"] == "odysee_blocked"


def test_engine_returns_the_verdict_instead_of_a_dead_link(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(401))
    result = asyncio.run(OdyseeEngine().analyze(ODYSEE_URL))
    assert result["error_reason"] == "odysee_blocked"
    assert result["media_type"] == "unknown"


def test_blocked_copy_exists_in_both_languages():
    from handlers.download import _friendly_error
    from locales import TRANSLATIONS

    text = _friendly_error("ar", {"user_message_key": "odysee_blocked"})
    assert text and text != "odysee_blocked" and "أوديسي" in text
    assert TRANSLATIONS["en"].get("odysee_blocked")
