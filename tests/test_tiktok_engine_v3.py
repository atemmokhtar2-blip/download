"""TikTok engine v3 — regression tests for the failures found in the v2 engine.

Every test here maps to a concrete failure observed against live TikTok links
on 2026-12-12, or to a code path that was dead in production.
"""
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.tiktok_scraper as tk


VIDEO_URL = "https://www.tiktok.com/@nflonfox/video/7716353156585622798"
PHOTO_URL = "https://www.tiktok.com/@tiktok/photo/7701866987609197837"


# --- URL forms -------------------------------------------------------------

def test_extracts_id_from_every_link_shape() -> None:
    shapes = [
        VIDEO_URL,
        VIDEO_URL + "?is_from_webapp=1&sender_device=pc&_r=1",
        "https://m.tiktok.com/v/7716353156585622798.html",
        "https://www.tiktok.com/embed/v2/7716353156585622798",
        "https://www.tiktok.com/@nflonfox/video/7716353156585622798?item_id=7716353156585622798",
    ]
    for shape in shapes:
        assert tk.extract_video_id(shape) == "7716353156585622798", shape


def test_photo_post_id_is_extracted() -> None:
    assert tk.extract_video_id(PHOTO_URL) == "7701866987609197837"
    assert tk.is_photo_post_url(PHOTO_URL) is True
    assert tk.is_photo_post_url(VIDEO_URL) is False


def test_short_link_is_recognised_and_not_mistaken_for_canonical() -> None:
    assert tk.is_short_link("https://vm.tiktok.com/ZMRxd5VLN/") is True
    assert tk.is_short_link("https://vt.tiktok.com/ZSabc/") is True
    assert tk.is_short_link(VIDEO_URL) is False


def test_canonical_url_drops_tracking_and_normalises_host() -> None:
    assert tk.canonical_post_url(
        "http://WWW.TIKTOK.COM/@nflonfox/video/7716353156585622798?lang=en&_r=1"
    ) == VIDEO_URL


def test_expired_short_link_is_classified_not_left_generic() -> None:
    # A dead vm.tiktok.com link redirects to the TikTok homepage with no post id.
    with patch.object(tk, "_safe_get", return_value=None):
        payload = tk.resolve_tiktok_ex("https://vm.tiktok.com/ZMRxd5VLN/")
    assert payload["ok"] is False
    assert payload["reason"] == tk.R_EXPIRED_LINK
    assert tk.scrape_tiktok("https://vm.tiktok.com/ZMRxd5VLN/")["user_message_key"] == "tiktok_expired_link"


# --- Resolution ------------------------------------------------------------

def _stub(url, *, play="https://cdn.example/v.mp4", images=None, height=0, title="cap"):
    return {
        "title": title, "uploader": "NFLonFOX", "handle": "nflonfox",
        "duration": 10, "thumbnail": "https://cdn.example/t.jpg",
        "play_url": play, "images": images or [], "height": height,
        "source": "tikwm", "webpage_url": url, "media_type": "video",
    }


def test_resolve_is_cached_so_analyze_and_download_do_not_resolve_twice() -> None:
    tk.clear_cache()
    calls = []

    def provider(url):
        calls.append(url)
        return _stub(url)

    with patch.object(tk, "PROVIDERS", [("stub", provider)]), \
         patch.object(tk, "PROVIDERS", [("stub", provider)]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)), \
         patch.object(tk, "_probe_media_url", return_value=(True, 2_000_000, "video/mp4")), \
         patch.object(tk, "probe_mp4_dimensions", return_value=(1080, 1920)):
        first = tk.resolve_tiktok(VIDEO_URL)
        second = tk.resolve_tiktok(VIDEO_URL)
    assert first and second
    assert len(calls) == 1, calls


def test_resolution_is_read_from_the_stream_when_providers_omit_it() -> None:
    tk.clear_cache()
    with patch.object(tk, "PROVIDERS", [("stub", lambda u: _stub(u))]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)), \
         patch.object(tk, "_probe_media_url", return_value=(True, 2_000_000, "video/mp4")), \
         patch.object(tk, "probe_mp4_dimensions", return_value=(720, 1280)):
        data = tk.scrape_tiktok(VIDEO_URL)
    assert data["height"] == 1280
    assert [q["label"] for q in data["qualities"]] == ["720p", "best"]


def test_no_watermark_stream_outranks_the_watermarked_one() -> None:
    watermarked = _stub(VIDEO_URL, play="https://cdn.example/playwm/v.mp4")
    clean = _stub(VIDEO_URL, play="https://cdn.example/video/tos/v.mp4")
    with patch.object(tk, "_probe_media_url", return_value=(True, 2_000_000, "video/mp4")):
        assert tk._score_result(clean) > tk._score_result(watermarked)


