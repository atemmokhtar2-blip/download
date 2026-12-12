"""9GAG engine v3 — Cloudflare's wall becomes one sentence.

Measured 2026-12-12 from the server: the post page and every JSON endpoint
(/v1/post, /v1/post-tag, /v1/group-posts) answer HTTP 403 with Cloudflare's
"Just a moment..." page. The old path had no resolver of its own, so the generic
og:video mining found nothing and the bot showed "analysis failed".

This engine uses one shared locale key for any platform that refuses the server:
platform_blocked, rendered with the platform's own name.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio

import services.light_scrapers as ls
from services.engines.direct import NineGagEngine


POST_URL = "https://9gag.com/gag/a4doLnw"


class _Resp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text
        self.url = ""


def test_cloudflare_wall_is_reported_as_blocked(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=None, allow_redirects=True, **k: _Resp(403))
    out = ls.resolve_ninegag(POST_URL)
    assert out["error_reason"] == "platform_blocked"
    assert out["platform"] == "9GAG"
    assert out["qualities"] == []


def test_challenge_page_with_a_200_is_blocked_too(monkeypatch):
    monkeypatch.setattr(
        ls, "_fetch_html_variants",
        lambda url, headers: ("<html><title>Just a moment...</title></html>", url),
    )
    out = ls.resolve_ninegag(POST_URL)
    assert out["error_reason"] == "platform_blocked"


def test_engine_returns_the_verdict_instead_of_an_empty_card(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=None, allow_redirects=True, **k: _Resp(403))
    result = asyncio.run(NineGagEngine().analyze(POST_URL))
    assert result["error_reason"] == "platform_blocked"
    assert result["media_type"] == "unknown"


def test_generic_verdict_names_the_platform_in_both_languages():
    from handlers.download import _friendly_error
    from locales import TRANSLATIONS

    text = _friendly_error("ar", {"user_message_key": "platform_blocked", "platform": "9GAG"})
    assert "9GAG" in text and text != "platform_blocked"
    assert "{platform}" in TRANSLATIONS["en"]["platform_blocked"]
    assert "{platform}" in TRANSLATIONS["ar"]["platform_blocked"]
