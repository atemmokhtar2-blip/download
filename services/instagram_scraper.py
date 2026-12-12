"""
Instagram extractor — multi-engine cascade tuned for 2026.

Public posts try, in order:
  1. Instagram web GraphQL (query_hash / doc_id) + Chrome TLS (curl_cffi)
  2. Embed page parse (video_url / display_url / og tags)
  3. gallery-dl (cookies.txt if present)
  4. instaloader (optional INSTAGRAM_SESSIONID / cookies)

Auth boosters:
  INSTAGRAM_SESSIONID — browser sessionid cookie
  cookies.txt — Netscape jar
"""
from __future__ import annotations

import html as html_lib
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urlparse

from utils import tls

# One consistent desktop browser identity for every Instagram request.
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

logger = logging.getLogger(__name__)

_SHORTCODE_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)"
    # Some apps and share sheets paste the bare shortcode as a path.
    r"|(?:instagram\.com|instagr\.am)/([A-Za-z0-9_-]{6,15})/?(?:[?#]|$)"
)
_IG_APP_ID = "936619743392459"
_GQL_QUERY_HASHES = (
    "9f8827793ef34641b2fb195d4a97f096",
    "2b0673e0dc4580674a88d32bac63519",
)
_GQL_DOC_IDS = ("10015918", "8845758582119845")
_PROVIDER_TIMEOUT = 24
_FALLBACK_TIMEOUT = 7  # session-free fallbacks must not hold the answer
_CDN_HOST_HINTS = ("cdninstagram", "fbcdn", "instagram", "scontent", "cdninstagram")


def _is_private_or_login_html(html: str) -> bool:
    text = (html or "").lower()
    return any(x in text for x in (
        "login_required", "please wait a few minutes", "this account is private",
        "content is unavailable", "page isn't available", "checkpoint_required",
        "temporarily blocked", "not-logged-in", "login • instagram",
    ))


def _probe_media_url(url: str | None, *, kind: str = "media") -> tuple[bool, int, str]:
    """Lightweight CDN validation. Returns (ok, size_bytes, content_type)."""
    if not url or not str(url).startswith("http"):
        return False, 0, ""
    try:
        host = urlparse(url).netloc.lower()
        if kind == "video" and not any(h in host for h in _CDN_HOST_HINTS):
            # Still allow mirrors, but score lower later.
            pass
        r = _http_get(
            url,
            headers={"Range": "bytes=0-2048", "Accept": "video/*,image/*,*/*"},
            timeout=10,
        )
        status = int(getattr(r, "status_code", 0) or 0)
        ctype = (getattr(r, "headers", {}) or {}).get("Content-Type", "").lower()
        clen = (getattr(r, "headers", {}) or {}).get("Content-Length", "0")
        try:
            size = int(clen or 0)
        except Exception:
            size = 0
        if status not in (200, 206):
            return False, size, ctype
        if any(x in ctype for x in ("text/html", "application/json")):
            return False, size, ctype
        if kind == "video" and ctype and not any(x in ctype for x in ("video", "octet-stream", "binary")):
            return False, size, ctype
        if kind == "image" and ctype and not ctype.startswith("image/"):
            return False, size, ctype
        return True, size, ctype
    except Exception as exc:
        logger.debug("IG media probe failed %s: %s", str(url)[:80], exc)
        return False, 0, ""


