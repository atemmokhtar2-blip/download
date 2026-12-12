"""Bilibili engine v3 — risk control gets a plain answer.

Measured 2026-12-12 from the server: the video page answers Bilibili's
risk-control response (the API returns code -412 with "请求错误") instead of the
player state, so window.__playinfo__ is missing and the old resolver returned
None — the bot showed the generic "analysis failed" for a public video that
works from a residential IP.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio

import services.light_scrapers as ls
from services.engines.direct import BilibiliEngine


VIDEO_URL = "https://www.bilibili.com/video/BV1RoCLzhEJT"


class _Resp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text
        self.url = ""


def test_missing_page_is_reported_as_blocked(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=None, allow_redirects=True, **k: _Resp(412))
    out = ls.resolve_bilibili(VIDEO_URL)
    assert out["error_reason"] == "bilibili_blocked"
    assert out["user_message_key"] == "bilibili_blocked"
    assert out["qualities"] == []


def test_challenge_page_without_player_state_is_blocked(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("<html>请求错误 -412</html>", url))
    out = ls.resolve_bilibili(VIDEO_URL)
    assert out["error_reason"] == "bilibili_blocked"


def test_engine_returns_the_verdict_instead_of_an_empty_card(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=None, allow_redirects=True, **k: _Resp(412))
    result = asyncio.run(BilibiliEngine().analyze(VIDEO_URL))
    assert result["error_reason"] == "bilibili_blocked"
    assert result["media_type"] == "unknown"


def test_copy_exists_in_both_languages():
    from handlers.download import _friendly_error
    from locales import TRANSLATIONS

    text = _friendly_error("ar", {"user_message_key": "bilibili_blocked"})
    assert text and text != "bilibili_blocked" and "بيليبيلي" in text
    assert TRANSLATIONS["en"].get("bilibili_blocked")
