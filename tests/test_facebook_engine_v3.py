"""Facebook engine v2 — regressions for what was weak on 2026-12-12.

Two concrete failures were reproduced on a live public video:
  * every Facebook video was downloaded through yt-dlp's page merge, because the
    engine assumed every CDN stream is video-only DASH - while the
    browser_native_hd_url stream was in fact a complete progressive 720p file
    with AAC audio, downloadable in one request;
  * a dead video id produced reason "extractor_outdated_or_unavailable", which
    is not what happened, and the bot had no quality options at all.
"""
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.facebook_scraper as fb


WATCH = "https://www.facebook.com/watch/?v=10153231379946729"
VID = "10153231379946729"


# --- mp4 inspection --------------------------------------------------------

def _box(typ: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + typ + payload


def _tkhd(width: int, height: int) -> bytes:
    payload = bytearray(84)
    payload[0] = 0  # version 0
    off = 76
    payload[off:off + 4] = (width << 16).to_bytes(4, "big")
    payload[off + 4:off + 8] = (height << 16).to_bytes(4, "big")
    return _box(b"tkhd", bytes(payload))


def _hdlr(kind: bytes) -> bytes:
    return _box(b"hdlr", bytes(8) + kind + bytes(12))


def _trak(width: int, height: int, audio: bool) -> bytes:
    mdia = _box(b"mdia", _hdlr(b"soun" if audio else b"vide"))
    return _box(b"trak", _tkhd(width, height) + mdia)


def _mp4(width: int, height: int, audio: bool) -> bytes:
    return _box(b"ftyp", b"isom" + bytes(4)) + _box(b"moov", _trak(width, height, audio))


def test_probe_reads_real_resolution_and_audio_track() -> None:
    w, h, audio = fb._inspect_moov(_mp4(1280, 720, True))
    assert (w, h, audio) == (1280, 720, True)


def test_video_only_stream_is_detected_as_silent() -> None:
    w, h, audio = fb._inspect_moov(_mp4(640, 360, False))
    assert (w, h, audio) == (640, 360, False)


def test_moov_at_the_end_is_probed_from_the_tail() -> None:
    calls = []

    class Resp:
        status_code = 206
        headers = {"Content-Range": "bytes 0-1/9000000"}

        def __init__(self, body):
            self.content = body

    def fake_get(url, headers=None, timeout=20):
        calls.append(headers.get("Range"))
        if len(calls) == 1:
            return Resp(_box(b"ftyp", b"isom" + bytes(4)))  # head: no moov
        return Resp(_mp4(1080, 1920, True))

    with patch.object(fb, "_http_get", side_effect=fake_get):
        info = fb.probe_mp4("https://cdn.example/v.mp4")
    assert info["ok"] is True
    assert (info["width"], info["height"], info["has_audio"]) == (1080, 1920, True)
    assert info["size"] == 9000000
    assert any(r and r.startswith("bytes=-") for r in calls)


# --- renditions -----------------------------------------------------------

def test_renditions_are_ranked_by_measured_resolution_and_bitrate() -> None:
    sizes = {"https://cdn.example/hd.mp4": 5_400_000, "https://cdn.example/sd.mp4": 1_180_000}
    dims = {"https://cdn.example/hd.mp4": (1280, 720, True),
            "https://cdn.example/sd.mp4": (400, 224, True)}

    def fake_probe(url, timeout=12):
        w, h, a = dims[url]
        return {"ok": True, "width": w, "height": h, "has_audio": a, "size": sizes[url]}

    with patch.object(fb, "probe_mp4", side_effect=fake_probe):
        renditions = fb._renditions_from_candidates(
            [("hd", "https://cdn.example/hd.mp4"), ("sd", "https://cdn.example/sd.mp4")], duration=74)
    assert [r["height"] for r in renditions] == [720, 224]
    assert renditions[0]["bitrate"] == int(5_400_000 * 8 / 74)
    labels = [q["label"] for q in fb._qualities_from_renditions(renditions)]
    assert labels == ["720p", "224p", "best"]


# --- page provider --------------------------------------------------------

PAGE = ('''
<html><head><title>Big game</title><meta property="og:image" content="https://cdn.example/t.jpg"></head>
<body><div id="content">''' + ("<!-- padding so the page passes the minimum-length check -->" * 10) + '''</div>
<script>{"browser_native_hd_url":"https://cdn.example/hd.mp4",
"browser_native_sd_url":"https://cdn.example/sd.mp4","playable_duration_in_ms":74000}</script>
</body></html>
''')


def test_page_provider_marks_a_progressive_stream_as_directly_downloadable() -> None:
    class Resp:
        status_code = 200
        text = PAGE
        url = WATCH

    with patch.object(fb, "_http_get", return_value=Resp()), \
         patch.object(fb, "probe_mp4",
                      side_effect=lambda u, timeout=12: {"ok": True, "width": 1280, "height": 720,
                                                         "has_audio": True, "size": 5_400_000}):
        result = fb._from_html(WATCH)
    assert result["direct_has_audio"] is True
    assert result["prefer_page_download"] is False
    assert result["play_url"] == "https://cdn.example/hd.mp4"
    assert result["height"] == 720
    # both candidates probed to the same resolution, so the menu dedupes
    assert [q["label"] for q in result["qualities"]] == ["720p", "best"]


def test_page_provider_still_defers_to_the_page_merge_for_silent_streams() -> None:
    class Resp:
        status_code = 200
        text = PAGE
        url = WATCH

    with patch.object(fb, "_http_get", return_value=Resp()), \
         patch.object(fb, "probe_mp4",
                      side_effect=lambda u, timeout=12: {"ok": True, "width": 1280, "height": 720,
                                                         "has_audio": False, "size": 5_400_000}):
        result = fb._from_html(WATCH)
    assert result["direct_has_audio"] is False
    assert result["prefer_page_download"] is True


# --- embed provider -------------------------------------------------------

def test_embed_provider_reads_the_public_player() -> None:
    class Resp:
        status_code = 200
        text = PAGE

    with patch.object(fb, "_http_get", return_value=Resp()), \
         patch.object(fb, "probe_mp4",
                      side_effect=lambda u, timeout=12: {"ok": True, "width": 1280, "height": 720,
                                                         "has_audio": True, "size": 5_400_000}):
        result = fb._from_embed(WATCH)
    assert result["source"] == "embed"
    assert result["play_url"] == "https://cdn.example/hd.mp4"


# --- link forms -----------------------------------------------------------

def test_every_link_form_normalises_to_the_video_id() -> None:
    forms = [
        WATCH,
        "https://www.facebook.com/reel/10153231379946729",
        "https://www.facebook.com/somepage/videos/10153231379946729/",
        "https://m.facebook.com/watch/?v=10153231379946729",
        "https://mbasic.facebook.com/watch/?v=10153231379946729",
        "https://www.facebook.com/watch/?v=10153231379946729&fbclid=abc&mibextid=xyz",
        "https://www.facebook.com/facebook/videos/10153231379946729/",
    ]
    for form in forms:
        assert fb.extract_video_id(form) == VID, form
        assert fb.normalize_facebook_url(form)


# --- truthful failures ----------------------------------------------------

def test_failure_codes_are_honest() -> None:
    assert fb._fb_reason("extractor_outdated_or_unavailable", "", WATCH) == fb.FB_NOT_FOUND
    assert fb._fb_reason("unavailable", "", WATCH) == fb.FB_REMOVED
    assert fb._fb_reason("rate_limited", "", WATCH) == fb.FB_RATE_LIMITED
    assert fb._fb_reason("checkpoint", "", WATCH) == fb.FB_CHECKPOINT
    assert fb._fb_reason("geo_blocked", "", WATCH) == fb.FB_REGION
    assert fb._fb_reason("login_required_or_private", "", WATCH) == fb.FB_LOGIN_REQUIRED
    assert fb._fb_reason("unknown", "You must log in to continue.", WATCH) == fb.FB_LOGIN_REQUIRED
    assert fb._fb_reason("unknown", "This content isn't available right now", WATCH) == fb.FB_REMOVED
    assert fb._fb_reason("unknown", "", "https://www.facebook.com/") == fb.FB_NOT_A_POST


def test_unresolvable_video_returns_a_reason_instead_of_none() -> None:
    class Resp:
        status_code = 200
        text = "This content isn't available right now"

    with patch.object(fb, "_from_html", return_value=None), \
         patch.object(fb, "_from_embed", return_value=None), \
         patch.object(fb, "_from_ytdlp", return_value={"error_reason": "extractor_outdated_or_unavailable"}), \
         patch.object(fb, "_http_get", return_value=Resp()):
        result = fb.scrape_facebook(WATCH)
    assert result is not None
    assert result["user_message_key"] == "fb_not_found"
    assert result["reason_code"] == fb.FB_NOT_FOUND
    assert result["downloadable"] is False


def test_login_wall_is_reported_as_login_required() -> None:
    class Resp:
        status_code = 200
        text = "You must log in to continue."

    with patch.object(fb, "_from_html", return_value=None), \
         patch.object(fb, "_from_embed", return_value=None), \
         patch.object(fb, "_from_ytdlp", return_value=None), \
         patch.object(fb, "_http_get", return_value=Resp()):
        result = fb.scrape_facebook(WATCH)
    assert result["reason_code"] == fb.FB_LOGIN_REQUIRED
    assert result["requires_login"] is True
