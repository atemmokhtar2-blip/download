from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.downloader import DownloadImpossibleError
from services.youtube_scraper import _extract_sync, _failure_payload


def test_download_impossible_error_accepts_all_documented_flags():
    error = DownloadImpossibleError(
        "YouTube requires sign-in",
        bot_check=True,
        format_exhausted=True,
        empty_file=True,
    )
    assert error.bot_check is True
    assert error.format_exhausted is True
    assert error.empty_file is True


def test_youtube_analysis_stops_profile_ladder_after_bot_check():
    class BlockedYDL:
        calls = 0

        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            type(self).calls += 1
            raise RuntimeError("Sign in to confirm you’re not a bot")

    with patch("services.youtube_scraper.yt_dlp.YoutubeDL", BlockedYDL):
        try:
            _extract_sync("https://www.youtube.com/watch?v=abcdefghijk")
        except RuntimeError as exc:
            assert "not a bot" in str(exc)
        else:
            raise AssertionError("expected YouTube bot-check error")
    assert BlockedYDL.calls == 1


def test_youtube_failure_payload_marks_bot_check_explicitly():
    payload = _failure_payload(
        "https://www.youtube.com/watch?v=abcdefghijk",
        RuntimeError("Sign in to confirm you’re not a bot"),
    )
    assert payload["requires_login"] is True
    assert payload["bot_check_required"] is True
    assert payload["error_reason"] == "youtube_bot_check"


if __name__ == "__main__":
    test_download_impossible_error_accepts_all_documented_flags()
    test_youtube_analysis_stops_profile_ladder_after_bot_check()
    test_youtube_failure_payload_marks_bot_check_explicitly()
    print("YouTube bot-check regression tests passed")
