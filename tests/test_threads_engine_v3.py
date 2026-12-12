"""Threads v3 — the public embed stopped publishing media; never show an empty card.

Measured on 2026-12-12: https://www.threads.net/@nasa/post/<code>/embed returns
the 284 KB SPA shell with no og:video / JSON-LD / mp4 URL, for both the .net and
.com hosts, and yt-dlp no longer supports Threads. The engine therefore produced
a result that still claimed media_type "video" with zero qualities and no reason.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from services.engines.direct import ThreadsEngine


POST = "https://www.threads.com/@nasa/post/DgptMiuCZ1h"


def test_threads_without_media_reports_login_required(monkeypatch):
    engine = ThreadsEngine()

    async def fake_super_analyze(url):
        # What the generic path returns today: a shell that claims video media
        # but carries no playable URL.
        return {"platform": "Threads", "media_type": "video", "url": url,
                "qualities": [], "play_url": "", "engine_profile": "yt-dlp-platform-fallback"}

    async def _fake(self, url):
        return await fake_super_analyze(url)

    monkeypatch.setattr("services.engines.generic.EmbedFallbackEngine.analyze", _fake)

    import asyncio
    result = asyncio.run(engine.analyze(POST))
    assert result["error_reason"] == "th_login_required"
    assert result["user_message_key"] == "th_login_required"
    assert result["qualities"] == []
    assert result["requires_login"] is True


def test_threads_with_real_media_still_passes_through(monkeypatch):
    engine = ThreadsEngine()

    async def _fake(self, url):
        return {"platform": "Threads", "media_type": "video", "url": url,
                "qualities": [{"label": "720p", "format_id": "best"}],
                "play_url": "https://scontent.cdninstagram.com/v/x.mp4"}

    monkeypatch.setattr("services.engines.generic.EmbedFallbackEngine.analyze", _fake)

    import asyncio
    result = asyncio.run(engine.analyze(POST))
    assert result["play_url"].endswith(".mp4")
    assert result.get("error_reason") is None


def test_friendly_error_maps_every_threads_code():
    from handlers.download import _friendly_error

    codes = ["th_login_required", "th_not_found", "th_private",
             "th_no_media", "th_not_a_post", "th_network"]
    generic = _friendly_error("ar", {"error_reason": "definitely_unknown_code"})
    for code in codes:
        for lang in ("ar", "en"):
            text = _friendly_error(lang, {"error_reason": code})
            assert text and text != code, f"{code} has no {lang} copy"
            assert text != generic
