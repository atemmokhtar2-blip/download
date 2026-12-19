"""Real progress + a 🛑 button that actually stops the work.

Three gaps this covers, all reported from the phone:

1. A direct CDN download (TikTok's no-watermark path) reported NO progress at
   all, so the card sat on "preparing" and then jumped — the bar looked fake.
   ``tiktok_scraper._stream_to_file`` now reports the real bytes/speed/ETA of
   the stream it is writing.
2. That same direct download could not be cancelled: ``cancel_check`` is now
   polled on every chunk.
3. Pressing 🛑 during the Telegram upload was ignored — the file landed
   anyway. ``_upload_cancellable`` cancels the in-flight request, and every
   path checks the flag before it starts uploading.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from middlewares import cancellation  # noqa: E402
from middlewares.cancellation import DownloadCancelledError  # noqa: E402
from services import tiktok_scraper  # noqa: E402


class _Loop:
    """A real event loop on a background thread (the stream writer reports
    progress from a worker thread with run_coroutine_threadsafe)."""

    def __init__(self):
        self.events = []
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    async def progress(self, payload):
        # Same surface as handlers.download._ProgressUI.__call__: an async
        # callable the downloader schedules with run_coroutine_threadsafe.
        self.events.append(payload)

    def close(self):
        time.sleep(0.3)  # let queued callbacks land before we stop the loop
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)


class _FakeResponse:
    """Minimal requests/curl_cffi streaming response."""

    def __init__(self, chunks, content_length=None, delay=0.0):
        self.chunks = chunks
        self.headers = {"Content-Length": str(content_length)} if content_length else {}
        self.delay = delay
        self.consumed = 0

    def iter_content(self, chunk_size=1024):
        for chunk in self.chunks:
            if self.delay:
                time.sleep(self.delay)
            self.consumed += 1
            yield chunk


def _chunks(count, size):
    return [b"\x00" * size for _ in range(count)]


def test_direct_stream_reports_real_progress(tmp_path):
    """The TikTok/CDN stream reports the bytes it actually wrote."""
    total = 6 * 512 * 1024
    response = _FakeResponse(_chunks(6, 512 * 1024), content_length=total, delay=0.55)
    runner = _Loop()
    out = str(tmp_path / "stream.mp4")
    try:
        path = tiktok_scraper._stream_to_file(
            response, out, progress=runner.progress, loop=runner.loop, total=total,
        )
    finally:
        runner.close()

    assert path == out
    assert runner.events, "the stream must report progress while it writes"
    last = runner.events[-1]
    assert last["total"] == total
    assert last["downloaded"] == total
    assert last["pct"] == 100
    assert last["speed"] > 0
    # every event carries real numbers, never a placeholder
    for ev in runner.events:
        assert ev["total"] == total
        assert 0 <= ev["pct"] <= 100
        assert ev["downloaded"] <= total


def test_direct_stream_stops_on_cancel(tmp_path):
    """🛑 aborts a direct CDN stream mid-flight, not after it finishes."""
    response = _FakeResponse(_chunks(50, 256 * 1024), content_length=50 * 256 * 1024)
    out = str(tmp_path / "stream.mp4")
    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        if calls["n"] >= 3:
            raise DownloadCancelledError("user pressed stop")

    with pytest.raises(DownloadCancelledError):
        tiktok_scraper._stream_to_file(response, out, cancel_check=cancel_check)

    assert response.consumed < 50, "the stream must stop early, not drain the whole body"


def test_upload_is_aborted_when_the_user_presses_stop():
    """🛑 during the Telegram upload cancels the request instead of delivering."""
    from handlers.download import _upload_cancellable

    user_id = 424242
    cancellation.clear_cancel(user_id)
    state = {"started": 0.0, "finished": False}

    async def slow_upload():
        state["started"] = time.monotonic()
        await asyncio.sleep(5)
        state["finished"] = True
        return "sent"

    async def scenario():
        async def press():
            await asyncio.sleep(0.3)
            cancellation.request_cancel(user_id)
        asyncio.create_task(press())
        with pytest.raises(DownloadCancelledError):
            await _upload_cancellable(slow_upload, user_id, poll=0.1)

    try:
        asyncio.run(scenario())
    finally:
        cancellation.clear_cancel(user_id)

    assert not state["finished"], "the upload must be cancelled, not completed"
    assert time.monotonic() - state["started"] < 3, "cancel must land promptly"


def test_cancel_before_upload_never_sends_the_file(monkeypatch, tmp_path):
    """A stop that arrives during the download prevents the upload entirely."""
    from handlers import download as H

    user_id = 777001
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"\x00" * 4096)

    async def fake_download_video(*a, **k):
        return str(media)

    sent = {"video": 0}

    class Msg:
        caption = None

        async def edit_text(self, *a, **k):
            return True

        async def reply_video(self, *a, **k):
            sent["video"] += 1
            return SimpleNamespace(video=SimpleNamespace(file_id="x"), message_id=1, chat_id=1)

    query = SimpleNamespace(message=Msg(), answer=_noop)
    user = SimpleNamespace(id=user_id, username="u", first_name="u")
    context = SimpleNamespace(bot=SimpleNamespace(), user_data={})
    ui = H._ProgressUI(Msg(), Msg().edit_text, None, "ar", user_id, show_progress=True)
    ui.start_download()

    monkeypatch.setattr(H, "download_video", fake_download_video)
    monkeypatch.setattr(H, "_enforce_user_size", lambda *a, **k: None)
    cancellation.clear_cancel(user_id)
    cancellation.request_cancel(user_id)  # pressed while the bytes were moving
    try:
        with pytest.raises(DownloadCancelledError):
            asyncio.run(H._run_download(
                query, context,
                {"url": "https://example.com/v", "title": "t", "platform": "p",
                 "qualities": [], "downloadable": True},
                user, "ar", "best", False, False, False, ui,
                audio_bitrate=None, delivery_mode="video",
                settings={"video_quality": "auto", "delivery_mode": "video",
                          "max_file_size_mb": 0, "notify_complete": 1},
            ))
    finally:
        cancellation.clear_cancel(user_id)

    assert sent["video"] == 0, "a cancelled download must never be uploaded"


def test_tiktok_engine_wires_progress_and_cancel(monkeypatch, tmp_path):
    """The TikTok direct path passes the progress hook AND the 🛑 check down."""
    from services.engines.major import TikTokEngine

    captured = {}

    def fake_direct(play_url, out_path, *, progress=None, loop=None, cancel_check=None):
        captured["progress"] = progress
        captured["cancel_check"] = cancel_check
        path = tmp_path / "tt.mp4"
        path.write_bytes(b"\x00" * 2048)
        return str(path)

    monkeypatch.setattr(tiktok_scraper, "scrape_tiktok", lambda url: {
        "play_url": "https://cdn.example.com/v.mp4",
        "webpage_url": url,
        "download_candidates": [{"provider": "cdn", "play_url": "https://cdn.example.com/v.mp4", "score": 10}],
    })
    monkeypatch.setattr(tiktok_scraper, "download_tiktok_direct", fake_direct)

    from services import downloader
    monkeypatch.setattr(downloader, "prepare_video_async", _passthrough)
    monkeypatch.setattr(downloader, "_enforce_max_file_size", lambda p: p)

    class Progress:
        async def __call__(self, payload):
            return None

        def cancel_check(self):
            return None

    progress = Progress()
    engine = TikTokEngine()
    result = asyncio.run(engine.download_video(
        "https://www.tiktok.com/@a/video/1", "best", "best", progress))

    assert result, "the engine must return the downloaded path"
    assert captured["progress"] is progress, "real progress must reach the CDN stream"
    assert captured["cancel_check"] == progress.cancel_check, "🛑 must reach the CDN stream"


async def _passthrough(path, **kwargs):
    return path


async def _noop(*a, **k):
    return None


def test_split_stream_download_keeps_one_rising_bar():
    """YouTube-style video+audio jobs must not hit 100% and restart at 0%.

    yt-dlp reports each stream from zero; the hook scales the bar to the whole
    job (requested_formats) and rolls finished streams in, so the percentage
    only ever climbs and the totals are the real job size.
    """
    from services.downloader import _base_opts

    runner = _Loop()
    try:
        opts = _base_opts(runner.progress, runner.loop)
        hook = opts["progress_hooks"][0]
        info = {"requested_formats": [{"filesize": 100}, {"filesize": 50}]}
        for name, done, total in (
            ("v.mp4", 25, 100), ("v.mp4", 60, 100), ("v.mp4", 100, 100),
            ("a.mp4", 10, 50), ("a.mp4", 50, 50),
        ):
            hook({"status": "downloading", "filename": name, "total_bytes": total,
                  "downloaded_bytes": done, "info_dict": info})
            time.sleep(0.55)
    finally:
        runner.close()

    pcts = [e["pct"] for e in runner.events]
    assert len(pcts) >= 4, f"expected several live updates, got {pcts}"
    assert pcts == sorted(pcts), f"the bar must never fall back: {pcts}"
    assert pcts[-1] == 100
    assert all(e["total"] == 150 for e in runner.events), "total must be the whole job"


# ---------------------------------------------------------------- HLS layer
def test_hls_duration_from_playlist(monkeypatch):
    """The playlist's #EXTINF sum is the only honest 'total' an HLS stream has."""
    from services import downloader

    class Resp:
        status_code = 200
        text = "#EXTM3U\n#EXTINF:4.0,\nseg0.ts\n#EXTINF:5.5,\nseg1.ts\n#EXTINF:0.5,\nseg2.ts\n"

    monkeypatch.setattr("utils.tls.get", lambda *a, **k: Resp())
    assert downloader._hls_duration_seconds("https://cdn.example/a.m3u8") == 10.0


