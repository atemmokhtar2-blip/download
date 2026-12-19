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


def test_tiktok_rendition_picker_honours_the_pressed_quality():
    from services.engines.major import _pick_tiktok_rendition

    renditions = [
        {"height": 1920, "width": 1080, "url": "https://cdn/1080.mp4"},
        {"height": 1280, "width": 720, "url": "https://cdn/720.mp4"},
        {"height": 1024, "width": 576, "url": "https://cdn/576.mp4"},
    ]
    assert _pick_tiktok_rendition(renditions, "1080p") == "https://cdn/1080.mp4"
    assert _pick_tiktok_rendition(renditions, "720p") == "https://cdn/720.mp4"
    assert _pick_tiktok_rendition(renditions, "576p") == "https://cdn/576.mp4"
    assert _pick_tiktok_rendition(renditions, "best") == "https://cdn/1080.mp4"
    # a bucket label with no exact match takes the closest rendition below it
    assert _pick_tiktok_rendition(renditions, "540p") == "https://cdn/576.mp4"


def test_annotate_measures_each_rendition_separately(monkeypatch):
    sizes = {
        "https://cdn/1080.mp4": 3_000_000,
        "https://cdn/720.mp4": 1_500_000,
        "https://cdn/576.mp4": 800_000,
    }
    monkeypatch.setattr(downloader, "measure_media_size", lambda url, **k: sizes.get(url, 0))
    info = {
        "play_url": "https://cdn/1080.mp4",
        "qualities": [
            {"label": "1080p", "play_url": "https://cdn/1080.mp4"},
            {"label": "720p", "play_url": "https://cdn/720.mp4"},
            {"label": "576p", "play_url": "https://cdn/576.mp4"},
        ],
    }
    out = downloader.annotate_media_size(info)
    got = [(q["label"], q["filesize"]) for q in out["qualities"]]
    assert got == [("1080p", 3_000_000), ("720p", 1_500_000), ("576p", 800_000)], got


def test_quality_gate_keeps_the_per_rendition_url():
    """The gate must not drop the url each rendition is measured from."""
    rows = downloader.normalize_qualities([
        {"label": "1080p", "format_id": "best", "play_url": "https://cdn/1080.mp4"},
        {"label": "720p", "format_id": "best", "play_url": "https://cdn/720.mp4"},
    ])
    assert {r.get("play_url") for r in rows} == {"https://cdn/1080.mp4", "https://cdn/720.mp4"}


def test_annotate_skips_rows_without_their_own_url(monkeypatch):
    monkeypatch.setattr(
        downloader, "measure_media_size",
        lambda url, **k: {"https://cdn/1080.mp4": 3_000_000, "https://cdn/576.mp4": 800_000}.get(url, 0),
    )
    info = {
        "play_url": "https://cdn/1080.mp4",
        "qualities": [
            {"label": "1080p", "play_url": "https://cdn/1080.mp4"},
            {"label": "576p", "play_url": "https://cdn/576.mp4"},
            {"label": "best"},
        ],
    }
    out = downloader.annotate_media_size(info)
    got = {q["label"]: q.get("filesize") for q in out["qualities"]}
    assert got == {"1080p": 3_000_000, "576p": 800_000, "best": None}, got


def test_tiktok_resolution_is_reused_between_analyze_and_download():
    """TikTok costs 5-8 s per resolution; the second one was pure waste."""
    from services.engines.major import _tiktok_cache_get, _tiktok_cache_put

    url = "https://www.tiktok.com/@x/video/1"
    meta = {"play_url": "https://cdn/x.mp4", "renditions": [{"height": 720, "url": "https://cdn/x.mp4"}]}
    _tiktok_cache_put(url, meta)
    assert _tiktok_cache_get(url) is meta
    assert _tiktok_cache_get("https://www.tiktok.com/@x/video/2") is None


def test_tiktok_cache_ignores_an_empty_resolution():
    from services.engines.major import _tiktok_cache_get, _tiktok_cache_put

    url = "https://www.tiktok.com/@x/video/3"
    _tiktok_cache_put(url, {"error_reason": "x"})
    assert _tiktok_cache_get(url) is None


def test_pinterest_analyze_measures_the_pin_size(monkeypatch):
    import asyncio

    from services import downloader
    from services.engines import major
    from services import pinterest_scraper

    monkeypatch.setattr(
        pinterest_scraper, "scrape_pinterest",
        lambda url: {"play_url": "https://cdn/pin.mp4", "media_type": "video", "qualities": []},
    )
    monkeypatch.setattr(downloader, "measure_media_size", lambda *a, **k: 18_403_864)

    info = asyncio.run(major.PinterestEngine().analyze("https://www.pinterest.com/pin/1/"))
    assert info["filesize"] == 18_403_864
    assert info["filesize_text"]
