"""
TikTok engine v3 — multi-strategy resolver, real metadata, honest failures.

Design goals (each one maps to a failure found in the v2 engine):
  * several independent extraction strategies, raced, with a second tier that
    only runs when the fast tier finds nothing;
  * a hard resolve deadline that does not block on a hung provider;
  * no-watermark stream preferred, watermarked stream kept as last resort;
  * real metadata: author, caption, duration, resolution, size, music, stats;
  * photo / slideshow posts resolved to images (never to their music track);
  * a short TTL cache so analyze+download does not resolve twice;
  * every failure carries a machine-readable reason so the bot can say
    something true instead of "try again later".
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any, Callable, Optional
from urllib.parse import quote, urlencode, urlparse

import requests

from config.settings import MAX_FILE_SIZE_BYTES

from utils import tls

from services import tiktok_signed

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
    "Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = tls.chrome_ua()
ANDROID_UA = (
    "com.ss.android.ugc.trill/340003 (Linux; U; Android 13; en_US; "
    "Pixel 7; Build/TQ3A.230805.001; Cronet/58.0.2991.0)"
)
USER_AGENTS = [MOBILE_UA, DESKTOP_UA, ANDROID_UA]

# Realistic, internally consistent fingerprints. One blocked combination must
# not kill the request, so callers rotate through these on retry.
FINGERPRINTS = [
    {
        "ua": DESKTOP_UA,
        "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "platform": "Win32",
        "screen": ("1920", "1080"),
    },
    {
        "ua": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"),
        "sec-ch-ua": '"Chromium";v="130", "Not?A_Brand";v="99", "Google Chrome";v="130"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "platform": "MacIntel",
        "screen": ("2560", "1440"),
    },
    {
        "ua": ("Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/129.0.0.0 Mobile Safari/537.36"),
        "sec-ch-ua": '"Chromium";v="129", "Not?A_Brand";v="8", "Google Chrome";v="129"',
        "sec-ch-ua-mobile": "?1",
        "sec-ch-ua-platform": '"Android"',
        "platform": "Linux armv8l",
        "screen": ("412", "915"),
    },
    {
        "ua": MOBILE_UA,
        "sec-ch-ua": '"Safari";v="17", "Not_A Brand";v="99"',
        "sec-ch-ua-mobile": "?1",
        "sec-ch-ua-platform": '"iOS"',
        "platform": "iPhone",
        "screen": ("390", "844"),
    },
]


def pick_fingerprint(exclude: Optional[int] = None) -> dict:
    """Rotate fingerprints so a blocked combination is not reused immediately."""
    choices = [i for i in range(len(FINGERPRINTS)) if i != exclude] or [0]
    return FINGERPRINTS[random.choice(choices)]


def fingerprint_headers(fp: dict) -> dict:
    return {
        "User-Agent": fp["ua"],
        "sec-ch-ua": fp["sec-ch-ua"],
        "sec-ch-ua-mobile": fp["sec-ch-ua-mobile"],
        "sec-ch-ua-platform": fp["sec-ch-ua-platform"],
    }

PROVIDER_TIMEOUT = 8          # per provider request
RESOLVE_DEADLINE = 10         # hard wall-clock budget for the whole resolve
SECONDARY_TIER_BUDGET = 6     # extra budget for the HTML-mirror tier
SECOND_TIER_BUDGET = 10       # extra budget for the HTML-mirror tier
DOWNLOAD_TIMEOUT = 90
MAX_RETRIES = 3
CACHE_TTL = 900               # seconds a resolved payload stays usable
CACHE_MAX = 256

# ---------------------------------------------------------------------------
# Refused-IP handling
# ---------------------------------------------------------------------------
# TikTok answers a flagged datacenter IP (Railway's egress among them) with a
# wall on every one of its own hosts, while its CDN keeps serving the signed
# stream urls. Two things follow:
#   * a wall we have just seen is remembered, so the next link does not repeat
#     the same handful of doomed requests to TikTok (that burst is what gets an
#     IP flagged in the first place);
#   * the post page is still reachable through a relay that fetches it from a
#     different IP, so the same parser runs on the same HTML and the resolve
#     succeeds where the direct fetch is refused.
WALL_COOLDOWN = 600           # seconds a seen wall is trusted
WALL_MARKERS = (
    "ip address is blocked",
    "blocked from accessing",
    "verify you are human",
    "verify to continue",
    "captcha",
    "unusual traffic",
)
RELAY_WAIT = 1.5              # seconds the relay waits for the direct path
RELAY_BASE = "https://www-tiktok-com.translate.goog"
RELAY_QUERY = "_x_tr_sl=auto&_x_tr_tl=ar&_x_tr_hl=en&_x_tr_pto=wapp"
RELAY_ENABLED = os.environ.get("TIKTOK_RELAY", "1").strip().lower() not in ("0", "false", "off", "no")
# Optional escape hatch for a refused IP: set TIKTOK_PROXY to an http(s)/socks
# proxy and every request to TikTok's own hosts goes through it. Unset (the
# default) changes nothing.
TIKTOK_PROXY = (os.environ.get("TIKTOK_PROXY") or "").strip()

_wall_lock = threading.Lock()
_wall_until = 0.0
_wall_note = ""

# Per-URL signal: the direct path answered with a real stream, so the relay is
# not needed for this link. Kept per URL so concurrent resolves never suppress
# each other's fallback.
_direct_events: dict = {}
_direct_lock = threading.Lock()


def _direct_event(url: str) -> threading.Event:
    with _direct_lock:
        ev = _direct_events.get(url)
        if ev is None:
            ev = threading.Event()
            _direct_events[url] = ev
        return ev


def _forget_direct_event(url: str) -> None:
    with _direct_lock:
        _direct_events.pop(url, None)


def _host_is_tiktok(url: str) -> bool:
    """True for TikTok's own web and mobile-API hosts.

    Media CDNs live under the same domain (v16-webapp-prime.us.tiktok.com,
    ...tiktokcdn-us.com) and answer 403 for an expired signed url; those are
    not the wall this module cares about, so they are excluded.
    """
    host = (urlparse(url).netloc or "").lower().split(":")[0]
    return host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com")


def note_wall(detail: str = "") -> None:
    """Remember that TikTok's own hosts are refusing this IP right now."""
    global _wall_until, _wall_note
    with _wall_lock:
        _wall_until = time.monotonic() + WALL_COOLDOWN
        _wall_note = (detail or "")[:200]


def wall_active() -> bool:
    with _wall_lock:
        return time.monotonic() < _wall_until


def wall_note() -> str:
    with _wall_lock:
        return _wall_note


def clear_wall() -> None:
    """A direct fetch worked again, so the remembered wall is stale."""
    global _wall_until, _wall_note
    with _wall_lock:
        _wall_until = 0.0
        _wall_note = ""


def _looks_walled(status: int, body: str) -> bool:
    """A refused IP, not an ordinary rate limit: 429 is rate limiting and the
    engine already reports it as such, so it never opens the wall."""
    low = (body or "")[:4096].lower()
    if any(marker in low for marker in WALL_MARKERS):
        return True
    return status == 403


def relay_url(url: str) -> Optional[str]:
    """The same post page, fetched through a relay that is not on this IP.

    Google's translate proxy fetches the page from its own infrastructure and
    returns the untouched HTML (the rehydration JSON keeps its real stream
    urls), so the ordinary page parser reads it unchanged.
    """
    if not RELAY_ENABLED or not url:
        return None
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    host = (parsed.netloc or "").lower()
    if host not in ("www.tiktok.com", "tiktok.com", "m.tiktok.com"):
        return None
    path = parsed.path or "/"
    if not re.match(r"^/@[^/]+/(video|photo)/\d+", path):
        return None
    query = parsed.query
    joiner = "&" if query else ""
    return f"{RELAY_BASE}{path}?{query}{joiner}{RELAY_QUERY}"

# Failure reasons. Stable strings: handlers/download.py maps them to text.
R_NOT_FOUND = "tiktok_not_found"
R_REMOVED = "tiktok_removed"
R_PRIVATE = "tiktok_private"
R_REGION = "tiktok_region_blocked"
R_AGE = "tiktok_age_restricted"
R_IP_BLOCKED = "tiktok_ip_blocked"
R_EXPIRED_LINK = "tiktok_expired_link"
R_NOT_A_POST = "tiktok_not_a_post"
R_RATE_LIMITED = "tiktok_rate_limited"
R_NETWORK = "tiktok_network"
R_UNKNOWN = "tiktok_unknown"

# Reasons the bot can tell the user plainly.
REASON_TEXT_KEYS = {
    R_NOT_FOUND: "tiktok_not_found",
    R_REMOVED: "tiktok_removed",
    R_PRIVATE: "tiktok_private",
    R_REGION: "region_blocked",
    R_AGE: "tiktok_age_restricted",
    R_IP_BLOCKED: "tiktok_busy",
    R_EXPIRED_LINK: "tiktok_expired_link",
    R_NOT_A_POST: "tiktok_not_a_post",
    R_RATE_LIMITED: "tiktok_busy",
    R_NETWORK: "tiktok_busy",
    R_UNKNOWN: "tiktok_busy",
}


def _stable_device_id(seed: str) -> str:
    """Deterministic TikTok-like 19 digit device id per url."""
    digest = hashlib.sha256(seed.encode("utf-8", "ignore")).hexdigest()
    return str(7000000000000000000 + (int(digest[:15], 16) % 999999999999999999))


