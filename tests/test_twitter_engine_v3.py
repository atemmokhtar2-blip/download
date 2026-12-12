"""X/Twitter engine v3 — regressions for what was broken on 2026-12-12.

Reproduced on live NASA posts:

  * ``x.com/NASA/status/2131478582140494288`` is a 405x720 vertical video whose
    variants are 320x568 / 480x852 / 720x1280 / 1080x1920. The engine advertised
    "1080p" and "1440p" with no sizes; 1440p does not exist on that post.
  * ``x.com/NASA/status/2130037478379663637`` is seven photos, and the engine
    returned the nasa.gov LINK CARD from the tweet text as the media instead.
  * ``twitter.com/NASA/status/2131076174310703349`` is one photo and the engine
    reported ten album items, because the HTML provider scraped every
    ``pbs.twimg.com`` image on the page.
  * ``x.com/NASA/status/2131513609939272163`` is a GIF and produced no quality
    row at all, so the bot showed no download button; when it did download, the
    central audio guard rejected the silent MP4.
  * Every failure collapsed into ``login_required_or_private_or_deleted``.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import services.twitter_scraper as tw


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.headers = {}
        self.url = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


VIDEO_ID = "2131478582140494288"
GIF_ID = "2131513609939272163"
ALBUM_ID = "2130037478379663637"
PHOTO_ID = "2131076174310703349"


def _video_payload(tweet_id=VIDEO_ID, *, text="In 2026, we sent four astronauts around the Moon."):
    return {
        "code": 200,
        "message": "OK",
        "tweet": {
            "text": text,
            "author": {"screen_name": "NASA"},
            "media": {
                "videos": [{
                    "type": "video",
                    "duration": 73.278,
                    "width": 405,
                    "height": 720,
                    "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
                    "variants": [
                        {"url": "https://video.twimg.com/a/vid/avc1/320x568/low.mp4", "bitrate": 632000,
                         "content_type": "video/mp4"},
                        {"url": "https://video.twimg.com/a/vid/avc1/480x852/mid.mp4", "bitrate": 950000,
                         "content_type": "video/mp4"},
                        {"url": "https://video.twimg.com/a/vid/avc1/720x1280/hd.mp4", "bitrate": 2176000,
                         "content_type": "video/mp4"},
                        {"url": "https://video.twimg.com/a/vid/avc1/1080x1920/full.mp4", "bitrate": 10368000,
                         "content_type": "video/mp4"},
                        {"url": "https://video.twimg.com/a/pl/master.m3u8", "bitrate": 0,
                         "content_type": "application/x-mpegURL"},
                    ],
                }],
                "photos": [],
            },
        },
    }


def _gif_payload():
    return {
        "code": 200,
        "tweet": {
            "text": "Take a close look.",
            "author": {"screen_name": "NASA"},
            "media": {
                "videos": [{
                    "type": "gif",
                    "duration": 0,
                    "width": 800,
                    "height": 800,
                    "thumbnail_url": "https://pbs.twimg.com/gif.jpg",
                    "variants": [{"url": "https://video.twimg.com/tweet_video/abc.mp4", "bitrate": 0,
                                  "content_type": "video/mp4"}],
                }],
                "photos": [],
            },
        },
    }


def _album_payload(n=7, text="Seven images. Hundreds of thousands of light-years away."):
    return {
        "code": 200,
        "tweet": {
            "text": text,
            "author": {"screen_name": "NASA"},
            "media": {
                "videos": [],
                "photos": [
                    {"type": "photo", "url": f"https://pbs.twimg.com/media/pic{i}.jpg"} for i in range(n)
                ],
            },
        },
    }


def _patch(monkeypatch, fx_payload=None, fx_status=200, vx_payload=None, vx_status=200, sizes=None):
    """Route the mirror APIs to canned payloads; measure with canned sizes."""
    sizes = sizes or {}

    def fake_get(url, headers=None, timeout=10, allow_redirects=True):
        if "api.fxtwitter.com" in url:
            return _Resp(fx_status, fx_payload, text="")
        if "api.vxtwitter.com" in url:
            return _Resp(vx_status, vx_payload, text="")
        return _Resp(404, None, text="")

    monkeypatch.setattr(tw, "_http_get", fake_get)

    def fake_head(url):
        for suffix, size in sizes.items():
            if url.endswith(suffix):
                return size, "video/mp4"
        return 0, ""

    monkeypatch.setattr(tw, "_head_size", fake_head)
    # yt-dlp / OpenGraph tiers are network calls; these tests cover the mirror
    # tiers and the classification, so they are stubbed out.
    monkeypatch.setattr(tw, "_from_ytdlp", lambda url, tid: (None, None))
    monkeypatch.setattr(tw, "_from_og", lambda url, tid: (None, None))


# --- video -----------------------------------------------------------------

def test_video_quality_is_measured_and_never_overstated(monkeypatch):
    sizes = {
        "/low.mp4": 2_539_497,
        "/mid.mp4": 4_671_252,
        "/hd.mp4": 9_022_110,
        "/full.mp4": 18_094_259,
    }
    _patch(monkeypatch, fx_payload=_video_payload(), sizes=sizes)
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{VIDEO_ID}")

    assert result["media_type"] == "video"
    labels = [q["label"] for q in result["qualities"]]
    # 320x568 -> 240p, 480x852 -> 480p, 720x1280 -> 720p, 1080x1920 -> 1080p
    assert labels == ["240p", "480p", "720p", "1080p"]
    assert "1440p" not in labels
    top = result["qualities"][-1]
    assert top["filesize"] == 18_094_259
    assert top["measured"] is True
    assert 1900 <= top["bitrate_kbps"] <= 2050  # 18.09 MB over 73.3 s
    assert all(q["url"].startswith("https://video.twimg.com/") for q in result["qualities"])
    assert result["duration"] == "1:13"


def test_hls_master_is_not_offered_as_a_quality(monkeypatch):
    _patch(monkeypatch, fx_payload=_video_payload())
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{VIDEO_ID}")
    assert not any(".m3u8" in (q.get("url") or "") for q in result["qualities"])


def test_link_card_in_the_text_is_never_media(monkeypatch):
    payload = _video_payload(text="Read more https://www.nasa.gov/blogs/watch-the-skies/2026/12/08/guide")
    _patch(monkeypatch, fx_payload=payload)
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{VIDEO_ID}")
    for q in result["qualities"]:
        assert "nasa.gov" not in q["url"]


# --- gif -------------------------------------------------------------------

def test_gif_becomes_a_real_silent_quality(monkeypatch):
    _patch(monkeypatch, fx_payload=_gif_payload(), sizes={"/abc.mp4": 326_230})
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{GIF_ID}")

    assert result["media_type"] == "gif"
    assert result["silent_ok"] is True
    assert [q["label"] for q in result["qualities"]] == ["720p"]  # 800x800 rounds DOWN
    assert result["qualities"][0]["has_audio"] is False
    assert result["qualities"][0]["filesize"] == 326_230
    assert result["play_url"].endswith("/abc.mp4")


# --- photos / albums -------------------------------------------------------

def test_seven_photo_post_is_an_album_of_seven(monkeypatch):
    _patch(monkeypatch, fx_payload=_album_payload(7))
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{ALBUM_ID}")

    assert result["media_type"] == "album"
    assert len(result["album_items"]) == 7
    assert all(item["type"] == "image" for item in result["album_items"])
    assert all("pbs.twimg.com/media/" in item["url"] for item in result["album_items"])
    assert all("name=orig" in item["url"] for item in result["album_items"])
    assert not result.get("play_url")


def test_single_photo_is_an_image_not_an_album(monkeypatch):
    _patch(monkeypatch, fx_payload=_album_payload(1, text="Get ready for a show!"))
    result = tw.scrape_twitter(f"https://twitter.com/NASA/status/{PHOTO_ID}")

    assert result["media_type"] == "image"
    assert result["image_url"].startswith("https://pbs.twimg.com/media/")
    assert result["album_items"] == []


def test_foreign_hosts_are_not_media(monkeypatch):
    payload = _album_payload(2)
    payload["tweet"]["media"]["photos"].append({"type": "photo", "url": "https://example.com/x.jpg"})
    _patch(monkeypatch, fx_payload=payload)
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{ALBUM_ID}")
    assert all("example.com" not in item["url"] for item in result["album_items"])


# --- failures --------------------------------------------------------------

def test_text_only_post_reports_no_media(monkeypatch):
    payload = {"code": 200, "tweet": {"text": "no media here", "author": {"screen_name": "NASA"},
                                       "media": {}}}
    _patch(monkeypatch, fx_payload=payload, vx_status=404)
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{VIDEO_ID}")
    assert result["error_reason"] == tw.TW_NO_MEDIA
    assert result["user_message_key"] == tw.TW_NO_MEDIA


def test_deleted_post_reports_not_found(monkeypatch):
    _patch(monkeypatch, fx_status=404, vx_status=404)
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{VIDEO_ID}")
    assert result["error_reason"] == tw.TW_NOT_FOUND


def test_protected_account_reports_private(monkeypatch):
    _patch(monkeypatch, fx_status=401, fx_payload={"message": "This account is protected"},
           vx_status=403)
    result = tw.scrape_twitter(f"https://x.com/NASA/status/{VIDEO_ID}")
    assert result["error_reason"] in {tw.TW_PRIVATE, tw.TW_LOGIN_REQUIRED}
    assert result["requires_login"] is True


def test_non_post_url_is_rejected():
    result = tw.scrape_twitter("https://x.com/NASA")
    assert result["error_reason"] == tw.TW_NOT_A_POST


def test_friendly_error_maps_every_twitter_code():
    from handlers.download import _friendly_error

    codes = [tw.TW_NOT_FOUND, tw.TW_REMOVED, tw.TW_PRIVATE, tw.TW_LOGIN_REQUIRED,
             tw.TW_RATE_LIMITED, tw.TW_NO_MEDIA, tw.TW_NOT_A_POST, tw.TW_NETWORK]
    generic = _friendly_error("ar", {"error_reason": "definitely_unknown_code"})
    for code in codes:
        for lang in ("ar", "en"):
            text = _friendly_error(lang, {"error_reason": code})
            assert text and text != code, f"{code} has no {lang} copy"
            assert text != generic


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
