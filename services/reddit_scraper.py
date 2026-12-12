from __future__ import annotations

import html
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import cookiejar as _cookiejar
from typing import Any
from urllib.parse import urlparse, urlunparse

import requests

from utils.logger import download_logger, error_logger
from utils import tls

UA = tls.chrome_ua()
MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1"
TIMEOUT = 14
_OAUTH_CACHE: dict = {}
CDN_HINTS = ("v.redd.it", "redd.it", "redditmedia.com", "reddituploads.com", "preview.redd.it", "i.redd.it")


def _headers(referer: str = "https://www.reddit.com/") -> dict[str, str]:
    h = tls.browser_headers(referer=referer)
    h["User-Agent"] = UA
    return h


def _cookies() -> dict:
    """Load the same Netscape cookies.txt yt-dlp uses (unlock private/NSFW posts)."""
    path = None
    try:
        from config.settings import YTDLP_COOKIES_FILE
        path = YTDLP_COOKIES_FILE
    except Exception:
        pass
    path = path or "cookies.txt"
    if not path or not os.path.exists(path):
        return {}
    try:
        cj = _cookiejar.MozillaCookieJar()
        cj.load(path, ignore_discard=True, ignore_expires=True)
        return {c.name: c.value for c in cj}
    except Exception as exc:
        download_logger.debug("Reddit cookie loading failed: %s", exc)
        return {}


# Failure codes (machine readable, prefixed rd_ for _friendly_error).
RD_NOT_FOUND = "rd_not_found"
RD_REMOVED = "rd_removed"
RD_PRIVATE = "rd_private"
RD_BLOCKED = "rd_blocked"
RD_RATE_LIMITED = "rd_rate_limited"
RD_NO_MEDIA = "rd_no_media"
RD_NOT_A_POST = "rd_not_a_post"
RD_NETWORK = "rd_network"


