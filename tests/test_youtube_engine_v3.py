"""YouTube engine v3 — regressions for what was broken on 2026-12-12.

Reproduced on live links before the rebuild:

  * ``https://www.youtube.com/watch?v=dQw4w9WgXcQ`` returned ONE quality row,
    "360p", with ``height=None`` and no size, while the same yt-dlp build
    listed 144p..2160p. The analysis ladder hard-coded fourteen forced
    ``player_client`` profiles; every one of them now returns storyboards only
    (``sb0..sb3``, mhtml), so the ladder exhausted itself and lost the real
    format list.
  * ``https://www.youtube.com/shorts/pFWvGjPg9Us`` spent 21.7s and answered
    ``login_or_age_or_private_required`` when the truth was YouTube's
    "Sign in to confirm you're not a bot" wall. That message tells the user to
    log in, which is wrong and unactionable.
  * A dead video id produced ``youtube_extract_failed``, which is not in
    ``_friendly_error``'s map, so the user saw the generic "analysis failed".
  * ``DownloadImpossibleError(bot_check=True)`` raised TypeError because the
    constructor only accepted ``empty_file``, so a real bot check during
    download surfaced as an unrelated crash.
"""
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import services.youtube_scraper as yt
from services.downloader import DownloadImpossibleError, normalize_qualities


WATCH = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
SHORTS = "https://www.youtube.com/shorts/pFWvGjPg9Us"
PLAYLIST = "https://www.youtube.com/playlist?list=PLoSWVnSA9vG9qV0CVCpg5WwEy3LiP7udY"


def _fmt(fid, height, *, size=0, tbr=0, ext="mp4", vcodec="avc1", acodec="none", proto="https", fps=30):
    return {
        "format_id": fid,
        "height": height,
        "width": int(height * 16 / 9) if height else 0,
        "filesize": size or None,
        "filesize_approx": None,
        "tbr": tbr,
        "ext": ext,
        "vcodec": vcodec,
        "acodec": acodec,
        "protocol": proto,
        "fps": fps,
    }


def _info(*formats, duration=213, live=False, url=None):
    data = {
        "id": "dQw4w9WgXcQ",
        "title": "Rick Astley - Never Gonna Give You Up",
        "uploader": "Rick Astley",
        "duration": duration,
        "formats": list(formats),
        "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hq.jpg",
        "webpage_url": WATCH,
    }
    if live:
        data["is_live"] = True
        data["live_status"] = "is_live"
    if url:
        data["url"] = url
    return data


# --- the ladder ------------------------------------------------------------

def test_bot_check_is_terminal_and_does_not_walk_the_ladder(monkeypatch):
    """A bot check is client-independent: one attempt, truthful code, fast."""
    calls = []

    def fake_extract(url, clients, flat=False):
        calls.append(list(clients))
        raise RuntimeError("ERROR: [youtube] pFWvGjPg9Us: Sign in to confirm you're not a bot.")

    monkeypatch.setattr(yt, "_extract_once", fake_extract)
    started = time.monotonic()
    result = yt.scrape_youtube(SHORTS)
    elapsed = time.monotonic() - started

    assert len(calls) == 1, "the ladder must stop on the first bot check"
    assert result["error_reason"] == yt.YT_BOT_CHECK
    assert result["user_message_key"] == yt.YT_BOT_CHECK
    assert result["qualities"] == []
    assert elapsed < 2.0


def test_removed_video_is_classified_and_terminal(monkeypatch):
    calls = []

    def fake_extract(url, clients, flat=False):
        calls.append(clients)
        raise RuntimeError("ERROR: [youtube] aaaaaaaaaaa: This video is unavailable")

    monkeypatch.setattr(yt, "_extract_once", fake_extract)
    result = yt.scrape_youtube("https://www.youtube.com/watch?v=aaaaaaaaaaa")

    assert len(calls) == 1
    assert result["error_reason"] == yt.YT_REMOVED


