"""Reddit engine v3 — the datacenter wall, honest codes, and the OAuth tier.

Measured on 2026-12-12 from the server:

  * ``www.reddit.com/r/<sub>/hot.json``, ``old.reddit.com`` and
    ``api.reddit.com`` all answer HTTP 403 with an HTML block page for every
    user agent tried (browser, mobile, and a self-identifying bot UA).
  * The old engine turned that into ``login_required_or_private`` (wrong: the
    post is public) or into a bare ``None`` when no provider produced a result,
    which the bot then showed as the generic "analysis failed".
  * The documented way out is an app-only OAuth token against oauth.reddit.com.

This module now reports the real reason, and ships an OAuth tier that is inert
until REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET exist.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import services.reddit_scraper as rd


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload
        self.headers = {}
        self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


POST_URL = "https://www.reddit.com/r/aww/comments/1abc234/some_cat/"


# --- classification --------------------------------------------------------

def test_datacenter_403_is_reported_as_blocked_not_login(monkeypatch):
    monkeypatch.setattr(rd, "_get", lambda url, mobile=False: _Resp(403))
    result = rd._from_reddit_json(POST_URL)
    assert result["error_reason"] == rd.RD_BLOCKED
    assert not result.get("requires_login")


def test_private_subreddit_is_reported_as_private(monkeypatch):
    monkeypatch.setattr(rd, "_get", lambda url, mobile=False: _Resp(451))
    result = rd._from_reddit_json(POST_URL)
    assert result["error_reason"] == rd.RD_PRIVATE
    assert result["requires_login"] is True


def test_rate_limit_is_reported(monkeypatch):
    monkeypatch.setattr(rd, "_get", lambda url, mobile=False: _Resp(429))
    assert rd._from_reddit_json(POST_URL)["error_reason"] == rd.RD_RATE_LIMITED


def test_missing_post_is_reported(monkeypatch):
    monkeypatch.setattr(rd, "_get", lambda url, mobile=False: _Resp(404))
    assert rd._from_reddit_json(POST_URL)["error_reason"] == rd.RD_NOT_FOUND


def test_scrape_reddit_never_returns_none(monkeypatch):
    """Every provider failing must still produce a reason, never a bare None."""
    monkeypatch.setattr(rd, "_from_reddit_json", lambda url: {"error_reason": rd.RD_BLOCKED})
    monkeypatch.setattr(rd, "_from_ytdlp", lambda url: None)
    monkeypatch.setattr(rd, "_from_oembed", lambda url: None)

    result = rd.scrape_reddit(POST_URL)
    assert result is not None
    assert result["error_reason"] == rd.RD_BLOCKED
    assert result["user_message_key"] == rd.RD_BLOCKED
    assert result["media_type"] == "unknown"


# --- oauth tier ------------------------------------------------------------

def test_oauth_tier_is_inert_without_credentials(monkeypatch):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    assert rd._oauth_token() is None


def test_oauth_token_is_used_when_configured(monkeypatch):
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "secret")
    rd._OAUTH_CACHE.clear()
    seen = {}

    class _PostResp:
        status_code = 200

        def json(self):
            return {"access_token": "tok123", "expires_in": 3600}

    def fake_post(url, headers=None, data=None, timeout=0):
        seen["url"] = url
        seen["grant"] = (data or {}).get("grant_type")
        return _PostResp()

    monkeypatch.setattr(rd.requests, "post", fake_post)
    assert rd._oauth_token() == "tok123"
    assert seen["url"].endswith("/api/v1/access_token")
    assert seen["grant"] == "client_credentials"

    # A configured token routes the JSON fetch through oauth.reddit.com.
    urls = []

    def fake_get(url, headers=None, **kwargs):
        urls.append(url)
        return _Resp(200, {"data": {"children": []}})

    monkeypatch.setattr(rd, "_request_get", fake_get)
    rd._get("https://www.reddit.com/r/aww/comments/1abc234/.json")
    assert any("oauth.reddit.com" in u for u in urls)


def test_friendly_error_maps_every_reddit_code():
    from handlers.download import _friendly_error

    codes = [rd.RD_BLOCKED, rd.RD_PRIVATE, rd.RD_NOT_FOUND, rd.RD_REMOVED,
             rd.RD_RATE_LIMITED, rd.RD_NO_MEDIA, rd.RD_NOT_A_POST, rd.RD_NETWORK]
    generic = _friendly_error("ar", {"error_reason": "definitely_unknown_code"})
    for code in codes:
        for lang in ("ar", "en"):
            text = _friendly_error(lang, {"error_reason": code})
            assert text and text != code, f"{code} has no {lang} copy"
            assert text != generic


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


# --- the embed tier: what actually works from the server -------------------

_EMBED_HTML = """<div id="canonical-url-updater" value="https://www.reddit.com/r/pics/comments/1vakc7c/guy_who_knows_how_to_pogo_with_a_stick/"></div>
<shreddit-screenview-data data="{"post":{"id":"t3_1vakc7c","url":"https://v.redd.it/jwrugfnvxagh1","type":"video"}}"></shreddit-screenview-data>
{"source":{"bitrateBps":373590,"dimensions":{"height":640,"width":296},"url":"https://packaged-media.redd.it/jwrugfnvxagh1/pb/m2-res_640p.mp4?m=DASHPlaylist.mpd"}},
{"source":{"bitrateBps":1859246,"dimensions":{"height":1280,"width":720},"url":"https://packaged-media.redd.it/jwrugfnvxagh1/pb/m2-res_1280p.mp4?m=DASHPlaylist.mpd"}}"""


class _TextResp(_Resp):
    def __init__(self, status=200, text=""):
        super().__init__(status)
        self.text = text


def test_embed_tier_measures_the_top_rendition(monkeypatch):
    monkeypatch.setattr(rd, "_get", lambda url, mobile=False: _TextResp(200, _EMBED_HTML))
    out = rd._from_embed("https://www.reddit.com/r/pics/comments/1vakc7c/guy_who_knows_how_to_pogo_with_a_stick/")
    assert out["media_type"] == "video"
    assert out["height"] == 1280 and out["width"] == 720
    assert out["bitrate"] == 1859246
    assert "1280p" in out["play_url"]
    assert out["title"] == "guy who knows how to pogo with a stick"


def test_embed_tier_ignores_a_page_for_another_post(monkeypatch):
    monkeypatch.setattr(rd, "_get", lambda url, mobile=False: _TextResp(200, _EMBED_HTML))
    assert rd._from_embed("https://www.reddit.com/r/pics/comments/1zzzzzz/nope/") is None