def test_watermarked_stream_is_kept_as_a_fallback_candidate() -> None:
    clean = _stub(VIDEO_URL, play="https://cdn.example/video/tos/v.mp4")
    clean["alternate_play_urls"] = ["https://cdn.example/playwm/v.mp4"]
    with patch.object(tk, "_probe_media_url", return_value=(True, 2_000_000, "video/mp4")):
        score = tk._score_result(clean)
    cands = tk._build_download_candidates([(score, "tikwm", clean)])
    urls = [c["play_url"] for c in cands]
    assert urls[0].endswith("/video/tos/v.mp4")
    assert "https://cdn.example/playwm/v.mp4" in urls


# --- Photo / slideshow posts ----------------------------------------------

def test_photo_post_never_reports_its_music_track_as_the_video() -> None:
    tk.clear_cache()
    photo = _stub(
        PHOTO_URL,
        play="https://v16-ies-music.tiktokcdn-us.com/sound.mp3",
        images=["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
    )
    with patch.object(tk, "PROVIDERS", [("stub", lambda u: photo)]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(PHOTO_URL, None)), \
         patch.object(tk, "_probe_media_url", return_value=(False, 0, "")):
        data = tk.scrape_tiktok(PHOTO_URL)
    assert data["media_type"] == "album"
    assert data["play_url"] is None
    assert data["qualities"] == []
    assert len(data["album_items"]) == 2
    assert data["downloadable"] is True


# --- Failure classification ----------------------------------------------

def test_each_failure_class_is_reported_truthfully() -> None:
    cases = {
        "Your IP address is blocked from accessing this post": tk.R_IP_BLOCKED,
        "This video is not available in your country": tk.R_REGION,
        "This post is age-restricted": tk.R_AGE,
        "This account is private": tk.R_PRIVATE,
        "Video currently unavailable": tk.R_REMOVED,
        "Sorry, video not found": tk.R_NOT_FOUND,
        "Url parsing is failed! Please check url.": tk.R_NOT_FOUND,
        "Invalid URL: not a post": tk.R_NOT_A_POST,
        "429 Too Many Requests": tk.R_RATE_LIMITED,
    }
    for message, expected in cases.items():
        assert tk.classify_failure([message], VIDEO_URL) == expected, message


def test_dead_post_with_a_valid_id_is_reported_as_not_found() -> None:
    # tikwm answers "Url parsing is failed" for a post that does not exist; with
    # a well-formed id that means the post is gone, not that the link is junk.
    assert tk.classify_failure(["Url parsing is failed!"], VIDEO_URL) == tk.R_NOT_FOUND


def test_unresolvable_post_returns_a_reason_the_bot_can_say() -> None:
    tk.clear_cache()
    with patch.object(tk, "PROVIDERS", [("stub", lambda u: None)]), \
         patch.object(tk, "SECONDARY_PROVIDERS", [("stub2", lambda u: None)]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)):
        tk._note_failure(VIDEO_URL, "Your IP address is blocked from accessing this post")
        data = tk.scrape_tiktok(VIDEO_URL)
    assert data["error_reason"] == tk.R_IP_BLOCKED
    assert data["user_message_key"] == "tiktok_busy"
    assert data["qualities"] == []


def test_resolve_never_blocks_past_its_deadline() -> None:
    import time as _time

    tk.clear_cache()

    def slow(_url):
        _time.sleep(5)
        return None

    start = _time.monotonic()
    with patch.object(tk, "PROVIDERS", [("slow", slow)]), \
         patch.object(tk, "SECONDARY_PROVIDERS", []), \
         patch.object(tk, "RESOLVE_DEADLINE", 0.5), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)):
        payload = tk.resolve_tiktok_ex(VIDEO_URL)
    elapsed = _time.monotonic() - start
    assert payload["ok"] is False
    assert elapsed < 3, elapsed


# --- Downloads ------------------------------------------------------------

class _FakeResponse:
    """Stands in for a curl_cffi response: streaming, NOT a context manager."""

    status_code = 200
    headers = {"Content-Type": "video/mp4", "Content-Length": "2048"}

    def __init__(self, payload: bytes = b"\x00\x00\x00\x1cftypisom" + b"x" * 4096):
        self._payload = payload
        self.closed = False

    def iter_content(self, chunk_size=1024):
        yield self._payload

    def close(self):
        self.closed = True


