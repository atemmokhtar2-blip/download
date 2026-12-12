"""TED engine v3 — a measured ladder from TED's own HLS master.

Measured 2026-12-12: a talk page carries the signed hls.ted.com master
(…/project_masters/<id>/manifest.m3u8?intro_master_id=…). The old path ran on the
generic og:video mining, which did find the manifest but exposed one unlabelled
"best" row, so the user never saw the heights TED actually publishes.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls
from services.engines.direct import TedEngine


TALK_URL = "https://www.ted.com/talks/bill_gates_the_next_outbreak_we_re_not_ready"
MANIFEST = "https://hls.ted.com/project_masters/11314/manifest.m3u8?intro_master_id=9294"

PAGE = (
    '<meta property="og:title" content="The next outbreak? We&#x27;re not ready">'
    '<meta property="og:image" content="https://pi.tedcdn.com/thumb.jpg">'
    '<meta property="og:site_name" content="TED">'
    '{"hls":"' + MANIFEST + '"}'
)

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=4154000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
https://hls.ted.com/project_masters/11314/variant_1080.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2709000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"
https://hls.ted.com/project_masters/11314/variant_720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1091000,RESOLUTION=854x480,CODECS="avc1.4d401f,mp4a.40.2"
https://hls.ted.com/project_masters/11314/variant_480.m3u8
"""


class _Resp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text


class _Session:
    def __init__(self, master):
        self.headers = {}
        self._master = master

    def get(self, url, headers=None, timeout=None, **kwargs):
        return _Resp(text=self._master)


def test_master_becomes_a_measured_ladder(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: (PAGE, url))
    monkeypatch.setattr(ls, "_session", lambda: _Session(MASTER))
    out = ls.resolve_ted(TALK_URL)
    assert out["engine_profile"] == "ted-hls-master+measured"
    assert [q["label"] for q in out["qualities"]] == ["1080p", "720p", "480p"]
    assert out["qualities"][0]["bitrate_kbps"] == 4154
    assert out["video_candidates"][0].endswith("variant_1080.m3u8")
    assert out["video_candidates"][-1] == MANIFEST
    assert out["title"] == "The next outbreak? We're not ready"
    assert out["media_id"] == "11314"


def test_page_without_a_master_is_left_to_the_generic_path(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("<html>no master</html>", url))
    assert ls.resolve_ted(TALK_URL) is None


def test_non_ted_url_is_ignored():
    assert ls.resolve_ted("https://example.com/talks/x") is None


def test_engine_is_wired_to_the_resolver():
    assert TedEngine.resolver_name == "resolve_ted"
    assert "ted.com" in TedEngine.domains
