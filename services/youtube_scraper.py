"""
YouTube v3 resolver.

What changed against the old engine (v2), all measured on live links:

* The old analysis ladder hard-coded fourteen ``player_client`` profiles, all of
  them forced, and every one of them was dead: YouTube now answers forced
  legacy clients with storyboards only (``sb0..sb3``, mhtml) and no media
  streams, so the ladder burned ~22s and then returned a single fake "360p"
  entry (height ``None``, no size) or a misleading
  ``login_or_age_or_private_required``. The new ladder leads with yt-dlp's OWN
  client choice (which still negotiates a working surface), then a short list of
  surfaces that actually return real streams, and it accepts a profile only
  when that profile produced at least one real video format.

* Bot checks are IP-level, not client-level: once YouTube says "Sign in to
  confirm you're not a bot", every other client answers the same thing. The
  ladder now stops on the first bot check and reports ``yt_bot_check`` instead
  of walking fourteen dead ends.

* Quality is measured, never labelled. Sizes come from the format list, the
  bitrate is size over clip duration (falling back to yt-dlp's own ``tbr`` and
  flagged as unmeasured), and only heights YouTube actually served are exposed.

* Failures carry a machine-readable code (``yt_*``) plus a locale key, so the
  bot shows a real reason in Arabic/English instead of "analysis failed".
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import yt_dlp

from config.settings import (
    MAX_FILE_SIZE_BYTES,
    YTDLP_COOKIES_FILE,
    YTDLP_COOKIES_FROM_BROWSER,
    DOWNLOAD_PROXY,
    YTDLP_CLIENT,
)

logger = logging.getLogger(__name__)

YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "music.youtube.com", "m.youtube.com")

# Total wall-clock budget for the analysis ladder. The old ladder had no budget
# and could spend 20s+ before answering; a truthful failure in a few seconds is
# worth more than a perfect answer the user has already given up on.
ANALYZE_BUDGET_SECS = float(os.getenv("YOUTUBE_ANALYZE_BUDGET_SECS", "9") or 9)
ATTEMPT_TIMEOUT = int(os.getenv("YOUTUBE_ATTEMPT_TIMEOUT_SECS", "8") or 8)

# Failure codes (machine readable, prefixed yt_ so _friendly_error can map them).
YT_BOT_CHECK = "yt_bot_check"
YT_LOGIN_REQUIRED = "yt_login_required"
YT_REMOVED = "yt_removed"
YT_REGION = "yt_region"
YT_TOO_LARGE = "yt_too_large"
YT_UNAVAILABLE = "yt_unavailable"
YT_EXTRACT_FAILED = "yt_extract_failed"
YT_NOT_A_POST = "yt_not_a_post"

# Strings YouTube uses when it wants a human. Client-independent.
_BOT_CHECK_MARKERS = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you\u2019re not a bot",
    "not a bot",
    "cookies for the authentication",
    "use --cookies",
)
_LOGIN_MARKERS = (
    "private video",
    "this video is private",
    "members-only",
    "join this channel",
    "confirm your age",
    "age-restricted",
    "inappropriate for some users",
    "login required",
    "this video requires payment",
)
_REMOVED_MARKERS = (
    "video unavailable",
    "video is unavailable",
    "this video is unavailable",
    "removed by the uploader",
    "has been removed",
    "account associated with this video has been terminated",
    "does not exist",
    "no longer available",
    "requested video is not available",
)
# Codes that no other player client can repair: stop the ladder immediately.
_TERMINAL_CODES = frozenset({YT_BOT_CHECK, YT_LOGIN_REQUIRED, YT_REMOVED, YT_REGION})

_REGION_MARKERS = (
    "not available in your country",
    "not made this video available in your country",
    "blocked it in your country",
    "geo",
)


def _safe_impersonate():
    try:
        import curl_cffi

        parts = [int(x) for x in curl_cffi.__version__.split(".")[:3] if x.isdigit()]
        ver = tuple(parts + [0] * (3 - len(parts)))
        if ver >= (0, 16, 0):
            return None
        return yt_dlp.networking.impersonate.ImpersonateTarget("chrome")
    except Exception:
        return None


def _configured_po_token() -> str:
    return (os.getenv("YOUTUBE_PO_TOKEN") or os.getenv("YT_PO_TOKEN") or "").strip()


def _configured_visitor_data() -> str:
    return (os.getenv("YOUTUBE_VISITOR_DATA") or os.getenv("YT_VISITOR_DATA") or "").strip()


def has_session_material() -> bool:
    """True when a cookie file / PO token is configured (i.e. bot checks can pass)."""
    cookie_path = YTDLP_COOKIES_FILE or "cookies.txt"
    return bool(_configured_po_token() or (cookie_path and os.path.exists(cookie_path)) or YTDLP_COOKIES_FROM_BROWSER)


def _base_opts(extra: dict | None = None) -> dict:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "ignoreerrors": False,
        "max_filesize": MAX_FILE_SIZE_BYTES,
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "http_headers": {
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        },
        # Fast failure matters more than endless retries: the ladder re-tries at
        # the client level, so a single attempt must give up quickly.
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 1,
        "socket_timeout": ATTEMPT_TIMEOUT,
        "sleep_interval_requests": 0.1,
        "geo_bypass": True,
        "http_chunk_size": 10485760,
    }
    impersonate = _safe_impersonate()
    if impersonate is not None:
        opts["impersonate"] = impersonate
    cookie_path = YTDLP_COOKIES_FILE or "cookies.txt"
    if cookie_path and os.path.exists(cookie_path):
        opts["cookiefile"] = cookie_path
    elif YTDLP_COOKIES_FROM_BROWSER:
        opts["cookiesfrombrowser"] = (YTDLP_COOKIES_FROM_BROWSER,)
    if DOWNLOAD_PROXY:
        opts["proxy"] = DOWNLOAD_PROXY
    # YTDLP_CLIENT is a YouTube player profile (android/web/ios), not always a yt-dlp http backend.
    # Only pass real network backends here; invalid values make YouTube extraction fail.
    if YTDLP_CLIENT in {"curl_cffi", "requests", "urllib"}:
        opts["http_client"] = YTDLP_CLIENT
    # PO token + visitor data unlock age-gated / bot-checked YouTube extraction.
    yt_po_token = _configured_po_token()
    yt_visitor_data = _configured_visitor_data()
    if yt_po_token:
        opts.setdefault("extractor_args", {}).setdefault("youtube", {})["po_token"] = [yt_po_token]
    if yt_visitor_data:
        opts.setdefault("extractor_args", {}).setdefault("youtube", {})["visitor_data"] = [yt_visitor_data]
    if extra:
        # Deep-merge nested options: a profile that carries ``extractor_args``
        # (e.g. ``player_client``) must NEVER wipe the PO token / visitor_data
        # configured above — plain ``update`` replaces the whole nested dict.
        _x = dict(extra)
        ea_extra = _x.pop("extractor_args", None)
        opts.update(_x)
        if isinstance(ea_extra, dict):
            base_ea = opts.setdefault("extractor_args", {})
            for ie_name, ie_opts in ea_extra.items():
                if not isinstance(ie_opts, dict):
                    base_ea[ie_name] = ie_opts
                    continue
                existing = base_ea.setdefault(ie_name, {})
                if isinstance(existing, dict):
                    existing.update(ie_opts)
                else:
                    base_ea[ie_name] = ie_opts
    return opts


def _client_ladder() -> list[tuple[str, list[str]]]:
    """Ordered player-client surfaces, best first.

    ``default`` (empty client list) means "let yt-dlp choose". That is the
    surface that still negotiates a working client today, so it must run first.
    The rest are the surfaces that keep returning real streams; the storyboard
    -only legacy clients (ios/android/tv as the FIRST choice) are gone.
    """
    available = set()
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS

        available = {k for k in INNERTUBE_CLIENTS if not str(k).startswith("_")}
    except Exception:
        available = set()

    def keep(clients: list[str]) -> list[str]:
        return [c for c in clients if not available or c in available]

    ladder: list[tuple[str, list[str]]] = [("default", [])]
    for name, clients in (
        ("visionos", ["visionos"]),
        ("tv_simply", ["tv_simply", "tv"]),
        ("mweb", ["mweb", "web_safari"]),
        ("web_embedded", ["web_embedded", "tv_embedded"]),
        ("android_vr", ["android_vr", "android"]),
    ):
        filtered = keep(clients)
        if filtered:
            ladder.append((name, filtered))
    return ladder


def classify_failure(exc: BaseException | None, url: str = "") -> tuple[str, str]:
    """Map a yt-dlp exception to (code, locale_key)."""
    msg = str(exc or "")
    low = msg.lower()
    if any(m in low for m in _BOT_CHECK_MARKERS):
        return YT_BOT_CHECK, YT_BOT_CHECK
    if "requested format is not available" in low:
        # A player surface that answered with no matching stream: another client
        # may still serve one, so this is NOT terminal.
        return YT_UNAVAILABLE, YT_UNAVAILABLE
    if any(m in low for m in _LOGIN_MARKERS):
        return YT_LOGIN_REQUIRED, YT_LOGIN_REQUIRED
    if any(m in low for m in _REGION_MARKERS):
        return YT_REGION, YT_REGION
    if any(m in low for m in _REMOVED_MARKERS):
        return YT_REMOVED, YT_REMOVED
    if "file is larger than max-filesize" in low or "max-filesize" in low:
        return YT_TOO_LARGE, YT_TOO_LARGE
    if "unsupported url" in low or "is not a valid url" in low:
        return YT_NOT_A_POST, YT_NOT_A_POST
    if "requested format is not available" in low:
        return YT_UNAVAILABLE, YT_UNAVAILABLE
    return YT_EXTRACT_FAILED, YT_EXTRACT_FAILED


def normalize_youtube_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if host.endswith("youtu.be"):
        video_id = parsed.path.lstrip("/").split("/")[0]
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
    return url


def _is_playlist_url(url: str) -> bool:
    parsed = urlparse(url)
    query = parse_qs(parsed.query or "")
    path = (parsed.path or "").lower()
    if path.rstrip("/").endswith("/playlist"):
        return True
    # A watch URL that also carries a list is a video first, playlist second.
    return bool(query.get("list")) and not query.get("v")


def _live_manifest(info: dict) -> str:
    """Return the HLS manifest URL of a live stream, or ''."""
    url = str(info.get("url") or "")
    if ".m3u8" in url:
        return url
    for f in info.get("formats") or []:
        proto = str(f.get("protocol") or "")
        furl = str(f.get("url") or "")
        if "m3u8" in proto or ".m3u8" in furl:
            return furl
    return ""


def _real_video_formats(info: dict) -> list[dict]:
    out = []
    for f in info.get("formats") or []:
        if (f.get("vcodec") or "none") == "none":
            continue
        if (f.get("protocol") or "") == "mhtml":
            continue
        if not (f.get("height") or f.get("width")):
            continue
        out.append(f)
    return out


def _audio_only_formats(info: dict) -> list[dict]:
    out = []
    for f in info.get("formats") or []:
        if (f.get("vcodec") or "none") != "none":
            continue
        if (f.get("acodec") or "none") == "none":
            continue
        if (f.get("protocol") or "") == "mhtml":
            continue
        out.append(f)
    return out


def _size_of(fmt: dict) -> int:
    return int(fmt.get("filesize") or fmt.get("filesize_approx") or 0)


def _bitrate_kbps(fmt: dict, duration: float) -> tuple[int, bool]:
    """Return (kbps, measured). Measured means size/duration, not yt-dlp's tbr."""
    size = _size_of(fmt)
    if size and duration and duration > 0:
        return int(round((size * 8) / duration / 1000)), True
    tbr = fmt.get("tbr") or 0
    if tbr:
        return int(round(float(tbr))), False
    return 0, False


