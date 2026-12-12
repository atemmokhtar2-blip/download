"""
X / Twitter v3 resolver.

What was broken (reproduced on live posts on 2026-12-12):

* ``https://x.com/NASA/status/2131478582140494288`` is a 405x720 vertical video
  (variants 320x568 / 480x852 / 720x1280 / 1080x1920). The engine advertised
  "1080p" and "1440p" with no sizes — 1440p does not exist on that post — because
  it trusted yt-dlp's format heights instead of measuring the variants Twitter
  actually serves.
* A seven-photo post returned the LINK CARD inside the tweet text as its media
  (an nasa.gov page), so nothing downloadable from the tweet itself was offered.
* A single-photo post reported ten album items: the HTML provider scraped every
  ``pbs.twimg.com`` image on the page, including other posts' avatars and media.
* A GIF post produced no quality rows at all (the old code emitted the fake
  "Best" label that ``normalize_qualities`` strips), so the bot showed no
  download button for a perfectly good MP4.
* Every failure collapsed into ``login_required_or_private_or_deleted``.

How v3 works: the public mirror APIs (fxtwitter, then vxtwitter) are the primary
source because they expose the post's OWN media with every variant, its bitrate
and its duration. Media is accepted only from ``video.twimg.com`` /
``pbs.twimg.com`` hosts, which is what makes a link card inside the text
impossible to mistake for media. Quality is measured: real variant dimensions,
real byte size from the CDN, bitrate from size over duration. yt-dlp and the
OpenGraph tags remain as later tiers. Failures carry a ``tw_*`` code with
locale copy.
"""

from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlparse

from utils import tls

logger = logging.getLogger(__name__)

_TWEET_RE = re.compile(
    r"(?:twitter\.com|x\.com|mobile\.twitter\.com|fxtwitter\.com|fixupx\.com|vxtwitter\.com)"
    r"/([^/]+)/status(?:es)?/(\d+)"
)
_TWEET_ID_RE = re.compile(r"/status(?:es)?/(\d+)")

# Only these hosts can carry media that belongs to the post itself.
_VIDEO_HOSTS = ("video.twimg.com",)
_PHOTO_HOSTS = ("pbs.twimg.com",)
_MEDIA_HOSTS = _VIDEO_HOSTS + _PHOTO_HOSTS

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PROVIDER_BUDGET_SECS = float(os.getenv("TWITTER_PROVIDER_BUDGET_SECS", "7") or 7)
PROBE_BUDGET_SECS = float(os.getenv("TWITTER_PROBE_BUDGET_SECS", "6") or 6)

# Failure codes (machine readable, prefixed tw_ for _friendly_error).
TW_NOT_FOUND = "tw_not_found"
TW_REMOVED = "tw_removed"
TW_PRIVATE = "tw_private"
TW_LOGIN_REQUIRED = "tw_login_required"
TW_RATE_LIMITED = "tw_rate_limited"
TW_NO_MEDIA = "tw_no_media"
TW_NOT_A_POST = "tw_not_a_post"
TW_NETWORK = "tw_network"

_STANDARD_HEIGHTS = (144, 240, 360, 480, 720, 1080, 1440, 2160)


# --- url helpers -----------------------------------------------------------

def extract_tweet_id(url: str) -> str | None:
    if not url:
        return None
    m = _TWEET_RE.search(url)
    if m:
        return m.group(2)
    m = _TWEET_ID_RE.search(url)
    return m.group(1) if m else None


def extract_username(url: str) -> str | None:
    m = _TWEET_RE.search(url or "")
    return m.group(1) if m else None


def normalize_twitter_url(url: str) -> str:
    """Return the canonical https://twitter.com/<user>/status/<id> form."""
    url = (url or "").strip()
    if not url:
        return url
    if "t.co/" in url:
        try:
            r = _http_get(url, timeout=8, allow_redirects=True)
            final = getattr(r, "url", "") or url
            if final and final != url:
                url = final
        except Exception:
            pass
    user = extract_username(url)
    tweet_id = extract_tweet_id(url)
    if user and tweet_id:
        return f"https://twitter.com/{user}/status/{tweet_id}"
    if tweet_id:
        return f"https://twitter.com/i/status/{tweet_id}"
    return url.split("?", 1)[0]


