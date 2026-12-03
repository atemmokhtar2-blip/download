"""Facebook engine v2: URL resolution, cookies, error classes, race, anchoring."""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest import mock

from services import facebook_scraper as fb


def test_extract_video_id_shapes() -> None:
    cases = {
        "https://www.facebook.com/watch/?v=1569199726448814": "1569199726448814",
        "https://www.facebook.com/reel/1195289147628387/?s=single_unit": "1195289147628387",
        "https://m.facebook.com/video.php?v=637842556329505": "637842556329505",
        "https://www.facebook.com/radiokicksfm/videos/3676516585958356/": "3676516585958356",
        "https://www.facebook.com/page/videos/some-title/3676516585958356/": "3676516585958356",
        "https://www.facebook.com/story.php?story_fbid=12345678901&id=99": "12345678901",
        "https://www.facebook.com/share/r/AbCdEf/": "",
    }
    for url, vid in cases.items():
        assert fb.extract_video_id(url) == vid, url


def test_clean_url_strips_tracking_and_mobile_hosts() -> None:
    out = fb._clean_url("https://m.facebook.com/watch/?v=1569199726448814&fbclid=abc&mibextid=zz&_rdr")
    assert out == "https://www.facebook.com/watch/?v=1569199726448814"


def test_unwrap_redirector() -> None:
    u = "https://l.facebook.com/l.php?u=https%3A%2F%2Fwww.facebook.com%2Freel%2F1195289147628387&h=x"
    assert fb._unwrap_redirector(u) == "https://www.facebook.com/reel/1195289147628387"


def test_candidate_urls_cover_all_shapes() -> None:
    urls = fb.candidate_urls("https://www.facebook.com/x/videos/1195289147628387/")
    assert urls[0].endswith("/x/videos/1195289147628387/")
    assert "https://www.facebook.com/watch/?v=1195289147628387" in urls
    assert "https://www.facebook.com/reel/1195289147628387" in urls
    assert "https://www.facebook.com/video.php?v=1195289147628387" in urls


def test_share_link_resolved_through_redirect() -> None:
    resp = SimpleNamespace(url="https://www.facebook.com/reel/1195289147628387/?mibextid=x", text="")
    with mock.patch.object(fb, "_http_get", return_value=resp):
        out = fb.normalize_facebook_url("https://www.facebook.com/share/r/1AbCdEf/")
    assert out == "https://www.facebook.com/reel/1195289147628387/"


def test_share_link_redirecting_to_login_is_not_taken_as_resolution() -> None:
    resp = SimpleNamespace(url="https://www.facebook.com/login/?next=x", text="")
    with mock.patch.object(fb, "_http_get", return_value=resp):
        out = fb.normalize_facebook_url("https://www.facebook.com/share/v/1AbCdEf/")
    assert "/login" not in out and "/share/v/" in out


def test_share_link_falls_back_to_og_url() -> None:
    resp = SimpleNamespace(url="https://www.facebook.com/share/v/1AbCdEf/",
                           text='<meta property="og:url" content="https://www.facebook.com/watch/?v=1569199726448814&amp;fbclid=1">')
    with mock.patch.object(fb, "_http_get", return_value=resp):
        out = fb.normalize_facebook_url("https://www.facebook.com/share/v/1AbCdEf/")
    assert out == "https://www.facebook.com/watch/?v=1569199726448814"


def test_classify_error() -> None:
    c = fb.classify_error
    assert c("This video is only available for registered users. Use --cookies") == "login_required_or_private"
    assert c("HTTP Error 429: Too Many Requests") == "rate_limited"
    assert c("The video is not available in your country") == "geo_blocked"
    assert c("Video unavailable: removed by the owner") == "unavailable"
    assert c("Cannot parse data") == "extractor_outdated_or_unavailable"
    assert c("weird") == "unknown"


def test_login_detection_not_triggered_by_login_link() -> None:
    assert not fb._is_login_or_unavailable("<a href='/login'>Login</a> some page about video")
    assert fb._is_login_or_unavailable("<div>You must log in to continue</div>")


def test_unescape_keeps_arabic_and_decodes_escapes() -> None:
    assert fb._unescape_url("https:\\/\\/a.com\\/x?a=1\\u0026b=2") == "https://a.com/x?a=1&b=2"
    assert "مرحبا" in fb._unescape_url("https://a.com/مرحبا")
    assert fb._unescape_url("https://a.com/\\u0645") == "https://a.com/م"


def test_media_id_stable_and_id_based() -> None:
    a = fb._base_result("https://www.facebook.com/watch/?v=1569199726448814", "http://x", "html")
    assert a["media_id"] == "1569199726448814"
    b = fb._base_result("https://www.facebook.com/someone/posts/abc", "http://x", "html")
    c = fb._base_result("https://www.facebook.com/someone/posts/abc", "http://x", "html")
    assert b["media_id"] == c["media_id"]


