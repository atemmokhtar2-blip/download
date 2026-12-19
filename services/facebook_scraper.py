"""
Facebook extractor — Pro resolver for videos, reels and fb.watch links.

Strategies:
  1. Normalize/expand fb.watch and mobile URLs.
  2. yt-dlp metadata extraction for authenticated/complex pages.
  3. Facebook HTML/OG parse for browser-rendered public videos.
  4. Mobile/mbasic page parse as a lightweight fallback.

The resolver returns direct `play_url` when possible and annotates provider
scores so admins can diagnose source quality quickly.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import parse_qs, quote, unquote, urlparse

from utils import tls

logger = logging.getLogger(__name__)

_PROVIDER_TIMEOUT = 24
_CDN_HOST_HINTS = ("fbcdn", "fbsbx", "akamaihd", "facebook", "cdninstagram", "scontent")


_FB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    "Referer": "https://www.facebook.com/",
}


def _facebook_cookie() -> str | None:
    raw = (os.getenv("FACEBOOK_COOKIES") or os.getenv("FB_COOKIES") or "").strip()
    if raw:
        return raw
    c_user = (os.getenv("FACEBOOK_C_USER") or "").strip()
    xs = (os.getenv("FACEBOOK_XS") or "").strip()
    if c_user and xs:
        return f"c_user={c_user}; xs={xs};"
    return None


def _http_get(url: str, headers: dict | None = None, timeout: int = 20):
    hdrs = dict(_FB_HEADERS)
    if headers:
        hdrs.update(headers)
    cookie = _facebook_cookie()
    if cookie:
        hdrs["Cookie"] = cookie
    try:
        resp = tls.get(url, headers=hdrs, timeout=timeout, allow_redirects=True)
        if resp is not None:
            return resp
    except Exception:
        pass
    import requests
    return requests.get(url, headers=hdrs, timeout=timeout, allow_redirects=True)


_FB_HOST_RE = re.compile(r"^(?:www\.|m\.|web\.|mbasic\.|mobile\.|touch\.|business\.|l\.|lm\.)?(?:facebook\.com|fb\.com|fb\.watch|fb\.me|facebookwkhpilnemxj7asaniu7vnjjbtjgcr3qtnk3ucd3rj5fdw5yd\.onion)$")
_TRACKING_PARAMS = {"fbclid", "mibextid", "__tn__", "__cft__", "__xts__", "_rdr", "sfnsn",
                    "extid", "ref", "refsrc", "s", "app", "rdid", "share_url", "_fb_noscript"}
_SHARE_RE = re.compile(r"^/share/(?:r|v|p|reel|videos?)/[^/?#]+", re.I)


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().split("@")[-1].split(":")[0]
    except Exception:
        return ""


def is_facebook_url(url: str) -> bool:
    return bool(_FB_HOST_RE.match(_host(url)))


def extract_video_id(url: str) -> str:
    """Best-effort numeric video/reel id from any Facebook URL shape."""
    try:
        u = urlparse(url)
    except Exception:
        return ""
    qs = parse_qs(u.query)
    for key in ("v", "video_id", "story_fbid", "fbid", "id"):
        val = (qs.get(key) or [""])[0]
        if val.isdigit() and len(val) >= 8:
            return val
    m = re.search(r"/(?:reel|reels|videos?|watch|v)/(?:[^/]+/)?(\d{8,})", u.path)
    if m:
        return m.group(1)
    m = re.search(r"/videos/(?:[^/]+/)?(\d{8,})", u.path)
    if m:
        return m.group(1)
    return ""


def _clean_url(url: str) -> str:
    """Drop tracking params and map every mobile/regional host to www."""
    try:
        u = urlparse(url)
    except Exception:
        return url
    host = u.netloc.lower()
    if host.endswith("facebook.com") and host not in ("www.facebook.com",):
        if host.split(".")[0] in ("m", "web", "mbasic", "mobile", "touch"):
            host = "www.facebook.com"
    qs = parse_qs(u.query, keep_blank_values=False)
    keep = [(k, v[0]) for k, v in qs.items() if k.lower() not in _TRACKING_PARAMS]
    from urllib.parse import urlencode, urlunparse
    return urlunparse((u.scheme or "https", host, u.path, "", urlencode(keep), ""))


def _unwrap_redirector(url: str) -> str:
    """l.facebook.com/l.php?u=<target> -> target."""
    try:
        u = urlparse(url)
        if u.netloc.lower() in ("l.facebook.com", "lm.facebook.com") and u.path.startswith("/l.php"):
            target = (parse_qs(u.query).get("u") or [""])[0]
            if target.startswith("http"):
                return unquote(target)
    except Exception:
        pass
    return url


def normalize_facebook_url(url: str) -> str:
    url = _unwrap_redirector((url or "").strip())
    if not url:
        return url
    if "://" not in url:
        url = "https://" + url
    host = _host(url)
    path = urlparse(url).path
    needs_expand = host in ("fb.watch", "fb.me", "fb.com", "www.fb.com") or bool(_SHARE_RE.match(path))
    url = _clean_url(url)
    if needs_expand:
        try:
            r = _http_get(url, timeout=15)
            final = getattr(r, "url", "") or ""
            # A redirect into a login/checkpoint wall is not a resolution.
            if (final and is_facebook_url(final) and not re.search(r"/(login|checkpoint)\b", final)
                    and not _SHARE_RE.match(urlparse(final).path)):
                url = _clean_url(_unwrap_redirector(final))
            else:
                text = getattr(r, "text", "") or ""
                m = re.search(r'property="og:url" content="([^"]+)"', text)
                if m:
                    url = _clean_url(html.unescape(m.group(1)))
        except Exception as exc:
            logger.debug("FB redirect expansion skipped for %s: %s", url, exc)
    return url


def candidate_urls(url: str) -> list[str]:
    """Ordered page-URL variants for the same video, original shape first."""
    out = [url]
    vid = extract_video_id(url)
    if vid:
        out += [
            f"https://www.facebook.com/watch/?v={vid}",
            f"https://www.facebook.com/reel/{vid}",
            f"https://www.facebook.com/video.php?v={vid}",
            f"https://m.facebook.com/watch/?v={vid}",
        ]
    return list(dict.fromkeys(out))


_COOKIE_FILE_CACHE: dict = {}


def cookie_file() -> str | None:
    """Netscape cookie file for yt-dlp built from FACEBOOK_COOKIES / FB_COOKIES /
    FACEBOOK_C_USER+XS, else a cwd cookies.txt. None when no session exists."""
    raw = _facebook_cookie()
    if not raw:
        return "cookies.txt" if os.path.exists("cookies.txt") else None
    cached = _COOKIE_FILE_CACHE.get(raw)
    if cached and os.path.exists(cached):
        return cached
    lines = ["# Netscape HTTP Cookie File"]
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.strip().split("=", 1)
        if k:
            lines.append(f".facebook.com\tTRUE\t/\tTRUE\t2147483647\t{k}\t{v}")
    fd, path = tempfile.mkstemp(prefix="fbcookies_", suffix=".txt")
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    _COOKIE_FILE_CACHE[raw] = path
    return path


def classify_error(text: str) -> str:
    """Map a yt-dlp/page error into a stable reason code."""
    t = (text or "").lower()
    if any(x in t for x in ("429", "too many requests", "rate limit", "rate-limit")):
        return "rate_limited"
    if any(x in t for x in ("not available in your country", "geo", "your location")):
        return "geo_blocked"
    if any(x in t for x in ("checkpoint", "temporarily blocked")):
        return "checkpoint"
    if any(x in t for x in ("registered users", "log in", "login required", "use --cookies", "cookies for the authentication")):
        return "login_required_or_private"
    if any(x in t for x in ("private", "friends")):
        return "login_required_or_private"
    if any(x in t for x in ("removed", "deleted", "isn't available", "is not available", "unavailable", "no video formats")):
        return "unavailable"
    if "cannot parse data" in t:
        return "extractor_outdated_or_unavailable"
    return "unknown"


def _unescape_url(value: str | None) -> str:
    if not value:
        return ""
    value = html.unescape(value)
    value = value.replace("\\/", "/")
    if "\\u" in value:
        try:
            value = json.loads('"' + value.replace('"', '\\"') + '"')
        except Exception:
            value = value.replace("\\u0025", "%").replace("\\u0026", "&")
    for _ in range(2):
        if "%" in value:
            value = unquote(value)
    return value


def _is_login_or_unavailable(html_text: str) -> bool:
    """True only for real wall/unavailable signals, not any page that links to login."""
    text = (html_text or "").lower()
    if any(x in text for x in (
        "you must log in", "log in to continue", "log into facebook",
        "content isn't available", "content is not available",
        "this video isn't available", "this content isn't available right now",
        "temporarily blocked", "sorry, this content isn't available",
    )):
        return True
    return "/checkpoint/" in text and "browser_native" not in text


def _probe_media_url(url: str | None) -> tuple[bool, int, str]:
    if not url or not str(url).startswith("http"):
        return False, 0, ""
    try:
        host = urlparse(url).netloc.lower()
        if not any(h in host for h in _CDN_HOST_HINTS):
            logger.debug("FB probe non-standard host: %s", host)
        r = _http_get(url, headers={"Range": "bytes=0-2048", "Accept": "video/*,*/*"}, timeout=10)
        status = int(getattr(r, "status_code", 0) or 0)
        headers = getattr(r, "headers", {}) or {}
        ctype = headers.get("Content-Type", "").lower()
        clen = headers.get("Content-Length", "0")
        try:
            size = int(clen or 0)
        except Exception:
            size = 0
        if status not in (200, 206):
            return False, size, ctype
        if any(x in ctype for x in ("text/html", "application/json")):
            return False, size, ctype
        if ctype and not any(x in ctype for x in ("video", "octet-stream", "binary")):
            return False, size, ctype
        return True, size, ctype
    except Exception as exc:
        logger.debug("FB CDN probe failed: %s", exc)
        return False, 0, ""


def _score_result(result: dict | None) -> int:
    if not result:
        return 0
    score = 0
    source = result.get("source") or "unknown"
    source_bonus = {"yt_dlp": 42, "html": 36, "mobile_html": 30, "og": 24}
    score += source_bonus.get(source, 12)
    if result.get("play_url"):
        score += 26
    if result.get("hd_url"):
        score += 16
    if result.get("thumbnail"):
        score += 5
    if result.get("title") and result.get("title") != "Facebook Video":
        score += 5
    ok, size, ctype = _probe_media_url(result.get("play_url")) if result.get("play_url") else (False, 0, "")
    result["cdn_probe"] = {"ok": ok, "size": size, "content_type": ctype}
    if ok:
        score += 35
    if size > 1_000_000:
        score += 4
    if "fbcdn" in (result.get("play_url") or "") or "fbsbx" in (result.get("play_url") or ""):
        score += 4
    result["provider_score"] = score
    return score


# ---------------------------------------------------------------------------
# MP4 inspection: real resolution, real size, and whether audio is in the file
# ---------------------------------------------------------------------------

def _iter_boxes(buf: bytes, start: int = 0, end: int | None = None):
    end = len(buf) if end is None else min(end, len(buf))
    i = start
    while i + 8 <= end:
        size = int.from_bytes(buf[i:i + 4], "big")
        typ = buf[i + 4:i + 8]
        header = 8
        if size == 1:
            if i + 16 > end:
                return
            size = int.from_bytes(buf[i + 8:i + 16], "big")
            header = 16
        elif size == 0:
            size = end - i
        if size < header or i + size > len(buf):
            return
        yield typ, i + header, i + size
        i += size


def _inspect_moov(buf: bytes) -> tuple[int, int, bool]:
    """(width, height, has_audio) from a buffered head of an mp4."""
    width = height = 0
    has_audio = False
    for typ, start, end in _iter_boxes(buf):
        if typ != b"moov":
            continue
        for t2, s2, e2 in _iter_boxes(buf, start, end):
            if t2 != b"trak":
                continue
            track_w = track_h = 0
            track_audio = False
            for t3, s3, e3 in _iter_boxes(buf, s2, e2):
                if t3 == b"tkhd" and e3 - s3 >= 84:
                    version = buf[s3]
                    off = s3 + (88 if version == 1 else 76)
                    if off + 8 <= e3:
                        track_w = int.from_bytes(buf[off:off + 4], "big") >> 16
                        track_h = int.from_bytes(buf[off + 4:off + 8], "big") >> 16
                elif t3 == b"mdia":
                    for t4, s4, e4 in _iter_boxes(buf, s3, e3):
                        if t4 == b"hdlr" and e4 - s4 >= 12:
                            handler = buf[s4 + 8:s4 + 12]
                            if handler == b"soun":
                                track_audio = True
            if track_w and track_h and track_w <= 7680 and track_h <= 7680:
                width, height = track_w, track_h
            has_audio = has_audio or track_audio
    return width, height, has_audio


def probe_mp4(url: str, timeout: int = 12) -> dict:
    """Range-probe a Facebook CDN stream: resolution, audio track, total size.

    Facebook serves some candidates as video-only DASH and others as complete
    progressive files; the moov header tells us which, without downloading it.
    """
    info = {"ok": False, "width": 0, "height": 0, "has_audio": False, "size": 0}
    if not url or not str(url).startswith("http"):
        return info
    headers = {
        "User-Agent": _FB_HEADERS.get("User-Agent", ""),
        "Referer": "https://www.facebook.com/",
        "Accept": "*/*",
        "Range": "bytes=0-524287",
    }
    for attempt in range(2):
        try:
            resp = _http_get(url, headers=headers, timeout=timeout)
            if resp is None:
                return info
            status = getattr(resp, "status_code", 0)
            if status not in (200, 206):
                return info
            size = 0
            m = re.search(r"/(\d+)\s*$", str(resp.headers.get("Content-Range") or ""))
            if m:
                size = int(m.group(1))
            elif str(resp.headers.get("Content-Length") or "").isdigit():
                size = int(resp.headers.get("Content-Length"))
            buf = getattr(resp, "content", b"") or b""
            width, height, has_audio = _inspect_moov(buf)
            if not height and attempt == 0:
                # moov may sit at the end of the file: ask for the tail.
                headers["Range"] = "bytes=-524288"
                continue
            info.update({"ok": bool(height), "width": width, "height": height,
                         "has_audio": has_audio, "size": size})
            return info
        except Exception:
            return info
    return info


def _renditions_from_candidates(candidates: list[tuple[str, str]], duration: int = 0) -> list[dict]:
    """Measure each CDN candidate so quality is chosen by reality, not a label."""
    out: list[dict] = []
    seen: set[str] = set()
    for quality, url in candidates:
        if not url or url in seen:
            continue
        seen.add(url)
        probed = probe_mp4(url)
        if not probed["ok"]:
            continue
        bitrate = int(probed["size"] * 8 / duration) if probed["size"] and duration else 0
        out.append({
            "url": url,
            "label_hint": quality,
            "width": probed["width"],
            "height": probed["height"],
            "bitrate": bitrate,
            "size": probed["size"],
            "has_audio": probed["has_audio"],
        })
    out.sort(key=lambda r: (min(r["height"], r["width"]), r["bitrate"]), reverse=True)
    return out


def _qualities_from_renditions(renditions: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[int] = set()
    for item in renditions or []:
        short = min(item.get("height") or 0, item.get("width") or 0) or item.get("height") or 0
        if short < 144 or short in seen:
            continue
        seen.add(short)
        label = "1080p" if short >= 1000 else ("720p" if short >= 700 else f"{short}p")
        out.append({
            "label": label,
            "format_id": "best",
            "has_audio": bool(item.get("has_audio")),
            "bitrate": item.get("bitrate") or 0,
            "play_url": item.get("url") or "",
        })
    if out:
        out.append({"label": "best", "format_id": "best", "has_audio": True})
    return out


def _base_result(url: str, play_url: str, source: str, title: str = "Facebook Video", thumbnail: str = "", hd_url: str = "") -> dict:
    return {
        "title": (title or "Facebook Video").split("\n")[0][:180],
        "uploader": "Facebook",
        "duration": "Unknown",
        "duration_secs": 0,
        "thumbnail": thumbnail or "",
        "platform": "Facebook",
        "media_type": "video",
        "qualities": [
            {"label": "HD", "format_id": "hd", "has_audio": True} if hd_url else None,
            {"label": "Best", "format_id": "best", "has_audio": True},
        ],
        "audio_formats": [],
        "image_url": None,
        "album_items": [],
        "url": url,
        "webpage_url": url,
        "ext": "mp4",
        "media_id": extract_video_id(url) or __import__("hashlib").md5(url.encode()).hexdigest()[:12],
        "play_url": hd_url or play_url,
        "sd_url": play_url,
        "hd_url": hd_url or None,
        "source": source,
    } | {"qualities": [q for q in [
        {"label": "HD", "format_id": "hd", "has_audio": True} if hd_url else None,
        {"label": "Best", "format_id": "best", "has_audio": True},
    ] if q]}


def _ytdlp_extract(url: str):
    """Run yt-dlp metadata extraction with session cookies, retries and variants.

    Returns (info, last_error_text). Walks page-URL variants built from the
    video id (watch / reel / video.php / m.) and retries transient failures.
    """
    import yt_dlp
    last_err = ""
    for variant in candidate_urls(url):
        for attempt in range(2):
            try:
                info = _ytdlp_once(yt_dlp, variant)
                if info:
                    return info, ""
                break
            except Exception as exc:
                last_err = str(exc)
                kind = classify_error(last_err)
                if kind in ("login_required_or_private", "unavailable", "geo_blocked", "checkpoint"):
                    break  # same video, another URL shape will not help
                if kind == "rate_limited" or attempt == 0:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                break
        # a definitive wall on the first shape is final
        if classify_error(last_err) in ("login_required_or_private", "geo_blocked", "checkpoint") and variant == url:
            if not extract_video_id(url):
                break
    return None, last_err


def _ytdlp_once(yt_dlp, url: str):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 20,
        "extractor_retries": 2,
        "extract_flat": False,
        "noplaylist": True,
        "http_headers": _FB_HEADERS,
    }
    cf = cookie_file()
    if cf:
        opts["cookiefile"] = cf
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def _from_ytdlp(url: str) -> dict | None:
    try:
        import yt_dlp
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 20,
            "extract_flat": False,
            "noplaylist": True,
            "http_headers": _FB_HEADERS,
        }
        info, err = _ytdlp_extract(url)
        if not info:
            if err:
                reason = classify_error(err)
                logger.info("Facebook yt-dlp provider failed reason=%s: %s", reason, err[:200])
                return {"requires_login": reason in ("login_required_or_private", "checkpoint"),
                        "error_reason": reason, "source": "yt_dlp"} if reason != "unknown" else None
            return None
        formats = info.get("formats") or []
        progressive = None
        video_only = None
        for fmt in sorted(formats, key=lambda f: (int(f.get("height") or 0), int(f.get("tbr") or 0)), reverse=True):
            fu = fmt.get("url")
            if not fu or fmt.get("vcodec") in (None, "none"):
                continue
            if fmt.get("acodec") not in (None, "none"):
                progressive = fmt
                break
            if video_only is None:
                video_only = fmt
        best = progressive or video_only
        play = (best or {}).get("url") or info.get("url")
        if not play:
            return None
        result = _base_result(
            url=info.get("webpage_url") or url,
            play_url=play,
            source="yt_dlp",
            title=info.get("title") or "Facebook Video",
            thumbnail=info.get("thumbnail") or "",
            hd_url=play if int((best or {}).get("height") or 0) >= 720 else "",
        )
        heights = sorted({int(f.get("height") or 0) for f in formats
                          if f.get("vcodec") not in (None, "none") and int(f.get("height") or 0) >= 144})
        if len(heights) > 1:
            result["available_heights"] = heights
            # Real per-height rows (downloader maps "720p" to a capped merge chain).
            result["qualities"] = [
                {"label": f"{h}p", "format_id": f"{h}p", "has_audio": True} for h in heights[-5:]
            ] + [{"label": "Best", "format_id": "best", "has_audio": True}]
        result["duration_secs"] = int(info.get("duration") or 0)
        result["duration"] = f"{result['duration_secs']}s" if result["duration_secs"] else "Unknown"
        result["media_id"] = str(info.get("id") or result["media_id"])
        result["direct_has_audio"] = bool(best and best.get("acodec") not in (None, "none"))
        result["direct_format_id"] = (best or {}).get("format_id")
        result["direct_height"] = int((best or {}).get("height") or 0)
        if not result["direct_has_audio"]:
            result["prefer_page_download"] = True
        return result
    except Exception as exc:
        logger.info("Facebook yt-dlp provider failed: %s", exc)
        return None


def _anchor_candidates(html_text: str, vid: str, candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Prefer candidates that sit near the requested video id (reels pages embed
    related videos too). Falls back to the original order when nothing anchors."""
    if not vid:
        return candidates
    pos = [m.start() for m in re.finditer(re.escape(vid), html_text)]
    if not pos:
        return candidates
    def dist(item):
        raw = item[1]
        key = raw.split("?")[0][-40:]
        i = html_text.find(key.replace("/", "\\/")) if key else -1
        if i < 0:
            i = html_text.find(key)
        return min((abs(i - p) for p in pos), default=10**9) if i >= 0 else 10**9
    near = [c for c in candidates if dist(c) < 20000]
    return near or candidates