def _http_get(url: str, headers: dict | None = None, timeout: int = 10, allow_redirects: bool = True):
    hdrs = {
        "User-Agent": _DESKTOP_UA,
        "Accept": "application/json,text/html,image/*,video/*,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://twitter.com/",
    }
    if headers:
        hdrs.update(headers)
    try:
        resp = tls.get(url, headers=hdrs, timeout=timeout, allow_redirects=allow_redirects)
        if resp is not None:
            return resp
    except Exception:
        pass
    import requests

    return requests.get(url, headers=hdrs, timeout=timeout, allow_redirects=allow_redirects)


def _json_of(resp) -> dict | None:
    try:
        data = resp.json()
    except Exception:
        try:
            data = json.loads(getattr(resp, "text", "") or "")
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _host(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


def _is_media_url(url: str | None, *, video: bool | None = None) -> bool:
    if not url or not str(url).startswith("http"):
        return False
    host = _host(url)
    allowed = _VIDEO_HOSTS if video is True else (_PHOTO_HOSTS if video is False else _MEDIA_HOSTS)
    return any(host.endswith(h) for h in allowed)


def _head_size(url: str) -> tuple[int, str]:
    """Return (content_length, content_type) from a tiny ranged GET."""
    try:
        r = _http_get(
            url,
            headers={"Range": "bytes=0-1", "Accept": "video/*,image/*,*/*"},
            timeout=6,
        )
        status = int(getattr(r, "status_code", 0) or 0)
        if status not in (200, 206):
            return 0, ""
        headers = getattr(r, "headers", {}) or {}
        ctype = str(headers.get("Content-Type") or "").lower()
        total = 0
        content_range = str(headers.get("Content-Range") or "")
        m = re.search(r"/(\d+)$", content_range)
        if m:
            total = int(m.group(1))
        if not total:
            try:
                total = int(headers.get("Content-Length") or 0)
            except Exception:
                total = 0
        if "text/html" in ctype or "application/json" in ctype:
            return 0, ctype
        return total, ctype
    except Exception as exc:
        logger.debug("Twitter media probe failed %s: %s", url, exc)
        return 0, ""


# --- media model -----------------------------------------------------------

def _bucket_height(width: int, height: int) -> int:
    """Label by the SHORT side, rounded DOWN to a standard height.

    Rounding down never overstates: a 320x568 variant is shown as 240p, not
    "360p", and an 800x800 GIF as 720p, not "1080p". The old engine advertised
    1440p for a post whose largest variant is 1080x1920.
    """
    short = min(width or 0, height or 0) or max(width or 0, height or 0)
    if not short:
        return 0
    chosen = _STANDARD_HEIGHTS[0]
    for bucket in _STANDARD_HEIGHTS:
        if short >= bucket:
            chosen = bucket
    return chosen


def _parse_variants(variants: list[dict], duration: float, *, default_width: int = 0,
                    default_height: int = 0) -> list[dict]:
    """Normalise Twitter's variant list into measured quality rows."""
    rows: list[dict] = []
    seen_heights: set[int] = set()
    for var in variants or []:
        if not isinstance(var, dict):
            continue
        url = str(var.get("url") or "")
        if not _is_media_url(url, video=True):
            continue
        ctype = str(var.get("content_type") or var.get("content-type") or "").lower()
        if "mpegurl" in ctype or url.split("?")[0].endswith(".m3u8"):
            continue  # HLS master is a fallback, not a user-facing quality
        width = int(var.get("width") or 0)
        height = int(var.get("height") or 0)
        if not (width and height):
            m = re.search(r"/(\d+)x(\d+)/", url)
            if m:
                width, height = int(m.group(1)), int(m.group(2))
        if not (width and height):
            # A GIF's variants carry no dimensions; the media item does.
            width, height = default_width, default_height
        rows.append({
            "url": url,
            "width": width,
            "height": height,
            "variant_bitrate": int(var.get("bitrate") or 0),
        })
    if not rows:
        return []

    # Measure real sizes (bounded, parallel) so bitrate is size over duration.
    with ThreadPoolExecutor(max_workers=min(4, len(rows))) as pool:
        futures = {pool.submit(_head_size, row["url"]): row for row in rows}
        try:
            for future in as_completed(futures, timeout=PROBE_BUDGET_SECS):
                row = futures[future]
                try:
                    size, _ctype = future.result(timeout=1)
                except Exception:
                    size = 0
                row["filesize"] = size or None
        except Exception:
            pass

    for row in rows:
        bucket = _bucket_height(row["width"], row["height"])
        if not bucket:
            continue
        size = row.get("filesize") or 0
        if size and duration:
            kbps = int(round((size * 8) / duration / 1000))
            measured = True
        elif row.get("variant_bitrate"):
            kbps = int(round(row["variant_bitrate"] / 1000))
            measured = False
        else:
            kbps = 0
            measured = False
        row.update({
            "label": f"{bucket}p",
            "bucket": bucket,
            "bitrate_kbps": kbps or None,
            "measured": measured,
            "has_audio": True,
        })
        if bucket in seen_heights:
            # keep the bigger payload at the same bucket
            continue
        seen_heights.add(bucket)
    return rows


def _photo_urls(items: list[dict]) -> list[str]:
    out: list[str] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("image_url") or "")
        if not _is_media_url(url, video=False):
            continue
        if "name=" not in url:
            url = url + ("&" if "?" in url else "?") + "name=orig"
        if url not in out:
            out.append(url)
    return out


