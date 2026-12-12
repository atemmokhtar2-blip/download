"""Dailymotion: the HLS manifest is where the renditions live - when readable.

Measured 2026-12-12: the player metadata now returns a single
qualities["auto"] entry pointing at a signed .m3u8, with no per-resolution MP4
ladder. The old resolver therefore produced one fake "best" row that the quality
gate strips, so the user got no quality buttons at all. Reading the master
playlist recovers the real ladder whenever the manifest is fetchable; the signed
Dailymotion manifest answers 403 from the server, which the resolver survives.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import services.light_scrapers as ls


MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
360/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
720/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4800000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
1080/index.m3u8
"""


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.headers = {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self, manifest_status=200, manifest_text=MASTER):
        self.headers = {}
        self.manifest_status = manifest_status
        self.manifest_text = manifest_text

    def get(self, url, **kwargs):
        if "player/metadata" in url:
            return _Resp(200, {
                "title": "Clip",
                "duration": 100,
                "qualities": {"auto": [{"type": "application/x-mpegURL",
                                        "url": "https://cdn.example/manifest.m3u8?sec=x"}]},
            })
        if "manifest" in url or ".m3u8" in url:
            return _Resp(self.manifest_status, None, self.manifest_text)
        if "oembed" in url:
            return _Resp(200, {"title": "Clip", "thumbnail_url": "https://t.example/x.jpg"})
        return _Resp(404)


def test_master_playlist_becomes_a_real_ladder(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session())
    result = ls.resolve_dailymotion("https://www.dailymotion.com/video/xc38r9q")

    labels = [q["label"] for q in result["qualities"]]
    assert labels == ["360p", "720p", "1080p"]
    assert [q["bitrate_kbps"] for q in result["qualities"]] == [800, 2400, 4800]


def test_signed_manifest_403_still_returns_a_candidate(monkeypatch):
    """The live Dailymotion manifest answers 403; the resolver must survive it."""
    monkeypatch.setattr(ls, "_session", lambda: _Session(manifest_status=403, manifest_text=""))
    result = ls.resolve_dailymotion("https://www.dailymotion.com/video/xc38r9q")
    assert result is not None
    assert result["video_candidates"]
    assert result["qualities"], "a fallback quality row must still exist"
