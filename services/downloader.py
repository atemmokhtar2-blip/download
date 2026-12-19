from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

from config.settings import (
    MAX_FILE_SIZE_BYTES, TEMP_DIR, DOWNLOAD_TIMEOUT, DOWNLOAD_SOCKET_TIMEOUT,
    DOWNLOAD_PROXY, MAX_FRAGMENT_CONCURRENCY, HTTP_CHUNK_SIZE_MB, ALBUM_CONCURRENCY,
    YTDLP_COOKIES_FILE, YTDLP_COOKIES_FROM_BROWSER, YTDLP_CLIENT,
    AUDIO_BITRATE, AUDIO_BITRATE_HIGH, FFMPEG_MAX_CONCURRENT,
)
from middlewares.cancellation import DownloadCancelledError
from services.content_intelligence import build_content_intelligence
from utils import tls

ALBUM_MAX_ITEMS = 10
QUALITY_MAX_ROWS = 6
_STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)
logger = logging.getLogger(__name__)

# Bounded gate over the heavy ffmpeg/ffprobe subprocesses across the whole
# process. A burst of concurrent downloads can otherwise spawn merge + remux +
# transcode processes all at once, saturating CPU and inviting the kernel OOM
# killer. The semaphore throttles the tooling (not the network I/O) so
# throughput stays high without destabilising the host.
_ffmpeg_sem = threading.Semaphore(FFMPEG_MAX_CONCURRENT)

# ffmpeg flags that make the HLS fallback paths dramatically faster and more
# resilient: all CPU cores for decode/mux, reconnect-on-drop for flaky segment
# CDNs, and positive timestamps so copy remuxes never need a re-encode pass.
_HLS_FFMPEG_FAST_FLAGS = [
    "-nostdin",
    "-threads", "0",
    "-fflags", "+genpts",
    "-reconnect", "1",
    "-reconnect_streamed", "1",
    "-reconnect_delay_max", "10",
]

# Facebook (and its short/legacy hosts) store video and audio as SEPARATE DASH
# streams. The scraped "direct" URLs (browser_native_hd_url /
# playable_url_quality_hd / og:video) are VIDEO-ONLY. For these hosts the
# downloader must NEVER trust the direct CDN URL: it always downloads the
# canonical page URL so yt-dlp can locate and merge bestvideo+bestaudio.
_FORCE_PAGE_DOWNLOAD_HOSTS = {
    "facebook.com", "fb.watch", "fb.com", "m.facebook.com",
    "mobile.facebook.com", "mbasic.facebook.com", "facebookreel.com",
}


def _force_page_download(url: str) -> bool:
    """True when the host serves video+audio as split streams (Facebook family).

    ``_generic_download_video`` consults this to decide whether to skip the
    fast direct-CDN target and go straight to the page URL for a yt-dlp
    bestvideo+bestaudio merge. The central audio guard then verifies the
    merged result, so a silent video can never be delivered.
    """
    try:
        host = urlparse(str(url or "").lower()).netloc.lower().replace("www.", "")
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in _FORCE_PAGE_DOWNLOAD_HOSTS)


def _quality_height(label) -> int:
    """Extract a numeric height from a quality label ('1080p60' -> 1080, 'Best' -> 0)."""
    match = re.search(r"(\d{3,4})", str(label or ""))
    return int(match.group(1)) if match else 0