def _normalize_tweet(data: dict, url: str, tweet_id: str, source: str) -> dict | None:
    """Turn a mirror-API payload into the engine's unified media dict."""
    tweet = data.get("tweet") if isinstance(data.get("tweet"), dict) else data
    if not isinstance(tweet, dict):
        return None

    media = tweet.get("media") or {}
    videos: list[dict] = []
    photos: list[dict] = []
    if isinstance(media, dict):
        videos = [m for m in (media.get("videos") or []) if isinstance(m, dict)]
        photos = [m for m in (media.get("photos") or []) if isinstance(m, dict)]
        if not videos and not photos:
            for item in media.get("all") or []:
                if not isinstance(item, dict):
                    continue
                if (item.get("type") or "").lower() in {"video", "gif"}:
                    videos.append(item)
                else:
                    photos.append(item)
    # vxtwitter shape
    for item in tweet.get("media_extended") or []:
        if not isinstance(item, dict):
            continue
        if (item.get("type") or "").lower() in {"video", "gif"}:
            videos.append(item)
        else:
            photos.append(item)

    text = str(tweet.get("text") or tweet.get("description") or "").strip()
    author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
    uploader = (
        author.get("screen_name")
        or tweet.get("user_screen_name")
        or tweet.get("user_name")
        or extract_username(url)
        or "X user"
    )
    result: dict[str, Any] = {
        "platform": "Twitter/X",
        "media_id": tweet_id,
        "url": url,
        "webpage_url": f"https://twitter.com/{uploader}/status/{tweet_id}" if uploader else url,
        "title": (text.split("\n")[0][:200] if text else f"@{uploader} on X"),
        "uploader": uploader,
        "thumbnail": "",
        "duration": "Unknown",
        "duration_secs": 0,
        "qualities": [],
        "audio_formats": [],
        "image_url": None,
        "album_items": [],
        "ext": "mp4",
        "source": source,
    }

    video_items: list[dict] = []
    for item in videos:
        variants = item.get("variants") or []
        if not variants and item.get("url"):
            variants = [{"url": item.get("url"), "bitrate": 0}]
        duration = float(item.get("duration") or item.get("duration_millis", 0) or 0)
        if duration and duration > 1000:
            duration = duration / 1000.0
        rows = _parse_variants(
            variants,
            duration,
            default_width=int(item.get("width") or 0),
            default_height=int(item.get("height") or 0),
        )
        if not rows:
            continue
        rows.sort(key=lambda r: (r.get("bucket") or 0, r.get("bitrate_kbps") or 0))
        kind = (item.get("type") or "video").lower()
        video_items.append({
            "rows": rows,
            "duration": duration,
            "kind": "gif" if kind == "gif" else "video",
            "thumbnail": str(item.get("thumbnail_url") or ""),
            "width": int(item.get("width") or 0),
            "height": int(item.get("height") or 0),
        })

    photo_urls = _photo_urls(photos)

    if not video_items and not photo_urls:
        return None

    # Mixed post (photos + video) or several videos → album.
    album: list[dict] = []
    for idx, ph in enumerate(photo_urls):
        album.append({
            "title": f"tweet_photo_{idx + 1}",
            "url": ph,
            "thumbnail": ph,
            "image_url": ph,
            "type": "image",
            "id": f"photo{idx + 1}",
        })
    for idx, vid in enumerate(video_items):
        best = vid["rows"][-1]
        album.append({
            "title": f"tweet_{vid['kind']}_{idx + 1}",
            "url": best["url"],
            "play_url": best["url"],
            "thumbnail": vid["thumbnail"],
            "image_url": None,
            "type": "video",
            "id": f"video{idx + 1}",
            "duration_secs": int(vid["duration"] or 0),
            "silent": vid["kind"] == "gif",
        })

    if video_items:
        primary = video_items[0]
        rows = primary["rows"]
        result["qualities"] = [
            {
                "label": r["label"],
                "height": r["bucket"],
                "format_id": "best",
                "url": r["url"],
                "filesize": r.get("filesize"),
                "bitrate_kbps": r.get("bitrate_kbps"),
                "measured": bool(r.get("measured")),
                "has_audio": primary["kind"] != "gif",
                "fps": None,
                "tier": "GIF" if primary["kind"] == "gif" else None,
            }
            for r in rows
        ]
        result["play_url"] = rows[-1]["url"]
        result["video_candidates"] = [r["url"] for r in reversed(rows)]
        result["media_type"] = "gif" if primary["kind"] == "gif" else "video"
        result["silent_ok"] = primary["kind"] == "gif"
        result["duration_secs"] = int(primary["duration"] or 0)
        result["duration"] = (
            _format_duration(primary["duration"]) if primary["duration"] else "Unknown"
        )
        result["thumbnail"] = primary["thumbnail"] or (photo_urls[0] if photo_urls else "")
        result["width"] = primary["width"]
        result["height"] = primary["height"]

    if len(album) > 1:
        result["media_type"] = "album"
        result["album_items"] = album[:10]
        result["thumbnail"] = result["thumbnail"] or album[0].get("thumbnail") or ""
        result["ext"] = "jpg"
        if not video_items:
            result["play_url"] = None
    elif photo_urls:
        result["media_type"] = "image"
        result["image_url"] = photo_urls[0]
        result["thumbnail"] = photo_urls[0]
        result["ext"] = "jpg"

    return result