def test_private_video_maps_to_login_required(monkeypatch):
    def fake_extract(url, clients, flat=False):
        raise RuntimeError("ERROR: [youtube] x: Private video. Sign in if you've been granted access")

    monkeypatch.setattr(yt, "_extract_once", fake_extract)
    result = yt.scrape_youtube(WATCH)
    assert result["error_reason"] == yt.YT_LOGIN_REQUIRED


def test_ladder_falls_through_a_dead_profile_and_still_answers(monkeypatch):
    """The fallback must answer even when the first (default) surface is dead."""
    seen = []

    def fake_extract(url, clients, flat=False):
        seen.append(list(clients))
        if not clients:  # the "default" profile fails
            raise RuntimeError("ERROR: Requested format is not available")
        return _info(_fmt("137", 1080, size=40_000_000, tbr=1500))

    monkeypatch.setattr(yt, "_extract_once", fake_extract)
    result = yt.scrape_youtube(WATCH)

    assert len(seen) >= 2, "the ladder must advance past the dead profile"
    assert not result.get("error_reason")
    assert [q["label"] for q in result["qualities"]] == ["1080p"]


def test_storyboard_only_profile_is_not_accepted(monkeypatch):
    """A profile that returns storyboards only must not be treated as success."""
    calls = []

    def fake_extract(url, clients, flat=False):
        calls.append(clients)
        if len(calls) == 1:
            return _info(
                _fmt("sb0", 180, vcodec="none", acodec="none", proto="mhtml", ext="mhtml"),
                _fmt("sb1", 90, vcodec="none", acodec="none", proto="mhtml", ext="mhtml"),
            )
        return _info(_fmt("18", 360, size=9_000_000, acodec="mp4a", tbr=400))

    monkeypatch.setattr(yt, "_extract_once", fake_extract)
    result = yt.scrape_youtube(WATCH)

    assert len(calls) == 2
    assert [q["label"] for q in result["qualities"]] == ["360p"]


# --- measured quality ------------------------------------------------------

def test_quality_is_measured_from_real_sizes():
    info = _info(
        _fmt("133", 240, size=4_000_000, tbr=160),
        _fmt("134", 360, size=8_000_000, tbr=320),
        _fmt("137", 1080, size=80_000_000, tbr=3000),
        _fmt("140", 0, size=3_400_000, acodec="mp4a", vcodec="none", tbr=129, ext="m4a"),
        duration=213,
    )
    qualities, audio = yt._build_qualities(info["formats"], info["duration"])

    assert [q["label"] for q in qualities] == ["240p", "360p", "1080p"]
    assert qualities[-1]["filesize"] == 80_000_000
    assert qualities[-1]["measured"] is True
    # 80 MB over 213s ≈ 3005 kbps
    assert 2900 <= qualities[-1]["bitrate_kbps"] <= 3100
    assert all(q["height"] in (240, 360, 1080) for q in qualities)
    assert all(q["has_audio"] for q in qualities), "delivery merges bestaudio"
    assert audio and audio[0]["abr"] == 129


def test_no_fake_best_row_is_ever_invented():
    """Video-only rows still yield a real ladder, never a bare 'Best' label."""
    info = _info(_fmt("137", 1080, size=10_000_000, tbr=900))
    qualities, _audio = yt._build_qualities(info["formats"], 60)
    assert [q["label"] for q in qualities] == ["1080p"]
    assert "Best" not in [q["label"] for q in qualities]


def test_measured_fields_survive_the_quality_gate():
    """normalize_qualities must not throw away the measurements."""
    raw = [{
        "label": "1080p",
        "height": 1080,
        "format_id": "bestvideo[height<=1080]+bestaudio",
        "filesize": 80_911_999,
        "bitrate_kbps": 3005,
        "measured": True,
        "has_audio": True,
        "tier": "Full HD",
    }]
    gated = normalize_qualities(raw)
    assert len(gated) == 1
    assert gated[0]["label"] == "1080p"
    assert gated[0]["filesize"] == 80_911_999
    assert gated[0]["bitrate_kbps"] == 3005
    assert gated[0]["measured"] is True
    assert gated[0]["filesize_text"]