def _oauth_token() -> str | None:
    """App-only OAuth token when REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET exist.

    Reddit answers plain unauthenticated JSON requests from datacenter IPs with
    HTTP 403, which is what the bot's host looks like. The documented fix is an
    app-only token (client_credentials) against oauth.reddit.com. The tier is
    inert until those two env vars are set, so nothing here changes behaviour
    today.
    """
    client_id = (os.getenv("REDDIT_CLIENT_ID") or "").strip()
    client_secret = (os.getenv("REDDIT_CLIENT_SECRET") or "").strip()
    if not client_id or not client_secret:
        return None
    cached = _OAUTH_CACHE.get("token")
    if cached and cached[1] > time.time() + 30:
        return cached[0]
    try:
        import base64

        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        resp = requests.post(
            "https://www.reddit.com/api/v1/access_token",
            headers={
                "Authorization": f"Basic {basic}",
                "User-Agent": UA,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials"},
            timeout=15,
        )
        if resp.status_code != 200:
            download_logger.info("Reddit oauth token HTTP %s", resp.status_code)
            return None
        body = resp.json()
        token = body.get("access_token")
        ttl = int(body.get("expires_in") or 3600)
        if token:
            _OAUTH_CACHE["token"] = (token, time.time() + ttl)
            return token
    except Exception as exc:
        download_logger.info("Reddit oauth token failed: %s", exc)
    return None


def _failure_payload(url: str, code: str, *, providers: list | None = None) -> dict:
    """Truthful failure instead of the old bare None (which became 'analysis failed')."""
    return {
        "platform": "Reddit",
        "media_type": "unknown",
        "url": url,
        "webpage_url": url,
        "media_id": "",
        "requires_login": code == RD_PRIVATE,
        "error_reason": code,
        "user_message_key": code,
        "provider_candidates": providers or [],
        "engine_profile": "reddit-json+ytdlp+oembed+cdn-probe",
    }


def _request_get(
    url: str,
    headers: dict | None = None,
    timeout: int = TIMEOUT,
    stream: bool = False,
    allow_redirects: bool = True,
):
    """Browser-grade GET: newest Chrome TLS impersonation + cookies.

    Reddit's JSON endpoint and CDN block plain-requests TLS fingerprints from
    datacenter IPs with 403. The shared tls layer replays a real Chrome
    handshake (chrome131 → safari fallback chain), and the requests fallback
    keeps the path working when curl_cffi is unavailable.
    """
    hdrs = _headers()
    if headers:
        hdrs.update(headers)
    cookies = _cookies()
    try:
        resp = tls.get(
            url,
            headers=hdrs,
            cookies=cookies or None,
            timeout=timeout,
            allow_redirects=allow_redirects,
            stream=stream,
        )
        if resp is not None:
            return resp
    except Exception:
        pass
    return requests.get(
        url,
        headers=hdrs,
        cookies=cookies,
        timeout=timeout,
        allow_redirects=allow_redirects,
        stream=stream,
    )


def _get(url: str, *, mobile: bool = False):
    headers = _headers()
    if mobile:
        headers["User-Agent"] = MOBILE_UA
    token = _oauth_token()
    if token:
        # OAuth surface: same paths, but oauth.reddit.com with a bearer token.
        oauth_url = url.replace("https://www.reddit.com", "https://oauth.reddit.com")
        oauth_url = oauth_url.replace("https://old.reddit.com", "https://oauth.reddit.com")
        headers["Authorization"] = f"Bearer {token}"
        resp = _request_get(oauth_url, headers=headers)
        if int(getattr(resp, "status_code", 0) or 0) == 200:
            return resp
    return _request_get(url, headers=headers)


def normalize_reddit_url(url: str) -> str:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url.lstrip("/")
    try:
        resp = _request_get(url, headers=_headers(), timeout=8, stream=True)
        if resp.url:
            url = resp.url
        resp.close()
    except Exception:
        pass
    parsed = urlparse(url)
    host = parsed.netloc.lower().replace("www.", "")
    if host in {"old.reddit.com", "new.reddit.com", "np.reddit.com", "m.reddit.com"}:
        parsed = parsed._replace(netloc="www.reddit.com")
    if host == "redd.it":
        # Keep short URL if expansion did not happen; Reddit JSON handles it poorly, yt-dlp fallback can still use it.
        return urlunparse(parsed._replace(scheme="https"))
    return urlunparse(parsed._replace(scheme="https"))


def _json_url(url: str) -> str:
    clean = url.split("?", 1)[0].rstrip("/")
    if clean.endswith(".json"):
        return clean
    return clean + ".json?raw_json=1"


def _unescape_url(value: Any) -> str | None:
    if not value:
        return None
    s = html.unescape(str(value)).replace("\\/", "/")
    s = s.replace("&amp;", "&")
    if s.startswith("//"):
        s = "https:" + s
    return s if s.startswith("http") else None


def _probe_media_url(url: str | None) -> dict[str, Any]:
    if not url:
        return {"ok": False, "reason": "empty"}
    headers = _headers()
    headers["Range"] = "bytes=0-1023"
    try:
        resp = _request_get(url, headers=headers, stream=True, timeout=10)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        clen = int(resp.headers.get("Content-Length") or 0)
        ok = resp.status_code in (200, 206) and not any(x in ctype for x in ("text/html", "application/json"))
        if resp.status_code in (403, 404, 410):
            ok = False
        if not ok and resp.status_code in (200, 206):
            try:
                chunk = next(resp.iter_content(256), b"")
                if b"<html" in chunk.lower() or b"error" in chunk.lower():
                    ok = False
            except Exception:
                pass
        resp.close()
        return {"ok": ok, "status": resp.status_code, "content_type": ctype, "size": clen, "final_url": resp.url}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


def _best_preview_image(data: dict[str, Any]) -> str | None:
    candidates: list[str] = []
    for image in (data.get("preview") or {}).get("images") or []:
        src = (image.get("source") or {}).get("url")
        if src:
            candidates.append(src)
        for res in image.get("resolutions") or []:
            if res.get("url"):
                candidates.append(res["url"])
    if data.get("url_overridden_by_dest"):
        candidates.append(data["url_overridden_by_dest"])
    if data.get("thumbnail") and str(data.get("thumbnail")).startswith("http"):
        candidates.append(data["thumbnail"])
    return _unescape_url(candidates[-1]) if candidates else None


def _extract_gallery(data: dict[str, Any]) -> list[dict[str, Any]]:
    gallery_data = data.get("gallery_data") or {}
    metadata = data.get("media_metadata") or {}
    items: list[dict[str, Any]] = []
    for item in gallery_data.get("items") or []:
        media_id = item.get("media_id")
        meta = metadata.get(media_id) or {}
        url = None
        media_type = "image"
        if meta.get("s", {}).get("u"):
            url = _unescape_url(meta["s"]["u"])
        elif meta.get("s", {}).get("gif"):
            url = _unescape_url(meta["s"]["gif"])
            media_type = "video"
        elif meta.get("s", {}).get("mp4"):
            url = _unescape_url(meta["s"]["mp4"])
            media_type = "video"
        if not url and media_id:
            ext = "jpg"
            mime = meta.get("m") or ""
            if "png" in mime:
                ext = "png"
            elif "gif" in mime:
                ext = "gif"
            url = f"https://i.redd.it/{media_id}.{ext}"
        if url:
            items.append({"url": url, "type": media_type, "width": meta.get("s", {}).get("x"), "height": meta.get("s", {}).get("y")})
    return items


def _video_candidates_from_data(data: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    media_blocks = [data.get("media") or {}, data.get("secure_media") or {}]
    crosspost = (data.get("crosspost_parent_list") or [{}])[0]
    if crosspost:
        media_blocks += [crosspost.get("media") or {}, crosspost.get("secure_media") or {}]
    for media in media_blocks:
        rv = media.get("reddit_video") or {}
        for key in ("fallback_url", "scrubber_media_url", "dash_url", "hls_url"):
            u = _unescape_url(rv.get(key))
            if u and u not in candidates:
                candidates.append(u)
    direct = _unescape_url(data.get("url_overridden_by_dest") or data.get("url"))
    if direct and any(h in direct for h in CDN_HINTS):
        candidates.append(direct)
    return candidates


def _extract_post_from_listing(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, list) and payload:
        payload = payload[0]
    if not isinstance(payload, dict):
        return None
    children = (((payload.get("data") or {}).get("children")) or [])
    if not children:
        return None
    data = children[0].get("data") or {}
    if data.get("crosspost_parent_list") and not (data.get("media") or data.get("gallery_data")):
        parent = data["crosspost_parent_list"][0]
        merged = dict(parent)
        merged.update({k: v for k, v in data.items() if k in ("title", "permalink", "subreddit", "author") and v})
        return merged
    return data


def _from_reddit_json(url: str) -> dict[str, Any] | None:
    resp = _get(_json_url(url))
    status = int(getattr(resp, "status_code", 0) or 0)
    if status == 403:
        # Reddit's datacenter-IP wall: not a private post, not a login problem.
        return {"error_reason": RD_BLOCKED, "user_message_key": RD_BLOCKED, "source": "reddit-json"}
    if status == 429:
        return {"error_reason": RD_RATE_LIMITED, "user_message_key": RD_RATE_LIMITED, "source": "reddit-json"}
    if status == 404:
        return {"error_reason": RD_NOT_FOUND, "user_message_key": RD_NOT_FOUND, "source": "reddit-json"}
    if status in (401, 451):
        return {"requires_login": True, "error_reason": RD_PRIVATE, "user_message_key": RD_PRIVATE, "source": "reddit-json"}
    if resp.status_code >= 400:
        return None
    try:
        payload = resp.json()
    except Exception:
        return None
    data = _extract_post_from_listing(payload)
    if not data:
        return None

    title = data.get("title") or "Reddit media"
    webpage_url = "https://www.reddit.com" + data.get("permalink", "") if data.get("permalink") else url
    base = {
        "platform": "Reddit",
        "title": title,
        "uploader": data.get("author"),
        "subreddit": data.get("subreddit"),
        "webpage_url": webpage_url,
        "thumbnail": _best_preview_image(data),
        "source": "reddit-json",
        "raw_kind": data.get("post_hint") or data.get("domain"),
    }

    gallery = _extract_gallery(data)
    if gallery:
        return base | {
            "media_type": "album",
            "album_items": gallery,
            "images": [x["url"] for x in gallery if x.get("type") == "image"],
            "image_url": gallery[0]["url"],
        }

    videos = _video_candidates_from_data(data)
    playable: list[dict[str, Any]] = []
    for u in videos:
        probe = _probe_media_url(u)
        if probe.get("ok") or any(ext in u for ext in (".mp4", ".m3u8", ".mpd")):
            playable.append({"url": u, "probe": probe})
    if playable:
        def rank(item: dict[str, Any]) -> tuple[int, int]:
            u = item["url"]
            score = 0
            if ".mp4" in u:
                score += 500
            if "DASH_" in u or "fallback" in u:
                score += 220
            if ".m3u8" in u:
                score += 60
            if ".mpd" in u:
                score += 40
            score += int(item.get("probe", {}).get("size") or 0) // 1024
            height = 0
            m = re.search(r"DASH_(\d+)\.mp4", u)
            if m:
                height = int(m.group(1))
                score += height
            return score, height
        best = sorted(playable, key=rank, reverse=True)[0]
        return base | {
            "media_type": "video",
            "play_url": best["url"],
            "formats": [{"format_id": "reddit_direct", "url": x["url"], "ext": "mp4" if ".mp4" in x["url"] else "web", "quality": "direct"} for x in playable],
            "cdn_probe": best.get("probe"),
        }

    image = _best_preview_image(data)
    direct = _unescape_url(data.get("url_overridden_by_dest") or data.get("url"))
    if direct and re.search(r"\.(jpg|jpeg|png|webp|gif)(\?|$)", direct, re.I):
        image = direct
    if image:
        return base | {"media_type": "image", "image_url": image, "images": [image]}
    if data.get("is_self"):
        return base | {"requires_login": False, "error_reason": "text_post_no_media"}
    return base


def _from_oembed(url: str) -> dict[str, Any] | None:
    try:
        endpoint = "https://www.reddit.com/oembed?url=" + requests.utils.quote(url, safe="")
        resp = _get(endpoint)
        if resp.status_code >= 400:
            return None
        data = resp.json()
        thumb = _unescape_url(data.get("thumbnail_url"))
        if thumb:
            return {
                "platform": "Reddit",
                "title": data.get("title") or "Reddit media",
                "thumbnail": thumb,
                "image_url": thumb,
                "images": [thumb],
                "media_type": "image",
                "source": "reddit-oembed",
                "webpage_url": url,
            }
    except Exception:
        return None
    return None


def _post_id(url: str) -> str | None:
    m = re.search(r"/comments/([a-z0-9]{4,10})", url) or re.search(r"redd\.it/([a-z0-9]{4,10})", url)
    return m.group(1) if m else None


def _from_embed(url: str) -> dict[str, Any] | None:
    """Resolve a post through Reddit's public embed page.

    Reddit answers /comments/<id>.json with a 403 from datacenter IPs, but the
    embed renderer still serves the post: it carries the canonical subreddit,
    the post type and every packaged-media rendition with bitrate and pixel
    size, so quality can be measured instead of guessed.
    """
    post_id = _post_id(url)
    if not post_id:
        return None
    sub = None
    m = re.search(r"/r/([A-Za-z0-9_]+)/comments/", url)
    if m:
        sub = m.group(1)
    for candidate_sub in ([sub] if sub else []) + ["pics"]:
        try:
            endpoint = f"https://embed.reddit.com/r/{candidate_sub}/comments/{post_id}/?showmedia=true"
            resp = _get(endpoint)
            if resp.status_code >= 400:
                continue
            body = html.unescape(resp.text).replace("\\/", "/")
            if f"t3_{post_id}" not in body:
                continue
        except Exception:
            continue
        canonical = re.search(r'canonical-url-updater" value="([^"]+)"', body)
        canonical_url = canonical.group(1) if canonical else None
        real_sub = None
        slug = None
        if canonical_url:
            cm = re.search(r'/r/([A-Za-z0-9_]+)/comments/[a-z0-9]+/([^/"]+)', canonical_url)
            if cm:
                real_sub, slug = cm.group(1), cm.group(2)
        title = (slug.replace("_", " ").strip() if slug else "") or "Reddit media"
        renditions = []
        for bitrate, height, width, media_url in re.findall(
            r'"bitrateBps":(\d+),"dimensions":\{"height":(\d+),"width":(\d+)\},'
            r'"url":"(https://packaged-media\.redd\.it[^"]+)"',
            body,
        ):
            clean = media_url.replace("&amp;", "&")
            renditions.append({
                "url": clean,
                "height": int(height),
                "width": int(width),
                "bitrate": int(bitrate),
                "container": "mp4",
            })
        images: list[str] = []
        for img in re.findall(r'https://i\.redd\.it/[^"\s\\]+', body):
            clean = img.replace("&amp;", "&")
            if clean not in images:
                images.append(clean)
        base = {
            "platform": "Reddit",
            "title": title,
            "source": "reddit-embed",
            "webpage_url": canonical_url or url,
            "subreddit": real_sub or sub,
        }
        if renditions:
            renditions.sort(key=lambda r: (r["height"], r["bitrate"]), reverse=True)
            best = renditions[0]
            base.update({
                "media_type": "video",
                "play_url": best["url"],
                "video_url": best["url"],
                "width": best["width"],
                "height": best["height"],
                "bitrate": best["bitrate"],
                "variants": renditions,
                "thumbnail": images[0] if images else None,
            })
            return base
        if images:
            base.update({
                "media_type": "album" if len(images) > 1 else "image",
                "image_url": images[0],
                "images": images,
                "album_items": images,
                "thumbnail": images[0],
            })
            return base
        return None
    return None


def _from_ytdlp(url: str) -> dict[str, Any] | None:
    try:
        import yt_dlp
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": TIMEOUT,
            "http_headers": _headers(),
        }
        cookie_path = None
        try:
            from config.settings import YTDLP_COOKIES_FILE
            cookie_path = YTDLP_COOKIES_FILE
        except Exception:
            pass
        cookie_path = cookie_path or "cookies.txt"
        if cookie_path and os.path.exists(cookie_path):
            opts["cookiefile"] = cookie_path
        # Same Chrome JA3/HTTP2 fingerprint the HTTP passes use — Reddit's yt-dlp
        # extractor benefits equally from impersonation on bot-gated endpoints.
        try:
            import curl_cffi
            parts = [int(x) for x in curl_cffi.__version__.split(".")[:3] if x.isdigit()]
            ver = tuple(parts + [0] * (3 - len(parts)))
            if ver < (0, 16, 0):
                opts["impersonate"] = yt_dlp.networking.impersonate.ImpersonateTarget("chrome")
        except Exception:
            pass
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            return None
        formats = info.get("formats") or []
        best_url = info.get("url")
        best_score = -1
        for f in formats:
            u = f.get("url")
            if not u:
                continue
            score = int(f.get("height") or 0) + int(f.get("tbr") or 0)
            if f.get("ext") == "mp4":
                score += 500
            if score > best_score:
                best_score = score
                best_url = u
        thumbs = info.get("thumbnails") or []
        thumb = info.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None)
        if best_url:
            return {
                "platform": "Reddit",
                "title": info.get("title") or "Reddit video",
                "uploader": info.get("uploader") or info.get("channel"),
                "duration": info.get("duration"),
                "thumbnail": thumb,
                "play_url": best_url,
                "formats": formats,
                "media_type": "video",
                "source": "yt-dlp",
                "webpage_url": info.get("webpage_url") or url,
            }
    except Exception as exc:
        error_logger.debug("Reddit yt-dlp provider failed: %s", exc)
    return None


