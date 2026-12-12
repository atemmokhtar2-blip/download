"""Instagram engine v2 — regressions for the failures found on 2026-12-12.

Every public form returned None before: the post page is a JS shell with no
og tags and no media JSON, the media API answers 401 require_login, and
gallery-dl gets 401. These tests pin the new behaviour: the numeric-id path,
session headers that stay inert without a session, every carousel image, the
resolver adapter, and a truthful reason instead of None.
"""
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.instagram_scraper as ig


SHORTCODE = "DHUbY9aSqK5"
MEDIA_ID = "3590615265383696357"
POST_URL = f"https://www.instagram.com/p/{SHORTCODE}/"


# --- shortcode <-> media id ------------------------------------------------

def test_shortcode_converts_to_the_numeric_media_id() -> None:
    # Instagram shortcodes are base64url of the media id.
    assert ig.shortcode_to_media_id(SHORTCODE) == "3590615265383719609"
    assert ig.media_id_to_shortcode("3590615265383719609") == SHORTCODE
    assert ig.shortcode_to_media_id("") is None
    assert ig.shortcode_to_media_id("bad!code") is None


# --- URL forms -------------------------------------------------------------

def test_every_link_form_yields_a_shortcode() -> None:
    forms = [
        POST_URL,
        f"https://www.instagram.com/reel/{SHORTCODE}/",
        f"https://www.instagram.com/tv/{SHORTCODE}/",
        f"https://instagram.com/p/{SHORTCODE}",
        f"https://www.instagram.com/p/{SHORTCODE}/?igsh=abc&utm_source=copy_link",
        f"https://www.instagram.com/{SHORTCODE}/",
    ]
    for form in forms:
        assert ig.extract_shortcode(form) == SHORTCODE, form


# --- session headers ------------------------------------------------------

def test_api_headers_carry_the_app_id_and_stay_inert_without_a_session(monkeypatch) -> None:
    monkeypatch.delenv("INSTAGRAM_SESSIONID", raising=False)
    monkeypatch.delenv("IG_SESSIONID", raising=False)
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "/nonexistent/cookies.txt")
    headers = ig._api_headers()
    assert headers["X-IG-App-ID"]
    assert "Cookie" not in headers
    assert ig._has_session() is False


def test_session_id_becomes_cookie_and_csrf_header(monkeypatch) -> None:
    monkeypatch.setenv("INSTAGRAM_SESSIONID", "12345%3Aabc%3A20")
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "/nonexistent/cookies.txt")
    monkeypatch.delenv("IG_SESSIONID", raising=False)
    headers = ig._api_headers()
    assert "sessionid=12345" in headers["Cookie"]
    assert ig._has_session() is True


# --- media info provider --------------------------------------------------

def _api_item(*, carousel: bool = False) -> dict:
    base = {
        "pk": "3590615265383719609",
        "media_type": 1,
        "caption": {"text": "a caption"},
        "user": {"username": "someone"},
        "image_versions2": {"candidates": [
            {"url": "https://cdn.example/small.jpg", "width": 640, "height": 640},
            {"url": "https://cdn.example/big.jpg", "width": 1440, "height": 1440},
        ]},
    }
    if carousel:
        base["media_type"] = 8
        base["carousel_media"] = [
            {"image_versions2": {"candidates": [{"url": "https://cdn.example/1.jpg", "width": 1080, "height": 1080}]}},
            {"video_versions": [{"url": "https://cdn.example/2.mp4", "width": 1080, "height": 1920}],
             "image_versions2": {"candidates": [{"url": "https://cdn.example/2.jpg", "width": 1080, "height": 1920}]}},
            {"image_versions2": {"candidates": [{"url": "https://cdn.example/3.jpg", "width": 1080, "height": 1080}]}},
        ]
    return base


class _Resp:
    def __init__(self, status, text):
        self.status_code = status
        self.text = text


def test_media_info_uses_the_numeric_id_endpoint() -> None:
    import json as _json

    seen = []

    def fake_get(url, headers=None, timeout=20):
        seen.append(url)
        return _Resp(200, _json.dumps({"items": [_api_item()]}))

    with patch.object(ig, "_http_get", side_effect=fake_get):
        result = ig._from_media_info(SHORTCODE, POST_URL)
    assert result and result["play_url"] is None
    assert result["image_url"] == "https://cdn.example/big.jpg"
    assert any("3590615265383719609" in u for u in seen)