def _score_result(result: dict | None) -> int:
    if not result:
        return 0
    score = 0
    source = result.get("source") or ""
    media_type = result.get("media_type") or ""
    source_bonus = {
        "graphql": 100,
        "graphql_doc": 95,
        "public_api": 90,
        "embed": 82,
        "gallery_dl": 76,
        "instaloader": 70,
    }.get(source, 40)
    score += source_bonus
    if result.get("play_url"):
        ok, size, ctype = _probe_media_url(result.get("play_url"), kind="video")
        result["cdn_probe_ok"] = ok
        result["cdn_content_type"] = ctype
        result["cdn_size_bytes"] = size
        score += 90 if ok else -80
        if size > 0:
            score += min(size // 1_000_000, 25)
    # A real playable stream is stronger evidence than a poster/preview image.
    # This prevents a fast embed image response from outranking a video result.
    if media_type == "video" and result.get("play_url"):
        score += 240
    if result.get("image_url"):
        ok, size, ctype = _probe_media_url(result.get("image_url"), kind="image")
        result["image_probe_ok"] = ok
        result["image_content_type"] = ctype
        result["image_size_bytes"] = size
        score += 55 if ok else -35
    album_items = result.get("album_items") or []
    if album_items:
        score += 35 + min(len(album_items) * 12, 90)
        valid = 0
        for item in album_items[:4]:
            kind = "video" if item.get("type") == "video" else "image"
            ok, _, _ = _probe_media_url(item.get("play_url") or item.get("url") or item.get("image_url"), kind=kind)
            if ok:
                valid += 1
        result["album_probe_valid"] = valid
        score += valid * 22
    if media_type == "album":
        score += 20
    if result.get("title") and result.get("title") not in ("Instagram Media", "Instagram Video", "Instagram Image"):
        score += 10
    result["provider_score"] = score
    return score


def extract_shortcode(url: str) -> str | None:
    if not url:
        return None
    m = _SHORTCODE_RE.search(url)
    if not m:
        return None
    return m.group(1) or m.group(2)


def _normalize_ig_url(url: str) -> str:
    url = (url or "").strip()
    if "?" in url:
        url = url.split("?", 1)[0]
    if not url.endswith("/"):
        url += "/"
    return url.replace("://m.instagram.com", "://www.instagram.com")


def _sessionid() -> str | None:
    return (os.getenv("INSTAGRAM_SESSIONID") or os.getenv("IG_SESSIONID") or "").strip() or None


_IG_COOKIE_NAMES = {
    "sessionid", "csrftoken", "ds_user_id", "ig_did", "rur", "mid", "shbid", "shbts",
}


def _cookie_header() -> str:
    """Assemble the Instagram auth cookie header for the request AND the direct CDN fetch.

    Prefers ``INSTAGRAM_SESSIONID`` / ``IG_SESSIONID`` and additionally reads the
    shared ``cookies.txt`` (Netscape jar) that yt-dlp also uses. A login-gated
    CDN URL then downloads with the very same identity that resolved it instead
    of 403-ing on a blank session.
    """
    parts: list[str] = []

    def _add(name: str, value: str | None) -> None:
        value = (value or "").strip()
        if value and f"{name}=" not in ";".join(parts):
            parts.append(f"{name}={value}")

    _add("sessionid", _sessionid())
    try:
        from config.settings import YTDLP_COOKIES_FILE
        cookie_file = YTDLP_COOKIES_FILE
    except Exception:
        cookie_file = "cookies.txt"
    cookie_file = os.getenv("YTDLP_COOKIES_FILE", cookie_file or "cookies.txt") or "cookies.txt"
    if os.path.exists(cookie_file):
        try:
            with open(cookie_file, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    cols = line.split("\t")
                    if len(cols) < 7:
                        continue
                    name, value = cols[5], cols[6]
                    if name in _IG_COOKIE_NAMES:
                        _add(name, value)
        except Exception:
            pass
    return "; ".join(parts)


def direct_download_headers() -> dict:
    """Referer/Origin + auth-cookie header for the direct-CDN download."""
    hdrs = {
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
    }
    cookie = _cookie_header()
    if cookie:
        hdrs["Cookie"] = cookie
    return hdrs


def _http_get(url: str, headers: dict | None = None, timeout: int = 20):
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
        "X-IG-App-ID": _IG_APP_ID,
        "X-ASBD-ID": "129477",
        "X-Requested-With": "XMLHttpRequest",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    if headers:
        hdrs.update(headers)
    # Send the FULL auth cookie jar (INSTAGRAM_SESSIONID + cookies.txt) so a
    # login-gated GraphQL/embed/public-API response does not 403-on-ask. This is
    # the same identity the direct-CDN download uses, keeping resolve and fetch
    # consistent — before this, cookies.txt only reached the CDN fetch, never
    # the resolvers that actually discover the media.
    cookie = _cookie_header()
    if cookie:
        hdrs["Cookie"] = cookie
    try:
        resp = tls.get(url, headers=hdrs, timeout=timeout)
        if resp is not None:
            return resp
    except Exception:
        pass
    import requests
    return requests.get(url, headers=hdrs, timeout=timeout)


def _unescape(u: str) -> str:
    if not u:
        return u
    try:
        return u.encode("utf-8").decode("unicode_escape").replace("\\/", "/")
    except Exception:
        return u.replace("\\/", "/").replace("\\u0026", "&")


def _best_media_candidate(items: list | None) -> str | None:
    """Choose the highest-resolution URL from Instagram's changing media arrays."""
    candidates = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        candidate = item.get("url") or item.get("src")
        if not candidate:
            continue
        try:
            width = int(item.get("width") or item.get("config_width") or 0)
            height = int(item.get("height") or item.get("config_height") or 0)
        except (TypeError, ValueError):
            width = height = 0
        candidates.append((width * height, width, _unescape(str(candidate))))
    return max(candidates, default=(0, 0, None))[2]


def _node_video_url(node: dict) -> str | None:
    direct = _unescape(node.get("video_url") or "")
    return direct or _best_media_candidate(
        node.get("video_versions") or node.get("video_resources")
    )


def _node_image_url(node: dict) -> str | None:
    direct = _unescape(node.get("display_url") or "")
    resources = node.get("display_resources") or []
    best = _best_media_candidate(resources)
    if not best:
        image_versions = node.get("image_versions2") or {}
        best = _best_media_candidate(image_versions.get("candidates") or [])
    return best or direct


def _node_to_result(node: dict, url: str, shortcode: str, source: str) -> dict | None:
    if not isinstance(node, dict):
        return None
    typename = node.get("__typename") or ""
    title = ""
    try:
        edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
        if edges:
            title = (edges[0].get("node") or {}).get("text") or ""
    except Exception:
        pass
    title = (title or "Instagram Media").split("\n")[0][:200]
    owner = (node.get("owner") or {}).get("username") or "Instagram User"

    album_items: list[dict] = []
    image_url = None
    play_url = None
    media_type = "image"
    duration_secs = 0

    children = (node.get("edge_sidecar_to_children") or {}).get("edges") or []
    if children:
        media_type = "album"
        for i, edge in enumerate(children):
            c = edge.get("node") or edge
            if not isinstance(c, dict):
                continue
            child_video_url = _node_video_url(c)
            if c.get("is_video") or c.get("__typename") == "GraphVideo" or child_video_url:
                vu = child_video_url
                if not vu:
                    continue
                album_items.append({
                    "title": f"{title}_{i + 1}",
                    "url": vu,
                    "thumbnail": _node_image_url(c) or "",
                    "image_url": None,
                    "type": "video",
                    "id": str(i),
                    "play_url": vu,
                })
            else:
                du = _node_image_url(c) or ""
                if not du:
                    continue
                album_items.append({
                    "title": f"{title}_{i + 1}",
                    "url": du,
                    "thumbnail": du,
                    "image_url": du,
                    "type": "image",
                    "id": str(i),
                })
        if len(album_items) < 2:
            if album_items and album_items[0]["type"] == "video":
                media_type, play_url = "video", album_items[0]["url"]
                image_url = album_items[0].get("thumbnail")
                album_items = []
            elif album_items:
                media_type, image_url = "image", album_items[0]["image_url"]
                album_items = []
    elif node.get("is_video") or typename == "GraphVideo" or _node_video_url(node):
        media_type = "video"
        play_url = _node_video_url(node)
        image_url = _node_image_url(node)
        try:
            duration_secs = int(float(node.get("video_duration") or 0))
        except Exception:
            duration_secs = 0
    else:
        media_type = "image"
        image_url = _node_image_url(node)

    if not (image_url or play_url or album_items):
        return None

    return {
        "title": title,
        "uploader": owner,
        "duration": f"{duration_secs}s" if duration_secs else "Unknown",
        "duration_secs": duration_secs,
        "thumbnail": image_url or (album_items[0].get("thumbnail") if album_items else ""),
        "platform": "Instagram",
        "media_type": media_type,
        "qualities": [{"label": "Best", "format_id": "best", "has_audio": True}] if media_type == "video" else [],
        "audio_formats": [],
        "image_url": image_url if media_type == "image" else None,
        "album_items": album_items if media_type == "album" else [],
        "url": url,
        "webpage_url": f"https://www.instagram.com/p/{shortcode}/",
        "ext": "mp4" if media_type == "video" else "jpg",
        "media_id": shortcode,
        "play_url": play_url,
        "source": source,
    }


def _from_graphql(shortcode: str, url: str) -> dict | None:
    variables = json.dumps(
        {"shortcode": shortcode, "fetch_tagged_user_count": None,
         "hoisted_comment_id": None, "hoisted_reply_id": None},
        separators=(",", ":"),
    )
    for qh in _GQL_QUERY_HASHES:
        try:
            endpoint = (
                "https://www.instagram.com/graphql/query/"
                f"?query_hash={qh}&variables={quote(variables)}"
            )
            r = _http_get(endpoint, timeout=18)
            if getattr(r, "status_code", 0) != 200:
                continue
            data = r.json()
            node = (
                (data.get("data") or {}).get("shortcode_media")
                or (data.get("data") or {}).get("xdt_shortcode_media")
            )
            result = _node_to_result(node, url, shortcode, "graphql")
            if result:
                return result
        except Exception as e:
            logger.debug("IG graphql hash %s: %s", qh, e)
    for doc_id in _GQL_DOC_IDS:
        try:
            endpoint = (
                "https://www.instagram.com/graphql/query/"
                f"?doc_id={doc_id}&variables={quote(variables)}"
            )
            r = _http_get(endpoint, timeout=18)
            if getattr(r, "status_code", 0) != 200:
                continue
            data = r.json()
            node = (
                (data.get("data") or {}).get("xdt_shortcode_media")
                or (data.get("data") or {}).get("shortcode_media")
            )
            result = _node_to_result(node, url, shortcode, "graphql_doc")
            if result:
                return result
        except Exception as e:
            logger.debug("IG graphql doc %s: %s", doc_id, e)
    return None


def _from_public_api(shortcode: str, url: str) -> dict | None:
    """Classic authless public-JSON endpoint (``?__a=1&__d=dis``).

    Independent of the GraphQL hash/doc-id ladder, this endpoint returns the
    ``graphql.shortcode_media`` document for public posts. It is a strong extra
    fallback whenever the GraphQL ladder is 404/empty/challenged.
    """
    try:
        r = _http_get(
            f"https://www.instagram.com/p/{shortcode}/?__a=1&__d=dis",
            headers={
                "Accept": "application/json,text/plain,*/*",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=18,
        )
        if getattr(r, "status_code", 0) != 200:
            return None
        data = r.json()
        node = (
            ((data.get("graphql") or {}).get("shortcode_media"))
            or ((data.get("data") or {}).get("shortcode_media"))
            or ((data.get("data") or {}).get("xdt_shortcode_media"))
        )
        if not isinstance(node, dict):
            return None
        return _node_to_result(node, url, shortcode, "public_api")
    except Exception as e:
        logger.debug("IG public_api %s: %s", shortcode, e)
        return None


def _extract_embed_video(html: str) -> tuple[str | None, bool]:
    """Extract an actual video stream and separately detect video-post evidence."""
    source = html or ""
    patterns = (
        r'"video_url"\s*:\s*"(https:[^"]+)"',
        r'video_url\\":\\"(https:[^\\"]+)',
        r'<meta[^>]+(?:property|name)=["\'](?:og:video(?::url)?|twitter:player:stream)["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:video(?::url)?|twitter:player:stream)["\']',
        r'"contentUrl"\s*:\s*"(https:[^"]+)"',
        r'<video[^>]+src=["\']([^"\']+)'
    )
    video = None
    for pattern in patterns:
        match = re.search(pattern, source, flags=re.IGNORECASE)
        if match:
            candidate = html_lib.unescape(_unescape(match.group(1))).replace("\\/", "/")
            if candidate.startswith("//"):
                candidate = "https:" + candidate
            if candidate.startswith("https://"):
                video = candidate
                break

    video_signal = bool(video) or bool(re.search(
        r'"(?:is_video|isVideo)"\s*:\s*true|'
        r'"__typename"\s*:\s*"GraphVideo"|'
        r'<meta[^>]+(?:og:type|twitter:card)[^>]+content=["\'](?:video|player)',
        source, flags=re.IGNORECASE,
    ))
    return video, video_signal


def _from_embed(shortcode: str, url: str) -> dict | None:
    for path in (
        f"/p/{shortcode}/embed/captioned/",
        f"/reel/{shortcode}/embed/captioned/",
        f"/p/{shortcode}/embed/",
        f"/reel/{shortcode}/embed/",
    ):
        try:
            r = _http_get(f"https://www.instagram.com{path}", timeout=20)
            page_html = getattr(r, "text", "") or ""
            if len(page_html) < 300:
                continue
            video, video_signal = _extract_embed_video(page_html)
            # A /reel/ URL is itself a strong video-post signal. Its og:image
            # is a poster frame, never the media payload.
            original_path = urlparse(url).path.lower()
            video_signal = video_signal or original_path.startswith(("/reel/", "/reels/"))
            image = None
            for pattern in (
                r'"display_url"\s*:\s*"(https:[^"]+)"',
                r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']',
                r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)',
            ):
                match = re.search(pattern, page_html, flags=re.IGNORECASE)
                if match:
                    image = html_lib.unescape(_unescape(match.group(1)))
                    break

            if video:
                return {
                    "title": "Instagram Video", "uploader": "Instagram User",
                    "duration": "Unknown", "duration_secs": 0,
                    "thumbnail": image or "", "platform": "Instagram",
                    "media_type": "video",
                    "qualities": [{"label": "Best", "format_id": "best", "has_audio": True}],
                    "audio_formats": [], "image_url": None, "album_items": [],
                    "url": url, "webpage_url": url, "ext": "mp4",
                    "media_id": shortcode, "play_url": video, "source": "embed",
                }

            # og:image is only a preview. If metadata says this is a video but
            # Instagram withheld the stream, let the other extractors try.
            if video_signal:
                logger.debug("IG embed identified video post but exposed no stream: %s", shortcode)
                continue

            if image:
                return {
                    "title": "Instagram Image", "uploader": "Instagram User",
                    "duration": "Unknown", "duration_secs": 0,
                    "thumbnail": image, "platform": "Instagram", "media_type": "image",
                    "qualities": [], "audio_formats": [], "image_url": image,
                    "album_items": [], "url": url, "webpage_url": url, "ext": "jpg",
                    "media_id": shortcode, "source": "embed",
                }
        except Exception as e:
            logger.debug("IG embed %s: %s", path, e)
    return None

def _from_gallery_dl(url: str) -> dict | None:
    try:
        from services.gallery_extractor import extract_gallery_items
        items = extract_gallery_items(url, max_items=10)
        if not items:
            return None
        shortcode = extract_shortcode(url) or ""
        if len(items) >= 2:
            album = [{
                "title": g.get("title") or f"slide_{i + 1}",
                "url": g["url"], "thumbnail": g.get("thumbnail") or g["url"],
                "image_url": g["url"] if g.get("type") == "image" else None,
                "type": g.get("type") or "image", "id": str(g.get("id") or i),
            } for i, g in enumerate(items)]
            return {
                "title": items[0].get("title") or "Instagram Album",
                "uploader": "Instagram User", "duration": "Unknown", "duration_secs": 0,
                "thumbnail": album[0]["url"], "platform": "Instagram", "media_type": "album",
                "qualities": [], "audio_formats": [], "image_url": None, "album_items": album,
                "url": url, "webpage_url": url, "ext": "jpg", "media_id": shortcode,
                "source": "gallery_dl",
            }
        g = items[0]
        is_vid = g.get("type") == "video"
        return {
            "title": g.get("title") or "Instagram Media", "uploader": "Instagram User",
            "duration": "Unknown", "duration_secs": 0,
            "thumbnail": g.get("thumbnail") or g["url"], "platform": "Instagram",
            "media_type": "video" if is_vid else "image",
            "qualities": [{"label": "Best", "format_id": "best", "has_audio": True}] if is_vid else [],
            "audio_formats": [], "image_url": None if is_vid else g["url"], "album_items": [],
            "url": url, "webpage_url": url, "ext": "mp4" if is_vid else "jpg",
            "media_id": shortcode, "play_url": g["url"] if is_vid else None, "source": "gallery_dl",
        }
    except Exception as e:
        logger.info("IG gallery-dl failed: %s", e)
        return None


def _from_instaloader(url: str) -> dict | None:
    shortcode = extract_shortcode(url)
    if not shortcode:
        return None
    try:
        import instaloader
        from instaloader import Post
    except ImportError:
        return None
    try:
        L = instaloader.Instaloader(
            download_pictures=False, download_videos=False,
            download_video_thumbnails=False, download_geotags=False,
            download_comments=False, save_metadata=False, compress_json=False, quiet=True,
        )
        sid = _sessionid()
        if sid:
            try:
                L.context._session.cookies.set("sessionid", sid, domain=".instagram.com")
            except Exception:
                pass
        if os.path.exists("cookies.txt"):
            try:
                L.load_session_from_file(None, filename="cookies.txt")
            except Exception:
                pass
        post = Post.from_shortcode(L.context, shortcode)
        title = (post.caption or "Instagram Post").split("\n")[0][:200]
        uploader = post.owner_username or "Instagram User"
        typename = post.typename
        album_items: list[dict] = []
        image_url = play_url = None
        media_type = "image"
        duration_secs = 0
        if typename == "GraphSidecar":
            media_type = "album"
            for i, node in enumerate(post.get_sidecar_nodes()):
                if node.is_video:
                    album_items.append({
                        "title": f"{title}_{i + 1}", "url": node.video_url,
                        "thumbnail": node.display_url, "image_url": None,
                        "type": "video", "id": str(i), "play_url": node.video_url,
                    })
                else:
                    album_items.append({
                        "title": f"{title}_{i + 1}", "url": node.display_url,
                        "thumbnail": node.display_url, "image_url": node.display_url,
                        "type": "image", "id": str(i),
                    })
            if len(album_items) < 2:
                if album_items and album_items[0]["type"] == "video":
                    media_type, play_url = "video", album_items[0]["url"]
                    album_items = []
                elif album_items:
                    media_type, image_url = "image", album_items[0]["image_url"]
                    album_items = []
        elif typename == "GraphVideo" or post.is_video:
            media_type = "video"
            play_url = post.video_url
            image_url = post.url
            try:
                duration_secs = int(post.video_duration or 0)
            except Exception:
                duration_secs = 0
        else:
            image_url = post.url
        return {
            "title": title, "uploader": uploader,
            "duration": f"{duration_secs}s" if duration_secs else "Unknown",
            "duration_secs": duration_secs,
            "thumbnail": image_url or (album_items[0]["thumbnail"] if album_items else ""),
            "platform": "Instagram", "media_type": media_type,
            "qualities": [{"label": "Best", "format_id": "best", "has_audio": True}] if media_type == "video" else [],
            "audio_formats": [], "image_url": image_url if media_type == "image" else None,
            "album_items": album_items if media_type == "album" else [],
            "url": url, "webpage_url": f"https://www.instagram.com/p/{shortcode}/",
            "ext": "mp4" if media_type == "video" else "jpg", "media_id": shortcode,
            "play_url": play_url, "source": "instaloader",
        }
    except Exception as e:
        logger.info("instaloader failed for %s: %s", shortcode, e)
        return None


# ---------------------------------------------------------------------------
# Failure reasons (stable strings; handlers/download.py maps them to Arabic)
# ---------------------------------------------------------------------------

IG_NOT_FOUND = "ig_not_found"
IG_REMOVED = "ig_removed"
IG_PRIVATE = "ig_private"
IG_LOGIN_REQUIRED = "ig_login_required"
IG_RATE_LIMITED = "ig_rate_limited"
IG_REGION = "ig_region_blocked"
IG_NETWORK = "ig_network"
IG_NOT_A_POST = "ig_not_a_post"

IG_REASON_TEXT_KEYS = {
    IG_NOT_FOUND: "ig_not_found",
    IG_REMOVED: "ig_removed",
    IG_PRIVATE: "ig_private",
    IG_LOGIN_REQUIRED: "ig_login_required",
    IG_RATE_LIMITED: "ig_busy",
    IG_REGION: "region_blocked",
    IG_NETWORK: "ig_busy",
    IG_NOT_A_POST: "ig_not_a_post",
}

# Instagram's shortcode is base64url of the numeric media id. Knowing that lets
# us call the media endpoint directly instead of scraping a JS-only page.
_SHORTCODE_ALPHABET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


def shortcode_to_media_id(shortcode: str) -> str | None:
    """DHUbY9aSqK5 -> 3590615265383719609 (base64url, big-endian)."""
    if not shortcode:
        return None
    value = 0
    for char in shortcode:
        index = _SHORTCODE_ALPHABET.find(char)
        if index < 0:
            return None
        value = value * 64 + index
    return str(value) if value else None


def media_id_to_shortcode(media_id: str) -> str | None:
    try:
        value = int(media_id)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    out = []
    while value:
        value, rem = divmod(value, 64)
        out.append(_SHORTCODE_ALPHABET[rem])
    return "".join(reversed(out))


def _app_id() -> str:
    """Instagram's public web app id; the API rejects requests without it."""
    return (os.getenv("INSTAGRAM_APP_ID") or "936619743392459").strip()


def _api_headers(extra: dict | None = None) -> dict:
    headers = {
        "User-Agent": _BROWSER_UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        "X-IG-App-ID": _app_id(),
        "X-ASBD-ID": "129477",
        "X-IG-WWW-Claim": "0",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    cookie = _cookie_header()
    if cookie:
        headers["Cookie"] = cookie
        csrf = ""
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "csrftoken":
                csrf = value
                break
        if csrf:
            headers["X-CSRFToken"] = csrf
    if extra:
        headers.update(extra)
    return headers


def _has_session() -> bool:
    return bool(_cookie_header())


def _item_to_result(item: dict, url: str, shortcode: str, source: str) -> dict | None:
    """Normalise one /api/v1/media/... item, carousels included."""
    if not isinstance(item, dict):
        return None
    if item.get("media_type") == 8 or item.get("carousel_media"):
        children = item.get("carousel_media") or []
        album: list = []
        for child in children:
            if not isinstance(child, dict):
                continue
            video = _node_video_url(child)
            image = _node_image_url(child)
            if video:
                album.append({"url": video, "thumbnail": image or "", "type": "video",
                              "id": str(child.get("pk") or child.get("id") or "")})
            elif image:
                album.append({"url": image, "thumbnail": image, "type": "image",
                              "id": str(child.get("pk") or child.get("id") or "")})
        if not album:
            return None
        caption = ""
        cap = item.get("caption")
        if isinstance(cap, dict):
            caption = cap.get("text") or ""
        elif isinstance(cap, str):
            caption = cap
        user = item.get("user") or {}
        return {
            "platform": "Instagram",
            "media_type": "album",
            "title": (caption or "Instagram album")[:200],
            "uploader": user.get("username") or user.get("full_name") or "Instagram User",
            "album_items": album,
            "image_url": next((a["url"] for a in album if a["type"] == "image"), None),
            "thumbnail": album[0].get("thumbnail") or album[0]["url"],
            "url": url,
            "webpage_url": url,
            "source": source,
            "shortcode": shortcode,
            "requires_login": False,
        }
    return _node_to_result(item, url, shortcode, source)


def _from_media_info(shortcode: str, url: str) -> dict | None:
    """Direct media endpoint using the numeric id we can derive from the code."""
    media_id = shortcode_to_media_id(shortcode)
    if not media_id:
        return None
    for host in ("https://www.instagram.com", "https://i.instagram.com"):
        api = f"{host}/api/v1/media/{media_id}/info/"
        resp = _http_get(api, headers=_api_headers(), timeout=12)
        if resp is None:
            continue
        status = getattr(resp, "status_code", 0)
        body = getattr(resp, "text", "") or ""
        if status == 429:
            _note_ig_failure(url, "rate limit 429")
            continue
        if status in (401, 403) or '"require_login":true' in body:
            _note_ig_failure(url, "require_login")
            continue
        if status != 200 or not body.strip().startswith("{"):
            continue
        try:
            data = json.loads(body)
        except Exception:
            continue
        for item in (data.get("items") or []):
            result = _item_to_result(item, url, shortcode, "media_info")
            if result and (result.get("play_url") or result.get("image_url") or result.get("album_items")):
                return result
    return None


def _from_resolver(url: str) -> dict | None:
    """Optional third-party resolver, like tikwm is for TikTok.

    Configured with INSTAGRAM_RESOLVER_URL: POST {"url": "<post url>"} and it
    answers JSON with play_url / image_url / album_items (or items[]). Inert
    when unset, so the engine never depends on it.
    """
    endpoint = (os.getenv("INSTAGRAM_RESOLVER_URL") or "").strip()
    if not endpoint:
        return None
    try:
        import requests

        resp = requests.post(endpoint, json={"url": url}, timeout=12)
        if getattr(resp, "status_code", 0) != 200:
            _note_ig_failure(url, f"resolver status {getattr(resp, 'status_code', '?')}")
            return None
        data = resp.json()
    except Exception as exc:
        _note_ig_failure(url, f"resolver error {exc}")
        return None
    if isinstance(data, list):
        data = {"album_items": data}
    if not isinstance(data, dict):
        return None
    play = data.get("play_url") or data.get("video_url") or ""
    image = data.get("image_url") or data.get("display_url") or ""
    album = data.get("album_items") or data.get("images") or []
    items: list = []
    for entry in album:
        if isinstance(entry, str):
            items.append({"url": entry, "type": "image", "thumbnail": entry})
        elif isinstance(entry, dict) and entry.get("url"):
            items.append({
                "url": entry["url"],
                "type": entry.get("type") or "image",
                "thumbnail": entry.get("thumbnail") or entry["url"],
            })
    if not (play or image or items):
        return None
    return {
        "platform": "Instagram",
        "media_type": "album" if len(items) > 1 else ("video" if play else "image"),
        "title": (data.get("title") or data.get("caption") or "Instagram media")[:200],
        "uploader": data.get("uploader") or data.get("username") or "Instagram User",
        "play_url": play or None,
        "image_url": image or None,
        "album_items": items,
        "thumbnail": data.get("thumbnail") or image or (items[0]["thumbnail"] if items else ""),
        "url": url,
        "webpage_url": url,
        "source": "resolver",
    }


_ig_notes: dict = {}


def _note_ig_failure(url: str, message: str) -> None:
    if not message:
        return
    bucket = _ig_notes.setdefault(url, [])
    if len(bucket) < 12:
        bucket.append(str(message)[:200])


def classify_ig_failure(messages: list, url: str = "") -> str:
    blob = " ".join(str(m).lower() for m in messages if m)
    if "rate limit" in blob or "429" in blob or "too many" in blob:
        return IG_RATE_LIMITED
    if "require_login" in blob or "login" in blob or "401" in blob or "checkpoint" in blob:
        return IG_LOGIN_REQUIRED
    if "private" in blob:
        return IG_PRIVATE
    if "not found" in blob or "404" in blob or "does not exist" in blob:
        return IG_NOT_FOUND
    if "removed" in blob or "unavailable" in blob or "gone" in blob:
        return IG_REMOVED
    if "country" in blob or "region" in blob or "geo" in blob:
        return IG_REGION
    if "timeout" in blob or "connection" in blob or "dns" in blob:
        return IG_NETWORK
    if not extract_shortcode(url or ""):
        return IG_NOT_A_POST
    return IG_LOGIN_REQUIRED if not _has_session() else IG_NETWORK


def scrape_instagram(url: str) -> dict | None:
    """Instagram Pro resolver: race web GraphQL/embed/gallery-dl/instaloader and keep best CDN-valid result."""
    if not url or ("instagram." not in url and "instagr.am" not in url):
        return None
    url = _normalize_ig_url(url)
    shortcode = extract_shortcode(url)
    if not shortcode:
        logger.warning("IG: cannot parse shortcode from %s", url)
        return None

    # Session first, resolver second. With a session the account-backed
    # endpoints are the reliable path; without one they can only 401, so they
    # are skipped and the session-free fallbacks (embed, gallery-dl,
    # instaloader, resolver) do the work.
    session_tier = [
        ("media_info", lambda: _from_media_info(shortcode, url)),
        ("graphql", lambda: _from_graphql(shortcode, url)),
        ("public_api", lambda: _from_public_api(shortcode, url)),
    ]
    fallback_tier = [
        ("embed", lambda: _from_embed(shortcode, url)),
        ("gallery_dl", lambda: _from_gallery_dl(url)),
        ("instaloader", lambda: _from_instaloader(url)),
        ("resolver", lambda: _from_resolver(url)),
    ]
    results: list[dict] = []
    failures: list[str] = []
    has_session = _has_session()
    if not has_session:
        failures.append("no_session: session endpoints skipped")

    def _run_tier(providers: list, budget: float = _PROVIDER_TIMEOUT) -> list[dict]:
        found: list[dict] = []

        def _run(name: str, fn):
            try:
                return name, fn()
            except Exception as exc:
                return name, {"_error": str(exc)}

        pool = ThreadPoolExecutor(max_workers=4)
        try:
            futures = {pool.submit(_run, name, fn): name for name, fn in providers}
            try:
                for fut in as_completed(futures, timeout=budget):
                    name = futures[fut]
                    try:
                        provider_name, result = fut.result()
                    except Exception as exc:
                        failures.append(f"{name}: {exc}")
                        continue
                    if not result:
                        failures.append(f"{provider_name}: empty")
                        continue
                    if result.get("_error"):
                        failures.append(f"{provider_name}: {result.get('_error')}")
                        continue
                    if result.get("image_url") or result.get("play_url") or result.get("album_items"):
                        result.setdefault("source", provider_name)
                        result["provider_score"] = _score_result(result)
                        found.append(result)
                        logger.info(
                            "Instagram provider=%s type=%s score=%s",
                            provider_name, result.get("media_type"), result.get("provider_score"),
                        )
            except TimeoutError:
                failures.append("resolver_timeout")
        finally:
            # Never join a hung provider: the answer is whatever we already have.
            pool.shutdown(wait=False)
        return found

    if has_session:
        results = _run_tier(session_tier)
    if not results:
        results.extend(_run_tier(fallback_tier, budget=_FALLBACK_TIMEOUT))

    if results:
        # Prefer an extracted playable video over a poster-only image result.
        # Providers may return an og:image before they reveal the actual stream;
        # never let that preview win when another provider found video media.
        playable_videos = [
            r for r in results
            if r.get("media_type") == "video" and r.get("play_url")
        ]
        ranked = playable_videos or results
        ranked.sort(key=lambda r: int(r.get("provider_score") or 0), reverse=True)
        best = ranked[0]
        best["provider_candidates"] = [
            {
                "source": r.get("source"),
                "media_type": r.get("media_type"),
                "score": r.get("provider_score"),
                "cdn_ok": r.get("cdn_probe_ok") or r.get("image_probe_ok") or bool(r.get("album_probe_valid")),
            }
            for r in sorted(results, key=lambda item: int(item.get("provider_score") or 0), reverse=True)[:8]
        ]
        logger.info(
            "Instagram Pro selected source=%s type=%s score=%s candidates=%s",
            best.get("source"), best.get("media_type"), best.get("provider_score"), len(results),
        )
        _ig_notes.pop(url, None)
        return best

    # One cheap final page check gives the admin a better diagnosis in logs.
    try:
        page = _http_get(url, timeout=12)
        html = getattr(page, "text", "") or ""
        if _is_private_or_login_html(html):
            logger.warning(
                "Instagram extract needs login/cookies for %s. Set INSTAGRAM_SESSIONID or cookies.txt. failures=%s",
                url, failures[:4],
            )
            return {
                "platform": "Instagram",
                "media_type": "unavailable",
                "title": "Instagram media requires login or is unavailable",
                "uploader": "Instagram User",
                "url": url,
                "webpage_url": url,
                "requires_login": True,
                "source": "diagnostic",
                "diagnostic": "login_required_or_private",
            }
    except Exception:
        pass

    notes = _ig_notes.pop(url, [])
    reason = classify_ig_failure(notes + failures, url)
    logger.warning(
        "Instagram Pro extract failed for %s reason=%s (set INSTAGRAM_SESSIONID or cookies.txt). failures=%s",
        url, reason, (notes + failures)[:6],
    )
    # Never a bare None for a real post: the bot can then say something true.
    return {
        "platform": "Instagram",
        "media_type": "unavailable",
        "title": "Instagram media is not reachable",
        "uploader": "Instagram User",
        "url": url,
        "webpage_url": url,
        "requires_login": reason == IG_LOGIN_REQUIRED,
        "source": "failed",
        "downloadable": False,
        "error_reason": reason,
        "user_message_key": IG_REASON_TEXT_KEYS.get(reason, "ig_busy"),
        "diagnostic": reason,
    }
