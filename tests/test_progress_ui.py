"""Tests for the real progress UI + cancel-button lifecycle.

Covers the four requirements the progress refactor promised:
  1. Real percentage/size/speed/ETA (including unknown-size streams).
  2. The 🛑 button survives quiet mode and is removed on terminal cards.
  3. Distinct phase messages (downloading -> processing -> uploading -> sent).
  4. Cancel semantics: flag check, end-of-download drop, stale-press isolation.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from handlers.download import (  # noqa: E402
    _ProgressUI,
    _format_eta,
    _final_edit,
    _finish_success_card,
    EMPTY_MARKUP,
)
from middlewares.cancellation import (  # noqa: E402
    DownloadCancelledError,
    request_cancel,
    clear_cancel,
)
from services.downloader import _rate_metrics  # noqa: E402


class _Recorder:
    """Bare stand-in for a bound ``message.edit_*`` method."""

    def __init__(self):
        self.calls = []

    async def __call__(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        return None


def _run(coro):
    return asyncio.run(coro)


def _make_ui(show_progress=True):
    rec = _Recorder()
    ui = _ProgressUI(None, rec, "MARKUP", "en", 999, show_progress=show_progress)
    return ui, rec


# ---------------------------------------------------------------- ETA format
def test_format_eta_values() -> None:
    assert _format_eta(None) == "—"
    assert _format_eta(0) == "—"
    assert _format_eta(-5) == "—"
    assert _format_eta(42) == "42s"
    assert _format_eta(65) == "1:05"
    assert _format_eta(3725) == "1:02:05"


# ------------------------------------------------------------- lenient parse
def test_parse_accepts_all_engine_shapes() -> None:
    full = _ProgressUI._parse({"pct": 50, "downloaded": 100, "total": 200,
                               "speed": 25, "eta": 4})
    assert full["pct"] == 50.0
    assert full["downloaded"] == 100
    assert full["total"] == 200
    assert full["speed"] == 25.0
    assert full["eta"] == 4

    partial = _ProgressUI._parse({"pct": 70})
    assert partial["pct"] == 70.0
    assert partial["downloaded"] == 0
    assert partial["total"] == 0

    nums = _ProgressUI._parse({"pct": "80", "downloaded": "1024", "total": "2048"})
    assert nums["pct"] == 80.0
    assert nums["downloaded"] == 1024
    assert nums["total"] == 2048

    bare_int = _ProgressUI._parse(35)
    assert bare_int["pct"] == 35.0
    assert _ProgressUI._parse("not-a-number") is None


# -------------------------------------------------------- real progress card
def test_real_progress_line_contains_sizes_speed_eta() -> None:
    ui, rec = _make_ui()
    ui.start_download()
    _run(ui({"pct": 50, "downloaded": 100 * 1024 * 1024,
             "total": 200 * 1024 * 1024, "speed": 1024 * 1024, "eta": 100}))

    text = rec.calls[0]["args"][0]
    assert "50%" in text
    assert "100.0 MB" in text
    assert "200.0 MB" in text
    assert "1.0 MB/s" in text
    assert "1:40" in text          # 100s as human ETA
    assert rec.calls[0]["kwargs"]["reply_markup"] == "MARKUP"


def test_unknown_total_shows_size_not_fake_percent() -> None:
    ui, rec = _make_ui()
    ui.start_download()
    _run(ui({"pct": 0, "downloaded": 5 * 1024 * 1024,
             "total": 0, "speed": 512 * 1024, "eta": 0}))

    text = rec.calls[0]["args"][0]
    assert "غير معروف" in text
    assert "5.0 MB" in text
    assert "512.0 KB/s" in text
    assert "%" not in text        # never fake a percentage bar for unknown size


def test_100_percent_becomes_processing_not_delivery_done() -> None:
    ui, rec = _make_ui()

    async def scenario():
        ui.start_download()
        await ui({"pct": 100, "downloaded": 2048, "total": 2048, "speed": 0, "eta": 0})
        ui.end_download()
        await ui.status("uploading")

    _run(scenario())
    text = rec.calls[0]["args"][0]
    assert "المعالجة" in text
    assert "100%" not in text
    assert "تم الإرسال" not in text


def test_merge_job_shows_one_closing_frame_with_the_merged_size() -> None:
    """video 100% then audio 100% must not flash two different sizes."""
    ui, rec = _make_ui()

    async def scenario():
        ui.start_download()
        await ui({"pct": 100, "downloaded": 2_800_000, "total": 2_800_000,
                  "speed": 40e6, "eta": 0})
        await ui({"pct": 100, "downloaded": 3_100_000, "total": 3_100_000,
                  "speed": 40e6, "eta": 0})
        ui.end_download()
        await ui.status("uploading")

    _run(scenario())
    finals = [c["args"][0] for c in rec.calls if "تم تنزيل" in str(c["args"][0])]
    assert len(finals) == 1, finals
    assert "3.0 MB" in finals[0] or "3.1 MB" in finals[0], finals


# ---------------------------------------------------------- edit throttling
def test_progress_edit_is_throttled() -> None:
    ui, rec = _make_ui()
    ui.start_download()
    _run(ui({"pct": 10, "downloaded": 10, "total": 100, "speed": 1, "eta": 90}))
    _run(ui({"pct": 20, "downloaded": 20, "total": 100, "speed": 1, "eta": 80}))
    assert len(rec.calls) == 1


def test_distinct_phase_signatures_are_not_throttled() -> None:
    ui, rec = _make_ui()
    _run(ui.status("preparing", signature="preparing"))
    _run(ui.status("queue", signature="queue"))
    _run(ui.status("uploading", signature="uploading"))
    assert len(rec.calls) == 3


# ----------------------------------------------- phase gating vs late events
def test_end_download_keeps_the_closing_frame_and_drops_late_noise() -> None:
    """Evidence from the production trace: the closing 100% lands after
    end_download(), and dropping it is what left the card with no size at all.
    It must render before the upload line — but never after it."""
    ui, rec = _make_ui()

    async def scenario():
        ui.start_download()
        await ui({"pct": 45, "downloaded": 45, "total": 100, "speed": 1, "eta": 55})
        ui.end_download()
        await ui({"pct": 100, "downloaded": 100, "total": 100, "speed": 0, "eta": 0})
        await ui.status("uploading", signature="uploading")
        # a duplicate late frame after the upload line must NOT overwrite it
        await ui({"pct": 100, "downloaded": 100, "total": 100, "speed": 0, "eta": 0})
        ui.finish()

    _run(scenario())
    texts = [str(c["args"][0]) for c in rec.calls]
    assert len(texts) == 3, texts                      # progress, closing, upload
    assert "تم تنزيل" in texts[1]
    assert texts[2].startswith("uploading") or "uploading" in texts[2]


def test_finish_drops_everything() -> None:
    ui, rec = _make_ui()
    ui.start_download()
    ui.finish()
    _run(ui({"pct": 50, "downloaded": 1, "total": 2}))
    _run(ui.status("uploading", signature="uploading"))
    assert rec.calls == []


# ------------------------------------------------------- quiet-mode semantics
def test_quiet_mode_hides_percent_but_keeps_cancel_on_phases() -> None:
    ui, rec = _make_ui(show_progress=False)
    ui.start_download()
    _run(ui({"pct": 50, "downloaded": 1, "total": 2}))
    assert rec.calls == []

    _run(ui.status("preparing", signature="preparing"))
    assert len(rec.calls) == 1
    assert rec.calls[0]["kwargs"]["reply_markup"] == "MARKUP"


# ----------------------------------------------------------- cancel plumbing
def test_cancel_check_raises_only_when_flagged() -> None:
    ui, _rec = _make_ui()
    ui.cancel_check()  # no flag -> no raise

    request_cancel(999)
    try:
        with pytest.raises(DownloadCancelledError):
            ui.cancel_check()
    finally:
        clear_cancel(999)


def test_rate_metrics_speed_and_eta() -> None:
    speed, eta = _rate_metrics(1024, 2048, 2.0)
    assert speed == 512.0
    assert eta == 2

    speed, eta = _rate_metrics(1024, 0, 2.0)   # unknown total -> no ETA
    assert speed == 512.0
    assert eta == 0

    speed, eta = _rate_metrics(1024, 2048, 0)  # zero elapsed -> clamped, no ZeroDivisionError
    assert speed > 0


# --------------------------------------------------- terminal cards drop 🛑
def test_final_edit_removes_cancel_markup() -> None:
    rec = _Recorder()
    _run(_final_edit(rec, "done"))
    assert rec.calls[0]["kwargs"]["parse_mode"] == "HTML"
    assert rec.calls[0]["kwargs"]["reply_markup"] is EMPTY_MARKUP


# --------------------------------------------- remove duplicate success card
def test_success_deletes_thumbnail_or_progress_card() -> None:
    class _StatusMessage:
        def __init__(self):
            self.deleted = False

        async def delete(self):
            self.deleted = True

    message = _StatusMessage()
    rec = _Recorder()
    _run(_finish_success_card(message, rec, "en"))

    assert message.deleted is True
    assert rec.calls == []


def test_success_card_falls_back_to_confirmation_if_delete_fails() -> None:
    from telegram.error import TelegramError

    class _UndeletableMessage:
        async def delete(self):
            raise TelegramError("cannot delete")

    rec = _Recorder()
    _run(_finish_success_card(_UndeletableMessage(), rec, "en"))

    assert len(rec.calls) == 1
    assert rec.calls[0]["kwargs"]["reply_markup"] is EMPTY_MARKUP


# ---------------------------------------------- image download cancel check
class _FakeImageResponse:
    headers = {"Content-Type": "image/jpeg", "Content-Length": "2000000"}

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        yield b"x" * 300000
        yield b"y" * 300000

    def close(self):
        pass


class _CancellingProgress:
    def cancel_check(self):
        raise DownloadCancelledError("user pressed stop")


def test_download_image_stops_and_cleans_on_cancel(monkeypatch, tmp_path) -> None:
    import services.downloader as dl

    monkeypatch.setattr("utils.url_safety.is_public_url", lambda *_a, **_k: (True, None))
    monkeypatch.setattr("services.downloader.tls.browser_headers", lambda: {})
    monkeypatch.setattr("services.downloader.tls.get", lambda *_a, **_k: _FakeImageResponse())
    monkeypatch.setattr("services.downloader.TEMP_DIR", str(tmp_path))

    with pytest.raises(DownloadCancelledError):
        asyncio.run(dl.download_image("https://cdn.example/img.jpg", None, _CancellingProgress()))

    assert list(tmp_path.iterdir()) == []


# ---- the two frames the user must always get -------------------------------
def test_last_transfer_frame_is_never_dropped() -> None:
    """A 1.5 MB file finishes inside the edit-throttle window. The closing
    frame (100% with the real size and speed) must still reach the card,
    otherwise the user jumps from "preparing" to "uploading" with no number."""
    ui, rec = _make_ui()

    async def scenario():
        await ui.status("preparing")
        ui.start_download()
        await ui({"pct": 40, "downloaded": 600_000, "total": 1_500_000,
                  "speed": 900_000, "eta": 1})       # inside the window: dropped
        await asyncio.sleep(0.45)
        await ui({"pct": 100, "downloaded": 1_500_000, "total": 1_500_000,
                  "speed": 1_400_000, "eta": 0})
        ui.end_download()
        await ui.status("uploading")   # the closing frame must land first
        ui.finish()

    _run(scenario())
    texts = [str(c["args"][0] if c["args"] else c["kwargs"].get("text")) for c in rec.calls]
    # the closing frame carries the real transferred size, not a bare "complete"
    assert any("تم تنزيل 1.4 MB" in t or "Downloaded 1.4 MB" in t for t in texts), texts


def test_silent_phases_show_elapsed_seconds() -> None:
    """No percentage exists while the bot analyzes or uploads — the card must
    still show that time is passing, with the real elapsed seconds."""
    ui, rec = _make_ui()

    async def scenario():
        ui.start_ticker()
        await ui.status("preparing the download")
        await asyncio.sleep(2.6)
        ui.finish()

    _run(scenario())
    texts = [str(c["args"][0] if c["args"] else c["kwargs"].get("text")) for c in rec.calls]
    assert any("⏱" in t for t in texts), f"no elapsed-time frame: {texts}"


# ---- the analyze phase must not look frozen --------------------------------
def test_analyze_phase_shows_elapsed_seconds(monkeypatch) -> None:
    """Analysis takes ~8 s on the production path; the status line has to move."""
    from handlers import download as H

    seen = []

    class _Msg:
        async def edit_text(self, text, **kwargs):
            seen.append(text)

    async def _slow_analyze(url):
        await asyncio.sleep(2.4)
        return {"downloadable": True}

    monkeypatch.setattr(H, "analyze_url", _slow_analyze)
    info = _run(H._analyze_with_ticker(_Msg(), "https://example.com/x", "ar"))
    assert info == {"downloadable": True}
    assert any("⏱" in text for text in seen), seen


def test_analyze_ticker_stops_before_the_result_is_written(monkeypatch) -> None:
    """No tick may land after the analysis line is replaced by the result."""
    from handlers import download as H

    seen = []

    class _Msg:
        async def edit_text(self, text, **kwargs):
            seen.append(text)

    async def _quick(url):
        return {"downloadable": True}

    monkeypatch.setattr(H, "analyze_url", _quick)
    _run(H._analyze_with_ticker(_Msg(), "https://example.com/x", "ar"))
    assert seen == [], seen


def test_closing_frame_survives_the_phase_flip() -> None:
    """The engine finishes, end_download() runs, and the 100% event lands after.

    Measured on the production trace: a real Instagram download showed only
    "preparing" then "uploading", with no size, because the last progress event
    was processed after the card had already moved to the upload phase.
    """
    ui, rec = _make_ui()

    async def scenario():
        await ui.status("preparing")
        ui.start_download()
        await ui({"pct": 0, "downloaded": 1492, "total": 4_422_813, "speed": 0, "eta": 0})
        ui.end_download()
        # the queued closing event arrives late, after the phase changed
        await ui({"pct": 100, "downloaded": 4_422_813, "total": 4_422_813,
                  "speed": 1_200_000, "eta": 0})
        await ui.status("uploading")
        ui.finish()

    _run(scenario())
    texts = [str(c["args"][0]) for c in rec.calls]
    finals = [t for t in texts if "تم تنزيل" in t]
    assert len(finals) == 1, texts
    assert "4.2 MB" in finals[0], finals
