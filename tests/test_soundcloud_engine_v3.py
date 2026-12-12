"""SoundCloud v3 — sc_* codes for the failures that were generic before.

Verified live: a public track resolves with a measured audio ladder
(hls_aac_160k 4.28MB, hls_aac_96k 2.57MB) and downloads in ~4.6s; a dead track
used to answer the shared "removed_or_not_found" string, which told the user
nothing specific about SoundCloud.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import services.soundcloud_scraper as sc


@pytest.mark.parametrize("message,code", [
    ("ERROR: [soundcloud] x: Unable to download JSON metadata: HTTP Error 404: Not Found", sc.SC_NOT_FOUND),
    ("ERROR: This track is private", sc.SC_PRIVATE),
    ("ERROR: Preview only, Go+ required", sc.SC_GO_PLUS),
    ("ERROR: not available in your country", sc.SC_REGION),
    ("ERROR: HTTP Error 429: Too Many Requests", sc.SC_BUSY),
    ("ERROR: something else entirely", sc.SC_NETWORK),
])
def test_failures_are_classified(message, code):
    payload = sc._classify_error(RuntimeError(message))
    assert payload["error_reason"] == code
    assert payload["user_message_key"] == code


def test_friendly_error_maps_every_soundcloud_code():
    from handlers.download import _friendly_error

    codes = [sc.SC_NOT_FOUND, sc.SC_PRIVATE, sc.SC_GO_PLUS, sc.SC_REGION,
             sc.SC_BUSY, sc.SC_NO_AUDIO, sc.SC_NOT_A_TRACK, sc.SC_NETWORK]
    generic = _friendly_error("ar", {"error_reason": "definitely_unknown_code"})
    for code in codes:
        for lang in ("ar", "en"):
            text = _friendly_error(lang, {"error_reason": code})
            assert text and text != code, f"{code} has no {lang} copy"
            assert text != generic