def _extract_video_candidates(html_text: str) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    patterns = [
        ("hd", r'"browser_native_hd_url"\s*:\s*"([^"]+)"'),
        ("sd", r'"browser_native_sd_url"\s*:\s*"([^"]+)"'),
        ("hd", r'"playable_url_quality_hd"\s*:\s*"([^"]+)"'),
        ("sd", r'"playable_url"\s*:\s*"([^"]+)"'),
        ("sd", r'property="og:video" content="([^"]+)"'),
        ("sd", r'property="og:video:url" content="([^"]+)"'),
        ("sd", r'content="(https://[^"]+\.mp4[^"]*)"'),
    ]
    seen: set[str] = set()
    for quality, pat in patterns:
        for m in re.finditer(pat, html_text):
            u = _unescape_url(m.group(1))
            if u and u.startswith("http") and u not in seen:
                seen.add(u)
                candidates.append((quality, u))
    return candidates


def _extract_title_thumb(html_text: str) -> tuple[str, str]:
    title = "Facebook Video"
    thumb = ""
    for pat in (
        r'property="og:title" content="([^"]+)"',
        r'<title[^>]*>(.*?)</title>',
        r'"title"\s*:\s*"([^"]+)"',
    ):
        m = re.search(pat, html_text, re.S)
        if m:
            title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() or title
            break
    for pat in (
        r'property="og:image" content="([^"]+)"',
        r'"preferred_thumbnail".*?"uri"\s*:\s*"([^"]+)"',
        r'"thumbnailImage".*?"uri"\s*:\s*"([^"]+)"',
    ):
        m = re.search(pat, html_text, re.S)
        if m:
            thumb = _unescape_url(m.group(1))
            break
    return title, thumb


