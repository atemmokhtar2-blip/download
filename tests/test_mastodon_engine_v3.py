"""Mastodon engine v3 — media from the instance's own public status API.

Measured 2026-12-12: a Mastodon post page is a JS shell, so the generic
og:video mining found nothing for video posts. Every instance answers
/api/v1/statuses/<id> for a public status without a token, and that payload
carries media_attachments with the real file URL plus meta.original
(width, height, duration, bitrate) — the same numbers the web player shows.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls
from services.engines.direct import MastodonEngine


POST_URL = "https://mas.to/@SpokedZ@sportsbots.xyz/117775622777065242"

VIDEO_STATUS = {
    "id": "117775622777065242",
    "content": "<p>Kiersted down the tunnel. Only a minor on Salomonsson</p>",
    "account": {"acct": "SpokedZ@sportsbots.xyz", "display_name": "Spoked"},
    "media_attachments": [
        {
            "type": "video",
            "url": "https://media.mas.to/cache/media_attachments/files/117/775/original/clip.mp4",
            "preview_url": "https://media.mas.to/preview.jpg",
            "description": "a hockey hit",
            "meta": {"original": {"width": 1406, "height": 772, "duration": 62.766667, "bitrate": 4068135}},
        }
    ],
}

IMAGE_STATUS = {
    "id": "117700000000000001",
    "content": "<p>two photos</p>",
    "account": {"acct": "someone@example.social"},
    "media_attachments": [
        {"type": "image", "url": "https://media.mas.to/a.jpg"},
        {"type": "image", "url": "https://media.mas.to/b.jpg"},
    ],
}

TEXT_STATUS = {
    "id": "117700000000000002",
    "content": "<p>just words</p>",
    "account": {"acct": "someone@example.social"},
    "media_attachments": [],
}


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload
        self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self, payload):
        self.headers = {}
        self._payload = payload

    def get(self, url, timeout=None, **kwargs):
        return _Resp(payload=self._payload)


def test_video_post_gets_a_measured_quality(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(VIDEO_STATUS))
    out = ls.resolve_mastodon(POST_URL)
    assert out["media_type"] == "video"
    assert out["qualities"][0]["height"] == 772
    assert out["qualities"][0]["width"] == 1406
    assert out["qualities"][0]["bitrate_kbps"] == 4068
    assert out["duration"] == "1:03"
    assert out["title"].startswith("Kiersted down the tunnel")
    assert out["video_candidates"][0].endswith("clip.mp4")


def test_image_post_becomes_an_album(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(IMAGE_STATUS))
    out = ls.resolve_mastodon("https://mas.to/@someone/117700000000000001")
    assert out["media_type"] == "album"
    assert out["album_items"] == ["https://media.mas.to/a.jpg", "https://media.mas.to/b.jpg"]


def test_text_only_post_has_no_media(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(TEXT_STATUS))
    assert ls.resolve_mastodon("https://mas.to/@someone/117700000000000002") is None


def test_engine_is_wired_to_the_resolver():
    assert MastodonEngine.resolver_name == "resolve_mastodon"
    assert "mastodon.social" in MastodonEngine.domains