def test_hls_duration_follows_master_playlist(monkeypatch):
    from services import downloader

    calls = []

    class Master:
        status_code = 200
        text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow/index.m3u8\n"

    class Media:
        status_code = 200
        text = "#EXTM3U\n#EXTINF:2.0,\na.ts\n#EXTINF:3.0,\nb.ts\n"

    def fake_get(url, *a, **k):
        calls.append(url)
        return Master() if url.endswith("master.m3u8") else Media()

    monkeypatch.setattr("utils.tls.get", fake_get)
    assert downloader._hls_duration_seconds("https://cdn.example/master.m3u8") == 5.0
    assert calls[-1] == "https://cdn.example/low/index.m3u8"


def test_ffmpeg_hls_reports_bytes_and_obeys_cancel(monkeypatch, tmp_path):
    """The ffmpeg fallback reports bytes-on-disk (real) and 🛑 kills ffmpeg."""
    from services import downloader

    out = tmp_path / "hls.mp4"
    user_id = 5150
    cancellation.clear_cancel(user_id)
    reports = []

    class FakeProc:
        def __init__(self, *a, **k):
            self.returncode = None
            self.stdout = iter([
                "out_time_us=1000000\n", "total_size=2048\n",
                "out_time_us=3000000\n", "total_size=6144\n",
            ])
            self.killed = False

        def poll(self):
            if self.killed:
                self.returncode = -9
            return self.returncode

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(downloader.subprocess, "Popen", FakeProc)

    async def cb(payload):
        reports.append(payload)

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def cancel_check():
        # press 🛑 after the first report
        if reports:
            cancellation.request_cancel(user_id)
        cancellation.check_cancelled(user_id)

    try:
        with pytest.raises(DownloadCancelledError):
            downloader._run_ffmpeg_with_progress(
                ["ffmpeg", "-i", "x", "y"], str(out),
                cancel_check=cancel_check, progress=cb, loop=loop,
                timeout=30, duration_s=10.0, poll=0.01,
            )
    finally:
        cancellation.clear_cancel(user_id)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)


def test_fragment_counter_drives_the_bar_for_hls(monkeypatch):
    """HLS size is only an estimate; the fragment counter is exact."""
    from services.downloader import _base_opts

    runner = _Loop()
    try:
        opts = _base_opts(runner.progress, runner.loop)
        hook = opts["progress_hooks"][0]
        for frag in (0, 8, 16, 24):
            hook({"status": "downloading", "filename": "hls.mp4",
                  "total_bytes_estimate": 900 * 1024 * 1024,
                  "downloaded_bytes": (frag + 1) * 6 * 1024 * 1024,
                  "fragment_index": frag, "fragment_count": 32,
                  "info_dict": {}})
            time.sleep(0.55)
    finally:
        runner.close()

    pcts = [e["pct"] for e in runner.events]
    assert pcts == sorted(pcts), f"bar must not fall back: {pcts}"
    assert pcts[-1] == 75, f"24 of 32 fragments is 75%, got {pcts}"
    # the size shown is derived from the exact fragment position
    assert abs(runner.events[-1]["total"] - runner.events[-1]["downloaded"] * 100 / 75) <= 2
