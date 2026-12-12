"""Every link must come back with a reason, never a bare None or an empty card.

Dozens of wrapper engines (the EmbedFallbackEngine family) returned None when
their resolver found nothing, and analyze_url then returned None as well, so the
bot showed the generic "analysis failed" with nothing to act on. Reproduced live
with a dead Vimeo id on 2026-12-12.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import services.downloader as dl


def test_analyze_url_returns_a_reason_when_nothing_resolves(monkeypatch):
    class _Engine:
        name = "BrokenEngine"

        async def analyze(self, url):
            return None

    monkeypatch.setattr(dl, "_select_engine", lambda url: _Engine())

    async def _none(url):
        return None

    monkeypatch.setattr(dl, "_generic_analyze_url", _none)

    import asyncio
    result = asyncio.run(dl.analyze_url("https://vimeo.com/999999999"))

    assert result is not None
    assert result["error_reason"] == "media_unavailable"
    assert result["user_message_key"] == "media_unavailable"
    assert result["platform"] == "Vimeo"


def test_empty_result_gets_a_reason(monkeypatch):
    """A provider that answers with an empty shell must not become a silent card."""
    info = {"platform": "Threads", "media_type": "video", "url": "https://x/y", "qualities": []}
    out = dl._finalize_analysis(dict(info))
    assert out["error_reason"] == "media_unavailable"


def test_real_media_is_untouched():
    info = {
        "platform": "TikTok",
        "qualities": [{"label": "720p", "format_id": "best", "has_audio": True}],
        "play_url": "https://cdn/x.mp4",
    }
    out = dl._finalize_analysis(dict(info))
    assert out.get("error_reason") is None


def test_friendly_error_has_copy_for_the_guarantee():
    from handlers.download import _friendly_error

    generic = _friendly_error("ar", {"error_reason": "definitely_unknown_code"})
    for lang in ("ar", "en"):
        text = _friendly_error(lang, {"error_reason": "media_unavailable"})
        assert text and text != "media_unavailable"
        assert text != generic