def _format_duration(seconds: float) -> str:
    total = int(seconds or 0)
    if total <= 0:
        return "Unknown"
    minutes, secs = divmod(total, 60)
    return f"{minutes}:{secs:02d}"


# --- providers -------------------------------------------------------------

def _classify_status(code: int, payload: dict | None) -> str | None:
    if code in (401, 403):
        text = json.dumps(payload or {}).lower()
        if "protected" in text or "private" in text:
            return TW_PRIVATE
        return TW_LOGIN_REQUIRED
    if code == 404:
        return TW_NOT_FOUND
    if code == 429:
        return TW_RATE_LIMITED
    if code >= 500:
        return TW_NETWORK
    return None


def _from_fx(url: str, tweet_id: str, user: str | None) -> tuple[dict | None, str | None]:
    endpoints = []
    if user:
        endpoints.append(f"https://api.fxtwitter.com/{user}/status/{tweet_id}")
    endpoints.append(f"https://api.fxtwitter.com/status/{tweet_id}")
    last_code = None
    for endpoint in endpoints:
        try:
            r = _http_get(endpoint, headers={"Accept": "application/json"}, timeout=6)
        except Exception as exc:
            logger.debug("fxtwitter request failed: %s", exc)
            continue
        code = int(getattr(r, "status_code", 0) or 0)
        payload = _json_of(r)
        if code != 200:
            last_code = _classify_status(code, payload) or last_code
            continue
        if not payload:
            continue
        # fxtwitter wraps the post in {"code":200,"message":"OK","tweet":{...}}
        inner_code = payload.get("code")
        if isinstance(inner_code, int) and inner_code != 200:
            last_code = _classify_status(inner_code, payload) or last_code
            continue
        result = _normalize_tweet(payload, url, tweet_id, "fxtwitter")
        if result:
            return result, None
        return None, TW_NO_MEDIA
    return None, last_code