def test_cookie_file_from_env(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("FACEBOOK_COOKIES", "c_user=1; xs=abc%3Adef")
    monkeypatch.chdir(tmp_path)
    fb._COOKIE_FILE_CACHE.clear()
    path = fb.cookie_file()
    text = open(path).read()
    assert ".facebook.com" in text and "\tc_user\t1" in text and "\txs\tabc%3Adef" in text
    monkeypatch.delenv("FACEBOOK_COOKIES")
    fb._COOKIE_FILE_CACHE.clear()
    assert fb.cookie_file() is None


def test_anchor_prefers_candidate_near_requested_video() -> None:
    html_text = ('"video_id":"111111111111","browser_native_hd_url":"https:\\/\\/v\\/other.mp4?x=1"'
                 + "x" * 30000 +
                 '"video_id":"222222222222","browser_native_hd_url":"https:\\/\\/v\\/mine.mp4?x=1"')
    cands = fb._extract_video_candidates(html_text)
    assert cands[0][1].endswith("other.mp4?x=1")
    out = fb._anchor_candidates(html_text, "222222222222", cands)
    assert out[0][1].endswith("mine.mp4?x=1")


def test_slow_provider_does_not_drop_finished_results(monkeypatch) -> None:
    monkeypatch.setattr(fb, "_PROVIDER_TIMEOUT", 1)
    monkeypatch.setattr(fb, "normalize_facebook_url", lambda u: u)
    good = fb._base_result("https://www.facebook.com/watch/?v=1569199726448814", "http://cdn/x.mp4", "yt_dlp")
    monkeypatch.setattr(fb, "_from_ytdlp", lambda u: good)
    monkeypatch.setattr(fb, "_from_html", lambda u, mobile=False: time.sleep(4))
    monkeypatch.setattr(fb, "_score_result", lambda r: 50)
    t = time.time()
    out = fb.scrape_facebook("https://www.facebook.com/watch/?v=1569199726448814")
    assert out and out["play_url"] == "http://cdn/x.mp4"
    assert time.time() - t < 3.5


def test_wall_reported_with_reason_not_false_login(monkeypatch) -> None:
    monkeypatch.setattr(fb, "normalize_facebook_url", lambda u: u)
    monkeypatch.setattr(fb, "_from_ytdlp", lambda u: {"requires_login": False, "error_reason": "geo_blocked", "source": "yt_dlp"})
    monkeypatch.setattr(fb, "_from_html", lambda u, mobile=False: None)
    out = fb.scrape_facebook("https://www.facebook.com/watch/?v=1569199726448814")
    assert out["error_reason"] == "geo_blocked" and out["requires_login"] is False


def test_ytdlp_walks_variants_until_one_works() -> None:
    calls = []

    def once(yt_dlp, url):
        calls.append(url)
        if "/reel/" in url:
            return {"id": "1"}
        raise Exception("Cannot parse data")

    with mock.patch.object(fb, "_ytdlp_once", side_effect=once), mock.patch.object(fb.time, "sleep"):
        info, err = fb._ytdlp_extract("https://www.facebook.com/page/videos/1195289147628387/")
    assert info == {"id": "1"} and any("/reel/" in c for c in calls)


def test_ytdlp_private_is_final_without_retry_storm() -> None:
    calls = []

    def once(yt_dlp, url):
        calls.append(url)
        raise Exception("This video is only available for registered users")

    with mock.patch.object(fb, "_ytdlp_once", side_effect=once):
        info, err = fb._ytdlp_extract("https://www.facebook.com/watch/?v=1569199726448814")
    assert info is None and fb.classify_error(err) == "login_required_or_private"
    assert len(calls) <= 5


def test_quality_rows_from_real_heights() -> None:
    info = {"id": "1", "title": "t", "webpage_url": "u", "formats": [
        {"url": "a", "vcodec": "h264", "acodec": "none", "height": 360},
        {"url": "b", "vcodec": "h264", "acodec": "none", "height": 720},
        {"url": "c", "vcodec": "h264", "acodec": "aac", "height": 1080}]}
    with mock.patch.object(fb, "_ytdlp_extract", return_value=(info, "")):
        res = fb._from_ytdlp("https://www.facebook.com/watch/?v=1569199726448814")
    labels = [q["label"] for q in res["qualities"]]
    assert labels == ["360p", "720p", "1080p", "Best"]


def test_mobile_html_host_not_doubled() -> None:
    seen = []

    def fake(url, headers=None, timeout=20):
        seen.append(url)
        return SimpleNamespace(url=url, text="")

    with mock.patch.object(fb, "_http_get", side_effect=fake):
        fb._from_html("https://www.facebook.com/watch/?v=1569199726448814", mobile=True)
    assert seen == ["https://mbasic.facebook.com/watch/?v=1569199726448814"]
