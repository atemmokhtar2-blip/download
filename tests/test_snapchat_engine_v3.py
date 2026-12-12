"""Snapchat engine v3 — the Spotlight id and the suffix-less CDN URL.

Measured 2026-12-12 on a live Spotlight link:
  * the id is not alphanumeric only (W7_EDlXWTBiXAEEniNoMPwAAYdHRlcGJjcHVh…), so
    the old pattern captured just "W7" and requested the wrong canonical page;
  * the canonical page does carry og:video, but the CDN URL has no .mp4 suffix,
    so the generic collector (which requires a media extension) dropped it;
  * the browser-TLS fetch returns an empty body for these pages while a plain
    desktop-UA GET returns the 260 KB page with the og:video tag.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls


SPOTLIGHT = "https://www.snapchat.com/spotlight/W7_EDlXWTBiXAEEniNoMPwAAYdHRlcGJjcHVhAZuxpfG-AZuxpfGoAAAAAQ"
CDN = "https://bolt-gcdn.sc-cdn.net/u/cv5yGlhJvnAWOLHsWlv4Z.1034.IRZXSOY?mo=abc"

PAGE = (
    '<meta property="og:video" content="' + CDN + '">'
    '<meta property="og:title" content="Spotlight">'
    '<meta property="og:image" content="https://bolt-gcdn.sc-cdn.net/thumb.jpg">'
)


class _Resp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text


class _Session:
    def __init__(self, text):
        self.headers = {}
        self._text = text

    def get(self, url, headers=None, timeout=None, **kwargs):
        return _Resp(text=self._text)


def test_spotlight_id_keeps_its_underscores():
    m = ls._SNAP_SPOTLIGHT_RE.search(SPOTLIGHT)
    assert m and m.group(1) == "W7_EDlXWTBiXAEEniNoMPwAAYdHRlcGJjcHVhAZuxpfG-AZuxpfGoAAAAAQ"


def test_plain_fetch_surface_resolves_the_suffixless_cdn_url(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))
    monkeypatch.setattr(ls, "_session", lambda: _Session(PAGE))
    out = ls.resolve_snapchat(SPOTLIGHT)
    assert out["media_type"] == "video"
    assert out["video_candidates"][0] == CDN
    assert out["engine_profile"] == "snapchat-spotlight-embed-og-video"


def test_page_without_og_video_still_returns_nothing(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("", url))
    monkeypatch.setattr(ls, "_session", lambda: _Session("<html>nothing</html>"))
    assert ls.resolve_snapchat(SPOTLIGHT) is None