def _from_html(url: str, *, mobile: bool = False) -> dict | None:
    fetch_url = url
    if mobile:
        fetch_url = re.sub(r"^(https?://)(?:[a-z0-9-]+\.)?facebook\.com", r"\1mbasic.facebook.com", url)
    try:
        r = _http_get(fetch_url, timeout=20)
        text = getattr(r, "text", "") or ""
        if len(text) < 400:
            return None
        candidates = _anchor_candidates(text, extract_video_id(url), _extract_video_candidates(text))
        if not candidates:
            return {"requires_login": True, "source": "mobile_html" if mobile else "html"} if _is_login_or_unavailable(text) else None
        title, thumb = _extract_title_thumb(text)
        hd = next((u for q, u in candidates if q == "hd"), "")
        sd = next((u for q, u in candidates if q == "sd"), "") or candidates[0][1]
        duration = 0
        m = re.search(r'"playable_duration_in_ms"\s*:\s*(\d+)', text) or \
            re.search(r'"duration_in_ms"\s*:\s*(\d+)', text)
        if m:
            duration = int(m.group(1)) // 1000
        renditions = _renditions_from_candidates(candidates[:4], duration)
        best = renditions[0] if renditions else None
        play = (best or {}).get("url") or hd or sd
        result = _base_result(
            url=getattr(r, "url", "") or url,
            play_url=play,
            source="mobile_html" if mobile else "html",
            title=title,
            thumbnail=thumb,
        )
        # _base_result prefers hd_url as the stream; here the measured best wins.
        result["hd_url"] = hd or None
        if renditions:
            result["renditions"] = renditions
            result["qualities"] = _qualities_from_renditions(renditions)
            result["width"] = best.get("width") or 0
            result["height"] = best.get("height") or 0
            result["bitrate"] = best.get("bitrate") or 0
            result["duration_secs"] = duration or result.get("duration_secs") or 0
        # Facebook mixes two kinds of CDN stream: complete progressive files
        # (video+audio) and video-only DASH. The probe tells us which one this
        # is, so a download can go direct when it is safe and fall back to the
        # yt-dlp page merge only when the stream really has no audio.
        has_audio = bool((best or {}).get("has_audio"))
        result["direct_has_audio"] = has_audio
        result["prefer_page_download"] = not has_audio
        return result
    except Exception as exc:
        logger.info("Facebook HTML provider failed mobile=%s: %s", mobile, exc)
        return None


