"""Streamable engine v3 — the API's own renditions become a measured ladder.

Measured 2026-12-12 on https://streamable.com/r4pb5:
api.streamable.com/videos/<code> answers 200 and lists files.mp4 (1280x720,
26.7 MB), files.mp4-mobile (640x360, 5.9 MB) and an original 1920x1080 entry
with no url. The old resolver kept only files.mp4["url"] and shipped one
unlabelled "best" row, so the user never saw the heights Streamable publishes.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls


API = {
    "title": "Editor",
    "thumbnail_url": "https://cdn-cf-east.streamable.com/image/r4pb5.jpg",
    "files": {
        "mp4": {"url": "https://cdn-cf-east.streamable.com/video/mp4/r4pb5.mp4?sig=1", "width": 1280, "height": 720, "size": 26710870},
        "mp4-mobile": {"url": "https://cdn-cf-east.streamable.com/video/mp4-mobile/r4pb5.mp4?sig=2", "width": 640, "height": 360, "size": 5899414},
        "original": {"width": 1920, "height": 1080, "size": 62408050},
    },
}


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self, payload):
        self.headers = {}
        self._payload = payload

    def get(self, url, timeout=None, **kwargs):
        if "api.streamable.com" in url:
            return _Resp(payload=self._payload)
        return _Resp(status=404)


def test_api_files_become_a_measured_ladder(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(API))
    out = ls.resolve_streamable("https://streamable.com/r4pb5")
    assert out["engine_profile"] == "streamable-api+measured-ladder"
    assert [q["label"] for q in out["qualities"]] == ["720p", "360p"]
    assert out["video_candidates"][0].endswith("mp4/r4pb5.mp4?sig=1")
    assert out["video_candidates"][1].endswith("mp4-mobile/r4pb5.mp4?sig=2")


def test_entry_without_a_url_is_not_offered(monkeypatch):
    monkeypatch.setattr(ls, "_session", lambda: _Session(API))
    out = ls.resolve_streamable("https://streamable.com/r4pb5")
    assert all("1080" not in url for url in out["video_candidates"])
    assert all(q["height"] != 1080 for q in out["qualities"])


def test_api_failure_falls_back_to_the_page(monkeypatch):
    class _S:
        headers = {}

        def get(self, url, timeout=None, **kwargs):
            if "api.streamable.com" in url:
                return _Resp(status=500)
            return _Resp(text='<meta property="og:video" content="https://cdn-cf-east.streamable.com/video/mp4/r4pb5.mp4">')

    monkeypatch.setattr(ls, "_session", lambda: _S())
    out = ls.resolve_streamable("https://streamable.com/r4pb5")
    assert out["engine_profile"] == "streamable-api+og-video"
    assert out["video_candidates"][0].startswith("https://cdn-cf-east.streamable.com/video/mp4/")