def test_direct_download_works_with_a_response_that_has_no_context_manager(tmp_path) -> None:
    # curl_cffi 0.15 responses have no __enter__; the v2 code used `with response`
    # and every TikTok download silently failed.
    fake = _FakeResponse()
    with patch.object(tk, "_open_stream", return_value=fake):
        path = tk.download_tiktok_direct("https://cdn.example/v.mp4", str(tmp_path / "vid"))
    assert path and Path(path).stat().st_size > 1000
    assert fake.closed is True


def test_html_error_page_is_rejected_as_a_video(tmp_path) -> None:
    fake = _FakeResponse(b"<!DOCTYPE html><html>blocked</html>" + b"x" * 4096)
    with patch.object(tk, "_open_stream", return_value=fake), \
         patch.object(tk, "MAX_RETRIES", 0):
        path = tk.download_tiktok_direct("https://cdn.example/v.mp4", str(tmp_path / "bad"))
    assert path is None


def test_audio_download_uses_the_direct_sound_file(tmp_path) -> None:
    fake = _FakeResponse(b"ID3\x04\x00\x00" + b"a" * 4096)
    with patch.object(tk, "_open_stream", return_value=fake):
        path = tk.download_tiktok_audio_direct("https://v16-ies-music.tiktokcdn-us.com/a.mp3",
                                               str(tmp_path / "aud"))
    assert path and Path(path).exists()


# --- v3.1: measured quality, rotating identity ------------------------------

def test_renditions_come_from_measured_streams_not_labels() -> None:
    tk.clear_cache()
    video = _stub(VIDEO_URL)
    video["duration"] = 10
    video["alternate_play_urls"] = ["https://cdn.example/v720.mp4", "https://cdn.example/v576.mp4"]
    sizes = {"https://cdn.example/v.mp4": 2_000_000,
             "https://cdn.example/v720.mp4": 3_000_000,
             "https://cdn.example/v576.mp4": 1_500_000}
    dims = {"https://cdn.example/v.mp4": (1080, 1920),
            "https://cdn.example/v720.mp4": (720, 1280),
            "https://cdn.example/v576.mp4": (576, 1024)}
    with patch.object(tk, "PROVIDERS", [("stub", lambda u: video)]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)), \
         patch.object(tk, "_probe_media_url",
                      side_effect=lambda u: (True, sizes.get(u, 0), "video/mp4")), \
         patch.object(tk, "probe_mp4_dimensions",
                      side_effect=lambda u: dims.get(u, (0, 0))):
        data = tk.scrape_tiktok(VIDEO_URL)
    labels = [q["label"] for q in data["qualities"]]
    assert labels[:3] == ["1080p", "720p", "576p"], labels
    assert labels[-1] == "best"
    bitrates = {q["label"]: q["bitrate"] for q in data["qualities"] if q.get("bitrate")}
    assert bitrates["1080p"] == 1_600_000  # 2 MB over 10s, measured not guessed
    assert data["bitrate"] == 1_600_000


def test_fingerprints_are_distinct_and_rotated() -> None:
    assert len(tk.FINGERPRINTS) >= 3
    uas = {fp["ua"] for fp in tk.FINGERPRINTS}
    assert len(uas) == len(tk.FINGERPRINTS)
    for fp in tk.FINGERPRINTS:
        headers = tk.fingerprint_headers(fp)
        assert headers["User-Agent"] == fp["ua"]
        assert headers["sec-ch-ua-platform"].startswith('"')
    seen = {tk.FINGERPRINTS.index(tk.pick_fingerprint(exclude=0)) for _ in range(40)}
    assert 0 not in seen, "the excluded fingerprint must never be reused on retry"


def test_blocked_request_is_retried_with_a_different_fingerprint() -> None:
    class Resp:
        def __init__(self, code):
            self.status_code = code

    calls = []

    def fake_tls_get(url, headers=None, **kwargs):
        calls.append(headers.get("User-Agent"))
        return Resp(403 if len(calls) == 1 else 200)

    class DeadSession:
        headers = {}

        def get(self, *a, **k):
            raise RuntimeError("plain requests transport blocked")

    with patch.object(tk.tls, "get", side_effect=fake_tls_get), \
         patch.object(tk, "_session", return_value=DeadSession()):
        r = tk._safe_get("https://www.tiktok.com/api/x", timeout=5)
    assert r is not None and r.status_code == 200
    assert len(calls) == 2 and calls[0] != calls[1]


