"""Tumblr engine v3 — the page wall gets a plain answer.

Measured 2026-12-12 from the server: every tumblr.com page fetch answers 403
(desktop and mobile UA), while www.tumblr.com/oembed/1.0 still answers 200. The
oEmbed payload for the posts I tried carried only a YouTube iframe, so there was
no Tumblr-hosted media to find — and the old resolver returned None, which the
bot showed as the generic "analysis failed".
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio

import services.light_scrapers as ls
from services.engines.direct import TumblrEngine


TUMBLR_URL = "https://prostheticknowledge.tumblr.com/post/176159819506/outside-short-video-by-vladimir-tomin-is-a"
OEMBED_YOUTUBE = {
    "title": "Outside — short video",
    "author_name": "prostheticknowledge",
    "html": '<iframe src="https://www.youtube.com/embed/abc123"></iframe>',
}


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.url = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _patch(monkeypatch, page_status, oembed=OEMBED_YOUTUBE):
    def fake_get(url, headers=None, timeout=None, allow_redirects=True, **kwargs):
        if "oembed" in url:
            import json as _json
            return _Resp(status=200, payload=oembed, text=_json.dumps(oembed))
        return _Resp(status=page_status, text="")

    monkeypatch.setattr(ls, "_impersonate_get", fake_get)
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))


def test_walled_page_is_reported_as_blocked(monkeypatch):
    _patch(monkeypatch, 403)
    out = ls.resolve_tumblr(TUMBLR_URL)
    assert out["error_reason"] == "tumblr_blocked"
    assert out["user_message_key"] == "tumblr_blocked"
    assert out["qualities"] == []


def test_engine_returns_the_verdict_instead_of_an_empty_card(monkeypatch):
    _patch(monkeypatch, 403)
    result = asyncio.run(TumblrEngine().analyze(TUMBLR_URL))
    assert result["error_reason"] == "tumblr_blocked"
    assert result["media_type"] == "unknown"


def test_external_embed_is_named_not_hidden(monkeypatch):
    _patch(monkeypatch, 200)
    out = ls.resolve_tumblr(TUMBLR_URL)
    assert out["error_reason"] == "tumblr_external_embed"


def test_copy_exists_in_both_languages():
    from handlers.download import _friendly_error
    from locales import TRANSLATIONS

    for code in ("tumblr_blocked", "tumblr_external_embed"):
        text = _friendly_error("ar", {"user_message_key": code})
        assert text and text != code
        assert TRANSLATIONS["en"].get(code)