def _aweme_common_params(seed: str) -> dict:
    device_id = _stable_device_id(seed)
    return {
        "aid": "1233", "app_name": "musical_ly", "version_code": "340000",
        "version_name": "34.0.0", "device_platform": "android", "os": "android",
        "device_type": "Pixel 7", "device_brand": "google", "os_version": "13",
        "manifest_version_code": "2023400000", "resolution": "1080*2400",
        "dpi": "420", "carrier_region": "US", "region": "US", "app_language": "en",
        "language": "en", "timezone_name": "UTC", "device_id": device_id,
        "iid": str(int(device_id) + 111111111111111111),
        "openudid": hashlib.md5(seed.encode("utf-8", "ignore")).hexdigest()[:16],
        "channel": "googleplay",
    }


def _mobile_api_headers() -> dict:
    return {
        "User-Agent": ANDROID_UA,
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "X-Argus": "",
        "X-Gorgon": "",
        "X-Khronos": str(int(time.time())),
    }


def _session(ua: str = DESKTOP_UA) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        "Referer": "https://www.tiktok.com/",
        "Origin": "https://www.tiktok.com",
        "Connection": "keep-alive",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-User": "?1",
        "Priority": "u=0, i",
    })
    return s


_cookie_lock = threading.Lock()
_cookie_jar: dict = {}
_cookie_at = 0.0
COOKIE_TTL = 900              # how long the page's cookies stay usable