# ---------------------------------------------------------------------------
# Failure reasons (stable strings; handlers/download.py maps them to Arabic)
# ---------------------------------------------------------------------------

FB_NOT_FOUND = "fb_not_found"
FB_REMOVED = "fb_removed"
FB_PRIVATE = "fb_private"
FB_LOGIN_REQUIRED = "fb_login_required"
FB_RATE_LIMITED = "fb_rate_limited"
FB_CHECKPOINT = "fb_checkpoint"
FB_REGION = "fb_region_blocked"
FB_NETWORK = "fb_network"
FB_NOT_A_POST = "fb_not_a_post"

FB_REASON_TEXT_KEYS = {
    FB_NOT_FOUND: "fb_not_found",
    FB_REMOVED: "fb_removed",
    FB_PRIVATE: "fb_private",
    FB_LOGIN_REQUIRED: "fb_login_required",
    FB_RATE_LIMITED: "fb_busy",
    FB_CHECKPOINT: "fb_busy",
    FB_REGION: "region_blocked",
    FB_NETWORK: "fb_busy",
    FB_NOT_A_POST: "fb_not_a_post",
}

_RAW_TO_FB = {
    "rate_limited": FB_RATE_LIMITED,
    "geo_blocked": FB_REGION,
    "checkpoint": FB_CHECKPOINT,
    "login_required_or_private": FB_LOGIN_REQUIRED,
    "unavailable": FB_REMOVED,
    "extractor_outdated_or_unavailable": FB_NOT_FOUND,
    "not_found": FB_NOT_FOUND,
    "private": FB_PRIVATE,
    "unknown": FB_NETWORK,
}


