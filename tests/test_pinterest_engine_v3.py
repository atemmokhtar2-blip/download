"""Pinterest engine v3 — what was broken and what the platform allows (2026-12-12).

Measured on the live site from a datacenter IP without a login:

  * A pin page is a 1.3 MB JavaScript shell: no ``og:image`` / ``og:video`` /
    ``og:title`` at all, and no ``i.pinimg.com`` media in the source, even when
    the request is sent with a Googlebot or facebookexternalhit user agent.
  * ``oembed.json?url=<pin>`` answers HTTP 400 "Url was not found" for every id
    tried, including ids the site itself hands out.
  * The legacy ``api.pinterest.com/v3/pidgets`` API answers 403 (code 29).
  * ``resource/PinResource/get`` is alive and answers proper JSON, but returns
    "Pin not found" for the opaque ``e1_...`` ids that search, the site and the
    board RSS all use.
  * yt-dlp's PinterestCollection gets HTTP 404 for the JSON metadata.
  * The engine then returned ``None``, so the bot retried the generic extractor
    and the user finally saw "analysis failed" with no reason at all.

What still works without a login, verified live:
  * board/profile RSS: ``/<user>/<board>.rss`` returns 25 real pins with titles
    and 236x thumbnails;
  * any thumbnail hash upgrades to the full-size original on i.pinimg.com.

So a board link now becomes a real album, and a single pin reports a truthful
``pin_login_required`` in under a second instead of failing silently.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import services.pinterest_scraper as ps


RSS = """<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>
<title>board</title><link>https://www.pinterest.com/aalexkit/board</link>
<item>
  <title>Nature scene</title>
  <link>https://www.pinterest.com/pin/e1_AfqPShxvcC9LMQ84BPBwkK9zN_-Lz1j1keMxRIEGBxXP1lUo57YF/</link>
  <description>&lt;a href=&quot;https://www.pinterest.com/pin/x/&quot;&gt;&lt;img src=&quot;https://i.pinimg.com/236x/b0/29/ca/b029ca6598c140342eb0ed39ca35c7d1.jpg&quot;&gt;&lt;/a&gt;Nature scene</description>
</item>
<item>
  <title>Second</title>
  <link>https://www.pinterest.com/pin/e1_AfqPShw0nhkmdmZjB0emIxy_j77s8cVKgcin2sCZ-EPAOVhuX0TNrg/</link>
  <description>&lt;img src=&quot;https://i.pinimg.com/236x/aa/bb/cc/aabbccddeeff00112233445566778899.jpg&quot;&gt;Second</description>
</item>
</channel></rss>"""


class _Resp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text
        self.headers = {"Content-Type": "text/xml"}


def _session(monkeypatch, status=200, text=RSS):
    calls = []

    class _S:
        def get(self, url, **kwargs):
            calls.append(url)
            return _Resp(status, text)

        def headers_update(self, *a, **k):
            pass

    monkeypatch.setattr(ps, "_session", lambda: _S())
    return calls


# --- board RSS -------------------------------------------------------------

def test_board_url_becomes_an_album_of_originals(monkeypatch):
    calls = _session(monkeypatch)
    result = ps.scrape_pinterest("https://www.pinterest.com/aalexkit/board/")

    assert result["media_type"] == "album"
    assert len(result["album_items"]) == 2
    first = result["album_items"][0]
    assert first["image_url"].startswith("https://i.pinimg.com/originals/")
    assert first["image_url"].endswith("b029ca6598c140342eb0ed39ca35c7d1.jpg")
    assert first["thumbnail"].startswith("https://i.pinimg.com/236x/")
    assert first["id"].startswith("e1_")
    assert result["source"] == "board_rss"
    assert any(u.endswith("board.rss") for u in calls)


def test_board_without_rss_is_a_truthful_failure(monkeypatch):
    _session(monkeypatch, status=404, text="")
    result = ps.scrape_pinterest("https://www.pinterest.com/aalexkit/board/")
    assert result["error_reason"] == ps.PIN_NOT_FOUND
    assert result["media_type"] == "unknown"


def test_board_page_is_not_treated_as_a_pin(monkeypatch):
    """A board must never be scraped as a single pin (the old false positive)."""
    _session(monkeypatch)
    result = ps.scrape_pinterest("https://www.pinterest.com/aalexkit/board/")
    assert result["media_type"] == "album"
    assert not result.get("play_url")


# --- single pins -----------------------------------------------------------

def test_single_pin_reports_login_required_not_none(monkeypatch):
    """The old engine returned None here; the user saw 'analysis failed'."""
    monkeypatch.setattr(ps, "_session", lambda: _NullSession())
    result = ps.scrape_pinterest(
        "https://www.pinterest.com/pin/e1_AfqPShxvcC9LMQ84BPBwkK9zN_-Lz1j1keMxRIEGBxXP1lUo57YF/"
    )
    assert result is not None
    assert result["error_reason"] == ps.PIN_LOGIN_REQUIRED
    assert result["user_message_key"] == ps.PIN_LOGIN_REQUIRED
    assert result["requires_login"] is True


class _NullSession:
    def get(self, url, **kwargs):
        raise RuntimeError("network blocked in tests")


# --- ids and helpers -------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://www.pinterest.com/pin/536891047215882350/", "536891047215882350"),
    ("https://www.pinterest.com/pin/some-slug--536891047215882350/", "536891047215882350"),
    ("https://www.pinterest.com/pin/e1_AfqPShxvcC9LMQ84BPBwkK9zN_-Lz1j1keMxRIEGBxXP1lUo57YF/",
     "e1_AfqPShxvcC9LMQ84BPBwkK9zN_-Lz1j1keMxRIEGBxXP1lUo57YF"),
])
def test_extract_pin_id_handles_every_id_shape(url, expected):
    assert ps.extract_pin_id(url) == expected


def test_upgrade_to_originals_keeps_foreign_hosts():
    assert ps.upgrade_to_originals("https://example.com/a.jpg") == "https://example.com/a.jpg"
    upgraded = ps.upgrade_to_originals("https://i.pinimg.com/236x/aa/bb/cc/aabbccddeeff00112233445566778899.jpg")
    assert "/originals/" in upgraded


@pytest.mark.parametrize("url,is_board", [
    ("https://www.pinterest.com/aalexkit/board/", True),
    ("https://www.pinterest.com/nasa/", True),
    ("https://www.pinterest.com/pin/536891047215882350/", False),
    ("https://www.pinterest.com/pin/e1_AfqPShxvcC9LMQ84BPBwkK9zN_-Lz1j1keMxRIEGBxXP1lUo57YF/", False),
])
def test_board_detection(url, is_board):
    assert ps._is_board_url(url) is is_board


def test_friendly_error_maps_every_pinterest_code():
    from handlers.download import _friendly_error

    codes = [ps.PIN_NOT_FOUND, ps.PIN_LOGIN_REQUIRED, ps.PIN_PRIVATE, ps.PIN_BUSY,
             ps.PIN_NO_MEDIA, ps.PIN_NOT_A_POST, ps.PIN_NETWORK]
    generic = _friendly_error("ar", {"error_reason": "definitely_unknown_code"})
    for code in codes:
        for lang in ("ar", "en"):
            text = _friendly_error(lang, {"error_reason": code})
            assert text and text != code, f"{code} has no {lang} copy"
            assert text != generic


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