def test_carousel_returns_every_image_and_the_video_slide() -> None:
    import json as _json

    with patch.object(ig, "_http_get", return_value=_Resp(200, _json.dumps({"items": [_api_item(carousel=True)]}))):
        result = ig._from_media_info(SHORTCODE, POST_URL)
    assert result["media_type"] == "album"
    assert len(result["album_items"]) == 3
    assert [a["type"] for a in result["album_items"]] == ["image", "video", "image"]
    assert result["album_items"][1]["url"] == "https://cdn.example/2.mp4"


def test_login_wall_is_recorded_not_silently_dropped() -> None:
    with patch.object(ig, "_http_get",
                      return_value=_Resp(401, '{"message":"","require_login":true,"status":"fail"}')):
        result = ig._from_media_info(SHORTCODE, POST_URL)
    assert result is None
    assert "require_login" in " ".join(ig._ig_notes.get(POST_URL, []))


# --- resolver adapter -----------------------------------------------------

def test_resolver_is_inert_when_not_configured(monkeypatch) -> None:
    monkeypatch.delenv("INSTAGRAM_RESOLVER_URL", raising=False)
    assert ig._from_resolver(POST_URL) is None


def test_resolver_payload_is_normalised(monkeypatch) -> None:
    monkeypatch.setenv("INSTAGRAM_RESOLVER_URL", "https://resolver.example/api")

    class _R:
        status_code = 200

        @staticmethod
        def json():
            return {"play_url": "https://cdn.example/v.mp4", "title": "reel",
                    "album_items": ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"]}

    with patch("requests.post", return_value=_R()):
        result = ig._from_resolver(POST_URL)
    assert result["media_type"] == "album"
    assert result["play_url"] == "https://cdn.example/v.mp4"
    assert len(result["album_items"]) == 2


# --- truthful failures ----------------------------------------------------

def test_failure_classes_are_reported() -> None:
    cases = {
        '{"require_login":true}': ig.IG_LOGIN_REQUIRED,
        "rate limit 429": ig.IG_RATE_LIMITED,
        "This account is private": ig.IG_PRIVATE,
        "Post not found 404": ig.IG_NOT_FOUND,
        "This post was removed": ig.IG_REMOVED,
        "not available in your country": ig.IG_REGION,
    }
    for message, expected in cases.items():
        assert ig.classify_ig_failure([message], POST_URL) == expected, message


def test_unresolvable_post_returns_a_reason_instead_of_none() -> None:
    with patch.object(ig, "_from_media_info", return_value=None), \
         patch.object(ig, "_from_graphql", return_value=None), \
         patch.object(ig, "_from_public_api", return_value=None), \
         patch.object(ig, "_from_embed", return_value=None), \
         patch.object(ig, "_from_gallery_dl", return_value=None), \
         patch.object(ig, "_from_instaloader", return_value=None), \
         patch.object(ig, "_from_resolver", return_value=None), \
         patch.object(ig, "_http_get", return_value=_Resp(200, "<html>shell</html>")):
        ig._note_ig_failure(POST_URL, "require_login")
        result = ig.scrape_instagram(POST_URL)
    assert result is not None
    assert result["error_reason"] == ig.IG_LOGIN_REQUIRED
    assert result["user_message_key"] == "ig_login_required"
    assert result["downloadable"] is False


def test_successful_resolve_has_no_error_reason(monkeypatch) -> None:
    # The session tier is only consulted when a session exists.
    monkeypatch.setenv("INSTAGRAM_SESSIONID", "12345%3Aabc%3A20")
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "/nonexistent/cookies.txt")
    good = {"platform": "Instagram", "media_type": "video", "play_url": "https://cdn.example/v.mp4",
            "title": "t", "uploader": "u", "url": POST_URL, "webpage_url": POST_URL}
    with patch.object(ig, "_from_media_info", return_value=good), \
         patch.object(ig, "_from_graphql", return_value=None), \
         patch.object(ig, "_from_public_api", return_value=None), \
         patch.object(ig, "_from_embed", return_value=None), \
         patch.object(ig, "_from_gallery_dl", return_value=None), \
         patch.object(ig, "_from_instaloader", return_value=None), \
         patch.object(ig, "_from_resolver", return_value=None), \
         patch.object(ig, "_probe_media_url", return_value=(True, 1_000_000, "video/mp4")):
        result = ig.scrape_instagram(POST_URL)
    assert result.get("play_url") == "https://cdn.example/v.mp4"
    assert not result.get("error_reason")