def _safe_selector(height: int) -> str:
    h = int(height)
    # Never expose a video-only selector to users. YouTube commonly serves
    # DASH video and audio separately; forcing +bestaudio keeps Telegram output audible.
    return (
        f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={h}]+bestaudio/"
        f"best[height<={h}][acodec!=none][vcodec!=none]/"
        f"best[height<={h}]/"
        "best[acodec!=none][vcodec!=none]/best"
    )


def _tier_for(height: int) -> str:
    if height >= 2160:
        return "4K"
    if height >= 1440:
        return "1440p"
    if height >= 1080:
        return "Full HD"
    if height >= 720:
        return "HD"
    if height >= 480:
        return "SD"
    return "Low"


def _build_qualities(formats: list[dict], duration: float = 0) -> tuple[list[dict], list[dict]]:
    """Build the video ladder and the audio ladder from REAL formats only."""
    best_by_height: dict[int, dict] = {}
    for f in formats or []:
        if (f.get("vcodec") or "none") == "none":
            continue
        if (f.get("protocol") or "") == "mhtml":
            continue
        height = int(f.get("height") or 0)
        width = int(f.get("width") or 0)
        if not height and not width:
            continue
        display_h = min(height, width) if height and width else (height or width)
        # Keep the real height; bucket only the odd vertical/shorts values that
        # would otherwise produce a dozen near-identical buttons.
        for bucket in (240, 360, 480, 720, 1080, 1440, 2160):
            if display_h <= bucket:
                display_h = bucket
                break
        existing = best_by_height.get(display_h)
        proto = str(f.get("protocol") or "")
        # Prefer a rendition we can actually MEASURE and download in one request:
        # a progressive https stream with a known byte size beats an HLS variant
        # whose tbr is an aggregate and whose size is unknown.
        score = (
            1 if _size_of(f) else 0,
            1 if proto in {"https", "http"} else 0,
            int(f.get("tbr") or 0),
            1 if (f.get("ext") or "") == "mp4" else 0,
            int(f.get("fps") or 0),
        )
        if existing is None or score > existing["_score"]:
            kbps, measured = _bitrate_kbps(f, duration)
            best_by_height[display_h] = {
                "label": f"{display_h}p",
                "height": display_h,
                "format_id": _safe_selector(display_h),
                "stream_format_id": str(f.get("format_id") or ""),
                "filesize": _size_of(f) or None,
                "bitrate_kbps": kbps or None,
                "measured": measured,
                # The delivery selector always merges bestaudio, so the file the
                # user receives is audible even when the video stream alone is not.
                "has_audio": True,
                "stream_has_audio": (f.get("acodec") or "none") != "none",
                "fps": int(f.get("fps") or 0) or None,
                "tier": _tier_for(display_h),
                "_score": score,
            }

    qualities = sorted(best_by_height.values(), key=lambda q: q["height"])
    if len(qualities) > 6:
        qualities = [qualities[0]] + qualities[-5:]
    for q in qualities:
        q.pop("_score", None)

    audio: list[dict] = []
    for f in _audio_only_formats({"formats": formats or []}):
        abr = int(round(float(f.get("abr") or f.get("tbr") or 0)))
        size = _size_of(f)
        if not abr and size and duration:
            abr = int(round((size * 8) / duration / 1000))
        audio.append({
            "format_id": str(f.get("format_id") or ""),
            "ext": f.get("ext") or "m4a",
            "abr": abr,
            "filesize": size or None,
            "label": f"{abr} kbps" if abr else "Audio",
        })
    audio.sort(key=lambda a: (a.get("abr") or 0, a.get("filesize") or 0), reverse=True)
    return qualities, audio[:4]