def _standard_height(value) -> int | None:
    """Map any probed height to the nearest Telegram-safe standard resolution."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    if v < 144:
        return None
    if v >= 2000:
        return 2160
    if v >= 1400:
        return 1440
    if v >= 1000:
        return 1080
    if v >= 700:
        return 720
    if v >= 450:
        return 480
    if v >= 360:
        return 360
    if v >= 240:
        return 240
    return 144


def _merge_measured_quality_fields(entry: dict, candidate: dict, height: int) -> None:
    """Carry MEASURED quality facts through the quality gate.

    The gate exists to drop fake labels (``Best``/``HD``); it must not throw
    away the measurements an engine already did (real byte size, bitrate,
    frame rate, container). Those fields drive the quality card and let the
    bot show "1080p · 42.1 MB · 1.6 Mbps" instead of a bare label.
    """
    for key in ("filesize", "bitrate_kbps", "ext", "fps", "tier", "stream_format_id", "play_url"):
        value = candidate.get(key)
        if value not in (None, "", 0) and not entry.get(key):
            entry[key] = value
    if candidate.get("measured") is True:
        entry["measured"] = True
    size = entry.get("filesize")
    if size and not entry.get("filesize_text"):
        try:
            from utils.helpers import format_size

            entry["filesize_text"] = format_size(int(size))
        except Exception:
            entry["filesize_text"] = f"{int(size) // 1024} KB"


def normalize_qualities(qualities) -> list:
    """Keep only real, standard video resolutions and drop fake quality rows.

    Scrapers for single-file platforms (TikTok/Instagram/Facebook/X/Reddit/
    Pinterest) attach labels like ``Best`` or ``HD`` that would render as
    "📹 Best" buttons even though no resolution probe was performed. Those are
    removed here. Non-standard heights (e.g. 768p, 1916p) are bucketed to the
    nearest standard resolution and deduped, so the inline keyboard only ever
    advertises qualities that really exist on the media.
    """
    buckets: dict[str, dict] = {}
    for candidate in qualities or []:
        if not isinstance(candidate, dict):
            continue
        raw = _quality_height(candidate.get("label"))
        if not raw and candidate.get("height") is not None:
            raw = _quality_height(f"{candidate.get('height')}p")
        std = _standard_height(raw) if raw else None
        if not std:
            continue

        label = f"{std}p"
        format_id = str(candidate.get("format_id") or "best").strip() or "best"
        entry = buckets.get(label)
        if entry is None:
            entry = {"label": label, "format_id": format_id}
            if candidate.get("has_audio") is not None:
                entry["has_audio"] = bool(candidate.get("has_audio"))
            _merge_measured_quality_fields(entry, candidate, std)
            buckets[label] = entry
            continue
        if (not entry.get("format_id") or entry.get("format_id") == "best") and format_id != "best":
            entry["format_id"] = format_id
        if entry.get("has_audio") is None and candidate.get("has_audio") is not None:
            entry["has_audio"] = bool(candidate.get("has_audio"))
        _merge_measured_quality_fields(entry, candidate, std)

    ordered = sorted(buckets.values(), key=lambda q: _quality_height(q["label"]))
    if len(ordered) > QUALITY_MAX_ROWS:
        ordered = ordered[-QUALITY_MAX_ROWS:]
    return ordered




class FileTooLargeError(Exception):
    def __init__(self, size_bytes: int | None = None, limit_bytes: int | None = None):
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes
        super().__init__("Media file exceeds the configured size limit.")


class EmptyFileError(Exception):
    """Raised when a media download produced zero usable bytes.

    yt-dlp's ``FragmentFD`` surfaces this as "The downloaded file is empty"
    when every HLS/DASH fragment was rejected or served empty (expired CDN
    token, geo/agent block, region restriction). No format selector can repair
    the SAME target URL — the downloader uses this type to skip the dead
    target cleanly instead of re-trying every selector on it.
    """


class DownloadImpossibleError(RuntimeError):
    """Raised once EVERY download strategy for a URL has been exhausted.

    Carries an ``empty_file`` flag so callers can distinguish "the host CDN
    rejected every segment (expired token, geo-block, rate-limit)" from "no
    downloadable stream exists". This lets the outer wrappers avoid re-running
    an already-exhausted generic fallback and lets the audio path skip a
    wasteful video->audio retry that would hit the SAME dead CDN.
    """

    def __init__(self, message: str, *, empty_file: bool = False, **flags: bool):
        super().__init__(message)
        self.empty_file = empty_file
        # ``bot_check`` / ``format_exhausted`` are set by the YouTube ladder so
        # the handler can show the right message. Accepting them here is what
        # stops a TypeError from swallowing the real reason.
        for name, value in flags.items():
            setattr(self, name, bool(value))


def _platform(url: str) -> str:
    host = urlparse(url).netloc.lower().replace("www.", "")
    if "youtu" in host: return "YouTube"
    if "tiktok" in host: return "TikTok"
    if "instagram" in host: return "Instagram"
    if "facebook" in host or "fb.watch" in host: return "Facebook"
    if "twitter" in host or host == "x.com": return "X"
    if "soundcloud" in host: return "SoundCloud"
    if "reddit" in host or host == "redd.it" or "v.redd.it" in host: return "Reddit"
    if "pinterest" in host or "pin.it" in host: return "Pinterest"
    if "threads.net" in host: return "Threads"
    if "snapchat" in host: return "Snapchat"
    if "vimeo" in host: return "Vimeo"
    if "dailymotion" in host or "dai.ly" in host: return "Dailymotion"
    if host in {"t.me", "telegram.me", "telegram.dog"}: return "Telegram"
    if "likee" in host: return "Likee"
    if "kwai" in host or "kw.ai" in host: return "Kwai"
    if "twitch" in host: return "Twitch"
    if "bilibili" in host or "b23.tv" in host: return "Bilibili"
    if "vk.com" in host or "vkvideo" in host or "vk.cc" in host: return "VK"
    if "tumblr" in host or "tmblr.co" in host: return "Tumblr"
    if "imgur" in host: return "Imgur"
    if "streamable" in host: return "Streamable"
    if "coub" in host: return "Coub"
    if "ok.ru" in host or "odnoklassniki" in host: return "Odnoklassniki"
    if "spotify" in host: return "Spotify"
    if "rumble" in host: return "Rumble"
    if "odysee" in host: return "Odysee"
    if "nicovideo" in host or host == "nico.ms": return "Niconico"
    if "douyin" in host: return "Douyin"
    if "xiaohongshu" in host or "xhslink" in host: return "Xiaohongshu"
    return host or "Generic"


# Fallback ONLY — the authoritative list is read dynamically from the installed
# yt-dlp build (INNERTUBE_CLIENTS). Values here mirror yt-dlp 2025.10.14 and are
# only used if the runtime inspection is somehow unavailable.
YOUTUBE_PLAYER_CLIENTS = {
    "android", "android_vr", "ios", "mweb",
    "tv", "tv_embedded", "tv_simply", "web",
    "web_creator", "web_embedded", "web_music", "web_safari",
    # Present in newer yt-dlp builds; harmless when not selected by our ladder.
    "tv_downgraded", "tv_samsung", "visionos",
}


def _available_youtube_clients() -> frozenset:
    """Player-client names supported by the INSTALLED yt-dlp build.

    Reads ``INNERTUBE_CLIENTS`` from the running library instead of trusting a
    frozen list, so the engine can NEVER pass stale clients an older hardcoded
    set would (``mediaconnect`` / ``ios_music`` / ``android_music`` were all
    dropped from recent yt-dlp), and automatically picks up newly added ones
    (``android_vr`` / ``tv_simply``) after the next yt-dlp upgrade — no code
    change needed. This is the same self-describing-config pattern modern
    download managers use to survive extractor churn.
    """
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
        names = frozenset(k for k in INNERTUBE_CLIENTS if not str(k).startswith("_"))
        if names:
            return names
    except Exception as exc:  # pragma: no cover - version drift only
        logger.debug("youtube client inspection failed: %s", exc)
    return frozenset(YOUTUBE_PLAYER_CLIENTS)


# Snapshot every client exposed by this installed yt-dlp build into the
# fallback registry as well. If later runtime introspection becomes unavailable
# (e.g. a transient import issue), the fallback still covers the installed
# extractor's full supported set rather than silently dropping new clients.
YOUTUBE_PLAYER_CLIENTS.update(_available_youtube_clients())


def _safe_youtube_clients() -> list[str]:
    """Order yt-dlp YouTube player clients from most to least reliable.

    ``ios`` / ``android`` / ``tv`` come FIRST: they expose the full DASH/HLS
    format ladder (real 1080p+ video and m4a/opus audio) and are the strongest
    surfaces for ordinary media URLs. ``web_embedded`` / ``tv_embedded`` sit
    later as bot-check-immune fallbacks — they only serve weak 360p-ish
    formats, so leading with them was collapsing the engine to weak quality.
    """
    available = _available_youtube_clients()
    candidates = [
        "ios", "android", "tv", "tv_embedded", "tv_simply",
        YTDLP_CLIENT,
        "web_creator", "web_safari", "web_music", "mweb", "web",
        "web_embedded", "android_vr",
    ]
    out: list[str] = []
    for raw in candidates:
        item = str(raw or "").strip()
        if item in available and item not in out:
            out.append(item)
    return out or ["ios", "android", "tv"]


def _safe_ytdlp_impersonate():
    """Return an ``ImpersonateTarget("chrome")`` when the pinned curl_cffi supports it.

    The generic yt-dlp path (UniversalEngine plus every platform's final
    generic fallback) otherwise negotiates TLS with the default requests
    fingerprint, which a growing number of CDNs 403/HTML-challenge. curl_cffi's
    ``impersonate`` option makes yt-dlp present a real Chrome JA3/HTTP2
    handshake — the same anti-bot technique the scrapers already use for HTML.
    Returns None when the installed curl_cffi version dropped the old API so
    the rest of ``_base_opts`` is untouched.
    """
    try:
        import curl_cffi

        parts = [int(x) for x in curl_cffi.__version__.split(".")[:3] if x.isdigit()]
        ver = tuple(parts + [0] * (3 - len(parts)))
        if ver >= (0, 16, 0):
            return None
        import yt_dlp.networking.impersonate as _imp

        return _imp.ImpersonateTarget("chrome")
    except Exception:
        return None


def _youtube_client_profiles() -> list[tuple[str, list[str]]]:
    """Bounded YouTube download profile matrix — quality + speed.

    The DOWNLOAD stage re-extracts with ``download=True``, so it only needs a
    short client ladder, not the full 14-surface matrix the ANALYSIS stage
    uses. Leading with ``ios``/``android``/``tv`` (full quality) and keeping
    ``web_embedded`` as the final bot-check-immune fallback stops the old
    behaviour of burning dozens of attempts on weak web/android clients.
    """
    preferred = _safe_youtube_clients()
    available = _available_youtube_clients()
    profiles: list[tuple[str, list[str]]] = [
        ("default", preferred[:4]),
        ("tv-embedded", ["tv_embedded", "tv"]),
        ("ios", ["ios"]),
        ("android", ["android"]),
        ("web-embedded", ["web_embedded"]),
        ("embedded", ["web_embedded", "tv_embedded"]),
        ("music", ["web_music", "mweb"]),
        ("tv-simply", ["tv_simply", "tv_embedded"]),
        ("full", [c for c in preferred if c in available][:8]),
    ]
    out: list[tuple[str, list[str]]] = []
    for name, clients in profiles:
        filtered = [c for c in clients if c in available]
        # Preserve named semantic profiles even when their current client list
        # matches another profile after filtering. The labels are part of the
        # retry matrix and keep callers/tests stable across yt-dlp versions.
        if filtered:
            out.append((name, filtered))
    return out


def _base_opts(progress=None, loop: asyncio.AbstractEventLoop | None = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "outtmpl": os.path.join(TEMP_DIR, "%(title).80s-%(id)s.%(ext)s"),
        "retries": 5,
        "extractor_retries": 5,
        "file_access_retries": 5,
        "fragment_retries": 8,
        "socket_timeout": DOWNLOAD_SOCKET_TIMEOUT,
        "continuedl": True,
        "overwrites": True,
        "concurrent_fragment_downloads": MAX_FRAGMENT_CONCURRENCY,
        "http_chunk_size": HTTP_CHUNK_SIZE_MB * 1024 * 1024,
        # Fast, bounded retry backoff: the default yt-dlp sleep chains can
        # stall a download for 10s+ per fragment failure. These caps keep
        # momentum (never more than ~2.5s per HTTP retry, ~2s per fragment)
        # while still giving the CDN breathing room after each attempt.
        "retry_sleep_functions": {
            "http": lambda n: 1.0 + 0.5 * min(int(n), 3),
            "extractor": lambda n: 1.0 + 0.5 * min(int(n), 3),
            "fragment": lambda n: min(2.0, 0.4 * (2 ** int(n))),
            "file_access": lambda n: min(2.0, 0.4 * (2 ** int(n))),
        },
        "windowsfilenames": True,
        "merge_output_format": "mp4",
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        },
        "extractor_args": {
            "youtube": {"player_client": _safe_youtube_clients()},
            "tiktok": {"api_hostname": [
                "api16-normal-c-useast1a.tiktokv.com",
                "api22-normal-c-useast1a.tiktokv.com",
                "api19-normal-c-useast1a.tiktokv.com",
                "api16-va.tiktokv.com",
            ]},
        },
    }
    # Chrome TLS impersonation for the generic yt-dlp path (UniversalEngine and
    # every platform's final generic fallback). Same technique the scrapers use:
    # a real browser handshake defeats bot-gated CDNs on 1000+ sites at once.
    impersonate = _safe_ytdlp_impersonate()
    if impersonate is not None:
        opts["impersonate"] = impersonate
    if DOWNLOAD_PROXY:
        opts["proxy"] = DOWNLOAD_PROXY
    if YTDLP_COOKIES_FROM_BROWSER:
        opts["cookiesfrombrowser"] = (YTDLP_COOKIES_FROM_BROWSER,)
    elif YTDLP_COOKIES_FILE and os.path.exists(YTDLP_COOKIES_FILE):
        opts["cookiefile"] = YTDLP_COOKIES_FILE
    yt_po_token = (os.getenv("YOUTUBE_PO_TOKEN") or os.getenv("YT_PO_TOKEN") or "").strip()
    yt_visitor_data = (os.getenv("YOUTUBE_VISITOR_DATA") or os.getenv("YT_VISITOR_DATA") or "").strip()
    if yt_po_token:
        opts.setdefault("extractor_args", {}).setdefault("youtube", {})["po_token"] = [yt_po_token]
    if yt_visitor_data:
        opts.setdefault("extractor_args", {}).setdefault("youtube", {})["visitor_data"] = [yt_visitor_data]
    if progress and loop:
        # yt-dlp calls progress hooks AND postprocessor hooks without wrapping
        # them in try/except (verified against yt_dlp 2025.x), so raising our
        # DownloadCancelledError from either hook aborts an in-flight download,
        # bestvideo+bestaudio merge, or MP3 extraction immediately — the user
        # never waits for the whole fallback matrix to finish.
        def _cancel_from_hook():
            cancel_check = getattr(progress, "cancel_check", None)
            if cancel_check is not None:
                cancel_check()

        # yt-dlp calls the progress hook on EVERY downloaded fragment (dozens
        # per second). Scheduling a coroutine at that rate would flood the event
        # loop even though the UI only honors one edit every ~1.2s. Cap actual
        # SCHEDULING to twice a second, so the UI always edits with a number
        # that is at most half a second old (a stale sample is what makes a
        # progress bar look wrong), but let the final event through so the
        # "processing" phase can appear.
        last_report = {"ts": 0.0}
        # yt-dlp downloads ONE stream at a time and reports each one from zero:
        # a 1080p YouTube pick runs video (0->100%) and then audio (0->100%).
        # Reporting the raw per-file numbers makes the bar hit 100% and then
        # fall back to 0% — the exact "the progress is fake" symptom. Roll the
        # finished streams into the totals so the percentage only ever climbs.
        agg = {"file": None, "file_total": 0, "done_bytes": 0, "expected_total": 0}
        started = time.monotonic()
        rate = _RateMeter()

        def hook(d):
            _cancel_from_hook()
            status = d.get("status")
            if status not in ("downloading", "finished"):
                return
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            if status == "finished" and total and downloaded < total:
                # The last "downloading" sample can arrive just under 100% (or
                # be throttled away). The finished event is the file being
                # complete, so it always carries the closing numbers.
                downloaded = total
            fname = d.get("filename") or ""
            if not agg["expected_total"]:
                # yt-dlp publishes the size of EVERY stream it is about to
                # fetch (video + audio) in requested_formats, so the bar can be
                # scaled to the whole job from the first event instead of
                # restarting at 0 when the second stream begins.
                try:
                    requested = (d.get("info_dict") or {}).get("requested_formats") or []
                    expected = 0
                    for fmt in requested:
                        expected += int(fmt.get("filesize") or fmt.get("filesize_approx") or 0)
                    if expected > 0:
                        agg["expected_total"] = expected
                except (TypeError, ValueError, AttributeError):
                    agg["expected_total"] = 0
            if agg["file"] is None:
                agg["file"] = fname
            elif fname != agg["file"]:
                # A new stream started: the previous one is fully on disk.
                agg["done_bytes"] += int(agg["file_total"] or 0)
                agg["file"] = fname
            agg["file_total"] = int(total or 0)
            denominator = agg["expected_total"] or (agg["done_bytes"] + agg["file_total"])
            overall_total = int(denominator) if denominator else 0
            overall_done = int(agg["done_bytes"] + downloaded)
            now = time.monotonic()
            if (now - last_report["ts"]) < 0.5 and not (total and downloaded >= total):
                return
            last_report["ts"] = now
            # HLS has no Content-Length, so the size yt-dlp reports is only an
            # estimate and it wobbles by hundreds of MB while fragments land.
            # The fragment counter, however, is exact: "fragment 54 of 64" IS
            # the download's real position. Use it for the percentage and derive
            # the size from it, so the bar and the numbers agree.
            frag_n = int(d.get("fragment_count") or 0)
            frag_i = int(d.get("fragment_index") or 0)
            pct = 0
            if frag_n > 0 and agg["done_bytes"] == 0:
                pct = min(99, int(frag_i * 100 / frag_n))
                # The size shown next to the bar is derived from the exact
                # fragment position, so "84% · 500 MB / 590 MB" always adds up.
                overall_total = int(overall_done * 100 / pct) if pct else 0
            elif overall_total:
                pct = min(100, int(overall_done * 100 / overall_total))
            # One speed definition for every path: bytes actually on disk over
            # elapsed time. yt-dlp's instantaneous speed spikes to absurd values
            # with concurrent HLS fragments, which is what made the card look
            # like it was inventing numbers.
            speed = rate.sample(overall_done, now)
            if total and downloaded >= total and overall_done >= overall_total > 0:
                # closing frame: report the average of the whole transfer
                speed = rate.average(overall_done, now) or speed
            eta = _eta_from(speed, overall_done, overall_total)
            try:
                asyncio.run_coroutine_threadsafe(progress({
                    "pct": pct,
                    "downloaded": overall_done,
                    "total": overall_total,
                    "speed": speed,
                    "eta": eta,
                }), loop)
            except RuntimeError as exc:
                logger.debug("Progress hook skipped: %s", exc)
        opts["progress_hooks"] = [hook]

        def pp_hook(_d):
            # Postprocessor phase (FFmpeg merger / FFmpegExtractAudio) also
            # honours the 🛑 button — same abort semantics as the download hook.
            _cancel_from_hook()
        opts["postprocessor_hooks"] = [pp_hook]

    # Use the system ffmpeg when present; otherwise point yt-dlp at the
    # imageio-ffmpeg bundled binary so video merging and MP3 extraction keep
    # working on hosts that don't install a system ffmpeg.
    ffmpeg_bin = _ffmpeg_path()
    if ffmpeg_bin:
        opts["ffmpeg_location"] = ffmpeg_bin
    return opts


def _run_sync(fn, *args):
    return asyncio.to_thread(fn, *args)


def _extract_info_sync(url: str) -> dict | None:
    """Extract metadata with layered fallbacks so odd URLs don't break analysis.

    Attempts, in order:
      1. full metadata extraction (normal case)
      2. in_playlist flat extraction (playlists / multi-item pages)
      3. plain flat extraction (aggressive fallback)

    yt-dlp already retries network I/O internally; this adds a second layer for
    extractor-level quirks that only surface with different extraction modes.
    """
    variants = (
        {"extract_flat": False},
        {"extract_flat": "in_playlist"},
        {"extract_flat": True},
    )
    last_error: Exception | None = None
    for variant in variants:
        try:
            with yt_dlp.YoutubeDL({**_base_opts(), "skip_download": True, **variant}) as ydl:
                info = ydl.extract_info(url, download=False)
                if info:
                    return info
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Extract pass failed fallback mode=%s url=%s error=%s",
                variant.get("extract_flat"), url[:120], exc,
            )
            continue
    if last_error:
        logger.warning("All extract passes failed for %s: %s", url[:120], last_error)
    return None


async def _generic_analyze_url(url: str) -> dict | None:
    try:
        info = await _run_sync(_extract_info_sync, url)
        if not info:
            return None
        entries = info.get("entries")
        if entries and isinstance(entries, list):
            items = [e for e in entries[:ALBUM_MAX_ITEMS] if e]
            if len(items) > 1:
                result = {
                    "url": url,
                    "title": info.get("title") or "Album",
                    "uploader": info.get("uploader") or info.get("channel") or "Unknown",
                    "duration": "Album",
                    "platform": _platform(url),
                    "media_type": "album",
                    "thumbnail": info.get("thumbnail") or (items[0].get("thumbnail") if items else None),
                    "album_items": [{"url": e.get("webpage_url") or e.get("url"), "title": e.get("title"), "type": "video"} for e in items],
                    "downloadable": True,
                }
                result["intelligence"] = build_content_intelligence(result, info)
                return result
            if items:
                info = items[0]
        formats = info.get("formats") or []
        qualities = []
        seen = set()
        for f in formats:
            height = f.get("height")
            if height and f.get("vcodec") != "none":
                label = f"{height}p"
                if label not in seen:
                    qualities.append({"label": label, "format_id": f.get("format_id")})
                    seen.add(label)
        qualities = sorted(qualities, key=lambda q: int(q["label"].replace("p", "")))
        ext = (info.get("ext") or "").lower()
        media_type = "audio" if info.get("vcodec") == "none" or ext in {"mp3", "m4a", "opus"} else "video"
        if not qualities and media_type == "video":
            qualities = [{"label": "best", "format_id": "best"}]
        result = {
            "url": info.get("webpage_url") or url,
            "title": info.get("title") or "Untitled",
            "uploader": info.get("uploader") or info.get("channel") or "Unknown",
            "duration": _format_duration(info.get("duration")),
            "platform": _platform(url),
            "media_type": media_type,
            "thumbnail": info.get("thumbnail"),
            "qualities": qualities[-5:],
            "media_id": info.get("id"),
            "downloadable": True,
        }
        result["intelligence"] = build_content_intelligence(result, info)
        return result
    except Exception as exc:
        logger.warning("URL analysis failed for %s: %s", url[:120], exc)
        return None


def _format_duration(seconds) -> str:
    if not seconds:
        return "Unknown"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _safe_remove(path: str | None) -> None:
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.debug("Temp cleanup failed for %s: %s", path, exc)


def _check_size(path: str) -> str:
    if os.path.getsize(path) > MAX_FILE_SIZE_BYTES:
        _safe_remove(path)
        raise FileTooLargeError()
    return path


def _run_process_cancellable(cmd: list[str], check_size, timeout: int = 90) -> bool:
    """Run a subprocess (FastStart remux / audio-conversion probe) but kill it
    the moment a cancel request is raised in another thread.

    Python's subprocess has no cooperative cancellation: ``check_size`` (a
    wrapper around progress.cancel_check + size guard) must be polled from the
    calling thread, so we run the process in the background and poll every 50ms.
    This is what makes 🛑 stop a mid-flight ffmpeg run instead of blocking for
    up to ``timeout`` seconds.
    """
    with _ffmpeg_sem:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if time.monotonic() > deadline:
                    proc.kill()
                    proc.wait()
                    raise TimeoutError("process timed out")
                if check_size is not None:
                    check_size()
                time.sleep(0.05)
        except BaseException:
            # Cancellation, size guard, or any other abort: never leave a stray
            # ffmpeg running that would hold the temp file open after we delete it.
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
            raise
        return proc.returncode == 0


def _rate_metrics(downloaded: int, total: int, elapsed_seconds: float) -> tuple[float, int]:
    """Return (bytes_per_second, eta_seconds) for a direct CDN stream.

    Previously direct downloads reported ``speed=0`` / ``eta=0``, which made
    the progress line look frozen even when data was moving. ETA stays 0 when
    the total size is unknown (no Content-Length) — the percentage is also
    unknowable in that case and the UI switches to a size-only display.
    """
    elapsed = max(float(elapsed_seconds or 0.0), 0.001)
    speed = float(downloaded) / elapsed
    eta = 0
    if total > downloaded > 0 and speed > 0:
        eta = int((total - downloaded) / speed)
    return speed, eta


class _RateMeter:
    """Speed measured over a short rolling window of real samples.

    Dividing the bytes written by the time since the download was *requested*
    is wrong: the request spends seconds resolving the link before the first
    byte arrives, so the first frame divided 1 KB by 5 s and the card read
    "548 B/s · المتبقي 1:27:38" for a 2.7 MB file that finished in 0.4 s. The
    meter only starts counting at the first byte, and reports the last couple
    of seconds, so every number on the card is about the transfer itself.
    """

    WINDOW = 2.0

    def __init__(self) -> None:
        self._samples: deque[tuple[float, int]] = deque(maxlen=64)
        self._first_ts: float | None = None

    def sample(self, bytes_done: int, now: float | None = None) -> float:
        """Record ``bytes_done`` and return bytes/second over the window."""
        now = time.monotonic() if now is None else now
        bytes_done = int(bytes_done or 0)
        if bytes_done <= 0:
            return 0.0
        if self._first_ts is None:
            self._first_ts = now
        self._samples.append((now, bytes_done))
        while len(self._samples) > 2 and (now - self._samples[0][0]) > self.WINDOW:
            self._samples.popleft()
        t0, b0 = self._samples[0]
        t1, b1 = self._samples[-1]
        dt = t1 - t0
        if dt < 0.05 or b1 <= b0:
            return 0.0
        return (b1 - b0) / dt

    def average(self, bytes_done: int, now: float | None = None) -> float:
        """Bytes/second since the first byte arrived (used for the last frame)."""
        now = time.monotonic() if now is None else now
        if not self._first_ts or bytes_done <= 0:
            return 0.0
        elapsed = max(now - self._first_ts, 0.001)
        return float(bytes_done) / elapsed


def _eta_from(speed: float, downloaded: int, total: int) -> int:
    if speed > 0 and total > downloaded > 0:
        eta = int((total - downloaded) / speed)
        return eta if eta < 86400 else 0
    return 0


def _download_direct_sync(
    url: str,
    headers: dict | None = None,
    timeout: int = 60,
    progress=None,
    loop: asyncio.AbstractEventLoop | None = None,
    prefix: str = "xdl-direct",
    retries: int = 2,
) -> str | None:
    """Stream a direct CDN video with browser TLS impersonation + bounded size.

    World-class hardening for every direct-CDN engine (TikTok/Instagram/Twitter/
    Reddit/Pinterest/Vimeo/Imgur/Streamable/Coub and every embed engine):
    the first pass runs through ``curl_cffi`` which impersonates Chrome's real
    TLS handshake (JA3/HTTP2 fingerprint) — the only reliable way to get past
    CDNs that 403/HTML-challenge the plain ``requests`` TLS fingerprint. If
    curl_cffi is unavailable the plain requests path still runs with full
    transient retries, size cap, cancellation and first-byte HTML sniffing.
    """
    import requests
    from utils.url_safety import is_public_url

    safe, _guard_reason = is_public_url(url)
    if not safe:
        logger.warning("Blocked direct CDN download (SSRF guard) for %s", str(url)[:120])
        return None

    parsed = urlparse(str(url or ""))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None

    Path(TEMP_DIR).mkdir(parents=True, exist_ok=True)
    fd, out_path = tempfile.mkstemp(prefix=f"{prefix}-", suffix=".mp4", dir=TEMP_DIR)
    os.close(fd)
    request_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
        ),
        "Accept": "video/*,application/octet-stream,*/*;q=0.8",
    }
    request_headers.update(headers or {})
    attempts = max(1, int(retries) + 1)
    cancel_check = getattr(progress, "cancel_check", None)

    def _consume(response, out: str) -> str:
        """Process a streaming GET into ``out``.

        Returns ``"ok"`` when a usable file was written, ``"retry"`` for
        transient HTTP/network failures, and ``"skip"`` for deterministic
        rejections (wrong content type, HTML challenge). Raises
        FileTooLargeError / DownloadCancelledError for hard aborts.
        """
        status = int(getattr(response, "status_code", 0) or 0)
        if status not in (200, 206):
            return "retry" if status in (408, 425, 429) or status >= 500 else "skip"

        headers_http = getattr(response, "headers", None) or {}
        content_type = str(headers_http.get("Content-Type") or "").lower()
        if content_type and not (
            content_type.startswith("video/")
            or content_type in {
                "application/octet-stream",
                "application/mp4",
                "binary/octet-stream",
            }
        ):
            return "skip"

        total = 0
        try:
            total = max(0, int(headers_http.get("Content-Length") or 0))
        except (TypeError, ValueError):
            pass
        if total > MAX_FILE_SIZE_BYTES:
            raise FileTooLargeError(size_bytes=total, limit_bytes=MAX_FILE_SIZE_BYTES)

        downloaded = 0
        start_ts = time.monotonic()
        rate = _RateMeter()
        last_report_ts = 0.0
        with open(out, "wb") as output:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                if cancel_check is not None:
                    cancel_check()
                if downloaded + len(chunk) > MAX_FILE_SIZE_BYTES:
                    raise FileTooLargeError(
                        size_bytes=downloaded + len(chunk),
                        limit_bytes=MAX_FILE_SIZE_BYTES,
                    )
                if downloaded == 0:
                    sample = chunk.lstrip().lower()
                    if sample.startswith((b"<!doctype html", b"<html", b"{", b"[")):
                        return "skip"
                output.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                # Report twice a second (and once at the end for known sizes)
                # instead of scheduling thousands of no-op coroutines.
                if progress and loop and (
                    (now - last_report_ts) >= 0.5 or (total and downloaded >= total)
                ):
                    last_report_ts = now
                    speed = rate.sample(downloaded, now)
                    if total and downloaded >= total:
                        speed = rate.average(downloaded, now) or speed
                    eta = _eta_from(speed, downloaded, total)
                    try:
                        asyncio.run_coroutine_threadsafe(progress({
                            "pct": int(downloaded * 100 / total) if total else 0,
                            "downloaded": downloaded,
                            "total": total,
                            "speed": speed,
                            "eta": eta,
                        }), loop)
                    except RuntimeError as exc:
                        logger.debug("Direct-download progress skipped: %s", exc)

        return "ok" if downloaded > 2048 else "skip"

    # Pass 1: curl_cffi Chrome TLS impersonation (single strong shot; the
    # requests pass below owns the retry loop).
    try:
        response = tls.get(
            url,
            headers=request_headers,
            timeout=timeout,
            stream=True,
        )
        if response is not None:
            _safe_remove(out_path)
            result = _consume(response, out_path)
            if result == "ok":
                return out_path
            if result == "retry":
                logger.debug("curl_cffi direct got transient HTTP status for %s", str(url)[:120])
    except FileTooLargeError:
        _safe_remove(out_path)
        raise
    except DownloadCancelledError:
        _safe_remove(out_path)
        raise
    except Exception as exc:
        logger.debug("curl_cffi direct pass unavailable/failed for %s: %s", str(url)[:120], exc)

    # Pass 2: plain requests with transient retries + exponential backoff.
    for attempt in range(attempts):
        _safe_remove(out_path)
        try:
            with requests.get(
                url, headers=request_headers, stream=True, timeout=timeout
            ) as response:
                result = _consume(response, out_path)
                if result == "ok":
                    return out_path
                if result == "retry":
                    _safe_remove(out_path)
                    if attempt + 1 < attempts:
                        time.sleep(0.5 * (2 ** attempt) + random.uniform(0, 0.4))
                        continue
                    return None
                _safe_remove(out_path)
                return None
        except FileTooLargeError:
            _safe_remove(out_path)
            raise
        except DownloadCancelledError:
            _safe_remove(out_path)
            raise
        except requests.RequestException as exc:
            _safe_remove(out_path)
            if attempt + 1 < attempts:
                time.sleep(0.5 * (2 ** attempt) + random.uniform(0, 0.4))
                continue
            logger.warning("Direct CDN download failed after retries: %s", exc)
            return None
        except OSError:
            _safe_remove(out_path)
            raise

    _safe_remove(out_path)
    return None


def _download_hls_native(play_url: str, prefix: str, headers: dict | None, timeout: int,
                         *, progress=None, loop: asyncio.AbstractEventLoop | None = None,
                         cancel_check=None) -> str | None:
    """Fast HLS path through yt-dlp's NATIVE multi-fragment downloader.

    ffmpeg's own HLS demuxer fetches segments SEQUENTIALLY — one HTTP round-trip
    per segment — which turns a 300-segment playlist into a minutes-long crawl.
    yt-dlp's native HLS downloader fetches up to ``MAX_FRAGMENT_CONCURRENCY``
    segments in parallel, resumes partial fragments, and then performs a single
    copy-remux to faststart MP4. This is the same technique modern download
    managers use and is typically 3-8x faster on Twitter/Reddit/Kick/Rutube HLS.

    Silent fallback: returns None on any failure so callers keep their existing
    ffmpeg stream-copy / re-encode passes.
    """
    Path(TEMP_DIR).mkdir(parents=True, exist_ok=True)
    if cancel_check is not None:
        cancel_check()
    unique = os.urandom(6).hex()
    opts = {
        # Same progress + 🛑 hooks as every other yt-dlp download: the native
        # HLS downloader reports per-fragment bytes, which is EXACT progress
        # (each fragment carries its own Content-Length).
        **_base_opts(progress, loop),
        "format": "best",
        "noplaylist": True,
        "merge_output_format": "mp4",
        # Unique prefix token → two parallel album items can never collide on
        # the same "NA-NA.mp4" temp filename.
        "outtmpl": os.path.join(TEMP_DIR, f"{prefix}-{unique}-%(title).60s.%(ext)s"),
        "hls_prefer_ffmpeg": False,
    }
    merged_headers = tls.browser_headers()
    if headers:
        merged_headers.update(headers)
    opts["http_headers"] = merged_headers
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(play_url, download=True)
            filename = ydl.prepare_filename(info)
            if opts.get("merge_output_format") == "mp4":
                mp4 = os.path.splitext(filename)[0] + ".mp4"
                if os.path.exists(mp4):
                    filename = mp4
            base = os.path.splitext(filename)[0]
            for candidate in (base + ".mp4", base + ".mkv", base + ".ts", base + ".webm", filename):
                if os.path.exists(candidate):
                    if os.path.getsize(candidate) == 0:
                        _safe_remove(candidate)
                        return None
                    return _check_size(candidate)
        return None
    except FileTooLargeError:
        raise
    except Exception as exc:
        logger.debug("Native HLS download failed for %s: %s", str(play_url)[:120], exc)
        return None


def _hls_duration_seconds(media_url: str, headers: dict | None = None,
                          timeout: int = 15) -> float:
    """Total runtime of an HLS playlist in seconds (0 when it cannot be read).

    This is the ONE honest total an HLS stream can offer: the playlist carries
    no file size, but the sum of its ``#EXTINF`` segment durations IS the
    length of the media. It is what every HLS player uses to draw a seek bar,
    and it lets the status card show a real percentage for platforms that
    never hand out a Content-Length. A master playlist is followed to its first
    variant so the segment list is the one actually downloaded.
    """
    import requests

    if not media_url or not str(media_url).startswith("http"):
        return 0.0
    try:
        from utils import tls
        response = tls.get(media_url, headers=headers or {}, timeout=timeout)
        if response is None or getattr(response, "status_code", 0) not in (200, 206):
            return 0.0
        text = response.text or ""
        if "#EXT-X-STREAM-INF" in text:
            # master playlist: take the first variant URI and read its segments
            for line in text.splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    variant = line if line.startswith("http") else (
                        media_url.rsplit("/", 1)[0] + "/" + line)
                    return _hls_duration_seconds(variant, headers, timeout)
            return 0.0
        total = 0.0
        for line in text.splitlines():
            if line.startswith("#EXTINF:"):
                try:
                    total += float(line.split(":", 1)[1].split(",")[0])
                except (ValueError, IndexError):
                    continue
        return round(total, 2)
    except Exception as exc:
        logger.debug("HLS duration probe failed for %s: %s", str(media_url)[:120], exc)
        return 0.0


def _run_ffmpeg_with_progress(
    cmd: list[str],
    out_path: str,
    *,
    cancel_check=None,
    progress=None,
    loop: asyncio.AbstractEventLoop | None = None,
    timeout: int = 420,
    duration_s: float = 0.0,
    poll: float = 0.25,
) -> bool:
    """Run an ffmpeg download, reporting the bytes it really wrote and honouring 🛑.

    ffmpeg writes the output file while it downloads, so the size on disk is
    the honest measure of what has arrived. ``-progress pipe:1`` also gives the
    media time processed, so when the playlist duration is known the percentage
    is time-based (exactly how an HLS player computes it) and the total is the
    extrapolated final size. With no duration the percentage stays unknown and
    the card shows bytes only — never an invented number.

    Returns True when ffmpeg exited 0. Raises DownloadCancelledError as soon as
    the user presses 🛑 (the process is killed, not left running).
    """
    import threading as _threading

    with _ffmpeg_sem:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1,
        )
        state = {"out_time": 0.0, "size": 0}

        def _reader():
            try:
                for raw in proc.stdout or []:
                    line = raw.strip()
                    if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                        try:
                            micros = int(line.split("=", 1)[1] or 0)
                        except ValueError:
                            continue
                        # both keys carry microseconds in current ffmpeg
                        state["out_time"] = max(0.0, micros / 1_000_000)
                    elif line.startswith("total_size="):
                        try:
                            state["size"] = int(line.split("=", 1)[1] or 0)
                        except ValueError:
                            pass
            except Exception:
                pass

        reader = _threading.Thread(target=_reader, daemon=True)
        reader.start()
        started = time.monotonic()
        rate = _RateMeter()
        deadline = started + timeout
        last_report = 0.0
        try:
            while proc.poll() is None:
                if time.monotonic() > deadline:
                    proc.kill()
                    raise TimeoutError("ffmpeg download timed out")
                if cancel_check is not None:
                    cancel_check()
                now = time.monotonic()
                if progress is not None and loop is not None and (now - last_report) >= 0.5:
                    last_report = now
                    size = state["size"]
                    if not size:
                        try:
                            size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
                        except OSError:
                            size = 0
                    total = 0
                    pct = 0
                    if duration_s > 0 and state["out_time"] > 0 and size > 0:
                        ratio = min(1.0, state["out_time"] / duration_s)
                        pct = min(99, int(ratio * 100))
                        total = int(size / max(ratio, 0.01))
                    speed = rate.sample(size, now)
                    eta = _eta_from(speed, size, total)
                    try:
                        asyncio.run_coroutine_threadsafe(progress({
                            "pct": pct,
                            "downloaded": int(size),
                            "total": int(total),
                            "speed": speed,
                            "eta": eta,
                        }), loop)
                    except RuntimeError:
                        pass
                time.sleep(poll)
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
            raise
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
        return proc.returncode == 0


def _ffmpeg_hls_single(
    ffmpeg: str,
    media_url: str,
    out_path: str,
    effective_headers: dict,
    timeout: int,
    *,
    cancel_check=None,
    progress=None,
    loop: asyncio.AbstractEventLoop | None = None,
    duration_s: float = 0.0,
) -> str | None:
    """Download ONE concrete HLS media URL into ``out_path`` via ffmpeg.

    Two passes — a stream-copy remux (fast/lossless) then a full H.264/AAC
    re-encode — sharing the fast/resilient flag set. Extracted so the
    master-playlist resolver and the legacy raw-URL fallback use the exact same
    code path. Returns ``out_path`` on success, or None after both passes fail.
    """
    header_args = ["-headers", "\r\n".join(
        f"{k}: {v}" for k, v in (effective_headers or {}).items() if k and v
    )]
    passes = (
        ["-c:v", "copy", "-c:a", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"],
        ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"],
    )
    for pass_args in passes:
        _safe_remove(out_path)
        try:
            ok = _run_ffmpeg_with_progress(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                    "-progress", "pipe:1",
                    *header_args,
                    *_HLS_FFMPEG_FAST_FLAGS,
                    "-i", media_url,
                    *pass_args,
                    out_path,
                ],
                out_path,
                cancel_check=cancel_check,
                progress=progress,
                loop=loop,
                timeout=timeout,
                duration_s=duration_s,
            )
            if ok and os.path.exists(out_path) and os.path.getsize(out_path) >= 2048:
                return out_path
            logger.debug("HLS download pass failed for %s", str(media_url)[:120])
        except DownloadCancelledError:
            _safe_remove(out_path)
            raise
        except Exception as exc:
            logger.debug("HLS download pass crashed for %s: %s", str(media_url)[:120], exc)
    _safe_remove(out_path)
    return None


def download_hls_mp4(play_url: str, prefix: str = "xdl-hls", headers: dict | None = None,
                     timeout: int = 420, *, progress=None,
                     loop: asyncio.AbstractEventLoop | None = None,
                     cancel_check=None) -> str | None:
    """Download an HLS (.m3u8) stream into a faststart MP4 via ffmpeg.

    Generic path for platforms whose direct player asset is an HLS playlist.
    Tries a stream-copy remux first (fast and lossless), then falls back to a
    full H.264/AAC re-encode when the playlist carries codecs that copy cannot
    package. The central audio guard (_prepare_video_for_delivery) still
    verifies the result before it can ever be delivered.
    """
    if not play_url or not str(play_url).startswith("http"):
        return None
    from utils.url_safety import is_public_url

    safe, _reason = is_public_url(play_url)
    if not safe:
        logger.warning("Blocked HLS download (SSRF guard) for %s", str(play_url)[:120])
        return None

    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        return None

    if cancel_check is not None:
        cancel_check()
    # Fast path: concurrent-fragment native HLS first; the ffmpeg passes below
    # only run when the native downloader can't handle the playlist.
    native = _download_hls_native(play_url, prefix, headers, timeout,
                                  progress=progress, loop=loop, cancel_check=cancel_check)
    if native:
        return native

    Path(TEMP_DIR).mkdir(parents=True, exist_ok=True)
    fd, out_path = tempfile.mkstemp(prefix=f"{prefix}-", suffix=".mp4", dir=TEMP_DIR)
    os.close(fd)
    _safe_remove(out_path)

    # ffmpeg advertises its own Lavf user-agent by default — an obvious bot tell
    # that HLS CDNs (Twitter, Kick, Rutube, Pinterest, Vimeo, ...) fingerprint.
    # Merge a real browser UA + modern Client Hints / Fetch Metadata / Priority
    # on top of the caller's Referer/Origin so every playlist AND segment request
    # looks like a genuine Chrome fetch instead of a video tool.
    effective_headers = tls.browser_headers()
    if headers:
        effective_headers.update(headers)

    # Master-playlist resolution (the silent-video fix). If the URL is a variant
    # playlist, resolve it into concrete media URLs that actually carry audio.
    # Otherwise ffmpeg picks one rendition on its own — frequently the
    # highest-bandwidth VIDEO-ONLY variant — and the central audio guard rejects
    # a silent file that a perfectly-good muxed rendition could have avoided.
    from services import hls as hlsmod

    plans = hlsmod.resolve_hls_targets(play_url, headers=headers, timeout=min(timeout, 60))
    # One duration probe per download: it is the only honest "total" an HLS
    # stream has (playlists carry no file size), and it turns the ffmpeg
    # fallback from "no progress at all" into a real time-based percentage.
    duration_s = _hls_duration_seconds(
        (plans[0].video_uri if plans and plans[0].video_uri else play_url),
        headers=effective_headers,
    )
    for plan in plans:
        if cancel_check is not None:
            cancel_check()
        if plan.kind == "split" and plan.video_uri and plan.audio_uri:
            merged = merge_hls_video_audio(
                plan.video_uri,
                plan.audio_uri,
                prefix=prefix,
                headers=headers,
                timeout=timeout,
                cancel_check=cancel_check,
                progress=progress,
                loop=loop,
                duration_s=duration_s,
            )
            if merged:
                return merged
            continue
        if plan.video_uri:
            result = _ffmpeg_hls_single(
                ffmpeg, plan.video_uri, out_path, effective_headers, timeout,
                cancel_check=cancel_check, progress=progress, loop=loop,
                duration_s=duration_s,
            )
            if result:
                return result

    # Legacy raw-URL fallback (unchanged for plain media playlists, or when the
    # resolver could not fetch/parse the playlist): feed the original URL to
    # ffmpeg through the same shared passes.
    return _ffmpeg_hls_single(
        ffmpeg, play_url, out_path, effective_headers, timeout,
        cancel_check=cancel_check, progress=progress, loop=loop,
        duration_s=duration_s,
    )


def merge_hls_video_audio(
    video_url: str,
    audio_url: str,
    prefix: str = "xdl-merge",
    headers: dict | None = None,
    timeout: int = 420,
    *,
    cancel_check=None,
    progress=None,
    loop: asyncio.AbstractEventLoop | None = None,
    duration_s: float = 0.0,
) -> str | None:
    """Merge a video-only HLS rendition with a separate audio HLS rendition.

    Pinterest (and a few other split-DASH/HLS platforms) exposes video and
    audio as SEPARATE ``.m3u8`` playlists. A single-input ``-c copy`` remux of
    the video playlist can therefore produce a silent file. This runs ffmpeg
    with BOTH inputs (video + audio) and falls back to a full H.264/AAC
    re-encode when stream-copy cannot package the codecs.
    """
    if not video_url or not audio_url:
        return None
    from utils.url_safety import is_public_url

    for u in (video_url, audio_url):
        safe, _reason = is_public_url(u)
        if not safe:
            logger.warning("Blocked HLS merge (SSRF guard) for %s", str(u)[:120])
            return None

    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        logger.warning("HLS merge skipped: no ffmpeg available")
        return None

    Path(TEMP_DIR).mkdir(parents=True, exist_ok=True)
    fd, out_path = tempfile.mkstemp(prefix=f"{prefix}-", suffix=".mp4", dir=TEMP_DIR)
    os.close(fd)
    _safe_remove(out_path)

    # Same browser-grade header suite as the single-input HLS path: ffmpeg must
    # not fall back to its own Lavf UA when fetching the two renderings'
    # playlists + segments, or bot-gated HLS CDNs reject the merge outright.
    effective_headers = tls.browser_headers()
    if headers:
        effective_headers.update(headers)
    header_args = ["-headers", "\r\n".join(
        f"{k}: {v}" for k, v in effective_headers.items() if k and v)]

    def _inputs() -> list[str]:
        args: list[str] = []
        for stream_url in (video_url, audio_url):
            if header_args:
                args.extend(header_args)
            args.extend(_HLS_FFMPEG_FAST_FLAGS)
            args.extend(["-i", stream_url])
        return args

    passes = (
        [
            "-map", "0:v:0?",
            "-map", "1:a:0?",
            "-c:v", "copy",
            "-c:a", "copy",
            "-bsf:a", "aac_adtstoasc",
            "-movflags", "+faststart",
        ],
        [
            "-map", "0:v:0?",
            "-map", "1:a:0?",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
        ],
    )

    for pass_args in passes:
        _safe_remove(out_path)
        try:
            ok = _run_ffmpeg_with_progress(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                    "-progress", "pipe:1",
                    *_inputs(),
                    *pass_args,
                    out_path,
                ],
                out_path,
                cancel_check=cancel_check,
                progress=progress,
                loop=loop,
                timeout=timeout,
                duration_s=duration_s,
            )
            if ok and os.path.exists(out_path) and os.path.getsize(out_path) >= 2048:
                return out_path
            logger.debug(
                "HLS merge pass failed for %s + %s",
                str(video_url)[:120], str(audio_url)[:120],
            )
        except DownloadCancelledError:
            _safe_remove(out_path)
            raise
        except Exception as exc:
            logger.debug(
                "HLS merge pass crashed for %s + %s: %s",
                str(video_url)[:100], str(audio_url)[:100], exc,
            )

    _safe_remove(out_path)
    return None


def _ffmpeg_path() -> str | None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        logger.debug("imageio-ffmpeg unavailable: %s", exc)
        return None


def _ffprobe_path() -> str | None:
    return shutil.which("ffprobe")


def _has_audio_stream(path: str) -> bool | None:
    """Return whether a local media file contains an audio stream.

    Uses ffprobe when installed; otherwise falls back to ffmpeg stderr parsing.
    The project now depends on imageio-ffmpeg, so even hosts without system
    ffmpeg can still perform a real audio check.
    """
    if not path or not os.path.exists(path):
        return None
    ffprobe = _ffprobe_path()
    if ffprobe:
        try:
            with _ffmpeg_sem:
                proc = subprocess.run(
                    [
                        ffprobe,
                        "-v", "error",
                        "-select_streams", "a",
                        "-show_entries", "stream=index",
                        "-of", "json",
                        path,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=20,
                    check=False,
                )
            if proc.returncode == 0:
                payload = json.loads(proc.stdout or "{}")
                return bool(payload.get("streams"))
            logger.debug("ffprobe audio check failed for %s: %s", path, proc.stderr[:200])
        except Exception as exc:
            logger.debug("ffprobe audio check skipped for %s: %s", path, exc)

    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        return None
    try:
        with _ffmpeg_sem:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", path, "-f", "null", "-"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=25,
                check=False,
            )
        output = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
        has_audio_stream = re.search(r"stream #\S*:.*audio:", output) is not None
        has_video_stream = re.search(r"stream #\S*:.*video:", output) is not None
        if has_audio_stream:
            return True
        if has_video_stream:
            return False
        return None
    except Exception as exc:
        logger.debug("ffmpeg audio check skipped for %s: %s", path, exc)
        return None


def _require_audio_or_none(path: str | None, *, source: str = "direct",
                           allow_silent: bool = False) -> str | None:
    """Reject silent or unverifiable video files so callers fall back to yt-dlp merge.

    Fail-closed: if we cannot prove the file has an audio stream we drop it.
    Delivering a silent video is always worse than retrying through a path that
    can merge audio (yt-dlp progressive or bestvideo+bestaudio).
    """
    if not path:
        return None
    has_audio = _has_audio_stream(path)
    if allow_silent:
        # An animated GIF is a silent MP4 by definition: silence is the correct
        # output there. False means "readable video, no audio stream" (that is
        # exactly the probe's contract); None means unverifiable, which still
        # fails closed.
        return path if has_audio is not None else None
    if has_audio is False:
        logger.warning("Rejected %s download without audio stream: %s", source, path)
        _safe_remove(path)
        return None
    if has_audio is None:
        logger.warning("Rejected %s download because audio stream could not be verified: %s", source, path)
        _safe_remove(path)
        return None
    return path


def _remux_mp4_faststart(path: str, cancel_check=None) -> str:
    """Copy-remux MP4 for Telegram streaming compatibility without re-encoding.

    Keeps the operation cheap (`-c copy`) while moving metadata to the front of
    the file. If ffmpeg is unavailable or remux fails, the original verified file
    is kept. ``cancel_check`` is polled every 50ms so the 🛑 button also stops a
    long remux instead of blocking for up to 90s.
    """
    ffmpeg = _ffmpeg_path()
    if not ffmpeg or not path or not os.path.exists(path):
        return path
    ext = os.path.splitext(path)[1].lower()
    if ext not in {".mp4", ".m4v", ".mov"}:
        return path
    fd, out_path = tempfile.mkstemp(prefix="xdl-faststart-", suffix=".mp4", dir=TEMP_DIR)
    os.close(fd)
    try:
        ok = _run_process_cancellable(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-i", path,
                "-map", "0:v:0?",
                "-map", "0:a:0?",
                "-c", "copy",
                "-movflags", "+faststart",
                out_path,
            ],
            cancel_check,
            timeout=90,
        )
        if not ok or not os.path.exists(out_path) or os.path.getsize(out_path) < 2048:
            logger.debug("ffmpeg faststart remux skipped for %s (returncode=%s)", path, ok)
            _safe_remove(out_path)
            return path
        # Never replace a verified audio file with a silent remux.
        if _has_audio_stream(out_path) is False:
            logger.warning("Faststart remux produced no audio; keeping original: %s", path)
            _safe_remove(out_path)
            return path
        _check_size(out_path)
        _safe_remove(path)
        return out_path
    except Exception as exc:
        logger.debug("ffmpeg faststart remux failed for %s: %s", path, exc)
        _safe_remove(out_path)
        return path


# ---------------------------------------------------------------------------
# Post-download guard idempotency registry.
#
# ``_prepare_video_for_delivery`` (reached via ``prepare_video_async``) is the
# project's single "verify audio + faststart-remux" gate. It is applied from
# TWO layers:
#   1. inside every specialized engine, once PER DIRECT CANDIDATE, so a silent
#      CDN URL is rejected and the next candidate is tried; and
#   2. inside the public :func:`download_video` chokepoint, as the final net.
# The result is that a successfully downloaded file historically went through
# ``ffprobe`` + an ffmpeg ``faststart`` remux TWICE on every delivery — each a
# real subprocess (up to 20s of probbing plus a full-file copy remux) that also
# holds one of the bounded ``_ffmpeg_sem`` slots. That doubled post-processing
# time and halved effective ffmpeg throughput under concurrency for no benefit.
#
# This registry records the (absolute path → stat identity) of files that have
# ALREADY passed the full guard, so the chokepoint's second pass becomes a cheap
# no-op while the per-candidate guard inside engines is preserved exactly as
# before. The identity check (mtime_ns + size) guarantees a file that was later
# replaced or modified is never wrongly skipped; stale entries are dropped once
# the file is deleted and the whole map is bounded so a long-lived process never
# leaks memory. Invariant relied upon: the chokepoint is always the LAST guard
# call for a file, so a recorded file is always already faststart-remuxed when
# the caller asks for ``allow_large=False``.
_prepare_lock = threading.Lock()
_prepared_files: dict[str, tuple[int, int]] = {}
_PREPARED_FILES_MAX = 512


def _file_stat_identity(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _was_prepared(path: str) -> bool:
    key = os.path.abspath(path)
    identity = _file_stat_identity(path)
    with _prepare_lock:
        recorded = _prepared_files.get(key)
        if recorded is None:
            return False
        if identity is None:
            # File was deleted after upload — drop the stale marker.
            _prepared_files.pop(key, None)
            return False
        return identity == recorded


def _record_prepared(path: str) -> None:
    identity = _file_stat_identity(path)
    if identity is None:
        return
    key = os.path.abspath(path)
    with _prepare_lock:
        if key not in _prepared_files and len(_prepared_files) >= _PREPARED_FILES_MAX:
            # Bounded memory: evict the oldest entry (dicts keep insertion order).
            _prepared_files.pop(next(iter(_prepared_files)), None)
        _prepared_files[key] = identity


def _prepare_video_for_delivery(
    path: str | None,
    *,
    source: str = "video",
    allow_large: bool = False,
    cancel_check=None,
    allow_silent: bool = False,
) -> str | None:
    """Final guard before Telegram upload/cache: verify audio and optimize MP4.

    When ``allow_large`` is set we skip the faststart remux (which enforces the
    size limit) and keep the oversized file intact so the caller can split it
    into Telegram-friendly parts afterwards. ``cancel_check`` makes the optional
    faststart remux honour the 🛑 button.

    Idempotent: a file that already passed the guard (recorded in
    ``_prepared_files``) is returned immediately, so the engine-level
    per-candidate verification and the public ``download_video`` chokepoint
    never run the same expensive ``ffprobe`` + ``faststart`` remux twice on one
    file.
    """
    if not path:
        return None
    if _was_prepared(path):
        return path
    path = _require_audio_or_none(path, source=source, allow_silent=allow_silent)
    if not path:
        return None
    result = path if allow_large else _remux_mp4_faststart(path, cancel_check=cancel_check)
    if result:
        _record_prepared(result)
    return result


async def prepare_video_async(
    path: str | None,
    *,
    source: str = "video",
    allow_large: bool = False,
    cancel_check=None,
    loop: asyncio.AbstractEventLoop | None = None,
    allow_silent: bool = False,
) -> str | None:
    """Non-blocking twin of :func:`_prepare_video_for_delivery`.

    The synchronous guard runs ffprobe (an up-to-20s subprocess) plus a ffmpeg
    faststart remux (a 50ms-polling subprocess up to 90s). Running those on the
    asyncio event loop freezes the ENTIRE bot — other users' buttons, queued
    downloads and analysis requests all stall behind one ffmpeg run. This helper
    moves the same work onto the shared download executor so the event loop stays
    responsive under load. ``functools.partial`` resolves the module-level
    function lazily, so test monkeypatches of ``_prepare_video_for_delivery``
    keep working exactly as before.
    """
    from middlewares.concurrency import get_executor

    loop = loop or asyncio.get_running_loop()
    return await loop.run_in_executor(
        get_executor(),
        functools.partial(
            _prepare_video_for_delivery,
            path,
            source=source,
            allow_large=allow_large,
            allow_silent=allow_silent,
            cancel_check=cancel_check,
        ),
    )


def extract_audio_mp3(path: str, bitrate: str = "192", cancel_check=None) -> str | None:
    """Extract the audio track of a local video to MP3 via ffmpeg.

    Used by platforms (e.g. Instagram) whose direct yt-dlp audio resolution is
    weak: instead grab the verified video through the robust video path, then
    transcode its audio track locally. Returns None on any failure.
    ``cancel_check`` is polled every 50ms so 🛑 aborts an in-flight transcode.
    """
    ffmpeg = _ffmpeg_path()
    if not ffmpeg or not path or not os.path.exists(path):
        return None
    rate = _valid_audio_bitrate(bitrate)
    fd, out_path = tempfile.mkstemp(prefix="xdl-audio-", suffix=".mp3", dir=TEMP_DIR)
    os.close(fd)
    _safe_remove(out_path)
    try:
        ok = _run_process_cancellable(
            [
                ffmpeg, "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-i", path,
                "-vn",
                "-acodec", "libmp3lame",
                "-b:a", f"{rate}k",
                "-f", "mp3",
                out_path,
            ],
            cancel_check,
            timeout=300,
        )
        if not ok or not os.path.exists(out_path) or os.path.getsize(out_path) < 2048:
            logger.debug("ffmpeg audio extract failed for %s (returncode=%s)", path, ok)
            _safe_remove(out_path)
            return None
        return out_path
    except Exception as exc:
        logger.debug("ffmpeg audio extract failed for %s: %s", path, exc)
        _safe_remove(out_path)
        return None


def _download_sync(url: str, opts: dict) -> str | None:
    return _download_sync_impl(url, opts, check_size=True)


def _download_sync_no_limit(url: str, opts: dict) -> str | None:
    """Same as _download_sync but keeps files that exceed the size limit.

    Large videos are later split into Telegram-friendly parts instead of being
    deleted and reported as failures.
    """
    return _download_sync_impl(url, opts, check_size=False)


def _download_sync_impl(url: str, opts: dict, check_size: bool) -> str | None:
    Path(TEMP_DIR).mkdir(parents=True, exist_ok=True)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)
            if opts.get("merge_output_format") == "mp4":
                mp4 = os.path.splitext(filename)[0] + ".mp4"
                if os.path.exists(mp4):
                    filename = mp4
            # audio postprocessors can change extension
            base = os.path.splitext(filename)[0]
            for candidate in (base + ".mp3", base + ".m4a", base + ".mp4", filename):
                if os.path.exists(candidate):
                    if os.path.getsize(candidate) == 0:
                        _safe_remove(candidate)
                        raise EmptyFileError(
                            "yt-dlp produced a zero-byte file (CDN rejected fragments)"
                        )
                    return candidate if not check_size else _check_size(candidate)
        return None
    except EmptyFileError:
        raise
    except Exception as exc:
        if _is_empty_file_error(exc):
            raise EmptyFileError(str(exc)) from exc
        raise


def _is_empty_file_error(exc: BaseException | None) -> bool:
    """True when yt-dlp's fragmented downloader wrote zero bytes.

    yt-dlp's FragmentFD reports "The downloaded file is empty" when every
    HLS/DASH fragment either failed silently or was served as an empty body
    (expired CDN token, geo/agent block, region restriction). No format
    selector can fix that for the SAME target URL — the right move is to
    advance to the next target/candidate instead of burning retries.
    """
    if isinstance(exc, EmptyFileError):
        return True
    text = str(exc or "").lower()
    return "file is empty" in text or "empty file" in text


def _is_youtube_bot_check(exc: BaseException | None) -> bool:
    """True when YouTube refused the request with a login / human-verification gate.

    These failures are identical across every ``player_client`` profile — the
    fix is a different video or an owner-supplied cookie/PO token, NOT another
    retry. Recognising them lets the download loops abort after the first hit.
    """
    text = str(exc or "").lower()
    return any(k in text for k in (
        "sign in to confirm", "not a bot", "login required",
        "age-restricted", "members-only", "this video is private",
        "private video", "sign in", "cookies",
    ))


def _is_youtube_format_error(exc: BaseException | None) -> bool:
    """True for "Requested format is not available" (not a network failure)."""
    text = str(exc or "").lower()
    return "requested format" in text and "not available" in text


def is_cdn_rejection(exc: BaseException | None) -> bool:
    """Public counterpart of :func:`_is_empty_file_error` for the UI layer.

    Returns True when an error means the host CDN rejected the media fragments —
    either through the typed ``DownloadImpossibleError(empty_file=True)`` marker
    or through the raw yt-dlp string ("The downloaded file is empty"). The
    Telegram handler uses this so a cryptic technical reason never leaks to a
    user, no matter which layer surfaced the failure.
    """
    if isinstance(exc, DownloadImpossibleError) and bool(getattr(exc, "empty_file", False)):
        return True
    return _is_empty_file_error(exc)


def _video_format_candidates(format_id: str = "best") -> list[str]:
    """Build yt-dlp format fallbacks that prefer video+audio merged output.

    Accepts three input shapes:

      * a FULL yt-dlp selector (contains ``/ [ +``) — YouTube quality rows
        carry these; use them verbatim instead of nesting them inside
        ``bestvideo[format_id=<selector>]`` (the old nesting produced the
        bogus "Requested format is not available" on Smart Download);
      * a height label (``1080p`` / ``720p``) or ``best``/``hd``/``sd`` —
        translate it into a capped bestvideo+bestaudio merge chain;
      * a concrete format id (``137`` …) from a non-YouTube scraper — keep
        the legacy nesting behaviour.

    Every chain ends in ``bestvideo*+bestaudio*/best*`` so a split-only stream
    (video and audio in SEPARATE renditions with no combined format) never
    raises "Requested format is not available"; the central audio guard
    rejects silent output afterwards instead.
    """
    requested = str(format_id or "best").strip()
    merged_best = (
        "bestvideo[ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]"
        "/bestvideo[ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo+bestaudio"
        "/best[acodec!=none][vcodec!=none]"
        "/bestvideo*+bestaudio*/best*"
    )
    merged_720 = (
        "bestvideo[height<=720][ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]"
        "/bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo[height<=720]+bestaudio"
        "/best[height<=720][acodec!=none][vcodec!=none]"
        "/best[height<=720]"
        "/bestvideo*+bestaudio*/best*"
    )
    safe_small = (
        "best[height<=720][acodec!=none][vcodec!=none]"
        "/best[acodec!=none][vcodec!=none]"
        "/bestvideo*+bestaudio*/best*"
    )

    # A full yt-dlp selector already — pass through unchanged (Smart Download).
    if any(ch in requested for ch in ("/", "[", "+")):
        return [requested, merged_720, merged_best, safe_small]

    lowered = requested.lower()
    # Only "1080p"-style labels are height caps; a bare numeric "137" is a
    # concrete yt-dlp format id and must keep the legacy nesting behaviour.
    height_m = re.search(r"(\d{3,4})p\b", lowered)
    height = int(height_m.group(1)) if height_m else 0
    synthetic = lowered in {"best", "best_quality", "hd", "high", "sd", "max", "highest"}
    if synthetic or height:
        if height:
            capped = (
                f"bestvideo[height<={height}][ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]"
                f"/bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]"
                f"/bestvideo[height<={height}]+bestaudio"
                f"/best[height<={height}][acodec!=none][vcodec!=none]"
                f"/best[height<={height}]"
                "/bestvideo*+bestaudio*/best*"
            )
            return [capped, merged_720, merged_best, safe_small]
        return [merged_best, merged_720, safe_small]

    # Concrete format id from a non-YouTube scraper.
    return [
        f"{requested}+bestaudio[ext=m4a]/{requested}+bestaudio/bestvideo[format_id={requested}]+bestaudio",
        merged_720,
        merged_best,
        safe_small,
    ]


def _youtube_client_candidates() -> list[str]:
    return _safe_youtube_clients()


async def _generic_download_video(url: str, format_id: str = "best", quality_label: str = "best", progress=None, play_url: str | None = None, allow_large: bool = False) -> str | None:
    loop = asyncio.get_running_loop() if progress else None
    cancel_check = getattr(progress, "cancel_check", None)
    host = urlparse(url).netloc.lower()
    formats = _video_format_candidates(format_id)
    _force_page = _force_page_download(url)
    targets: list[tuple[str, str]] = []
    if not _force_page and play_url and play_url != url:
        # Direct CDN URLs are often video-only. Try them first for speed, but if
        # audio verification fails, fall back to the canonical page URL so yt-dlp
        # can locate and merge bestaudio.
        targets.append((play_url, "direct-play-url"))
    # Facebook's direct URLs are video-only; always start from the page URL so
    # yt-dlp merges bestvideo+bestaudio (see _FORCE_PAGE_DOWNLOAD_HOSTS).
    targets.append((url, "page-url"))
    last_error: Exception | None = None

    for target, target_kind in targets:
        if "youtu" in host and target_kind == "page-url":
            client_profiles = _youtube_client_profiles()
        else:
            client_profiles = [("default", [YTDLP_CLIENT] if YTDLP_CLIENT else [])]
        # A single dead target (the CDN rejected every fragment) must not burn
        # the remaining format/profile candidates on the SAME URL — mark it dead
        # and advance to the next target. This also covers YouTube's multi-profile
        # matrix, where a bare `break` would only leave the format loop and then
        # re-run every selector on the next profile.
        target_dead = False
        for profile_name, clients in client_profiles:
            if target_dead:
                break
            for fmt in formats:
                if target_dead:
                    break
                if cancel_check is not None:
                    cancel_check()
                opts = {**_base_opts(progress, loop), "format": fmt, "merge_output_format": "mp4", "noplaylist": True}
                if _force_page and "cookiefile" not in opts and "cookiesfrombrowser" not in opts:
                    try:
                        from services.facebook_scraper import cookie_file as _fb_cookie_file
                        _fbcf = _fb_cookie_file()
                        if _fbcf:
                            opts["cookiefile"] = _fbcf
                    except Exception:
                        pass
                if clients:
                    opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = clients
                try:
                    sync_fn = _download_sync_no_limit if allow_large else _download_sync
                    path = await _run_sync(sync_fn, target, opts)
                    path = await prepare_video_async(
                        path,
                        source=f"yt-dlp:{target_kind}",
                        allow_large=allow_large,
                        cancel_check=cancel_check,
                        loop=loop,
                    )
                    if path:
                        if target_kind != "page-url" or fmt != formats[0] or profile_name != client_profiles[0][0]:
                            logger.info(
                                "Download fallback succeeded: target=%s profile=%s clients=%s format=%s url=%s",
                                target_kind, profile_name, clients, fmt, url[:100],
                            )
                        return path
                    if target_kind == "direct-play-url":
                        logger.info("Direct play_url produced no verified audio; trying page URL for merge: %s", url[:100])
                        target_dead = True
                        break
                except FileTooLargeError:
                    raise
                except DownloadCancelledError:
                    raise
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "Download attempt failed target=%s profile=%s clients=%s format=%s url=%s error=%s",
                        target_kind, profile_name, clients, fmt, url[:100], exc,
                    )
                    if _is_empty_file_error(exc):
                        logger.info(
                            "Empty-file/CDN rejection on target=%s; skipping to next target for %s",
                            target_kind, url[:100],
                        )
                        target_dead = True
                        break
                    if "youtu" in host and _is_youtube_bot_check(exc):
                        # Same gate on EVERY player profile — stop the matrix now.
                        raise DownloadImpossibleError(
                            "YouTube requested sign-in / human verification for this content. "
                            "Supply cookies or a PO token, or send a different link.",
                            bot_check=True,
                        )
                    if _is_youtube_format_error(exc) and fmt == formats[-1]:
                        # The universal `bestvideo*+bestaudio*/best*` tail also
                        # reported no available format → zero playable streams.
                        raise DownloadImpossibleError(
                            "YouTube returned no playable format for this video.",
                            format_exhausted=True,
                        )
                    continue

    if last_error:
        if _is_empty_file_error(last_error):
            raise DownloadImpossibleError(
                "The media stream returned zero data — the host CDN rejected or "
                "expired the segment URLs. Try again in a moment, pick a lower "
                "quality, or send a different link.",
                empty_file=True,
            )
        raise last_error
    raise DownloadImpossibleError(
        "No downloadable video stream returned after all formats and fallbacks were exhausted"
    )


def _valid_audio_bitrate(value: str | None) -> str:
    raw = str(value or "").strip()
    return raw if raw.isdigit() and 32 <= int(raw) <= 320 else "192"


def _audio_format_candidates() -> list[str]:
    """Layered audio format fallbacks — m4a-first, then bitrate-tight, then any audio."""
    return [
        "bestaudio[ext=m4a]/bestaudio[acodec!=none]/bestaudio/best[acodec!=none]/best",
        "bestaudio[abr<=256]/bestaudio[abr<=192]/bestaudio/best[acodec!=none]/best",
        "best[acodec!=none]/bestaudio/best",
    ]


async def _generic_download_audio(url: str, progress=None, bitrate: str | None = None) -> str | None:
    """Bullet-proof audio/music download with client-profile + format fallbacks.

    YouTube is the only engine that is player-client sensitive; for every other
    platform a single default profile suffices and we simply walk the format
    candidates. Every attempt runs inside yt-dlp's own network retries, so this
    adds a second layer instead of replacing a failed one-off call.
    """
    loop = asyncio.get_running_loop() if progress else None
    cancel_check = getattr(progress, "cancel_check", None)
    preferred_quality = _valid_audio_bitrate(bitrate or AUDIO_BITRATE)
    host = urlparse(url).netloc.lower()
    formats = _audio_format_candidates()

    if "youtu" in host:
        client_profiles = _youtube_client_profiles()
    else:
        client_profiles = [("default", [YTDLP_CLIENT] if YTDLP_CLIENT else [])]

    last_error: Exception | None = None
    # Like the video path: when the host CDN rejects every fragment (empty
    # file), no audio format selector can repair the SAME URL — stop walking
    # profiles/selectors and surface a clear message instead.
    stream_rejected = False
    for profile_name, clients in client_profiles:
        if stream_rejected:
            break
        for fmt in formats:
            if stream_rejected:
                break
            if cancel_check is not None:
                cancel_check()
            opts = {
                **_base_opts(progress, loop),
                "format": fmt,
                "noplaylist": True,
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": preferred_quality,
                    },
                    # Embed title/artist metadata so delivered MP3s show proper
                    # tags in music players instead of "Unknown - Unknown".
                    {"key": "FFmpegMetadata"},
                ],
            }
            if clients and "youtu" in host:
                opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = clients
            try:
                path = await _run_sync(_download_sync, url, opts)
                if path:
                    if profile_name != client_profiles[0][0] or fmt != formats[0]:
                        logger.info(
                            "Audio fallback succeeded: profile=%s clients=%s format=%s url=%s",
                            profile_name, clients, fmt, url[:100],
                        )
                    return path
            except FileTooLargeError:
                raise
            except DownloadCancelledError:
                raise
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Audio attempt failed profile=%s clients=%s format=%s url=%s error=%s",
                    profile_name, clients, fmt, url[:100], exc,
                )
                if _is_empty_file_error(exc):
                    stream_rejected = True
                    break
                if "youtu" in host and _is_youtube_bot_check(exc):
                    raise DownloadImpossibleError(
                        "YouTube requested sign-in / human verification for this audio. "
                        "Supply cookies or a PO token, or send a different link.",
                        bot_check=True,
                    )
                continue

    if last_error:
        if _is_empty_file_error(last_error):
            raise DownloadImpossibleError(
                "The media stream returned zero data — the host CDN rejected or "
                "expired the segment URLs. Try again in a moment or send a different link.",
                empty_file=True,
            )
        raise last_error
    raise DownloadImpossibleError(
        "No downloadable audio stream returned after all formats and fallbacks were exhausted"
    )


def measure_media_size(url: str, referer: str | None = None, timeout: float = 6.0) -> int:
    """Exact byte size of a resolved media URL, or 0 when the CDN won't say.

    One ranged GET (``Range: bytes=0-0``) through the browser-TLS client: the
    ``Content-Range`` header carries the real total. A HEAD is not enough —
    several CDNs (TikTok's and Instagram's included) answer HEAD without a
    length or refuse it outright.

    This is what lets the quality card show "1.5 MB" BEFORE the user presses
    anything, instead of only after the transfer has already finished.
    """
    if not url:
        return 0
    # An HLS master answers with the PLAYLIST's own length (a few hundred
    # bytes), not the video's: measuring it would put "508 B" on the card for a
    # 200 MB video. No size is the honest answer for a manifest.
    if ".m3u8" in url.split("?", 1)[0].lower():
        return 0
    headers = tls.browser_headers(referer=referer) if hasattr(tls, "browser_headers") else {}
    headers = dict(headers or {})
    headers["Range"] = "bytes=0-0"
    try:
        response = tls.get(url, headers=headers, timeout=timeout, stream=True)
    except Exception as exc:
        logger.debug("size probe failed (%s): %s", url[:80], exc)
        return 0
    if response is None:
        return 0
    try:
        hdrs = getattr(response, "headers", {}) or {}
        content_range = str(hdrs.get("Content-Range") or hdrs.get("content-range") or "")
        match = re.search(r"/\s*(\d+)\s*$", content_range)
        if match:
            return int(match.group(1))
        length = str(hdrs.get("Content-Length") or hdrs.get("content-length") or "")
        if length.isdigit() and int(length) > 1:
            return int(length)
        return 0
    finally:
        try:
            response.close()
        except Exception:
            pass


def annotate_media_size(info: dict | None, referer: str | None = None) -> dict | None:
    """Stamp the real byte size on an analyzed info dict and its qualities.

    Best effort by design: a CDN that refuses the probe leaves the card exactly
    as it was (no size), never a failed analysis.
    """
    if not info or info.get("filesize"):
        return info
    # A multi-rendition resolver (ok.ru, Rumble, Vimeo) lists several different
    # files: one probe of the best one would stamp "3.2 GB" on the 144p row too.
    # No size beats a size attached to the wrong rendition.
    distinct = {
        c for c in (info.get("video_candidates") or [])
        if isinstance(c, str) and c.startswith("http")
    }
    if len(distinct) > 1:
        return info
    target = info.get("play_url") or ""
    if not target:
        items = info.get("album_items") or []
        if items and isinstance(items[0], dict):
            target = items[0].get("url") or items[0].get("play_url") or ""
    if not target:
        return info
    # A platform that hands over real per-rendition URLs (TikTok's 1080/720/576
    # ladder) gets one probe per rendition, so each button carries its OWN size
    # instead of the best file's size copied onto every row.
    per_row: dict[int, int] = {}
    rows = [q for q in (info.get("qualities") or []) if isinstance(q, dict)]
    if len(rows) > 1:
        for index, row in enumerate(rows[:4]):
            row_url = row.get("play_url") or ""
            if not isinstance(row_url, str) or not row_url.startswith("http"):
                # A row with no url of its own (the "best"/audio rows) stays
                # unmeasured rather than borrowing another rendition's size.
                continue
            measured_row = measure_media_size(row_url, referer=referer or info.get("url"))
            if measured_row:
                per_row[index] = measured_row
    if per_row:
        try:
            from utils.helpers import format_size as _fmt
        except Exception:
            _fmt = lambda n: f"{int(n) // 1024} KB"
        for index, measured_row in per_row.items():
            row = rows[index]
            row["filesize"] = int(measured_row)
            row["filesize_text"] = _fmt(int(measured_row))
            row["measured"] = True
        info["measured"] = True
        return info

    size = measure_media_size(target, referer=referer or info.get("url"))
    if not size:
        return info
    try:
        from utils.helpers import format_size

        size_text = format_size(int(size))
    except Exception:
        size_text = f"{int(size) // 1024} KB"
    info["filesize"] = int(size)
    info["filesize_text"] = size_text
    info["measured"] = True
    for quality in info.get("qualities") or []:
        if isinstance(quality, dict) and not quality.get("filesize"):
            quality["filesize"] = int(size)
            quality["filesize_text"] = size_text
            quality["measured"] = True
    return info


def _normalize_tiktok_info(raw: dict, original_url: str) -> dict:
    """Normalize TikTok scraper output into the downloader contract."""
    images = raw.get("images") or []
    album_items = raw.get("album_items") or []
    image_url = raw.get("image_url") or (images[0] if images else None)
    play_url = raw.get("play_url") or raw.get("video_url") or raw.get("download_url")
    media_type = "album" if album_items or len(images) > 1 else ("image" if image_url and not play_url else "video")
    normalized = {
        "url": raw.get("webpage_url") or original_url,
        "title": raw.get("title") or raw.get("desc") or "TikTok media",
        "uploader": raw.get("uploader") or raw.get("author") or "TikTok",
        "duration": _format_duration(raw.get("duration")),
        "platform": "TikTok",
        "media_type": media_type,
        "thumbnail": raw.get("thumbnail") or image_url,
        "qualities": [{"label": "best", "format_id": "best"}] if play_url or media_type == "video" else [],
        "media_id": raw.get("id") or raw.get("aweme_id"),
        "downloadable": bool(play_url or image_url or album_items or images),
        "play_url": play_url,
        "image_url": image_url,
        "album_items": album_items or [{"url": img, "title": raw.get("title") or "TikTok image", "type": "image"} for img in images],
    }
    normalized["intelligence"] = build_content_intelligence(normalized, raw)
    return normalized


def _select_engine(url: str):
    """Choose a platform-specific engine lazily to avoid import cycles."""
    from services.engines import registered_engines
    from services.engines.base import first_match
    from services.engines.platforms import UniversalEngine

    return first_match(url, registered_engines(), UniversalEngine())


def _format_height_candidates(formats) -> list:
    """Extract real video quality candidates from raw yt-dlp format rows.

    Only rows that actually carry a video stream (``vcodec`` not ``none``) and a
    numeric height are considered. Audio-only rows and placeholder rows are
    excluded so the keyboard can never advertise a quality that does not exist.
    """
    out: list[dict] = []
    for f in formats or []:
        if not isinstance(f, dict):
            continue
        if f.get("vcodec") in (None, "none"):
            continue
        try:
            height = int(f.get("height") or 0)
        except (TypeError, ValueError):
            height = 0
        if height <= 0:
            continue
        out.append({
            "label": f"{height}p",
            "format_id": str(f.get("format_id") or "best"),
            "has_audio": f.get("acodec") not in (None, "none"),
        })
    return out


def _heights_from_urls(*urls) -> list[int]:
    """Parse concrete video heights embedded in CDN filenames (e.g. Reddit's DASH_720)."""
    heights: list[int] = []
    for value in urls or []:
        url = str(value or "")
        if not url.startswith("http"):
            continue
        m = re.search(r"DASH_(\d{3,4})", url)
        if m:
            heights.append(int(m.group(1)))
            continue
        m = re.search(r"(\d{3,4})x(\d{3,4})", url)
        if m:
            heights.append(min(int(m.group(1)), int(m.group(2))))
    return heights


def _collect_quality_candidates(info: dict) -> list:
    """Gather every real, probed quality hint from an analyzed media result.

    Sources, in order of confidence:
      1. Existing ``qualities`` entries (YouTube already builds safe selectors,
         and generic yt-dlp analysis already probed every DASH/HLS rendition).
      2. Raw ``formats`` rows that carry a true video stream + height.
      3. Single-file direct height hints (``direct_height`` on Facebook/others).
      4. Concrete heights embedded in CDN URLs (``DASH_720``, ``1920x1080``).

    Fake labels (``Best`` / ``HD``) are left for ``normalize_qualities`` to drop;
    this function's job is only to widen the real signal, never to invent one.
    """
    candidates: list[dict] = [
        q for q in (info.get("qualities") or []) if isinstance(q, dict)
    ]
    candidates.extend(_format_height_candidates(info.get("formats")))

    try:
        direct_height = int(info.get("direct_height") or 0)
    except (TypeError, ValueError):
        direct_height = 0
    if direct_height > 0:
        candidates.append({"label": f"{direct_height}p", "format_id": "best"})

    for key in ("play_url", "hd_url", "sd_url"):
        for height in _heights_from_urls(info.get(key)):
            candidates.append({"height": height, "format_id": "best"})

    return candidates


def _finalize_analysis(info: dict | None) -> dict | None:
    """Sanitize and probe qualities for every platform before the UI renders.

    Every analysis result — no matter which engine produced it — passes through
    one quality gate: only standard, real resolutions (144p–2160p) that were
    actually seen in formats, scraper height fields, or CDN URLs survive.
    ``Best``/``HD`` labels are dropped, so the inline keyboard only advertises
    qualities that genuinely exist on the media. The intelligence card is kept
    in sync with the final list.
    """
    if not info:
        return None
    info["qualities"] = normalize_qualities(_collect_quality_candidates(info))

    # Shared guarantee for EVERY engine: a result that carries no media and no
    # reason is a bug, not a success. Dozens of wrapper engines (the whole
    # EmbedFallbackEngine family) used to return exactly that, so the bot showed
    # an empty media card and the user had nothing to tap and nothing to read.
    if not (info.get("play_url") or info.get("image_url") or info.get("album_items")
            or info["qualities"]) and not info.get("error_reason"):
        info["error_reason"] = "media_unavailable"
        info["user_message_key"] = "media_unavailable"

    intel = info.get("intelligence")
    if isinstance(intel, dict):
        qs = info["qualities"]
        best = qs[-1]["label"] if qs else "best"
        intel["best_quality"] = best
        intel["available_qualities"] = [q["label"] for q in qs]
        details = []
        for detail in intel.get("details") or []:
            if isinstance(detail, str) and detail.startswith("Best quality:"):
                details.append(f"Best quality: {best}")
            else:
                details.append(detail)
        intel["details"] = details
    return info


async def analyze_url(url: str) -> dict | None:
    engine = _select_engine(url)
    try:
        info = await engine.analyze(url)
    except DownloadCancelledError:
        raise
    except Exception as exc:
        logger.warning("Engine analyze failed (%s) for %s: %s", getattr(engine, "name", "unknown"), url[:120], exc)
        info = await _generic_analyze_url(url)
    if not info:
        # Hardening: transient extractor/network hiccups are common on busy
        # platforms. One delayed retry through the generic yt-dlp path recovers
        # a meaningful share of first-pass failures without user-visible cost.
        await asyncio.sleep(0.8)
        try:
            info = await _generic_analyze_url(url)
            if info:
                logger.info("Analysis retry succeeded for %s", url[:100])
        except Exception as exc:
            logger.warning("Analysis retry failed for %s: %s", url[:120], exc)
            info = None
    if not info:
        # Shared guarantee: EVERY link gets a reason. Returning None made the bot
        # fall back to the generic "analysis failed" with nothing to act on,
        # which is what every wrapper engine did when its resolver found nothing.
        info = {
            "platform": _platform(url),
            "media_type": "unknown",
            "url": url,
            "webpage_url": url,
            "media_id": "",
            "qualities": [],
            "audio_formats": [],
            "album_items": [],
            "image_url": None,
            "requires_login": False,
            "error_reason": "media_unavailable",
            "user_message_key": "media_unavailable",
            "provider_candidates": [{"provider": "generic", "ok": False}],
            "engine_profile": "no-provider-returned-media",
        }
    return _finalize_analysis(info)


async def download_video(url: str, format_id: str = "best", quality_label: str = "best", progress=None, play_url: str | None = None, allow_large: bool = False) -> str | None:
    # ALWAYS run the platform engine first. The old `allow_large` shortcut
    # silently bypassed every scraper-first engine (Pinterest above all, but
    # also TikTok / Instagram / Facebook / Reddit) whenever auto-split was
    # enabled — which is the DEFAULT. Pinterest videos therefore went straight
    # into generic yt-dlp, which cannot resolve its video pins reliably, while
    # images flowed through a different path (download_image) and kept working.
    engine = _select_engine(url)
    cancel_check = getattr(progress, "cancel_check", None)
    try:
        path = await engine.download_video(url, format_id, quality_label, progress, play_url)
        path = await prepare_video_async(
            path,
            source=f"engine:{getattr(engine, 'name', 'unknown')}",
            allow_large=allow_large,
            cancel_check=cancel_check,
        )
        if path:
            return path
        logger.warning("Engine returned no verified-audio video (%s); forcing generic merge fallback for %s", getattr(engine, "name", "unknown"), url[:120])
        return await _generic_download_video(url, format_id, quality_label, progress, None, allow_large=allow_large)
    except FileTooLargeError:
        if allow_large:
            # The engine located a real stream but its direct downloader enforces
            # the byte cap. With auto-split enabled retry through the no-limit
            # generic path so the large file is kept and split, never dropped.
            logger.warning("Engine hit size cap (%s); retrying no-limit generic for %s", getattr(engine, "name", "unknown"), url[:120])
            return await _generic_download_video(url, format_id, quality_label, progress, None, allow_large=True)
        raise
    except DownloadCancelledError:
        raise
    except DownloadImpossibleError:
        # The engine already walked its direct candidates AND exhausted the
        # generic fallback. Re-running it here would double the wait on a dead
        # URL — surface the clear result instead.
        raise
    except Exception as exc:
        logger.warning("Engine video download failed (%s) for %s: %s", getattr(engine, "name", "unknown"), url[:120], exc)
        return await _generic_download_video(url, format_id, quality_label, progress, None, allow_large=allow_large)


async def download_audio(url: str, progress=None, bitrate: str | None = None) -> str | None:
    from services.engines.base import PlatformEngine

    requested = _valid_audio_bitrate(bitrate or AUDIO_BITRATE)
    cancel_check = getattr(progress, "cancel_check", None)
    last_error: Exception | None = None
    generic_exhausted = False

    # Platform audio overrides only run for default-bitrate requests; explicit
    # high-bitrate requests (e.g. 320) go straight to the reliable yt-dlp/ffmpeg
    # path. A real override is detected by checking the engine replaced the base
    # implementation, which avoids a redundant duplicate yt-dlp pass.
    use_engine = requested == AUDIO_BITRATE and requested != AUDIO_BITRATE_HIGH
    engine = _select_engine(url) if use_engine else None
    if engine is not None and type(engine).download_audio is not PlatformEngine.download_audio:
        try:
            path = await engine.download_audio(url, progress)
            if path:
                return path
        except FileTooLargeError:
            raise
        except DownloadCancelledError:
            raise
        except DownloadImpossibleError as exc:
            # The engine override already exhausted the generic audio path
            # (e.g. SoundCloud's override IS `_generic_download_audio`). Never
            # rerun it. An empty CDN rejection means the video->audio fallback
            # below would hit the SAME dead CDN, so surface it immediately.
            generic_exhausted = True
            last_error = exc
            if exc.empty_file:
                raise
            logger.warning("Engine audio download exhausted (%s) for %s: %s", getattr(engine, "name", "unknown"), url[:120], exc)
        except Exception as exc:
            if last_error is None:
                last_error = exc
            logger.warning("Engine audio download failed (%s) for %s: %s", getattr(engine, "name", "unknown"), url[:120], exc)

    if not generic_exhausted:
        try:
            path = await _generic_download_audio(url, progress, requested)
            if path:
                return path
        except FileTooLargeError:
            raise
        except DownloadCancelledError:
            raise
        except DownloadImpossibleError as exc:
            last_error = exc
            if exc.empty_file:
                # A dead CDN is not fixable by the video path — raise now.
                raise
            logger.warning("Generic audio download exhausted for %s: %s", url[:120], exc)
        except Exception as exc:
            if last_error is None:
                last_error = exc
            logger.warning("Generic audio download failed for %s: %s", url[:120], exc)

    # Universal last resort: download the verified video path, then transcode its
    # audio track locally. This closes the gap for platforms where yt-dlp cannot
    # isolate an audio-only stream but the robust video path still succeeds.
    try:
        video_path = await download_video(url, "best", "best", progress, allow_large=True)
        if not video_path:
            raise RuntimeError("video fallback returned no file")
        audio_path = await _run_sync(extract_audio_mp3, video_path, requested, cancel_check)
        _safe_remove(video_path)
        if not audio_path:
            raise RuntimeError("audio extraction produced no file")
        logger.info("Audio extracted from verified video for %s", url[:120])
        return audio_path
    except FileTooLargeError:
        raise
    except DownloadCancelledError:
        raise
    except DownloadImpossibleError as exc:
        if exc.empty_file:
            raise
        if last_error is None:
            last_error = exc
        logger.warning("Universal video->audio fallback exhausted for %s: %s", url[:120], exc)
    except Exception as exc:
        if last_error is None:
            last_error = exc
        logger.warning("Universal video->audio fallback failed for %s: %s", url[:120], exc)

    if last_error:
        raise last_error
    raise DownloadImpossibleError("No downloadable audio stream returned after all fallbacks were exhausted")


# Compatibility aliases used by platform engines.
_enforce_max_file_size = _check_size


def _download_image_sync(target: str, cancel_check) -> str | None:
    """Blocking core of :func:`download_image` — runs on the download executor."""
    import requests
    from utils.url_safety import is_public_url

    safe, _guard_reason = is_public_url(target)
    if not safe:
        logger.warning("Blocked image download (SSRF guard) for %s", str(target)[:120])
        raise RuntimeError("blocked_url")

    Path(TEMP_DIR).mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="xdl-img-", suffix=".jpg", dir=TEMP_DIR)
    os.close(fd)
    headers = tls.browser_headers()
    headers["Accept"] = "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"

    # Stream to disk with a hard size cap instead of buffering the whole image in
    # memory — a hostile/oversized response could otherwise exhaust RAM across
    # concurrent downloads. Fetch through the browser-grade TLS layer first (image
    # CDNs now fingerprint plain Python TLS), then fall back to plain requests.
    downloaded = 0
    r = None
    try:
        try:
            r = tls.get(target, headers=headers, timeout=45, stream=True)
            if r is None:
                r = requests.get(target, timeout=45, headers=headers, stream=True)
        except Exception:
            r = requests.get(target, timeout=45, headers=headers, stream=True)

        r.raise_for_status()
        content_type = (r.headers.get("Content-Type") or "").lower()
        if content_type and "text/html" in content_type:
            _safe_remove(path)
            raise RuntimeError("image endpoint returned HTML")

        try:
            total = max(0, int(r.headers.get("Content-Length") or 0))
        except (TypeError, ValueError):
            total = 0
        if total > MAX_FILE_SIZE_BYTES:
            _safe_remove(path)
            raise FileTooLargeError(size_bytes=total, limit_bytes=MAX_FILE_SIZE_BYTES)

        with open(path, "wb") as fh:
            for chunk in r.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                if cancel_check is not None:
                    cancel_check()
                if downloaded + len(chunk) > MAX_FILE_SIZE_BYTES:
                    _safe_remove(path)
                    raise FileTooLargeError(
                        size_bytes=downloaded + len(chunk),
                        limit_bytes=MAX_FILE_SIZE_BYTES,
                    )
                if downloaded == 0:
                    sample = chunk.lstrip().lower()
                    if sample.startswith((b"<!doctype html", b"<html", b"<script")):
                        _safe_remove(path)
                        raise RuntimeError("image endpoint returned a web page")
                fh.write(chunk)
                downloaded += len(chunk)
    except FileTooLargeError:
        raise
    except Exception:
        _safe_remove(path)
        raise
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass

    if downloaded < 64:
        _safe_remove(path)
        raise RuntimeError("image too small")
    return _check_size(path)


async def download_image(url: str, image_url: str | None = None, progress=None) -> str | None:
    """Download a single image without blocking the asyncio event loop.

    The SSRF guard, TLS handshake and streamed disk write are all synchronous
    I/O; running them inside a ``download_album`` gather previously froze the
    entire bot behind slow image CDNs. The whole operation now executes on the
    shared download executor so message routing and every other user keep
    running while images stream.
    """
    cancel_check = getattr(progress, "cancel_check", None)
    target = image_url or url
    return await asyncio.to_thread(_download_image_sync, target, cancel_check)


async def download_album(items: list[dict], progress=None) -> list[dict]:
    """Download album/carousel items with bounded parallelism.

    Items run concurrently (up to ``ALBUM_CONCURRENCY``) so a 10-photo
    Instagram carousel, TikTok slideshow or Reddit gallery finishes in roughly
    1/N of the old item-by-item time. Every item still honours the 🛑
    ``cancel_check`` (between items AND inside each item) and reports its
    original item X/N index so the UI stays accurate. On any item failure the
    already-downloaded temp files are cleaned up and the error re-raised, so a
    partial album never leaves orphan files behind.
    """
    items = list(items[:ALBUM_MAX_ITEMS])
    if not items:
        return []
    cancel_check = getattr(progress, "cancel_check", None)
    semaphore = asyncio.Semaphore(ALBUM_CONCURRENCY)
    total = len(items)

    async def _fetch_one(idx: int, item: dict):
        async with semaphore:
            if cancel_check is not None:
                cancel_check()
            if progress:
                await progress({"album_index": idx, "album_total": total})
            if item.get("type") == "image":
                path = await download_image(item.get("url"), item.get("url"), progress)
                item_type = "image"
            else:
                path = await download_video(item.get("url"), "best", "best", progress)
                item_type = "video"
            if not path:
                return None
            return (idx, {
                "path": path,
                "title": item.get("title") or f"item-{idx}",
                "type": item_type,
            })

    results = await asyncio.gather(
        *(_fetch_one(idx, item) for idx, item in enumerate(items, start=1)),
        return_exceptions=True,
    )
    downloaded: list[tuple[int, dict]] = []
    first_error: BaseException | None = None
    for result in results:
        if isinstance(result, BaseException):
            if first_error is None:
                first_error = result
        elif result is not None:
            downloaded.append(result)

    if first_error is not None:
        # Keep the temp dir clean: a failed album must not leak half-written files.
        for _idx, entry in downloaded:
            _safe_remove(entry.get("path"))
        raise first_error

    # Preserve the original item order for media-group captions and uploads.
    downloaded.sort(key=lambda entry: entry[0])
    return [entry for _idx, entry in downloaded]
