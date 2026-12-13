"""Public HTTP API for the landing site at kj7bot.pages.dev.

Two endpoints only:
  POST /api/analyze   -> the measured quality ladder for a link
  GET  /api/download  -> the file itself

Everything runs through the same engines the Telegram bot uses, so the site
never claims a platform, a quality or a size the bot cannot deliver.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, FileResponse

from config.settings import MAX_FILE_SIZE_MB, TEMP_DIR
from services.engines import registered_engines
from services.engines.base import PlatformEngine, first_match

router = APIRouter(prefix="/api", tags=["media"])

ANALYZE_TIMEOUT = 45.0
DOWNLOAD_TIMEOUT = 180.0
ALLOWED_ORIGINS = {
    "https://kj7bot.pages.dev",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
}

FAIL = {
    "bad_url": ("لينك مش صالح", "الصق لينك كامل من منصة معروفة."),
    "unsupported": ("المنصة مش مدعومة", "اللينك ده مش من منصة البوت بيشتغل عليها."),
    "private": ("المحتوى مش متاح", "الفيديو ده خاص أو محذوف، أو محتاج تسجيل دخول."),
    "region": ("مقفول في المنطقة", "المنصة بتمنع الوصول من هنا."),
    "too_large": ("الفايل أكبر من الحد", "الحد الأقصى للفايل {mb} ميجا."),
    "timeout": ("المنصة اتأخرت", "المنصة مجاوبتش في الوقت المسموح، جرّب تاني."),
    "engine": ("التحليل فشل", "السيرفر مقدرش يقرأ اللينك ده دلوقتي."),
}


def _fail(code: str, status: int = 200, **fmt) -> JSONResponse:
    label, message = FAIL.get(code, FAIL["engine"])
    if fmt:
        message = message.format(**fmt)
    return JSONResponse(
        status_code=status,
        content={"ok": False, "code": code, "label": label, "message": message},
    )


def _origin_allowed(origin: str | None) -> str:
    return origin if origin in ALLOWED_ORIGINS else "https://kj7bot.pages.dev"


def _cors(resp, origin: str | None):
    resp.headers["Access-Control-Allow-Origin"] = _origin_allowed(origin)
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "content-type"
    resp.headers["Vary"] = "Origin"
    return resp


def _clean_url(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value or len(value) > 2048:
        return None
    if "://" not in value:
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return value


def _pick_engine(url: str) -> PlatformEngine:
    return first_match(url, registered_engines(), PlatformEngine())


def _reason_code(exc: BaseException) -> str:
    text = f"{type(exc).__name__} {exc}".lower()
    if "private" in text or "login" in text or "unavailable" in text:
        return "private"
    if "region" in text or "geo" in text or "country" in text:
        return "region"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    return "engine"


def _ladder(info: dict) -> list[dict]:
    """Map engine qualities to the site's rows, best first, no invented sizes."""
    rows = []
    for item in info.get("qualities") or []:
        size = item.get("filesize_text")
        if not size and item.get("filesize"):
            mb = int(item["filesize"]) / (1024 * 1024)
            size = f"{mb:.1f} MB"
        rows.append(
            {
                "label": item.get("label") or "best",
                "format_id": item.get("format_id") or "best",
                "ext": item.get("ext") or ("mp3" if info.get("media_type") == "audio" else "mp4"),
                "size": size or None,
                "measured": bool(item.get("filesize") or item.get("bitrate_kbps")),
            }
        )
    return rows


@router.options("/analyze")
async def analyze_preflight():
    return _cors(JSONResponse(content={"ok": True}), None)


@router.post("/analyze")
async def analyze(payload: dict):
    origin = None
    url = _clean_url((payload or {}).get("url", ""))
    if not url:
        return _cors(_fail("bad_url", 400), origin)

    engine = _pick_engine(url)
    if engine is None:
        return _cors(_fail("unsupported"), origin)

    started = time.time()
    try:
        info = await asyncio.wait_for(engine.analyze(url), timeout=ANALYZE_TIMEOUT)
    except asyncio.TimeoutError:
        return _cors(_fail("timeout"), origin)
    except Exception as exc:  # engine-specific wall
        return _cors(_fail(_reason_code(exc)), origin)

    if not info:
        return _cors(_fail("unsupported"), origin)

    # The engines hand back a classified wall instead of raising: pass it on
    # with the bot's own words rather than showing an empty ladder.
    if info.get("downloadable") is False or info.get("error_reason"):
        return _cors(
            JSONResponse(
                status_code=200,
                content={
                    "ok": False,
                    "code": "blocked",
                    "label": "المنصة رفضت الوصول",
                    "message": info.get("user_message")
                    or "المنصة مش بتسمح بالسيرفر ده دلوقتي. جرّب تاني بعد شوية.",
                    "engine": info.get("engine") or engine.name,
                    "reason": info.get("error_reason"),
                },
            ),
            origin,
        )

    body = {
        "ok": True,
        "url": info.get("url") or url,
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or "",
        "duration": info.get("duration") or "",
        "platform": info.get("platform") or engine.name,
        "engine": info.get("engine") or engine.name,
        "media_type": info.get("media_type") or "video",
        "thumbnail": info.get("thumbnail"),
        "downloadable": info.get("downloadable", True),
        "qualities": _ladder(info) or (
            [{"label": "best", "format_id": "best", "ext": "mp4", "size": None, "measured": False}]
            if (info.get("play_url") or info.get("album_items"))
            else []
        ),
        "elapsed_ms": int((time.time() - started) * 1000),
    }
    return _cors(JSONResponse(content=body), origin)


@router.options("/download")
async def download_preflight():
    return _cors(JSONResponse(content={"ok": True}), None)


@router.get("/download")
async def download(
    url: str = Query(..., max_length=2048),
    format_id: str = Query("best", max_length=600),
    label: str = Query("best", max_length=40),
    kind: str = Query("video", pattern="^(video|audio)$"),
):
    clean = _clean_url(url)
    if not clean:
        return _cors(_fail("bad_url", 400), None)

    engine = _pick_engine(clean)
    if engine is None:
        return _cors(_fail("unsupported"), None)

    try:
        if kind == "audio":
            path = await asyncio.wait_for(engine.download_audio(clean), timeout=DOWNLOAD_TIMEOUT)
        else:
            path = await asyncio.wait_for(
                engine.download_video(clean, format_id, label), timeout=DOWNLOAD_TIMEOUT
            )
    except asyncio.TimeoutError:
        return _cors(_fail("timeout"), None)
    except Exception as exc:
        return _cors(_fail(_reason_code(exc)), None)

    if not path or not os.path.exists(path):
        return _cors(_fail("engine"), None)

    size = os.path.getsize(path)
    if size > MAX_FILE_SIZE_MB * 1024 * 1024:
        try:
            os.remove(path)
        except OSError:
            pass
        return _cors(_fail("too_large", mb=MAX_FILE_SIZE_MB), None)

    ext = os.path.splitext(path)[1] or (".mp3" if kind == "audio" else ".mp4")
    safe = re.sub(r"[^\w\u0600-\u06FF.-]+", "-", (label or "file")).strip("-") or "file"
    filename = f"K_J7Bot-{safe}{ext}"
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=filename,
        headers={"Access-Control-Allow-Origin": "https://kj7bot.pages.dev"},
    )