def _content_kind(url: str, info: dict) -> str:
    path = urlparse(url).path.lower()
    live_status = str(info.get("live_status") or "").lower()
    if info.get("is_live") or live_status in {"is_live", "is_upcoming"}:
        return "live"
    if "/shorts/" in path or (
        int(info.get("duration") or 0) <= 180
        and info.get("aspect_ratio")
        and float(info.get("aspect_ratio") or 0) < 1
    ):
        return "shorts"
    return "video"


def _failure_payload(url: str, code: str, detail: str, *, attempts: list[dict] | None = None) -> dict:
    needs_session = code == YT_BOT_CHECK and not has_session_material()
    return {
        "title": "YouTube video",
        "uploader": "Unknown",
        "duration": "Unknown",
        "duration_secs": 0,
        "thumbnail": "",
        "platform": "YouTube",
        "media_type": "video",
        "qualities": [],
        "audio_formats": [],
        "image_url": None,
        "album_items": [],
        "url": url,
        "webpage_url": url,
        "ext": "mp4",
        "media_id": "",
        "requires_login": code in {YT_LOGIN_REQUIRED, YT_BOT_CHECK},
        "error_reason": code,
        "user_message_key": code,
        "needs_session": needs_session,
        "provider_candidates": attempts or [{"provider": "yt-dlp-youtube", "ok": False, "error": detail[:240]}],
        "engine_profile": "yt-dlp-client-ladder+measured-quality",
    }


