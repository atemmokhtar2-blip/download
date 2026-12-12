"""Kick engine v3 — the clip's own metadata and the master's real ladder.

Measured 2026-12-12 on a live clip:
  * kick.com/api/v2/clips/<id> answers with the clip's own title ("x"), its
    duration (180 s) and thumbnail, while the channel page's og:title was
    "xQc Live Stream - Watch Live on KICK" — the page title used to win.
  * the clip's playable URL is an HLS master (clips.kick.com/.../master.m3u8),
    which describes the renditions Kick actually publishes (1080p at 8769 kbps
    for this clip). The old resolver shipped one unlabelled "best" row.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls


CLIP_URL = "https://kick.com/xqc?clip=clip_01M9P696BHFPP4XZ0KQ6JEWQPW"
MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=8769000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
https://clips.kick.com/clips/36/clip_1/playlist_1080.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"
https://clips.kick.com/clips/36/clip_1/playlist_720.m3u8
"""

CLIP_API = {
    "clip": {
        "id": "clip_01M9P696BHFPP4XZ0KQ6JEWQPW",
        "title": "x",
        "duration": 180,
        "thumbnail_url": "https://clips.kick.com/clips/36/clip_1/thumbnail.webp",
        "video_url": "https://clips.kick.com/clips/36/clip_1/master.m3u8",
    }
}

PAGE = '<meta property="og:title" content="xQc Live Stream - Watch Live on KICK">'


class _Resp:
    def __init__(self, status=200, payload=None, text="", headers=None):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self):
        self.headers = {}

    def get(self, url, headers=None, timeout=None, **kwargs):
        if "api/v2/clips" in url:
            return _Resp(payload=CLIP_API, headers={"Content-Type": "application/json"})
        if url.endswith(".m3u8"):
            return _Resp(text=MASTER)
        return _Resp(status=404)


def _patch(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: (PAGE, url))
    monkeypatch.setattr(ls, "_session", lambda: _Session())


def test_clip_metadata_outranks_the_channel_page(monkeypatch):
    _patch(monkeypatch)
    out = ls.resolve_kick(CLIP_URL)
    assert out["title"] == "x"
    assert out["duration"] == "3:00"
    assert out["thumbnail"].startswith("https://clips.kick.com/")


def test_master_playlist_becomes_a_measured_ladder(monkeypatch):
    _patch(monkeypatch)
    out = ls.resolve_kick(CLIP_URL)
    assert out["engine_profile"] == "kick-api+measured-ladder"
    assert [q["label"] for q in out["qualities"]] == ["1080p", "720p"]
    assert out["qualities"][0]["bitrate_kbps"] == 8769
    assert out["video_candidates"][0].endswith("playlist_1080.m3u8")


def test_missing_clip_returns_nothing(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: (PAGE, url))

    class _S:
        headers = {}

        def get(self, url, headers=None, timeout=None, **kwargs):
            return _Resp(status=404)

    monkeypatch.setattr(ls, "_session", lambda: _S())
    assert ls.resolve_kick(CLIP_URL) is None