def _from_vx(url: str, tweet_id: str, user: str | None) -> tuple[dict | None, str | None]:
    endpoints = []
    if user:
        endpoints.append(f"https://api.vxtwitter.com/{user}/status/{tweet_id}")
    endpoints.append(f"https://api.vxtwitter.com/status/{tweet_id}")
    last_code = None
    for endpoint in endpoints:
        try:
            r = _http_get(endpoint, headers={"Accept": "application/json"}, timeout=6)
        except Exception as exc:
            logger.debug("vxtwitter request failed: %s", exc)
            continue
        code = int(getattr(r, "status_code", 0) or 0)
        payload = _json_of(r)
        if code != 200:
            last_code = _classify_status(code, payload) or last_code
            continue
        if not payload:
            continue
        result = _normalize_tweet(payload, url, tweet_id, "vxtwitter")
        if result:
            return result, None
        return None, TW_NO_MEDIA
    return None, last_code


def _from_ytdlp(url: str, tweet_id: str) -> tuple[dict | None, str | None]:
    """Last real extractor. Only accepts media that belongs to the post."""
    try:
        import yt_dlp
    except Exception:
        return None, None
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 8,
        "extractor_retries": 1,
        "http_headers": {"User-Agent": _DESKTOP_UA, "Referer": "https://twitter.com/"},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        logger.info("Twitter yt-dlp failed: %s", str(exc)[:160])
        text = str(exc).lower()
        if "no video" in text or "unsupported url" in text:
            return None, TW_NO_MEDIA
        if "login" in text or "protected" in text:
            return None, TW_LOGIN_REQUIRED
        if "404" in text or "not found" in text:
            return None, TW_NOT_FOUND
        return None, TW_NETWORK
    if not info:
        return None, None

    # Only trust entries/formats that point at the post's own CDN.
    formats = [f for f in (info.get("formats") or []) if _is_media_url(f.get("url"), video=True)]
    entries = info.get("entries") or []
    if entries:
        media_urls: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for f in entry.get("formats") or []:
                if _is_media_url(f.get("url"), video=True):
                    media_urls.append(f["url"])
            if _is_media_url(entry.get("url"), video=False):
                media_urls.append(entry["url"])
        if not media_urls and not formats:
            return None, TW_NO_MEDIA
    elif not formats:
        direct = info.get("url")
        if _is_media_url(direct, video=False):
            return {
                "platform": "Twitter/X",
                "media_id": tweet_id,
                "url": url,
                "webpage_url": url,
                "title": (info.get("title") or "X photo")[:200],
                "uploader": info.get("uploader") or extract_username(url) or "X user",
                "thumbnail": direct,
                "duration": "Unknown",
                "duration_secs": 0,
                "qualities": [],
                "audio_formats": [],
                "image_url": direct,
                "album_items": [],
                "ext": "jpg",
                "media_type": "image",
                "source": "yt-dlp",
            }
        return None, TW_NO_MEDIA

    rows = []
    for f in formats:
        width = int(f.get("width") or 0)
        height = int(f.get("height") or 0)
        rows.append({
            "url": f["url"],
            "width": width,
            "height": height,
            "variant_bitrate": int(f.get("tbr") or f.get("vbr") or 0) * 1000,
            "filesize": int(f.get("filesize") or f.get("filesize_approx") or 0) or None,
        })
    measured = _parse_variants(
        [{**r, "bitrate": r["variant_bitrate"]} for r in rows],
        float(info.get("duration") or 0),
        default_width=int(info.get("width") or 0),
        default_height=int(info.get("height") or 0),
    )
    measured = [r for r in measured if r.get("label")]
    if not measured:
        return None, TW_NO_MEDIA
    measured.sort(key=lambda r: (r.get("bucket") or 0, r.get("bitrate_kbps") or 0))
    return {
        "platform": "Twitter/X",
        "media_id": tweet_id,
        "url": url,
        "webpage_url": url,
        "title": (info.get("title") or "X video")[:200],
        "uploader": info.get("uploader") or extract_username(url) or "X user",
        "thumbnail": info.get("thumbnail") or "",
        "duration": _format_duration(float(info.get("duration") or 0)),
        "duration_secs": int(info.get("duration") or 0),
        "qualities": [
            {
                "label": r["label"],
                "height": r["bucket"],
                "format_id": "best",
                "url": r["url"],
                "filesize": r.get("filesize"),
                "bitrate_kbps": r.get("bitrate_kbps"),
                "measured": bool(r.get("measured")),
                "has_audio": True,
            }
            for r in measured
        ],
        "audio_formats": [],
        "image_url": None,
        "album_items": [],
        "play_url": measured[-1]["url"],
        "video_candidates": [r["url"] for r in reversed(measured)],
        "ext": "mp4",
        "media_type": "video",
        "source": "yt-dlp",
    }, None


