"""Vimeo engine v3 — DRM verdict and a measured HLS ladder.

Measured on 2026-12-12 from the server:

  * ``player.vimeo.com/<id>/config`` answers 200 for a public video, but
    ``request.files.progressive`` is an empty list: there is no progressive mp4
    left to hand out.
  * The adaptive HLS master sits under a ``/drm/`` path and the config lists
    fairplay / playready / widevine under ``request.drm.cdms``. yt-dlp refuses
    the variant playlist with "This video is DRM protected".
  * So the old engine returned nothing for a perfectly public video and the bot
    fell back to the generic "analysis failed".

The engine now reads the signed HLS master for a measured ladder when the video
is not DRM-protected, and says plainly that a protected video cannot be
downloaded when it is.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio

import pytest

import services.light_scrapers as ls
from services.engines.direct import VimeoEngine


CONFIG_DRM = {
    "video": {"title": "Protected clip", "duration": 62, "width": 1280, "height": 720},
    "request": {
        "drm": {"cdms": {"fairplay": {"id": "com.apple.fps.1_0"}, "widevine": {"id": "com.widevine.alpha"}}},
        "files": {
            "progressive": [],
            "hls": {
                "default_cdn": "akfire_interconnect_quic",
                "cdns": {"akfire_interconnect_quic": {"url": "https://vod-adaptive.example/exp=1~acl=/x/drm/psid=1/v2/playlist.m3u8?pssh=0"}},
                "streams_avc": [{"quality": "720p", "id": "abc", "fps": 24}],
            },
        },
    },
}

MASTER_NO_DRM = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=3063040,RESOLUTION=1280x720,CODECS="avc1.64001F,mp4a.40.2",AUDIO="audio-high"
https://cdn.example/av/5850de2a/media.m3u8?st=video
#EXT-X-STREAM-INF:BANDWIDTH=922000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="audio-high"
https://cdn.example/av/3e8cd9c0/media.m3u8?st=video
"""

CONFIG_NO_DRM = {
    "video": {"title": "Open clip", "duration": 30},
    "request": {
        "files": {
            "progressive": [],
            "hls": {
                "default_cdn": "akfire_interconnect_quic",
                "cdns": {"akfire_interconnect_quic": {"url": "https://vod-adaptive.example/playlist.m3u8"}},
            },
        },
    },
}


class _Resp:
    def __init__(self, payload=None, text="", status=200):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self, config, master=None):
        self.headers = {}
        self._config = config
        self._master = master

    def get(self, url, timeout=None, **kwargs):
        if url.endswith("/config"):
            return _Resp(payload=self._config)
        if self._master is not None:
            return _Resp(text=self._master)
        return _Resp(status=404)


def test_drm_video_is_reported_as_protected(monkeypatch):
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=20, allow_redirects=True: _Session(CONFIG_DRM).get(url))
    out = ls.resolve_vimeo("https://vimeo.com/76979871")
    assert out["error_reason"] == "vimeo_drm_protected"
    assert out["user_message_key"] == "vimeo_drm_protected"
    assert out["qualities"] == []


def test_open_video_gets_a_measured_ladder(monkeypatch):
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=20, allow_redirects=True: _Session(CONFIG_NO_DRM, MASTER_NO_DRM).get(url))
    out = ls.resolve_vimeo("https://vimeo.com/76979871")
    assert out["engine_profile"] == "vimeo-player-config+hls-master-ladder"
    assert out["qualities"][0]["label"] == "720p"
    assert out["qualities"][0]["height"] == 720
    assert out["qualities"][0]["bitrate_kbps"] == 3063
    assert out["qualities"][1]["label"] == "360p"
    assert out["video_candidates"][0].endswith("st=video")


def test_engine_returns_the_drm_verdict_instead_of_an_empty_card(monkeypatch):
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=20, allow_redirects=True: _Session(CONFIG_DRM).get(url))
    result = asyncio.run(VimeoEngine().analyze("https://vimeo.com/76979871"))
    assert result["error_reason"] == "vimeo_drm_protected"
    assert result["media_type"] == "unknown"


def test_friendly_error_has_copy_for_every_vimeo_code():
    from handlers.download import _friendly_error

    for code in ("vimeo_drm_protected", "vimeo_unavailable"):
        text = _friendly_error("ar", {"user_message_key": code})
        assert text and text != code and "🔒" in text