def test_fake_labels_are_still_dropped_by_the_gate():
    gated = normalize_qualities([{"label": "Best", "format_id": "best"}, {"label": "HD", "format_id": "best"}])
    assert gated == []


# --- shapes ----------------------------------------------------------------

def test_audio_ladder_is_ranked_by_bitrate():
    info = _info(
        _fmt("139", 0, size=1_000_000, acodec="mp4a", vcodec="none", tbr=48, ext="m4a"),
        _fmt("140", 0, size=3_400_000, acodec="mp4a", vcodec="none", tbr=129, ext="m4a"),
        _fmt("251", 0, size=3_600_000, acodec="opus", vcodec="none", tbr=135, ext="webm"),
        duration=213,
    )
    _q, audio = yt._build_qualities(info["formats"], info["duration"])
    assert [a["abr"] for a in audio] == [135, 129, 48]


def test_live_stream_gets_a_live_quality(monkeypatch):
    def fake_extract(url, clients, flat=False):
        return _info(_fmt("sb0", 180, vcodec="none", acodec="none", proto="mhtml"), live=True,
                     url="https://manifest.googlevideo.com/api/manifest/hls_variant/x/index.m3u8")

    monkeypatch.setattr(yt, "_extract_once", fake_extract)
    result = yt.scrape_youtube("https://www.youtube.com/@SkyNews/live")

    assert result["content_kind"] == "live"
    assert result["qualities"][0]["label"] == "Live"
    assert "m3u8" in (result.get("play_url") or "")


def test_playlist_reports_entries_and_resolves_the_first_video(monkeypatch):
    def fake_extract(url, clients, flat=False):
        if flat:
            return {"_type": "playlist", "title": "New Uploads", "entries": [
                {"id": "abc12345678", "title": "First", "url": "https://www.youtube.com/watch?v=abc12345678"},
                {"id": "def12345678", "title": "Second", "url": "https://www.youtube.com/watch?v=def12345678"},
            ]}
        return _info(_fmt("18", 360, size=9_000_000, acodec="mp4a", tbr=400), duration=100)

    monkeypatch.setattr(yt, "_extract_once", fake_extract)
    result = yt.scrape_youtube(PLAYLIST)

    assert result["content_kind"] == "playlist"
    assert result["playlist_count"] == 2
    assert result["playlist_entries"][0]["id"] == "abc12345678"
    assert [q["label"] for q in result["qualities"]] == ["360p"]


def test_non_youtube_url_is_not_claimed():
    assert yt.scrape_youtube("https://vimeo.com/76979871") is None


# --- error plumbing --------------------------------------------------------

def test_download_impossible_error_accepts_bot_check_flag():
    """The downloader passes bot_check/format_exhausted; it must not TypeError."""
    err = DownloadImpossibleError("blocked", bot_check=True)
    assert getattr(err, "bot_check", False) is True
    assert err.empty_file is False

    err2 = DownloadImpossibleError("no format", format_exhausted=True)
    assert getattr(err2, "format_exhausted", False) is True


def test_friendly_error_maps_every_youtube_code():
    from handlers.download import _friendly_error

    for code in (
        yt.YT_BOT_CHECK, yt.YT_LOGIN_REQUIRED, yt.YT_REMOVED, yt.YT_REGION,
        yt.YT_UNAVAILABLE, yt.YT_TOO_LARGE, yt.YT_EXTRACT_FAILED, yt.YT_NOT_A_POST,
    ):
        for lang in ("ar", "en"):
            text = _friendly_error(lang, {"error_reason": code})
            assert text and text != code, f"{code} has no {lang} copy"
            assert text != _friendly_error(lang, {"error_reason": "totally_unknown_code"})


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