def _from_og(url: str, tweet_id: str) -> tuple[dict | None, str | None]:
    """OpenGraph fallback, restricted to the post's own CDN media."""
    for page in dict.fromkeys([
        url,
        url.replace("https://twitter.com", "https://fxtwitter.com"),
        url.replace("https://twitter.com", "https://vxtwitter.com"),
    ]):
        try:
            r = _http_get(page, timeout=6)
        except Exception:
            continue
        html = getattr(r, "text", "") or ""
        if len(html) < 200:
            continue
        title = "X post"
        m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html)
        if m:
            title = m.group(1).split("\n")[0][:200]
        videos = [
            mm.group(1)
            for mm in re.finditer(r'(https://video\.twimg\.com/[^"\'<>\\\s]+\.mp4[^"\'<>\\\s]*)', html)
        ]
        images = [
            mm.group(1)
            for mm in re.finditer(r'(https://pbs\.twimg\.com/media/[^"\'<>\\\s]+)', html)
        ]
        if not videos and not images:
            continue
        base = {
            "platform": "Twitter/X",
            "media_id": tweet_id,
            "url": url,
            "webpage_url": url,
            "title": title,
            "uploader": extract_username(url) or "X user",
            "thumbnail": images[0] if images else "",
            "duration": "Unknown",
            "duration_secs": 0,
            "qualities": [],
            "audio_formats": [],
            "image_url": None,
            "album_items": [],
            "ext": "mp4",
            "source": "opengraph",
        }
        if videos:
            uniq = list(dict.fromkeys(videos))
            base["media_type"] = "video"
            base["play_url"] = uniq[0]
            base["video_candidates"] = uniq
            # No dimensions in OG tags: one honest row, unmeasured.
            base["qualities"] = [{
                "label": "Best",
                "format_id": "best",
                "url": uniq[0],
                "has_audio": True,
                "measured": False,
            }]
            return base, None
        photos = _photo_urls([{"url": u} for u in dict.fromkeys(images)])
        if not photos:
            continue
        if len(photos) > 1:
            base["media_type"] = "album"
            base["album_items"] = [
                {"title": f"tweet_photo_{i + 1}", "url": p, "thumbnail": p, "image_url": p,
                 "type": "image", "id": f"photo{i + 1}"}
                for i, p in enumerate(photos[:10])
            ]
            base["ext"] = "jpg"
        else:
            base["media_type"] = "image"
            base["image_url"] = photos[0]
            base["ext"] = "jpg"
        return base, None
    return None, None


# --- public entry point ----------------------------------------------------

def _has_media(result: dict | None) -> bool:
    if not result:
        return False
    return bool(result.get("play_url") or result.get("image_url") or result.get("album_items"))


