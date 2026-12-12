"""The wrapper family's shared wall check.

Twenty-odd engines run on resolve_embed_media. Measured 2026-12-12, several of
those platforms answer this server with a bot wall (Cloudflare's "Just a
moment...", 403/412/429) and the generic resolver returned None, so the bot
showed the generic "analysis failed" with nothing the user could act on.

One check now covers all of them: a wall is recognised and answered with the
shared platform_blocked key, naming the platform the link belongs to.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls


class _Resp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text
        self.url = ""


def test_cloudflare_marker_on_an_empty_page_is_a_wall(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=None, allow_redirects=True, **k: _Resp(403))
    out = ls.resolve_embed_media("https://likee.video/@someone/video/123")
    assert out["error_reason"] == "platform_blocked"
    assert out["platform"] == "Likee"


def test_wall_status_alone_is_enough(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("<html>nothing</html>", url))
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=None, allow_redirects=True, **k: _Resp(429))
    out = ls.resolve_embed_media("https://www.aparat.com/v/abc123")
    assert out["error_reason"] == "platform_blocked"
    assert out["platform"] == "Aparat"


def test_a_plain_empty_page_is_not_called_a_wall(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("<html>no media here</html>", url))
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=None, allow_redirects=True, **k: _Resp(200, "<html>no media here</html>"))
    assert ls.resolve_embed_media("https://example.com/post/1") is None


def test_platform_names_come_from_the_host():
    assert ls._platform_name_from_url("https://9gag.com/gag/x") == "9GAG"
    assert ls._platform_name_from_url("https://video.fc2.com/a/x") == "FC2"
    assert ls._platform_name_from_url("https://tv.naver.com/v/1") == "Naver"