def _extract_once(url: str, clients: list[str], *, flat: bool = False) -> dict:
    extra: dict[str, Any] = {
        "skip_download": True,
        "extract_flat": flat,
        "noplaylist": True,
        "youtube_include_dash_manifest": True,
        "youtube_include_hls_manifest": True,
    }
    if clients:
        extra["extractor_args"] = {"youtube": {"player_client": list(clients)}}
    opts = _base_opts(extra)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def _extract_with_ladder(url: str) -> tuple[dict | None, str | None, list[dict]]:
    """Walk the client ladder until a profile returns real video formats.

    Returns (info, failure_code, attempts). A bot check is terminal: YouTube
    answers every client the same way, so the ladder stops immediately.
    """
    import time

    started = time.monotonic()
    attempts: list[dict] = []
    last_code: str | None = None
    last_detail = ""
    for name, clients in _client_ladder():
        if time.monotonic() - started > ANALYZE_BUDGET_SECS:
            attempts.append({"provider": f"yt-dlp:{name}", "ok": False, "error": "budget exhausted"})
            break
        try:
            info = _extract_once(url, clients)
        except Exception as exc:
            code, _key = classify_failure(exc, url)
            attempts.append({"provider": f"yt-dlp:{name}", "ok": False, "error": str(exc)[:200]})
            last_code, last_detail = code, str(exc)
            logger.info("YouTube profile %s failed (%s): %s", name, code, str(exc)[:180])
            if code in _TERMINAL_CODES:
                # Client-independent: YouTube answers every client the same way,
                # so stop burning the ladder (this is what turned a 21s failure
                # into a sub-second one).
                return None, code, attempts
            continue
        real = _real_video_formats(info or {})
        if not real and (info or {}).get("is_live") and _live_manifest(info or {}):
            # Live streams legitimately expose an HLS manifest instead of a
            # progressive ladder; that is a success, not a dead profile.
            attempts.append({"provider": f"yt-dlp:{name}", "ok": True, "error": "", "formats": "live-hls"})
            return info, None, attempts
        if not real:
            attempts.append({"provider": f"yt-dlp:{name}", "ok": False, "error": "no real video formats (storyboards only)"})
            last_code = YT_UNAVAILABLE
            continue
        attempts.append({"provider": f"yt-dlp:{name}", "ok": True, "error": "", "formats": len(real)})
        return info, None, attempts
    return None, last_code or YT_EXTRACT_FAILED, attempts