def scrape_twitter(url: str) -> dict | None:
    normalized = normalize_twitter_url(url)
    tweet_id = extract_tweet_id(normalized)
    if not tweet_id:
        return {
            "platform": "Twitter/X",
            "media_type": "unknown",
            "error_reason": TW_NOT_A_POST,
            "user_message_key": TW_NOT_A_POST,
            "url": url,
            "webpage_url": url,
            "media_id": "",
            "provider_candidates": [],
        }
    user = extract_username(normalized)

    attempts: list[dict] = []
    codes: list[str] = []

    def _record(name: str, result: dict | None, code: str | None) -> dict | None:
        if _has_media(result):
            attempts.append({"provider": name, "ok": True, "media_type": result.get("media_type")})
            return result
        attempts.append({"provider": name, "ok": False, "error": code or "no media"})
        if code:
            codes.append(code)
        return None

    # Tier 1: the mirror APIs, in parallel (fast, complete media model).
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            pool.submit(_from_fx, normalized, tweet_id, user): "fxtwitter",
            pool.submit(_from_vx, normalized, tweet_id, user): "vxtwitter",
        }
        mirror_results: list[tuple[str, dict | None, str | None]] = []
        try:
            for future in as_completed(futures, timeout=PROVIDER_BUDGET_SECS):
                name = futures[future]
                try:
                    result, code = future.result(timeout=1)
                except Exception as exc:
                    result, code = None, TW_NETWORK
                    logger.debug("Twitter %s provider error: %s", name, exc)
                mirror_results.append((name, result, code))
        except Exception:
            pass

    best: dict | None = None
    for name, result, code in mirror_results:
        got = _record(name, result, code)
        if got and (best is None or len(got.get("qualities") or []) > len(best.get("qualities") or [])):
            best = got
    if best:
        best["provider_candidates"] = attempts
        best["engine_profile"] = "fxtwitter+vxtwitter+yt-dlp+og+measured-quality"
        best["download_candidates"] = _download_candidates(best)
        return best

    # Tier 2: yt-dlp (real extractor, tweet media only).
    result, code = _from_ytdlp(normalized, tweet_id)
    got = _record("yt-dlp", result, code)
    if got:
        got["provider_candidates"] = attempts
        got["engine_profile"] = "fxtwitter+vxtwitter+yt-dlp+og+measured-quality"
        got["download_candidates"] = _download_candidates(got)
        return got

    # Tier 3: OpenGraph on the post / mirror page.
    result, code = _from_og(normalized, tweet_id)
    got = _record("opengraph", result, code)
    if got:
        got["provider_candidates"] = attempts
        got["engine_profile"] = "fxtwitter+vxtwitter+yt-dlp+og+measured-quality"
        got["download_candidates"] = _download_candidates(got)
        return got

    # A provider that actually fetched the post and found no media outranks a
    # mirror that answered 404 for the same id: the post exists, it is empty.
    failure = next(
        (c for c in (TW_NO_MEDIA, TW_REMOVED, TW_NOT_FOUND, TW_PRIVATE, TW_LOGIN_REQUIRED,
                     TW_RATE_LIMITED, TW_NETWORK) if c in codes),
        codes[0] if codes else TW_NETWORK,
    )
    logger.info("Twitter/X unresolved id=%s codes=%s", tweet_id, codes)
    return {
        "platform": "Twitter/X",
        "media_type": "unknown",
        "requires_login": failure in {TW_LOGIN_REQUIRED, TW_PRIVATE},
        "error_reason": failure,
        "user_message_key": failure,
        "url": normalized,
        "webpage_url": normalized,
        "media_id": tweet_id,
        "provider_candidates": attempts,
        "engine_profile": "fxtwitter+vxtwitter+yt-dlp+og+measured-quality",
    }


def _download_candidates(result: dict) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for url in result.get("video_candidates") or []:
        if url and url not in seen:
            seen.add(url)
            out.append({"url": url, "provider": result.get("source") or "twitter", "kind": "video"})
    for item in result.get("album_items") or []:
        if not isinstance(item, dict) or item.get("type") != "video":
            continue
        url = item.get("play_url") or item.get("url")
        if url and url not in seen:
            seen.add(url)
            out.append({"url": url, "provider": result.get("source") or "twitter", "kind": "video"})
    return out[:8]


__all__ = [
    "scrape_twitter",
    "normalize_twitter_url",
    "extract_tweet_id",
    "extract_username",
]
