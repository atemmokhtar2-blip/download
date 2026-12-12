"""PeerTube engine v3 — measured renditions from the instance's own API.

Measured 2026-12-12: the generic og:video path did resolve a PeerTube link, but
it produced one unlabelled "best" row while the instance's public API
(/api/v1/videos/<id>, no token) lists every file with its resolution label and
byte size plus the video duration. Size over duration is a real bitrate, so the
ladder is measured, not guessed.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls
from services.engines.direct import PeerTubeEngine


VIDEO_URL = "https://video.blender.org/w/myD1BCHGe5KGsa5ZeX3ugR"

VIDEO = {
    "uuid": "a68561e6-c9b8-4f42-8830-54ce3ee8c2a7",
    "name": "The future of ASSET BROWSER - Blender Tomorrow",
    "duration": 854,
    "thumbnailPath": "/lazy-static/thumbnails/abc.jpg",
    "channel": {"displayName": "Blender Developers", "name": "blender"},
    "files": [
        {"resolution": {"id": 480, "label": "480p"}, "size": 43040384,
         "fileUrl": "https://video.blender.org/object-storage/web_videos/480.mp4"},
        {"resolution": {"id": 1080, "label": "1080p"}, "size": 91593051,
         "fileUrl": "https://video.blender.org/object-storage/web_videos/1080.mp4"},
        {"resolution": {"id": 0, "label": "Audio only"}, "size": 13805781,
         "fileUrl": "https://video.blender.org/object-storage/web_videos/audio.ogg"},
    ],
}

HLS_ONLY = {
    "uuid": "b0000000-0000-0000-0000-000000000001",
    "name": "HLS only",
    "duration": 60,
    "channel": {"displayName": "someone"},
    "files": [],
    "streamingPlaylists": [{"playlistUrl": "https://video.example/static/streaming-playlists/hls/x/master.m3u8"}],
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


def test_files_become_a_measured_ladder(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(VIDEO))
    out = ls.resolve_peertube(VIDEO_URL)
    assert out["engine_profile"] == "peertube-api-files+measured"
    assert [q["label"] for q in out["qualities"]] == ["1080p", "480p"]
    assert out["qualities"][0]["bitrate_kbps"] == 858
    assert out["qualities"][1]["bitrate_kbps"] == 403
    assert out["video_candidates"][0].endswith("1080.mp4")
    assert out["uploader"] == "Blender Developers"
    assert out["duration"] == "14:14"
    assert out["thumbnail"].startswith("https://video.blender.org/lazy-static/")


def test_audio_only_file_is_not_offered_as_a_quality(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(VIDEO))
    out = ls.resolve_peertube(VIDEO_URL)
    assert all(q["height"] > 0 for q in out["qualities"])
    assert not any("audio" in url for url in out["video_candidates"])


def test_hls_only_instance_hands_the_playlist_to_the_hls_resolver(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(HLS_ONLY))
    out = ls.resolve_peertube("https://video.example/w/abcdef123456")
    assert out["engine_profile"] == "peertube-api-hls"
    assert out["video_candidates"][0].endswith("master.m3u8")


def test_engine_is_wired_to_the_resolver():
    assert PeerTubeEngine.resolver_name == "resolve_peertube"