def _fb_reason(raw: str, page_text: str = "", url: str = "") -> str:
    """Turn a raw provider reason plus the page itself into one honest code.

    A definite provider answer wins over the page: Facebook answers a dead id
    with a login wall, so the wall alone cannot tell "gone" from "private".
    """
    if raw in ("rate_limited", "geo_blocked", "unavailable", "checkpoint", "private",
               "extractor_outdated_or_unavailable", "login_required_or_private"):
        return _RAW_TO_FB[raw]
    text = (page_text or "").lower()
    if any(x in text for x in ("you must log in", "log in to continue", "log into facebook")):
        return FB_LOGIN_REQUIRED
    if any(x in text for x in (
        "content isn't available", "content is not available",
        "this video isn't available", "this content isn't available right now",
        "sorry, this content isn't available", "video unavailable",
    )):
        return FB_REMOVED
    if "checkpoint" in text:
        return FB_CHECKPOINT
    if not extract_video_id(url or ""):
        return FB_NOT_A_POST
    return FB_NETWORK


def _from_embed(url: str) -> dict | None:
    """Facebook's public video plugin - a login-free surface that still works.

    It is documented, needs no session, and returns the same player JSON the
    watch page does, so it is a real second opinion when the page is walled.
    """
    vid = extract_video_id(url)
    if not vid:
        return None
    # The plugin resolves the href EXACTLY as given: pointing it at a made-up
    # "/facebook/videos/<id>/" page made Facebook answer "content unavailable"
    # for videos that are public. Use the real URL the user sent.
    href = url if url.startswith("http") else f"https://www.facebook.com/videos/{vid}/"
    embed = ("https://www.facebook.com/plugins/video.php?href="
             + quote(href, safe="")
             + "&show_text=false")
    try:
        r = _http_get(embed, timeout=15)
        text = getattr(r, "text", "") or ""
        if len(text) < 400:
            return None
        candidates = _extract_video_candidates(text)
        if not candidates:
            return None
        duration = 0
        m = re.search(r'"playable_duration_in_ms"\s*:\s*(\d+)', text)
        if m:
            duration = int(m.group(1)) // 1000
        renditions = _renditions_from_candidates(candidates[:4], duration)
        if not renditions:
            return None
        best = renditions[0]
        title, thumb = _extract_title_thumb(text)
        result = _base_result(url=url, play_url=best["url"], source="embed",
                              title=title, thumbnail=thumb)
        result["hd_url"] = renditions[1]["url"] if len(renditions) > 1 else None
        result["renditions"] = renditions
        result["qualities"] = _qualities_from_renditions(renditions)
        result["width"] = best["width"]
        result["height"] = best["height"]
        result["bitrate"] = best.get("bitrate") or 0
        result["duration_secs"] = duration
        result["direct_has_audio"] = bool(best.get("has_audio"))
        result["prefer_page_download"] = not bool(best.get("has_audio"))
        return result
    except Exception as exc:
        logger.info("Facebook embed provider failed: %s", exc)
        return None


