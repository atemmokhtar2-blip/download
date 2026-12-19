"""Fixes from the engine audit: honest size before download, 9GAG, ok.ru."""
import sys
from types import SimpleNamespace

sys.path.insert(0, ".")

from services import downloader
from services import light_scrapers


class _Resp:
    def __init__(self, headers):
        self.headers = headers

    def close(self):
        pass


def test_measure_media_size_reads_content_range(monkeypatch):
    monkeypatch.setattr(
        downloader.tls, "get",
        lambda *a, **k: _Resp({"Content-Range": "bytes 0-0/1543891"}),
    )
    assert downloader.measure_media_size("https://cdn.example/x.mp4") == 1543891


def test_measure_media_size_falls_back_to_content_length(monkeypatch):
    monkeypatch.setattr(
        downloader.tls, "get", lambda *a, **k: _Resp({"Content-Length": "2048"})
    )
    assert downloader.measure_media_size("https://cdn.example/x.mp4") == 2048


def test_measure_media_size_is_silent_when_the_cdn_refuses(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("403")

    monkeypatch.setattr(downloader.tls, "get", boom)
    assert downloader.measure_media_size("https://cdn.example/x.mp4") == 0


def test_annotate_media_size_stamps_info_and_every_quality(monkeypatch):
    monkeypatch.setattr(downloader, "measure_media_size", lambda *a, **k: 1543891)
    info = {
        "url": "https://www.tiktok.com/@a/video/1",
        "play_url": "https://cdn.example/x.mp4",
        "qualities": [{"label": "1080p", "format_id": "best"},
                      {"label": "720p", "format_id": "best"}],
    }
    out = downloader.annotate_media_size(info)
    assert out["filesize"] == 1543891
    assert out["measured"] is True
    assert all(q["filesize"] == 1543891 for q in out["qualities"])
    assert all(q.get("filesize_text") for q in out["qualities"])


def test_annotate_media_size_leaves_info_alone_without_a_size(monkeypatch):
    monkeypatch.setattr(downloader, "measure_media_size", lambda *a, **k: 0)
    info = {"play_url": "https://cdn.example/x.mp4", "qualities": [{"label": "720p"}]}
    out = downloader.annotate_media_size(info)
    assert "filesize" not in out
    assert "filesize" not in out["qualities"][0]


def test_ninegag_content_url_inside_inline_json_is_found():
    """9GAG's player state carries the CDN url as an escaped JSON string."""
    html = (
        '<html><script type="application/ld+json">'
        '{"@type":"VideoObject","contentUrl":'
        '"https:\\/\\/img-9gag-fun.9cache.com\\/photo\\/ae5Ag7B_460sv.mp4"}'
        "</script></html>"
    )
    candidates = light_scrapers._collect_video_candidates(html)
    assert any("ae5Ag7B_460sv.mp4" in url for url in candidates), candidates


def test_ok_flashvars_merge_pulls_the_rendition_ladder():
    options = {
        "playerId": "x",
        "flashvars": (
            '{"metadata": {"movie": {"title": "Ghost", "poster": "https://p/x.jpg"},'
            ' "videos": [{"name": "full", "url": "https://vd1/1080"},'
            '             {"name": "sd", "url": "https://vd1/480"}],'
            ' "hlsManifestUrl": "https://vd1/master.m3u8"}}'
        ),
    }
    merged = light_scrapers._ok_merge_flashvars(options)
    assert [v["url"] for v in merged["videos"]] == ["https://vd1/1080", "https://vd1/480"]
    assert merged["title"] == "Ghost"
    assert merged["thumbnailUrl"] == "https://p/x.jpg"
    assert merged["hlsManifestUrl"] == "https://vd1/master.m3u8"


def test_ok_flashvars_merge_is_safe_without_flashvars():
    assert light_scrapers._ok_merge_flashvars({"playerId": "x"}) == {"playerId": "x"}


def test_measure_media_size_never_reports_a_playlist_length(monkeypatch):
    """An .m3u8 answers with the playlist's own size, not the video's."""
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return _Resp({"Content-Length": "508"})

    monkeypatch.setattr(downloader.tls, "get", fake_get)
    assert downloader.measure_media_size("https://cdn.example/master.m3u8?token=1") == 0
    assert calls == []   # no request is made at all


def test_annotate_skips_multi_rendition_resolvers(monkeypatch):
    """One probe cannot speak for six renditions: no size instead of a wrong one."""
    monkeypatch.setattr(downloader, "measure_media_size", lambda *a, **k: 3_200_000_000)
    info = {
        "play_url": "https://cdn.example/1080.mp4",
        "video_candidates": ["https://cdn.example/1080.mp4", "https://cdn.example/144.mp4"],
        "qualities": [{"label": "1080p"}, {"label": "144p"}],
    }
    out = downloader.annotate_media_size(info)
    assert "filesize" not in out
    assert all("filesize" not in q for q in out["qualities"])