def _score_result(result: dict[str, Any] | None) -> int:
    if not result:
        return -1
    if result.get("requires_login"):
        return 5
    score = 0
    src = result.get("source")
    score += {"reddit-json": 280, "reddit-embed": 300, "yt-dlp": 230, "reddit-oembed": 90}.get(src, 20)
    mt = result.get("media_type")
    if mt == "video" and result.get("play_url"):
        score += 900
        u = result["play_url"]
        if ".mp4" in u:
            score += 260
        if "v.redd.it" in u:
            score += 140
        if result.get("cdn_probe", {}).get("ok"):
            score += 250
    elif mt == "album" and result.get("album_items"):
        score += 780 + len(result["album_items"]) * 35
    elif mt == "image" and result.get("image_url"):
        score += 620
    if result.get("thumbnail"):
        score += 30
    return score


def scrape_reddit(url: str) -> dict[str, Any] | None:
    started = time.time()
    normalized = normalize_reddit_url(url)
    providers = [
        ("reddit-json", _from_reddit_json, normalized),
        ("reddit-embed", _from_embed, normalized),
        ("yt-dlp", _from_ytdlp, normalized),
        ("reddit-oembed", _from_oembed, normalized),
    ]
    results: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=3) as executor:
        future_map = {executor.submit(func, arg): name for name, func, arg in providers}
        for future in as_completed(future_map, timeout=TIMEOUT + 8):
            name = future_map[future]
            try:
                result = future.result()
                score = _score_result(result)
                candidates.append({"provider": name, "ok": bool(result), "score": score, "media_type": result.get("media_type") if result else None, "error": result.get("error_reason") if result else None})
                if result:
                    result.setdefault("source", name)
                    result["provider_score"] = score
                    results.append(result)
            except Exception as exc:
                candidates.append({"provider": name, "ok": False, "score": -1, "error": str(exc)[:120]})

    if not results:
        codes = [c.get("error") for c in candidates if c.get("error")]
        code = next(
            (c for c in (RD_PRIVATE, RD_REMOVED, RD_NOT_FOUND, RD_RATE_LIMITED, RD_BLOCKED,
                         RD_NO_MEDIA, RD_NETWORK) if c in codes),
            RD_NETWORK,
        )
        download_logger.info("Reddit unresolved url=%s codes=%s", normalized, codes)
        return _failure_payload(normalized, code, providers=candidates)
    best = sorted(results, key=_score_result, reverse=True)[0]
    # A provider can answer with only a REASON (403 wall, private sub, 404).
    # That is a failure, not a result: hand back the structured payload so the
    # bot shows the real message instead of an empty media card.
    if not (best.get("play_url") or best.get("image_url") or best.get("album_items")):
        code = best.get("error_reason") or RD_NO_MEDIA
        return _failure_payload(normalized, code, providers=candidates)
    best["provider_score"] = _score_result(best)
    best["provider_candidates"] = sorted(candidates, key=lambda x: x.get("score", -1), reverse=True)
    best["engine_profile"] = "reddit-embed+reddit-json+ytdlp+oembed+cdn-probe"
    best["resolved_url"] = normalized
    download_logger.info("RedditEnginePro selected source=%s score=%s elapsed=%.2fs", best.get("source"), best.get("provider_score"), time.time() - started)
    return best