def scrape_facebook(url: str) -> dict | None:
    url = normalize_facebook_url(url)
    providers = [
        ("html", lambda: _from_html(url, mobile=False)),
        ("mobile_html", lambda: _from_html(url, mobile=True)),
        ("embed", lambda: _from_embed(url)),
        ("yt_dlp", lambda: _from_ytdlp(url)),
    ]
    results: list[dict] = []
    login_hint = False
    reasons: list[str] = []
    pool = ThreadPoolExecutor(max_workers=len(providers))
    try:
        future_map = {pool.submit(fn): name for name, fn in providers}
        done, pending = wait(list(future_map), timeout=_PROVIDER_TIMEOUT)
        for fut in pending:
            fut.cancel()
            logger.info("Facebook provider=%s timed out after %ss", future_map[fut], _PROVIDER_TIMEOUT)
        for future in done:
            name = future_map[future]
            try:
                result = future.result()
            except Exception as exc:
                logger.debug("Facebook provider=%s failed: %s", name, exc)
                continue
            if result and result.get("requires_login"):
                login_hint = True
                if result.get("error_reason"):
                    reasons.append(result["error_reason"])
                continue
            if result and result.get("error_reason") and not result.get("play_url"):
                reasons.append(result["error_reason"])
                continue
            if result and result.get("play_url"):
                _score_result(result)
                logger.info("Facebook provider=%s score=%s", name, result.get("provider_score"))
                results.append(result)
    finally:
        pool.shutdown(wait=False)  # never block on a hung provider thread

    if results:
        results.sort(key=lambda r: int(r.get("provider_score") or 0), reverse=True)
        best = results[0]
        best["provider_candidates"] = [
            {"source": r.get("source"), "score": r.get("provider_score"), "probe": r.get("cdn_probe")}
            for r in results
        ]
        best["engine_profile"] = "yt-dlp+html+mobile+cdn-probe+cookies+variants"
        logger.info("FacebookEnginePro selected source=%s score=%s", best.get("source"), best.get("provider_score"))
        return best

    # Nothing resolved. Ask the page itself why, then report one honest code
    # instead of a bare None (the old behaviour: generic "try again later").
    raw = next((r for r in reasons if r != "unknown"), "unknown")
    code = _RAW_TO_FB.get(raw, FB_NETWORK)
    # Only ask the page itself when the providers gave us nothing to go on:
    # one extra request, and it keeps the common paths deterministic.
    if raw == "unknown" or login_hint:
        page_text = ""
        try:
            page = _http_get(url, timeout=12)
            page_text = getattr(page, "text", "") or ""
        except Exception:
            pass
        code = _fb_reason(raw, page_text, url)
    logger.info("Facebook resolve failed url=%s raw=%s code=%s", url, raw, code)
    return {
        "platform": "Facebook",
        "media_type": "unavailable",
        "title": "Facebook media is not reachable",
        "uploader": "Facebook",
        "url": url,
        "webpage_url": url,
        "downloadable": False,
        "requires_login": code in (FB_LOGIN_REQUIRED, FB_CHECKPOINT),
        # error_reason keeps its existing raw value for existing callers; the
        # Arabic copy comes from user_message_key.
        "error_reason": raw,
        "reason_code": code,
        "user_message_key": FB_REASON_TEXT_KEYS.get(code, "fb_busy"),
        "message": "Facebook media is not reachable",
        "source": "facebook_pro",
        "provider_candidates": [],
    }