def test_caller_pinned_user_agent_is_never_rewritten() -> None:
    class Resp:
        status_code = 403

    seen = []

    def fake_tls_get(url, headers=None, **kwargs):
        seen.append(headers.get("User-Agent"))
        return Resp()

    class DeadSession:
        headers = {}

        def get(self, *a, **k):
            raise RuntimeError("plain requests transport blocked")

    with patch.object(tk.tls, "get", side_effect=fake_tls_get), \
         patch.object(tk, "_session", return_value=DeadSession()):
        tk._safe_get("https://cdn.example/v.mp4", timeout=3,
                     headers={"User-Agent": tk.MOBILE_UA})
    assert seen and all(ua == tk.MOBILE_UA for ua in seen)


# --- v3.2: optional signed tier must never be load-bearing ----------------

def test_signed_tier_is_skipped_entirely_when_not_configured(monkeypatch) -> None:
    monkeypatch.delenv("TIKTOK_SIGNED_ENDPOINT", raising=False)
    monkeypatch.delenv("TIKTOK_SIGNED_CMD", raising=False)
    assert tk.tiktok_signed.available() is False
    assert tk.tiktok_signed.fetch(VIDEO_URL) is None


def test_resolve_still_answers_when_the_signed_tier_fails(monkeypatch) -> None:
    import time as _time

    tk.clear_cache()
    monkeypatch.setenv("TIKTOK_SIGNED_ENDPOINT", "http://127.0.0.1:9/sign")

    def exploding(url, timeout=2.0):
        raise RuntimeError("signer is down")

    with patch.object(tk.tiktok_signed, "fetch", side_effect=exploding), \
         patch.object(tk, "PROVIDERS", [("stub", lambda u: _stub(u))]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)), \
         patch.object(tk, "_probe_media_url", return_value=(True, 2_000_000, "video/mp4")), \
         patch.object(tk, "probe_mp4_dimensions", return_value=(1080, 1920)):
        start = _time.monotonic()
        data = tk.scrape_tiktok(VIDEO_URL)
        elapsed = _time.monotonic() - start
    assert data["play_url"], "the ordinary ladder must still answer"
    assert elapsed < 2.5, elapsed


def test_slow_signed_tier_never_delays_the_answer(monkeypatch) -> None:
    import time as _time

    tk.clear_cache()
    monkeypatch.setenv("TIKTOK_SIGNED_ENDPOINT", "http://127.0.0.1:9/sign")

    def slow(url, timeout=2.0):
        _time.sleep(3)
        return {"desc": "too late"}

    with patch.object(tk.tiktok_signed, "fetch", side_effect=slow), \
         patch.object(tk, "PROVIDERS", [("stub", lambda u: _stub(u))]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)), \
         patch.object(tk, "_probe_media_url", return_value=(True, 2_000_000, "video/mp4")), \
         patch.object(tk, "probe_mp4_dimensions", return_value=(1080, 1920)):
        start = _time.monotonic()
        data = tk.scrape_tiktok(VIDEO_URL)
        elapsed = _time.monotonic() - start
    assert data["play_url"]
    assert elapsed < 2.5, elapsed


def test_signed_tier_result_is_used_when_it_arrives_in_time(monkeypatch) -> None:
    tk.clear_cache()
    monkeypatch.setenv("TIKTOK_SIGNED_ENDPOINT", "http://127.0.0.1:9/sign")
    item = {
        "id": "7716353156585622798",
        "desc": "signed caption",
        "author": {"nickname": "NFLonFOX", "uniqueId": "nflonfox"},
        "video": {
            "duration": 10000,
            "width": 1080,
            "height": 1920,
            "playAddr": "https://cdn.example/signed.mp4",
            "bitrateInfo": [{
                "Bitrate": 2_400_000, "Quality": "hd", "Width": 1080, "Height": 1920,
                "PlayAddr": {"UrlList": ["https://cdn.example/signed-hd.mp4"]},
            }],
        },
    }
    with patch.object(tk.tiktok_signed, "fetch", return_value=item), \
         patch.object(tk, "PROVIDERS", [("stub", lambda u: _stub(u))]), \
         patch.object(tk, "expand_tiktok_url_detail", return_value=(VIDEO_URL, None)), \
         patch.object(tk, "_probe_media_url", return_value=(True, 4_000_000, "video/mp4")), \
         patch.object(tk, "probe_mp4_dimensions", return_value=(1080, 1920)):
        data = tk.scrape_tiktok(VIDEO_URL)
    assert data["source"] == "signed_api", data["source"]
    assert data["bitrate"] == 2_400_000
    assert [q["label"] for q in data["qualities"]][0] == "1080p"