def _playlist_payload(url: str, info: dict) -> dict:
    entries = [e for e in (info.get("entries") or []) if e]
    count = len(entries) or int(info.get("playlist_count") or 0)
    first_id = ""
    if entries:
        first = entries[0] or {}
        first_id = str(first.get("id") or "")
    payload = {
        "title": info.get("title") or "YouTube playlist",
        "uploader": info.get("uploader") or info.get("channel") or "Unknown",
        "duration": "Unknown",
        "duration_secs": 0,
        "thumbnail": "",
        "platform": "YouTube",
        "media_type": "video",
        "qualities": [],
        "audio_formats": [],
        "image_url": None,
        "album_items": [],
        "url": url,
        "webpage_url": url,
        "ext": "mp4",
        "media_id": first_id,
        "content_kind": "playlist",
        "playlist_count": count,
        "playlist_entries": [
            {
                "title": (e.get("title") or "")[:80],
                "url": e.get("url") or e.get("webpage_url") or "",
                "id": e.get("id") or "",
            }
            for e in entries[:25]
        ],
        "engine_profile": "yt-dlp-client-ladder+measured-quality",
    }
    # A playlist the user can actually download from: resolve the first video.
    if first_id:
        first_url = f"https://www.youtube.com/watch?v={first_id}"
        first_info, code, _attempts = _extract_with_ladder(first_url)
        if first_info:
            qualities, audio = _build_qualities(
                first_info.get("formats") or [], float(first_info.get("duration") or 0)
            )
            payload["qualities"] = qualities
            payload["audio_formats"] = audio
            payload["duration"] = _format_duration(first_info.get("duration"))
            payload["duration_secs"] = int(first_info.get("duration") or 0)
            payload["thumbnail"] = first_info.get("thumbnail") or ""
        elif code:
            payload["error_reason"] = code
            payload["user_message_key"] = code
    return payload