def _remember_cookies(response) -> None:
    """Keep the cookies a TikTok web response set.

    The stream urls TikTok puts in a post page (v16-webapp-prime.us.tiktok.com
    and friends) are refused with Akamai "Access Denied" unless the request
    carries the `tt_chain_token` cookie the page itself set. The page is
    fetched with one session and the media with another, so without this the
    resolved stream is a dead link even from a perfectly healthy IP.
    """
    global _cookie_at
    try:
        jar = getattr(response, "cookies", None)
        if not jar:
            return
        try:
            data = jar.get_dict()
        except Exception:
            data = dict(jar)
        if not isinstance(data, dict):
            return
        fresh = {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
        if not fresh:
            return
        with _cookie_lock:
            _cookie_jar.update(fresh)
            _cookie_at = time.time()
    except Exception:
        pass


def stream_cookies() -> dict:
    """The TikTok cookies a media request should carry, or {} when stale."""
    with _cookie_lock:
        if not _cookie_jar or (time.time() - _cookie_at) > COOKIE_TTL:
            return {}
        return dict(_cookie_jar)


def proxy_for(url: str) -> Optional[dict]:
    """Proxy dict for TikTok's own hosts when TIKTOK_PROXY is configured."""
    if not TIKTOK_PROXY or not url:
        return None
    host = (urlparse(url).netloc or "").lower().split(":")[0]
    if not (host.endswith("tiktok.com") or host.endswith("tiktokv.com") or host.endswith("tiktokv.us")):
        return None
    return {"http": TIKTOK_PROXY, "https": TIKTOK_PROXY}


def _is_media_host(url: str) -> bool:
    """True for TikTok's media CDNs (which want the page cookies), not its web hosts."""
    host = (urlparse(url).netloc or "").lower().split(":")[0]
    if not host:
        return False
    if host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com"):
        return False
    return (host.endswith("tiktokcdn.com") or host.endswith("tiktokcdn-us.com")
            or host.endswith("tiktokcdn-eu.com") or host.endswith("tiktokv.com")
            or host.endswith("tiktokv.us") or host.endswith(".tiktok.com"))


def _safe_get(url: str, **kwargs) -> Optional[requests.Response]:
    """GET with Chrome TLS impersonation, rotating fingerprints on a block.

    The caller's own headers always win, so download paths that pin a UA are
    untouched. When the caller does not pin one, a rejected attempt is retried
    with a different realistic fingerprint instead of the same blocked one.
    """
    timeout = kwargs.pop("timeout", PROVIDER_TIMEOUT)
    session = kwargs.pop("session", None)
    headers = kwargs.pop("headers", None)
    base = {}
    if session is not None and getattr(session, "headers", None):
        base.update(dict(session.headers))
    if headers:
        base.update(headers)
    caller_pinned_ua = bool(base.get("User-Agent"))
    attempts = 1 if caller_pinned_ua else 2
    used = None
    last = None
    for attempt in range(attempts):
        hdrs = dict(base)
        if not caller_pinned_ua:
            fp = pick_fingerprint(exclude=used)
            used = FINGERPRINTS.index(fp)
            hdrs.update(fingerprint_headers(fp))
        hdrs.setdefault("User-Agent", DESKTOP_UA)
        cookies = stream_cookies() if _is_media_host(url) else None
        proxies = proxy_for(url)
        try:
            r = tls.get(url, headers=hdrs, timeout=timeout, allow_redirects=True,
                        cookies=cookies, proxies=proxies, **kwargs)
            if r is not None and getattr(r, "status_code", 0) not in (403, 429):
                return r
            last = r
        except Exception:
            pass
        try:
            s = session or _session()
            r2 = s.get(url, timeout=timeout, allow_redirects=True, headers=hdrs,
                       cookies=cookies, proxies=proxies, **kwargs)
            if r2 is not None and getattr(r2, "status_code", 0) not in (403, 429):
                return r2
            last = r2 or last
        except Exception as e:
            logger.debug("GET fail %s (attempt %s): %s", url[:70], attempt + 1, e)
    return last


def _safe_post(url: str, **kwargs) -> Optional[requests.Response]:
    """POST with Chrome TLS impersonation, plain requests fallback."""
    timeout = kwargs.pop("timeout", PROVIDER_TIMEOUT)
    session = kwargs.pop("session", None)
    headers = kwargs.pop("headers", None)
    hdrs = {}
    if session is not None and getattr(session, "headers", None):
        hdrs.update(dict(session.headers))
    if headers:
        hdrs.update(headers)
    try:
        r = tls.post(url, headers=hdrs or None, timeout=timeout, allow_redirects=True, **kwargs)
        if r is not None:
            return r
    except Exception:
        pass
    try:
        s = session or _session()
        return s.post(url, timeout=timeout, allow_redirects=True, headers=headers, **kwargs)
    except Exception as e:
        logger.debug("POST fail %s: %s", url[:70], e)
        return None


# ---------------------------------------------------------------------------
# URL parsing — every shape people actually paste
# ---------------------------------------------------------------------------

_SHORT_HOSTS = ("vm.tiktok.com", "vt.tiktok.com", "vt.tiktok.com", "tiktok.com/t/",
                "m.tiktok.com/v/", "tiktok.com/share/")

_ID_PATTERNS = (
    r"tiktok\.com/@[^/\s]+/video/(\d+)",
    r"tiktok\.com/@[^/\s]+/photo/(\d+)",
    r"m\.tiktok\.com/v/(\d+)\.html",
    r"tiktok\.com/(?:embed|v)/(?:v2/)?(\d+)",
    r"tiktok\.com/(?:share/)?video/(\d+)",
    r"[?&](?:item_id|aweme_id|video_id|itemId)=(\d{15,})",
    r"/(?:video|photo|v)/(\d{15,})",
    r"tiktok\.com/.*?(\d{15,})",
)


def is_short_link(url: str) -> bool:
    low = (url or "").lower()
    if "vm.tiktok.com" in low or "vt.tiktok.com" in low:
        return True
    if "tiktok.com/t/" in low or "tiktok.com/share/" in low:
        return True
    if "m.tiktok.com/v/" in low and ".html" in low:
        return False  # legacy mobile form already carries the id
    return False


def extract_video_id(url: str) -> Optional[str]:
    """Pull the numeric post id out of any TikTok URL shape (video or photo)."""
    if not url:
        return None
    for pat in _ID_PATTERNS:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def is_photo_post_url(url: str) -> bool:
    return bool(re.search(r"tiktok\.com/@[^/\s]+/photo/\d+", url or "", re.I))


def canonical_post_url(url: str) -> str:
    """Strip tracking junk and normalise the host/scheme."""
    if not url:
        return url
    clean = url.strip().split("?")[0].split("#")[0]
    clean = re.sub(r"^http://", "https://", clean, flags=re.I)
    clean = re.sub(r"^https://(?:m\.|www\.)?tiktok\.com", "https://www.tiktok.com", clean, flags=re.I)
    clean = re.sub(r"^https://www\.tiktok\.com/v/", "https://www.tiktok.com/@i/video/", clean, flags=re.I)
    clean = re.sub(r"^https://www\.tiktok\.com/(?:embed|v)/(?:v2/)?(\d+).*",
                   r"https://www.tiktok.com/@i/video/\1", clean, flags=re.I)
    return clean


def expand_tiktok_url(url: str) -> str:
    """Resolve short links to a canonical post URL. Returns the input unchanged
    when it already carries an id or when the link cannot be resolved."""
    if not url:
        return url
    url = url.strip()
    if extract_video_id(url) and not is_short_link(url):
        return canonical_post_url(url)
    for ua in USER_AGENTS[:2]:
        r = _safe_get(url, session=_session(ua), timeout=9)
        if r is None:
            continue
        final = (r.url or url)
        vid = extract_video_id(final)
        if vid:
            photo = "/photo/" in final
            return f"https://www.tiktok.com/@i/{'photo' if photo else 'video'}/{vid}"
        body = r.text or ""
        m = re.search(r'"itemId":"(\d{15,})"', body) or re.search(
            r'https?://(?:www\.)?tiktok\.com/@[^/"]+/(video|photo)/(\d+)', body)
        if m:
            gid = m.group(2) if m.lastindex and m.lastindex >= 2 else m.group(1)
            kind = "photo" if (m.lastindex and m.lastindex >= 2 and m.group(1) == "photo") else "video"
            return f"https://www.tiktok.com/@i/{kind}/{gid}"
    return url


def expand_tiktok_url_detail(url: str) -> tuple[str, Optional[str]]:
    """Like expand_tiktok_url but also reports why a short link failed.

    Second element is a reason string (R_EXPIRED_LINK / R_NOT_A_POST) when the
    short link resolved to something that is not a post, else None.
    """
    expanded = expand_tiktok_url(url)
    if extract_video_id(expanded):
        return expanded, None
    if is_short_link(url):
        return expanded, R_EXPIRED_LINK
    return expanded, None


# ---------------------------------------------------------------------------
# Media inspection helpers
# ---------------------------------------------------------------------------

def _iter_mp4_boxes(buf: bytes, start: int = 0, end: Optional[int] = None):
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


def _mp4_dimensions(buf: bytes) -> tuple[int, int]:
    """Read width/height from a faststart mp4's moov/trak/tkhd header."""
    for typ, s, e in _iter_mp4_boxes(buf):
        if typ != b"moov":
            continue
        for t2, s2, e2 in _iter_mp4_boxes(buf, s, e):
            if t2 != b"trak":
                continue
            for t3, s3, e3 in _iter_mp4_boxes(buf, s2, e2):
                if t3 != b"tkhd" or e3 - s3 < 84:
                    continue
                version = buf[s3]
                off = s3 + (88 if version == 1 else 76)
                if off + 8 > e3:
                    continue
                w = int.from_bytes(buf[off:off + 4], "big") >> 16
                h = int.from_bytes(buf[off + 4:off + 8], "big") >> 16
                if 0 < w <= 7680 and 0 < h <= 7680:
                    return w, h
    return 0, 0


def probe_mp4_dimensions(url: str) -> tuple[int, int]:
    """Range-fetch the head of a TikTok mp4 and read its real resolution."""
    if not url or not str(url).startswith("http"):
        return 0, 0
    headers = {
        "User-Agent": MOBILE_UA,
        "Referer": "https://www.tiktok.com/",
        "Accept": "*/*",
        "Range": "bytes=0-262143",
    }
    r = _safe_get(url, headers=headers, timeout=8, stream=True)
    if r is None:
        return 0, 0
    try:
        if getattr(r, "status_code", 0) not in (200, 206):
            return 0, 0
        buf = b""
        for chunk in r.iter_content(65536):
            buf += chunk
            if len(buf) >= 262144:
                break
        return _mp4_dimensions(buf)
    except Exception:
        return 0, 0
    finally:
        try:
            r.close()
        except Exception:
            pass


def _probe_media_url(url: str) -> tuple[bool, int, str]:
    """Range probe a candidate CDN URL without downloading it."""
    if not url or not str(url).startswith("http"):
        return False, 0, ""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return False, 0, ""
    headers = {
        "User-Agent": DESKTOP_UA,
        "Referer": "https://www.tiktok.com/",
        "Accept": "video/mp4,video/*,*/*",
        "Range": "bytes=0-1",
    }
    r = _safe_get(url, headers=headers, timeout=8, stream=True)
    if r is None:
        return False, 0, ""
    try:
        ctype = (r.headers.get("Content-Type") or "").lower()
        size = 0
        content_range = str(r.headers.get("Content-Range") or "")
        m = re.search(r"/(\d+)\s*$", content_range)
        if m:
            size = int(m.group(1))
        if not size:
            raw_len = str(r.headers.get("Content-Length") or "0")
            size = int(raw_len) if raw_len.isdigit() else 0
        ok = getattr(r, "status_code", 0) in (200, 206) and "text/html" not in ctype \
            and "application/json" not in ctype
        return ok, size, ctype
    except Exception:
        return False, 0, ""
    finally:
        try:
            r.close()
        except Exception:
            pass


def _looks_like_music(url: str) -> bool:
    low = (url or "").lower()
    return any(x in low for x in ("-ies-music", "/music/", "music.tiktok", "ies-music"))


def _looks_watermarked(url: str) -> bool:
    low = (url or "").lower()
    return any(x in low for x in ("wmplay", "watermark", "/w/", "playwm"))


def _result(
    play_url: str,
    *,
    title: str = "",
    uploader: str = "",
    handle: str = "",
    thumbnail: str = "",
    duration: int = 0,
    width: int = 0,
    height: int = 0,
    size: int = 0,
    source: str = "unknown",
    webpage_url: str = "",
    music_url: Optional[str] = None,
    music_title: str = "",
    music_author: str = "",
    images: Optional[list] = None,
    stats: Optional[dict] = None,
    create_time: int = 0,
    post_id: str = "",
) -> dict:
    img_list = [u for u in (images or []) if u and str(u).startswith("http")]
    media_type = "album" if len(img_list) >= 2 else ("image" if len(img_list) == 1 else "video")
    if media_type != "video":
        # A photo post's "video" url is its music track. Never present it as a stream.
        if _looks_like_music(play_url):
            music_url = music_url or play_url
            play_url = ""
    return {
        "title": (title or "").strip() or "TikTok Video",
        "uploader": (uploader or "").strip() or "TikTok User",
        "handle": (handle or "").strip().lstrip("@"),
        "duration": int(duration or 0),
        "thumbnail": thumbnail or (img_list[0] if img_list else ""),
        "play_url": play_url or "",
        "music_url": music_url,
        "music_title": music_title,
        "music_author": music_author,
        "width": int(width or 0),
        "height": int(height or 0),
        "size": int(size or 0),
        "webpage_url": webpage_url,
        "source": source,
        "platform": "TikTok",
        "media_type": media_type,
        "images": img_list,
        "stats": stats or {},
        "create_time": int(create_time or 0),
        "post_id": post_id,
    }


def _score_result(result: dict) -> int:
    """Rank provider results: playable no-watermark HD > album > metadata only."""
    if not result:
        return -1
    score = 0
    play = str(result.get("play_url") or "")
    images = result.get("images") or []
    if play:
        score += 1000
        if not _looks_watermarked(play):
            score += 250
        if any(x in play.lower() for x in ("tiktokcdn", "byteoversea", "bytecdn", "muscdn", "akamaized")):
            score += 150
        ok, size, ctype = _probe_media_url(play)
        if ok:
            score += 700
            if size:
                score += min(size // (1024 * 1024), 80)
            if "video" in ctype or "octet-stream" in ctype:
                score += 75
        else:
            score -= 450
    if len(images) >= 2:
        score += 900 + min(len(images), 10) * 20
    elif len(images) == 1:
        score += 450
    score += min(int(result.get("height") or 0), 2160) // 3
    score += {"tikwm": 220, "aweme": 200, "page_json": 160, "yt-dlp": 140}.get(
        str(result.get("source") or ""), 70)
    if result.get("title") and result.get("title") != "TikTok Video":
        score += 25
    if result.get("thumbnail"):
        score += 20
    return score


# ---------------------------------------------------------------------------
# Shared JSON walkers
# ---------------------------------------------------------------------------

def _deep_find_url(obj: Any, keys: tuple) -> Optional[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, str) and v.startswith("http"):
                return v
            found = _deep_find_url(v, keys)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _deep_find_url(v, keys)
            if found:
                return found
    return None


def _deep_find_str(obj: Any, keys: tuple) -> Optional[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, str) and v.strip():
                return v.strip()
            found = _deep_find_str(v, keys)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _deep_find_str(v, keys)
            if found:
                return found
    return None


def _addr_urls(addr: Any) -> list:
    urls: list = []
    if not addr:
        return urls
    if isinstance(addr, str) and addr.startswith("http"):
        return [addr]
    if isinstance(addr, dict):
        for key in ("UrlList", "url_list", "urlList", "urls"):
            for u in (addr.get(key) or []):
                if isinstance(u, str) and u.startswith("http") and u not in urls:
                    urls.append(u)
        for key in ("uri", "Url", "url"):
            u = addr.get(key)
            if isinstance(u, str) and u.startswith("http") and u not in urls:
                urls.append(u)
    return urls


def _addr_url(addr: Any) -> Optional[str]:
    urls = _addr_urls(addr)
    return urls[0] if urls else None


def _rank_play_urls(urls: list) -> list:
    def score(u: str) -> int:
        lu = u.lower()
        s = 0
        if any(x in lu for x in ("download", "watermark=0", "mime_type=video_mp4")):
            s += 120
        if any(x in lu for x in ("playwm", "watermark", "wmplay")):
            s -= 300
        if any(x in lu for x in ("byteoversea", "bytecdn", "tiktokcdn", "muscdn", "akamaized")):
            s += 80
        if ".mp4" in lu:
            s += 40
        if "ratio=1080p" in lu or "1080" in lu:
            s += 35
        elif "ratio=720p" in lu or "720" in lu:
            s += 20
        return s

    unique: list = []
    for u in urls:
        if u and str(u).startswith("http") and u not in unique:
            unique.append(u)
    return sorted(unique, key=score, reverse=True)


def _walk_for_item(obj: Any, found: list) -> None:
    if isinstance(obj, dict):
        if "video" in obj and isinstance(obj.get("video"), dict):
            v = obj["video"]
            if any(k in v for k in ("playAddr", "downloadAddr", "play_addr", "download_addr")):
                found.append(obj)
        for v in obj.values():
            _walk_for_item(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _walk_for_item(v, found)


def _from_item(item: dict) -> dict:
    """Normalise a TikTok aweme item (page JSON or mobile API) into our result."""
    video = item.get("video") or {}
    play_urls: list = []
    for key in ("downloadAddr", "download_addr", "playAddr", "play_addr", "bit_rate", "bitrate"):
        val = video.get(key)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, dict):
                    play_urls.extend(_addr_urls(
                        entry.get("play_addr") or entry.get("playAddr")
                        or entry.get("download_addr") or entry.get("downloadAddr")))
        else:
            play_urls.extend(_addr_urls(val))
    play_urls = _rank_play_urls(play_urls)

    # Every rendition TikTok publishes, with its real bitrate and resolution.
    renditions: list = []
    for entry in (video.get("bitrateInfo") or video.get("bit_rate") or []):
        if not isinstance(entry, dict):
            continue
        urls = _addr_urls(entry.get("PlayAddr") or entry.get("play_addr")
                          or entry.get("playAddr") or entry.get("play_addr_265"))
        if not urls:
            continue
        try:
            bitrate = int(entry.get("Bitrate") or entry.get("bit_rate") or 0)
        except Exception:
            bitrate = 0
        try:
            rw = int(entry.get("Width") or 0)
            rh = int(entry.get("Height") or 0)
        except Exception:
            rw = rh = 0
        if rw > 10000 or rh > 10000:  # TikTok sometimes reports x10000
            rw, rh = rw // 10000, rh // 10000
        renditions.append({
            "url": urls[0],
            "urls": urls,
            "bitrate": bitrate,
            "width": rw,
            "height": rh,
            "quality": str(entry.get("Quality") or entry.get("GearName") or ""),
            "codec": str(entry.get("CodecType") or entry.get("codec_type") or ""),
        })
    if renditions:
        # Best = highest resolution first, then the highest real bitrate.
        renditions.sort(key=lambda r: (min(r["height"] or 0, r["width"] or 0), r["bitrate"]),
                        reverse=True)
        play_urls = _rank_play_urls([r["url"] for r in renditions] +
                                    [u for r in renditions for u in r["urls"]] + play_urls)

    author = item.get("author") or {}
    author_name = author.get("nickname") or item.get("authorName") or ""
    handle = author.get("uniqueId") or author.get("unique_id") or ""
    title = item.get("desc") or item.get("description") or item.get("title") or ""
    duration = video.get("duration") or item.get("duration") or 0
    try:
        duration = int(duration)
        if duration > 1000:
            duration = duration // 1000
    except Exception:
        duration = 0

    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)

    images: list = []
    image_post = item.get("imagePost") or item.get("image_post") or {}
    for im in (image_post.get("images") or []):
        if not isinstance(im, dict):
            continue
        image_url = im.get("imageURL") or im.get("image_url") or im.get("displayImage") or {}
        if isinstance(image_url, str) and image_url.startswith("http"):
            images.append(image_url)
            continue
        if isinstance(image_url, dict):
            for u in (image_url.get("urlList") or image_url.get("url_list") or []):
                if u and str(u).startswith("http"):
                    images.append(str(u))
                    break

    music_url = None
    music = item.get("music") or {}
    if isinstance(music, dict):
        for key in ("playUrl", "play_url", "playUri", "url"):
            candidate = music.get(key)
            if isinstance(candidate, str) and candidate.startswith("http"):
                music_url = candidate
                break
        if not music_url:
            music_url = _addr_url(music)

    stats = {}
    for src_key, dst in (("stats", None), ("statsV2", None), ("statistics", None)):
        blob = item.get(src_key)
        if isinstance(blob, dict):
            stats = {
                "plays": int(blob.get("playCount") or blob.get("play_count") or 0),
                "likes": int(blob.get("diggCount") or blob.get("digg_count") or 0),
                "comments": int(blob.get("commentCount") or blob.get("comment_count") or 0),
                "shares": int(blob.get("shareCount") or blob.get("share_count") or 0),
            }
            break

    result = _result(
        play_urls[0] if play_urls else "",
        title=title,
        uploader=author_name,
        handle=handle,
        thumbnail=_addr_url(video.get("cover")) or _addr_url(video.get("originCover")) or "",
        duration=duration,
        width=width,
        height=height,
        source="page_json",
        music_url=music_url,
        music_title=str((music or {}).get("title") or "") if isinstance(music, dict) else "",
        music_author=str((music or {}).get("authorName") or "") if isinstance(music, dict) else "",
        images=images,
        stats=stats,
        create_time=int(item.get("createTime") or item.get("create_time") or 0),
        post_id=str(item.get("id") or item.get("aweme_id") or ""),
    )
    result["alternate_play_urls"] = play_urls[1:10]
    result["renditions"] = renditions
    if renditions:
        result["bitrate"] = renditions[0]["bitrate"]
        if not result.get("height") and renditions[0]["height"]:
            result["height"] = renditions[0]["height"]
            result["width"] = renditions[0]["width"]
    return result


# ---------------------------------------------------------------------------
# Provider 1: tikwm (fast, reliable, gives HD + SD + watermarked + photo images)
# ---------------------------------------------------------------------------

def provider_tikwm(url: str) -> Optional[dict]:
    endpoints = [
        f"https://www.tikwm.com/api/?url={quote(url, safe='')}&hd=1",
        f"https://tikwm.com/api/?url={quote(url, safe='')}&hd=1",
        f"https://www.tikwm.com/api/?url={quote(url, safe='')}",
    ]
    for api in endpoints:
        r = _safe_get(api, session=_session(DESKTOP_UA), timeout=PROVIDER_TIMEOUT)
        if r is None or getattr(r, "status_code", 0) != 200:
            continue
        try:
            data = r.json()
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        d = data.get("data")
        if not isinstance(d, dict):
            if data.get("msg"):
                _note_failure(url, str(data.get("msg")))
            continue
        raw_images = d.get("images") or []
        images: list = []
        if isinstance(raw_images, list):
            for im in raw_images:
                if isinstance(im, str) and im.startswith("http"):
                    images.append(im)
                elif isinstance(im, dict):
                    u = im.get("url") or im.get("image") or im.get("display_image")
                    if u and str(u).startswith("http"):
                        images.append(str(u))
        hd = d.get("hdplay") or ""
        sd = d.get("play") or ""
        wm = d.get("wmplay") or ""
        # Photo posts: tikwm reports the music track in `play`. Keep it as audio.
        music = d.get("music") or ""
        if images:
            hd = "" if _looks_like_music(hd) else hd
            sd = "" if _looks_like_music(sd) else sd
            wm = "" if _looks_like_music(wm) else wm
        play = hd if hd.startswith("http") else (sd if sd.startswith("http") else "")
        if not play and not images and wm.startswith("http"):
            play = wm
        if not play and not images:
            continue
        author = d.get("author") or {}
        music_info = d.get("music_info") or {}
        height = int(d.get("height") or 0)
        width = int(d.get("width") or 0)
        size = int(d.get("hd_size") or 0) or int(d.get("size") or 0)
        if not height:
            if hd:
                height = 1280 if not width else 0
        result = _result(
            play,
            title=d.get("title") or "",
            uploader=(author.get("nickname") if isinstance(author, dict) else "") or "",
            handle=(author.get("unique_id") if isinstance(author, dict) else "") or "",
            thumbnail=d.get("origin_cover") or d.get("cover") or (images[0] if images else ""),
            duration=int(d.get("duration") or 0),
            width=width,
            height=height,
            size=size,
            source="tikwm",
            webpage_url=url,
            music_url=music if isinstance(music, str) and music.startswith("http") else None,
            music_title=str((music_info or {}).get("title") or "") if isinstance(music_info, dict) else "",
            music_author=str((music_info or {}).get("author") or "") if isinstance(music_info, dict) else "",
            images=images,
            stats={
                "plays": int(d.get("play_count") or 0),
                "likes": int(d.get("digg_count") or 0),
                "comments": int(d.get("comment_count") or 0),
                "shares": int(d.get("share_count") or 0),
            },
            create_time=int(d.get("create_time") or 0),
            post_id=str(d.get("id") or ""),
        )
        alternates = [u for u in (hd, sd, wm) if u.startswith("http") and u != result["play_url"]]
        result["alternate_play_urls"] = _rank_play_urls(alternates)
        return result
    return None


# ---------------------------------------------------------------------------
# Provider 2: the public post page itself (works from datacenter IPs)
# ---------------------------------------------------------------------------

_POST_HTML_PATTERNS = (
    r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
    r'<script[^>]+id="SIGI_STATE"[^>]*>(.*?)</script>',
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
)


def _parse_post_html(html: str, post_id: Optional[str]) -> Optional[dict]:
    """Pull the aweme item out of a TikTok post page's inline JSON."""
    items: list = []
    for pat in _POST_HTML_PATTERNS:
        for m in re.finditer(pat, html or "", re.DOTALL | re.I):
            try:
                blob = json.loads(m.group(1).strip())
            except Exception:
                continue
            _walk_for_item(blob, items)
    if not items:
        return None
    # Prefer the item that matches the requested id.
    items.sort(key=lambda it: str(it.get("id") or "") != str(post_id or ""))
    meta = _from_item(items[0])
    if meta.get("play_url") or meta.get("images"):
        return meta
    return None


def _page_meta_from_html(html: str, url: str) -> Optional[dict]:
    """Last resort on a post page: its og: tags (metadata only, no stream)."""
    title = ""
    m = re.search(r'property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html or "", re.I)
    if m:
        title = m.group(1)
    thumb = ""
    m = re.search(r'property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html or "", re.I)
    if m:
        thumb = m.group(1)
    if not (title or thumb):
        return None
    return {
        "title": title or "TikTok Video",
        "uploader": "TikTok User",
        "handle": "",
        "duration": 0,
        "thumbnail": thumb,
        "play_url": "",
        "width": 0,
        "height": 0,
        "webpage_url": canonical_post_url(url),
        "source": "page_meta",
        "platform": "TikTok",
        "media_type": "video",
        "images": [],
    }


def provider_page_json(url: str) -> Optional[dict]:
    post_id = extract_video_id(url)
    for ua in USER_AGENTS[:2]:
        r = _safe_get(url, session=_session(ua), timeout=PROVIDER_TIMEOUT)
        if r is None:
            continue
        status = int(getattr(r, "status_code", 0) or 0)
        _remember_cookies(r)
        if status != 200:
            if _looks_walled(status, ""):
                note_wall(f"post page -> {status}")
            continue
        html = r.text or ""
        meta = _parse_post_html(html, post_id)
        if meta:
            # A real item came back from TikTok's own page, so this IP is not
            # walled; the remembered wall is stale.
            clear_wall()
            meta["source"] = "page_json"
            meta["webpage_url"] = canonical_post_url(r.url or url)
            return meta
        if _looks_walled(status, html):
            note_wall(f"page wall on {url.split('?')[0]}")
        page_meta = _page_meta_from_html(html, r.url or url)
        if page_meta:
            return page_meta
    return None


# ---------------------------------------------------------------------------
# Provider 2b: the same post page, fetched through a relay on another IP
# ---------------------------------------------------------------------------

def provider_page_relay(url: str, wait: Optional[float] = None) -> Optional[dict]:
    """Fetch the post page from a non-TikTok IP and parse it identically.

    This is the rung that answers when TikTok refuses this server's address:
    the page is fetched by a relay, so the HTML (and its signed stream urls)
    arrives unchanged, and the ordinary parser reads it. When the direct path
    has already answered, the relay stays silent and costs nothing.
    """
    target = relay_url(url)
    if not target:
        return None
    if not wall_active():
        pause = RELAY_WAIT if wait is None else wait
        if pause and _direct_event(url).wait(pause):
            return None
    post_id = extract_video_id(url)
    for ua in USER_AGENTS[:2]:
        r = _safe_get(target, session=_session(ua), timeout=PROVIDER_TIMEOUT)
        if r is None or getattr(r, "status_code", 0) != 200:
            continue
        html = r.text or ""
        meta = _parse_post_html(html, post_id)
        if not meta:
            continue
        play = str(meta.get("play_url") or "")
        if play:
            # The stream url was minted for the relay's address; TikTok's media
            # CDN refuses it from ours. Say so now instead of promising a
            # download that cannot happen - the ladder keeps looking, and the
            # external APIs (whose urls are not address-bound) can deliver.
            ok, _size, _ctype = _probe_media_url(play)
            if not ok:
                logger.info("TikTok relay stream not fetchable from this IP; keeping metadata only")
                meta["play_url"] = ""
                meta["alternate_play_urls"] = []
                meta["relay_stream_unusable"] = True
        meta["source"] = "page_relay"
        meta["webpage_url"] = canonical_post_url(url)
        # Deliberately not clear_wall(): a relayed page says nothing about
        # whether TikTok will talk to this address again.
        logger.info("TikTok relay answered for %s", url.split("?")[0])
        return meta
    _note_failure(url, "relay returned no post")
    return None




# ---------------------------------------------------------------------------
# Provider 3: yt-dlp (best metadata and real formats when the IP is not blocked)
# ---------------------------------------------------------------------------

def _result_from_ytdlp_info(info: dict, url: str) -> Optional[dict]:
    if not info:
        return None
    formats = info.get("formats") or []
    ranked = []
    for f in formats:
        fu = f.get("url") or ""
        if not fu.startswith("http") or f.get("vcodec") in (None, "none"):
            continue
        h = int(f.get("height") or 0)
        score = h
        note = ((f.get("format_note") or "") + (f.get("format_id") or "")).lower()
        if "watermark" in note:
            score -= 5000
        ranked.append((score, fu, h, int(f.get("width") or 0)))
    ranked.sort(key=lambda x: x[0], reverse=True)
    play = ranked[0][1] if ranked else info.get("url")
    height = ranked[0][2] if ranked else 0
    width = ranked[0][3] if ranked else 0
    images = []
    for e in (info.get("entries") or []):
        if e and e.get("url"):
            images.append(e["url"])
    if not play and not images:
        return None
    result = _result(
        play or "",
        title=info.get("title") or "",
        uploader=info.get("uploader") or info.get("creator") or "",
        handle=info.get("uploader_id") or "",
        thumbnail=info.get("thumbnail") or "",
        duration=int(info.get("duration") or 0),
        width=width,
        height=height,
        source="yt-dlp",
        webpage_url=info.get("webpage_url") or url,
        music_url=None,
        images=images,
        stats={
            "likes": int(info.get("like_count") or 0),
            "comments": int(info.get("comment_count") or 0),
            "plays": int(info.get("view_count") or 0),
        },
        create_time=int(info.get("timestamp") or 0),
        post_id=str(info.get("id") or ""),
    )
    result["alternate_play_urls"] = [u for _s, u, _h, _w in ranked[:10] if u != result["play_url"]]
    return result


def provider_ytdlp(url: str) -> Optional[dict]:
    try:
        import yt_dlp
    except ImportError:
        return None
    api_profiles = [
        ["api16-normal-c-useast1a.tiktokv.com", "api22-normal-c-useast1a.tiktokv.com"],
        ["api19-normal-c-useast1a.tiktokv.com", "api16-va.tiktokv.com"],
        ["api16-normal-c-useast2a.tiktokv.com", "api.tiktokv.com"],
    ]
    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": PROVIDER_TIMEOUT,
        "http_headers": {
            "User-Agent": DESKTOP_UA,
            "Referer": "https://www.tiktok.com/",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        },
    }
    for host_list in api_profiles:
        opts = dict(base_opts)
        opts["extractor_args"] = {"tiktok": {"api_hostname": host_list}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            result = _result_from_ytdlp_info(info, url)
            if result:
                return result
        except Exception as e:
            logger.debug("provider_ytdlp: %s", e)
            _note_failure(url, str(e))
            if _looks_walled(0, str(e)):
                note_wall(f"yt-dlp: {str(e)[:120]}")
            continue
    return None


# ---------------------------------------------------------------------------
# Provider 4: mobile aweme API (raw, unsigned — often blocked, kept as a ladder rung)
# ---------------------------------------------------------------------------

def provider_aweme(url: str) -> Optional[dict]:
    vid = extract_video_id(url)
    if not vid:
        return None
    hosts = [
        "api16-normal-c-useast1a.tiktokv.com",
        "api22-normal-c-useast1a.tiktokv.com",
        "api16-va.tiktokv.com",
    ]
    endpoints = [
        ("/aweme/v1/feed/", {"aweme_id": vid}),
        ("/aweme/v1/multi/aweme/detail/", {"aweme_ids": f"[{vid}]"}),
    ]
    base_params = _aweme_common_params(url)
    headers = _mobile_api_headers()
    for host in hosts:
        for path, specific in endpoints:
            params = dict(base_params)
            params.update(specific)
            api = f"https://{host}{path}?{urlencode(params)}"
            r = _safe_get(api, session=_session(ANDROID_UA), headers=headers, timeout=PROVIDER_TIMEOUT)
            if r is None or getattr(r, "status_code", 0) != 200:
                continue
            try:
                data = r.json()
            except Exception:
                continue
            aweme_list = data.get("aweme_list") or data.get("aweme_details") or []
            detail = data.get("aweme_detail") or data.get("aweme") or {}
            if detail:
                aweme_list = [detail] + list(aweme_list or [])
            for item in aweme_list:
                if not isinstance(item, dict):
                    continue
                meta = _from_item(item)
                if meta.get("play_url") or meta.get("images"):
                    meta["source"] = "aweme"
                    meta["webpage_url"] = url
                    return meta
    return None


# ---------------------------------------------------------------------------
# Provider 5: oEmbed (metadata only — used for captions and as a liveness check)
# ---------------------------------------------------------------------------

def provider_oembed(url: str) -> Optional[dict]:
    api = f"https://www.tiktok.com/oembed?url={quote(url, safe='')}"
    r = _safe_get(api, session=_session(DESKTOP_UA), timeout=PROVIDER_TIMEOUT)
    if r is None or getattr(r, "status_code", 0) != 200:
        return None
    try:
        data = r.json()
    except Exception:
        return None
    return {
        "title": data.get("title") or "",
        "uploader": data.get("author_name") or "",
        "handle": (data.get("author_url") or "").rstrip("/").split("@")[-1],
        "duration": 0,
        "thumbnail": data.get("thumbnail_url") or "",
        "play_url": "",
        "width": 0,
        "height": 0,
        "webpage_url": url,
        "source": "oembed",
        "platform": "TikTok",
        "media_type": "video",
        "images": [],
    }


# ---------------------------------------------------------------------------
# Second tier: HTML mirrors (only consulted when the fast tier finds nothing)
# ---------------------------------------------------------------------------

def provider_musicaldown(url: str) -> Optional[dict]:
    try:
        s = _session(DESKTOP_UA)
        home = _safe_get("https://musicaldown.com/", session=s, timeout=6)
        if home is None:
            return None
        token = None
        m = re.search(r'name="token"\s+value="([^"]+)"', home.text or "")
        if m:
            token = m.group(1)
        data = {"url": url, "submit": "Download"}
        if token:
            data["token"] = token
        r = _safe_post(
            "https://musicaldown.com/download", session=s, data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Referer": "https://musicaldown.com/"},
            timeout=PROVIDER_TIMEOUT,
        )
        if r is None or getattr(r, "status_code", 0) != 200:
            return None
        html = r.text or ""
        links = re.findall(r'href="(https?://[^"]+\.mp4[^"]*)"', html, re.I)
        links += re.findall(r'href="(https?://[^"]+)"[^>]*>\s*(?:Download|MP4|Without|HD)', html, re.I)
        for link in links:
            if any(x in link for x in (".mp4", "video", "cdn", "byte", "tiktok")):
                return _result(link, source="musicaldown", webpage_url=url)
    except Exception as e:
        logger.debug("musicaldown: %s", e)
    return None


def provider_ssstik(url: str) -> Optional[dict]:
    try:
        s = _session(DESKTOP_UA)
        home = _safe_get("https://ssstik.io/en", session=s, timeout=6)
        if home is None:
            return None
        tt = None
        m = re.search(r's_tt\s*=\s*[\'"]([^\'"]+)', home.text or "")
        if m:
            tt = m.group(1)
        r = _safe_post(
            "https://ssstik.io/abc?url=dl", session=s,
            data={"id": url, "locale": "en", "tt": tt or "0"},
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "HX-Request": "true", "HX-Target": "target",
                "HX-Current-URL": "https://ssstik.io/en",
                "Referer": "https://ssstik.io/en",
            },
            timeout=PROVIDER_TIMEOUT,
        )
        if r is None or getattr(r, "status_code", 0) != 200:
            return None
        for link in re.findall(r'href="(https?://[^"]+)"', r.text or ""):
            if any(x in link for x in (".mp4", "/dl/", "cdn", "video", "byte")):
                return _result(link, source="ssstik", webpage_url=url)
    except Exception as e:
        logger.debug("ssstik: %s", e)
    return None


def provider_snaptik(url: str) -> Optional[dict]:
    for base in ("https://snaptik.app", "https://snaptik.pro"):
        try:
            s = _session(DESKTOP_UA)
            home = _safe_get(f"{base}/en2", session=s, timeout=6) or _safe_get(f"{base}/", session=s, timeout=6)
            token = None
            if home is not None:
                m = re.search(r'name="token"\s+value="([^"]+)"', home.text or "")
                if m:
                    token = m.group(1)
            data = {"url": url}
            if token:
                data["token"] = token
            r = _safe_post(f"{base}/abc2.php", session=s, data=data,
                           headers={"Content-Type": "application/x-www-form-urlencoded",
                                    "Referer": f"{base}/"}, timeout=PROVIDER_TIMEOUT)
            if r is None or getattr(r, "status_code", 0) != 200:
                continue
            for link in re.findall(r'href="(https?://[^"]+)"', r.text or ""):
                if any(x in link for x in (".mp4", "cdn", "video", "byte", "tiktokcdn")):
                    return _result(link, source="snaptik", webpage_url=url)
        except Exception as e:
            logger.debug("snaptik %s: %s", base, e)
    return None


# ---------------------------------------------------------------------------
# Provider ladders
# ---------------------------------------------------------------------------

# Fast ladder: the strategies that answer in a couple of seconds.
PROVIDERS: list = [
    ("aweme", provider_aweme),
    ("ytdlp", provider_ytdlp),
    ("page_json", provider_page_json),
    ("tikwm", provider_tikwm),
    ("oembed", provider_oembed),
    # Rides along in the same race but only spends a request when the direct
    # path is slow or refused (it waits RELAY_WAIT for a direct answer first).
    ("page_relay", provider_page_relay),
]

# When TikTok's own hosts are refusing this IP, talking to them again only
# wastes the budget and feeds the block. The relay plus the external APIs are
# the whole ladder in that state.
BLOCKED_PROVIDERS: list = [
    ("page_relay", provider_page_relay),
    ("tikwm", provider_tikwm),
]
# Only consulted when the fast ladder finds nothing at all.
SECONDARY_PROVIDERS: list = [
    ("ssstik", provider_ssstik),
    ("snaptik", provider_snaptik),
    ("musicaldown", provider_musicaldown),
]


# ---------------------------------------------------------------------------
# Failure notes + classification
# ---------------------------------------------------------------------------

_notes_lock = threading.Lock()
_failure_notes: dict = {}


def _note_failure(url: str, message: str) -> None:
    if not message:
        return
    with _notes_lock:
        bucket = _failure_notes.setdefault(url, [])
        if len(bucket) < 12:
            bucket.append(str(message)[:300])


def _take_failure_notes(url: str) -> list:
    with _notes_lock:
        return _failure_notes.pop(url, [])


_CLASSIFY_RULES = (
    (R_IP_BLOCKED, ("ip address is blocked", "ip blocked", "blocked from accessing",
                    "your ip", "captcha", "verify you are human")),
    (R_RATE_LIMITED, ("rate limit", "too many requests", "429", "slow down")),
    (R_AGE, ("age-restricted", "age restricted", "confirm your age", "age gate",
             "sensitive content", "inappropriate for some users")),
    (R_PRIVATE, ("private", "login required", "log in to", "author's privacy",
                 "follow this account", "not available because the account")),
    (R_REGION, ("not available in your country", "not available in your region",
                "region", "geo-restricted", "geoblock", "in your country")),
    (R_REMOVED, ("removed", "deleted", "no longer available", "status_code\":10202",
                 "unavailable")),
    (R_NOT_FOUND, ("not found", "does not exist", "doesn't exist", "status_code\":10204",
                   "item_id", "video not found", "post not found")),
    (R_NOT_A_POST, ("url parsing is failed", "invalid url", "unsupported url",
                    "not a valid", "no video")),
)


def classify_failure(messages: list, url: str = "") -> str:
    """Map provider messages onto one reason the bot can explain."""
    blob = " ".join(str(m).lower() for m in messages if m)
    for reason, needles in _CLASSIFY_RULES:
        for needle in needles:
            if needle in blob:
                # "Url parsing is failed" on a well-formed id means the post is
                # gone, not that the link was junk.
                if needle == "url parsing is failed" and extract_video_id(url):
                    return R_NOT_FOUND
                return reason
    return R_UNKNOWN


# ---------------------------------------------------------------------------
# Small TTL cache: analyze and download must not resolve the same link twice
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
_cache: dict = {}


def _cache_get(url: str) -> Optional[dict]:
    key = (url or "").strip()
    with _cache_lock:
        entry = _cache.get(key)
        if not entry:
            return None
        expires, payload = entry
        if expires < time.time():
            _cache.pop(key, None)
            return None
        return dict(payload)


def _cache_put(url: str, payload: dict, ttl: int = CACHE_TTL) -> None:
    key = (url or "").strip()
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            for stale in sorted(_cache, key=lambda k: _cache[k][0])[: max(1, CACHE_MAX // 4)]:
                _cache.pop(stale, None)
        _cache[key] = (time.time() + ttl, dict(payload))


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def _run_ladder(providers: list, target: str, budget: int, errors: list) -> list:
    """Race a provider ladder; never block past `budget` seconds."""
    candidates: list = []

    def _run(item):
        name, fn = item
        try:
            return name, fn(target)
        except Exception as exc:  # a provider must never kill the resolve
            logger.debug("TikTok provider %s crashed: %s", name, exc)
            errors.append(f"{name}: {exc}")
            return name, None

    pool = ThreadPoolExecutor(max_workers=max(1, min(6, len(providers))))
    grace = 2.0  # keep listening briefly after the first usable answer
    try:
        futures = {pool.submit(_run, p): p[0] for p in providers}
        pending = set(futures)
        deadline = time.monotonic() + budget
        good_since = None
        while pending:
            now = time.monotonic()
            if now >= deadline:
                errors.append("resolve-deadline")
                logger.info("TikTok resolve deadline hit after %ss", budget)
                break
            slice_timeout = min(deadline - now, grace) if good_since else (deadline - now)
            done, pending = wait(pending, timeout=max(0.05, slice_timeout),
                                 return_when="FIRST_COMPLETED")
            if not done:
                break  # grace expired with an answer in hand, or the deadline
            for fut in done:
                try:
                    name, result = fut.result()
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                if not result:
                    continue
                result["url"] = target
                result.setdefault("webpage_url", target)
                score = _score_result(result)
                candidates.append((score, name, result))
                logger.info("TikTok provider=%s score=%s source=%s", name, score, result.get("source"))
                if result.get("play_url") or result.get("images"):
                    _direct_event(target).set()
                if good_since is None and score >= 1500 and (result.get("play_url") or result.get("images")):
                    good_since = time.monotonic()
    finally:
        pool.shutdown(wait=False)
    return candidates


def _merge_metadata(best: dict, others: list) -> dict:
    """Fill gaps in the winning result from the other providers."""
    fill_str = ("title", "uploader", "handle", "thumbnail", "music_title", "music_author")
    for _score, _name, other in others:
        if not other:
            continue
        for field in fill_str:
            if not best.get(field) and other.get(field):
                best[field] = other[field]
        for field in ("duration", "width", "height", "size", "music_url", "create_time",
                      "bitrate"):
            if not best.get(field) and other.get(field):
                best[field] = other[field]
        # Renditions carry real bitrate/resolution even when the winning
        # provider (e.g. tikwm) reports neither.
        if not best.get("renditions") and other.get("renditions"):
            best["renditions"] = other["renditions"]
        if not best.get("stats") and other.get("stats"):
            best["stats"] = other["stats"]
        if not best.get("images") and other.get("images"):
            best["images"] = other["images"]
        if not best.get("post_id") and other.get("post_id"):
            best["post_id"] = other["post_id"]
    if best.get("title") in (None, "", "TikTok Video") and best.get("handle"):
        best["title"] = f"TikTok @{best['handle']}"
    return best


def _measure_renditions(result: dict, limit: int = 3) -> list:
    """Measure the streams we actually hold: resolution from the mp4 header,
    bitrate from the CDN's real byte size over the clip duration."""
    urls = []
    for candidate in [result.get("play_url")] + list(result.get("alternate_play_urls") or []):
        if candidate and candidate not in urls and not _looks_watermarked(str(candidate)):
            urls.append(str(candidate))
    duration = int(result.get("duration") or 0)
    out: list = []
    for url in urls[:limit]:
        ok, size, _ctype = _probe_media_url(url)
        if not ok:
            continue
        width, height = probe_mp4_dimensions(url)
        bitrate = int(size * 8 / duration) if size and duration else 0
        if not height and not bitrate:
            continue
        out.append({"url": url, "width": width, "height": height, "bitrate": bitrate})
    out.sort(key=lambda r: (min(r.get("height") or 0, r.get("width") or 0) or r.get("height") or 0,
                            r.get("bitrate") or 0), reverse=True)
    return out


def _build_download_candidates(candidates: list) -> list:
    out: list = []
    seen: set = set()
    for score, provider, result in candidates:
        urls = []
        if result.get("play_url"):
            urls.append(result.get("play_url"))
        urls.extend(result.get("alternate_play_urls") or [])
        for idx, play in enumerate(_rank_play_urls([str(u) for u in urls if u])):
            if not play or play in seen:
                continue
            seen.add(play)
            out.append({
                "provider": provider,
                "source": result.get("source"),
                "score": score - idx,
                "play_url": play,
                "height": int(result.get("height") or 0),
                "watermarked": _looks_watermarked(play),
            })
            if len(out) >= 18:
                return out
    return out


def resolve_tiktok_ex(url: str) -> dict:
    """Resolve a TikTok link. Returns {"ok", "result", "reason"} and never raises."""
    if not url or "tiktok" not in url.lower():
        return {"ok": False, "result": None, "reason": R_NOT_A_POST}
    cached = _cache_get(url)
    if cached is not None:
        return dict(cached)

    errors: list = []
    target, link_reason = expand_tiktok_url_detail(url)
    if link_reason:
        # A short link that will not expand is usually expired - but a refused
        # IP also fails to expand, and then the external resolvers can still
        # read the short link themselves. Only call it expired when the direct
        # path was actually answering.
        if not (link_reason == R_EXPIRED_LINK and wall_active()):
            payload = {"ok": False, "result": None, "reason": link_reason}
            _cache_put(url, payload, ttl=120)
            return dict(payload)
        logger.info("TikTok short link %s did not expand while walled; trying it as-is", url)
        target = url

    # Optional signed tier: runs beside the ladder, never in front of it. It is
    # checked without waiting, so it cannot slow down a resolve the ladder
    # already answered - a broken signer costs a log line and nothing else.
    signed_pool = None
    signed_future = None
    if tiktok_signed.available():
        signed_pool = ThreadPoolExecutor(max_workers=1)
        signed_future = signed_pool.submit(tiktok_signed.fetch, target, 2.0)

    _direct_event(target).clear()
    ladder = BLOCKED_PROVIDERS if wall_active() else PROVIDERS
    if wall_active():
        logger.info("TikTok wall remembered (%s); using relay + external APIs only", wall_note())
    candidates = _run_ladder(ladder, target, RESOLVE_DEADLINE, errors)
    if not candidates:
        candidates = _run_ladder(SECONDARY_PROVIDERS, target, SECONDARY_TIER_BUDGET, errors)
    _forget_direct_event(target)

    if signed_future is not None:
        try:
            raw = signed_future.result(timeout=0.05)
        except Exception:
            raw = None
        finally:
            try:
                signed_pool.shutdown(wait=False)
            except Exception:
                pass
        if isinstance(raw, dict) and raw:
            try:
                signed_result = _from_item(raw)
            except Exception as exc:
                logger.info("signed tier: unusable payload (%s)", exc)
                signed_result = None
            if signed_result and (signed_result.get("play_url") or signed_result.get("images")):
                signed_result["source"] = "signed_api"
                signed_result["webpage_url"] = target
                score = _score_result(signed_result)
                candidates.append((score + 40, "signed_api", signed_result))
                logger.info("signed tier: answered score=%s", score)

    if not candidates:
        notes = _take_failure_notes(url) + _take_failure_notes(target)
        reason = classify_failure(notes + errors, target or url)
        logger.warning("TikTok resolve FAILED %s reason=%s notes=%s", url, reason, (notes or errors)[:3])
        payload = {"ok": False, "result": None, "reason": reason}
        _cache_put(url, payload, ttl=90)
        return dict(payload)

    playable = [c for c in candidates if c[2].get("play_url") or c[2].get("images")]
    if not playable:
        # Only metadata came back (e.g. an error page's og: tags). That is not a
        # download, so report the real reason instead of a fake success.
        notes = _take_failure_notes(url) + _take_failure_notes(target)
        reason = classify_failure(notes + errors, target or url)
        if reason == R_UNKNOWN and extract_video_id(target or url):
            reason = R_NOT_FOUND
        logger.warning("TikTok resolve metadata-only %s reason=%s", url, reason)
        payload = {"ok": False, "result": None, "reason": reason}
        _cache_put(url, payload, ttl=90)
        return dict(payload)
    candidates = playable
    candidates.sort(key=lambda x: x[0], reverse=True)
    score, name, result = candidates[0]
    result = _merge_metadata(result, candidates[1:5])
    # Providers rarely report a resolution for TikTok. Read it from the stream
    # itself so the bot can offer a real quality instead of a bare "best".
    if result.get("play_url") and not result.get("height"):
        width, height = probe_mp4_dimensions(str(result["play_url"]))
        if height:
            result["width"], result["height"] = width, height
    if not result.get("renditions"):
        result["renditions"] = _measure_renditions(result)
    if result.get("renditions") and not result.get("bitrate"):
        result["bitrate"] = int(result["renditions"][0].get("bitrate") or 0)
    result["provider_score"] = score
    result["provider_candidates"] = [
        {"provider": n, "score": s, "source": r.get("source"),
         "has_play": bool(r.get("play_url")), "images": len(r.get("images") or [])}
        for s, n, r in candidates[:5]
    ]
    result["download_candidates"] = _build_download_candidates(candidates)
    result["url"] = url
    result.setdefault("webpage_url", target)
    _take_failure_notes(url)
    _take_failure_notes(target)
    payload = {"ok": True, "result": result, "reason": None}
    _cache_put(url, payload)
    logger.info("TikTok resolve OK via %s score=%s candidates=%s", name, score, len(candidates))
    return dict(payload)


def resolve_tiktok(url: str) -> Optional[dict]:
    """Resolve a TikTok link to a normalised payload, or None."""
    payload = resolve_tiktok_ex(url)
    return payload.get("result") if payload.get("ok") else None


# ---------------------------------------------------------------------------
# Bot-facing entry point
# ---------------------------------------------------------------------------

def _qualities_for(data: dict) -> list:
    """Real quality options only: heights we actually know about."""
    if (data.get("media_type") or "video") != "video":
        return []
    renditions = data.get("renditions") or []
    if renditions:
        seen = set()
        out = []
        for r in renditions:
            short = min(r.get("height") or 0, r.get("width") or 0) or r.get("height") or 0
            if short < 360 or short in seen:
                continue
            seen.add(short)
            label = "1080p" if short >= 1000 else ("720p" if short >= 700 else f"{short}p")
            out.append({
                "label": label,
                "format_id": "best",
                "has_audio": True,
                "bitrate": r.get("bitrate") or 0,
                "play_url": r.get("url") or "",
            })
        if out:
            out.sort(key=lambda q: (int(q["label"].rstrip("p")) if q["label"].endswith("p") else 0),
                     reverse=True)
            out.append({"label": "best", "format_id": "best", "has_audio": True})
            return out
    height = int(data.get("height") or 0)
    width = int(data.get("width") or 0)
    if height and width:
        short_side = min(height, width)
    elif height:
        # Vertical video: the labelled quality is the short side.
        short_side = height if height <= 1280 else int(height * 9 / 16)
    else:
        short_side = 0
    out: list = []
    if short_side >= 360:
        label = "1080p" if short_side >= 1000 else ("720p" if short_side >= 700 else f"{short_side}p")
        out.append({"label": label, "format_id": "best", "has_audio": True})
    out.append({"label": "best", "format_id": "best", "has_audio": True})
    return out


def scrape_tiktok(url: str) -> dict:
    """Public entry used by downloader.analyze_url / download_video. Never raises."""
    try:
        payload = resolve_tiktok_ex(url)
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("scrape_tiktok fatal (swallowed): %s", exc)
        payload = {"ok": False, "result": None, "reason": R_UNKNOWN}
    data = payload.get("result")
    if not data:
        reason = payload.get("reason") or R_UNKNOWN
        return {
            "title": "TikTok Video",
            "uploader": "TikTok User",
            "duration": 0,
            "thumbnail": "",
            "platform": "TikTok",
            "media_type": "video",
            "url": url,
            "webpage_url": url,
            "play_url": None,
            "qualities": [],
            "downloadable": False,
            "source": "failed",
            "error_reason": reason,
            "user_message_key": REASON_TEXT_KEYS.get(reason, "tiktok_busy"),
        }

    images = [u for u in (data.get("images") or []) if u and str(u).startswith("http")]
    media_type = "album" if len(images) >= 2 else ("image" if len(images) == 1 else "video")
    play_url = data.get("play_url") or ""
    if media_type != "video":
        play_url = ""  # photo post: the stream field never carries its music track
    return {
        "title": data.get("title") or "TikTok Video",
        "uploader": data.get("uploader") or "TikTok User",
        "handle": data.get("handle") or "",
        "duration": int(data.get("duration") or 0),
        "thumbnail": data.get("thumbnail") or (images[0] if images else ""),
        "platform": "TikTok",
        "media_type": media_type,
        "url": data.get("webpage_url") or url,
        "webpage_url": data.get("webpage_url") or url,
        "play_url": play_url or None,
        "music_url": data.get("music_url"),
        "music_title": data.get("music_title") or "",
        "width": int(data.get("width") or 0),
        "height": int(data.get("height") or 0),
        "size": int(data.get("size") or 0),
        "stats": data.get("stats") or {},
        "images": images,
        "image_url": images[0] if len(images) == 1 else None,
        "album_items": [
            {
                "title": f"{data.get('title') or 'TikTok Photo'} #{i + 1}",
                "url": img,
                "thumbnail": img,
                "image_url": img,
                "type": "image",
                "id": str(i),
            }
            for i, img in enumerate(images[:35])
        ] if len(images) >= 2 else [],
        "qualities": _qualities_for({**data, "media_type": media_type}),
        "video_id": extract_video_id(data.get("webpage_url") or url),
        "downloadable": bool(play_url or images),
        "source": data.get("source") or "unknown",
        "provider_score": data.get("provider_score"),
        "provider_candidates": data.get("provider_candidates") or [],
        "download_candidates": data.get("download_candidates") or [],
        "bitrate": int(data.get("bitrate") or 0),
        "renditions": data.get("renditions") or [],
        "error_reason": None,
    }


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------

_DL_HEADER_SETS = (
    {"User-Agent": MOBILE_UA, "Referer": "https://www.tiktok.com/", "Accept": "*/*"},
    {"User-Agent": DESKTOP_UA, "Referer": "https://www.tiktok.com/", "Accept": "video/mp4,video/*,*/*"},
    {"User-Agent": ANDROID_UA, "Referer": "https://www.tiktok.com/", "Accept": "*/*"},
)


def _open_stream(url: str, headers: dict, timeout: int):
    """Open a streaming response with curl_cffi, then plain requests.

    curl_cffi responses are not context managers in every supported version,
    so callers must close them explicitly - never `with response`.
    """
    cookies = stream_cookies() if _is_media_host(url) else None
    proxies = proxy_for(url)
    try:
        r = tls.get(url, headers=headers, timeout=timeout, stream=True,
                    allow_redirects=True, cookies=cookies, proxies=proxies)
        if r is not None:
            return r
    except Exception as exc:
        logger.debug("tls stream failed: %s", exc)
    try:
        s = _session(headers.get("User-Agent") or DESKTOP_UA)
        return s.get(url, headers=headers, timeout=timeout, stream=True,
                     allow_redirects=True, cookies=cookies, proxies=proxies)
    except Exception as exc:
        logger.debug("requests stream failed: %s", exc)
        return None


def _stream_to_file(response, path: str, *, cancel_check=None, progress=None,
                    loop=None, total: int = 0) -> Optional[str]:
    """Write a streamed response to disk with size guard and content sniffing.

    ``cancel_check`` (the 🛑 button) is polled on every chunk, so a direct CDN
    stream stops the moment the user asks instead of running to completion.
    ``progress``/``loop`` report the REAL bytes, speed and ETA of this stream —
    the same shape the yt-dlp and generic CDN paths send — so the status card
    never shows a guessed percentage.
    """
    from services.downloader import FileTooLargeError, _rate_metrics

    written = 0
    first = True
    start_ts = time.monotonic()
    last_report_ts = 0.0
    try:
        total = max(0, int(total or 0))
    except (TypeError, ValueError):
        total = 0
    with open(path, "wb") as f:
        for chunk in response.iter_content(chunk_size=256 * 1024):
            if not chunk:
                continue
            if cancel_check is not None:
                cancel_check()
            if first:
                first = False
                sample = chunk.lstrip()[:16].lower()
                if sample.startswith((b"<!doctype", b"<html", b"{", b"[")):
                    f.close()
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    return None
            if written + len(chunk) > MAX_FILE_SIZE_BYTES:
                f.close()
                try:
                    os.remove(path)
                except OSError:
                    pass
                raise FileTooLargeError(size_bytes=written + len(chunk),
                                        limit_bytes=MAX_FILE_SIZE_BYTES)
            f.write(chunk)
            written += len(chunk)
            now = time.monotonic()
            if progress is not None and loop is not None and (
                (now - last_report_ts) >= 0.5 or (total and written >= total)
            ):
                last_report_ts = now
                speed, eta = _rate_metrics(written, total, now - start_ts)
                try:
                    asyncio.run_coroutine_threadsafe(progress({
                        "pct": int(written * 100 / total) if total else 0,
                        "downloaded": written,
                        "total": total,
                        "speed": speed,
                        "eta": eta,
                    }), loop)
                except RuntimeError:
                    pass
    size = os.path.getsize(path) if os.path.exists(path) else 0
    if size > 1000:
        return path
    try:
        os.remove(path)
    except OSError:
        pass
    return None


def _download_stream(url: str, out_path: str, *, suffix: str, content_hint: str = "",
                     progress=None, loop=None, cancel_check=None) -> Optional[str]:
    """Shared retry loop for TikTok CDN media.

    ``progress``/``loop``/``cancel_check`` reach the chunk loop so the status
    card shows this stream's real bytes and the 🛑 button aborts it mid-flight.
    """
    from services.downloader import FileTooLargeError

    if not url or not str(url).startswith("http"):
        return None
    path = out_path if out_path.endswith(suffix) else out_path + suffix
    last_error: Optional[str] = None
    for attempt in range(MAX_RETRIES + 1):
        headers = dict(_DL_HEADER_SETS[attempt % len(_DL_HEADER_SETS)])
        if content_hint:
            headers["Accept"] = content_hint
        response = _open_stream(url, headers, DOWNLOAD_TIMEOUT)
        if response is None:
            time.sleep(0.4 * (attempt + 1))
            continue
        try:
            status = getattr(response, "status_code", 0)
            if status not in (200, 206):
                last_error = f"status {status}"
                time.sleep(0.4 * (attempt + 1))
                continue
            ctype = (response.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype or "application/json" in ctype:
                last_error = f"content-type {ctype}"
                time.sleep(0.4 * (attempt + 1))
                continue
            declared = str(response.headers.get("Content-Length") or "")
            if declared.isdigit() and int(declared) > MAX_FILE_SIZE_BYTES:
                raise FileTooLargeError(size_bytes=int(declared), limit_bytes=MAX_FILE_SIZE_BYTES)
            result = _stream_to_file(
                response, path,
                cancel_check=cancel_check, progress=progress, loop=loop,
                total=int(declared) if declared.isdigit() else 0,
            )
            if result:
                return result
            last_error = "empty or non-media body"
        except FileTooLargeError:
            raise
        except Exception as exc:
            # A 🛑 press is not a transient failure: re-raise it instead of
            # burning the retry ladder (that delay is what made the button
            # feel dead — the cancel only landed after every retry finished).
            from services.downloader import DownloadCancelledError
            if isinstance(exc, DownloadCancelledError):
                raise
            last_error = str(exc)
            logger.debug("tiktok stream attempt %s failed: %s", attempt, exc)
        finally:
            try:
                response.close()
            except Exception:
                pass
        time.sleep(0.4 * (attempt + 1))
    if last_error:
        logger.info("TikTok download gave up (%s): %s", last_error, url[:90])
    return None


def download_tiktok_direct(play_url: str, out_path: str, *, progress=None, loop=None,
                           cancel_check=None) -> Optional[str]:
    """Stream a TikTok video stream to disk (no-watermark preferred by caller)."""
    return _download_stream(play_url, out_path, suffix=".mp4", content_hint="video/mp4,video/*,*/*",
                            progress=progress, loop=loop, cancel_check=cancel_check)


def download_tiktok_audio_direct(music_url: str, out_path: str, *, progress=None, loop=None,
                                 cancel_check=None) -> Optional[str]:
    """Stream TikTok's own music/sound file to disk (raw bytes; caller converts)."""
    return _download_stream(music_url, out_path, suffix=".audio", content_hint="audio/*,*/*",
                            progress=progress, loop=loop, cancel_check=cancel_check)


def download_tiktok_image(image_url: str, out_path: str) -> Optional[str]:
    """Save one slide of a photo post."""
    if not image_url or not str(image_url).startswith("http"):
        return None
    ext = ".jpg"
    low = str(image_url).lower()
    for candidate in (".jpg", ".jpeg", ".png", ".webp", ".heic"):
        if candidate in low:
            ext = candidate
            break
    path = out_path if out_path.endswith(ext) else out_path + ext
    headers = {"User-Agent": MOBILE_UA, "Referer": "https://www.tiktok.com/", "Accept": "image/*,*/*"}
    response = _open_stream(image_url, headers, 30)
    if response is None:
        return None
    try:
        if getattr(response, "status_code", 0) not in (200, 206):
            return None
        return _stream_to_file(response, path)
    except Exception as exc:
        logger.debug("tiktok image failed: %s", exc)
        return None
    finally:
        try:
            response.close()
        except Exception:
            pass