def _format_duration(seconds: int | float | None) -> str:
    total = int(seconds or 0)
    if total <= 0:
        return "Unknown"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def scrape_youtube(url: str) -> dict | None:
    normalized = normalize_youtube_url(url)
    parsed = urlparse(normalized)
    if parsed.netloc and not any(h in parsed.netloc.lower() for h in YOUTUBE_HOSTS):
        return None

    if _is_playlist_url(normalized):
        try:
            flat = _extract_once(normalized, [], flat=True)
        except Exception as exc:
            code, _key = classify_failure(exc, normalized)
            return _failure_payload(normalized, code, str(exc))
        if flat and (flat.get("entries") is not None or flat.get("_type") == "playlist"):
            return _playlist_payload(normalized, flat)
        return _failure_payload(normalized, YT_NOT_A_POST, "playlist URL returned no entries")

    info, code, attempts = _extract_with_ladder(normalized)
    if not info:
        return _failure_payload(normalized, code or YT_EXTRACT_FAILED, f"all profiles failed: {code}", attempts=attempts)

    duration = float(info.get("duration") or 0)
    qualities, audio_formats = _build_qualities(info.get("formats") or [], duration)
    kind = _content_kind(normalized, info)

    if kind == "live" and not qualities:
        hls = _live_manifest(info)
        qualities = [{
            "label": "Live",
            "height": 0,
            "format_id": "best[acodec!=none][vcodec!=none]/best",
            "has_audio": True,
            "tier": "Live",
            "measured": False,
        }]
        if hls:
            info["play_url"] = hls

    if not qualities:
        return _failure_payload(
            normalized, YT_UNAVAILABLE, "no playable video format returned", attempts=attempts
        )

    sizes = [q.get("filesize") for q in qualities if q.get("filesize")]
    return {
        "title": info.get("title") or "YouTube video",
        "uploader": info.get("uploader") or info.get("channel") or "Unknown",
        "duration": _format_duration(duration),
        "duration_secs": int(duration),
        "thumbnail": info.get("thumbnail") or "",
        "platform": "YouTube",
        "media_type": "video",
        "qualities": qualities,
        "audio_formats": audio_formats,
        "image_url": None,
        "album_items": [],
        "url": normalized,
        "webpage_url": info.get("webpage_url") or normalized,
        "play_url": info.get("play_url") or info.get("url") or "",
        "ext": "mp4",
        "media_id": str(info.get("id") or ""),
        "content_kind": kind,
        "is_live": bool(info.get("is_live")),
        "measured": bool(sizes),
        "largest_filesize": max(sizes) if sizes else None,
        "provider_candidates": attempts,
        "engine_profile": "yt-dlp-client-ladder+measured-quality",
    }
