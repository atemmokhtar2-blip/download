from __future__ import annotations

import asyncio
import os
import re
import uuid
import logging
import time
from html import escape
from telegram import (
    Update, InlineKeyboardMarkup, InputFile,
    InputMediaPhoto, InputMediaVideo,
)
from utils.button_text import inline_button
from telegram.ext import ContextTypes
from telegram.error import TelegramError, NetworkError

from database.users import get_user, increment_downloads
from database.downloads import log_download
from services import plan_policy
from database.user_settings import get_user_settings, AUDIO_QUALITY_BITRATE
from database.cache import (
    get_cached, set_cache, invalidate_cache, get_cached_album, set_cache_album,
    resolve_cached_delivery, set_cache_with_meta, make_fingerprint,
)
from services.media_vault import archive_to_vault, deliver_from_vault, get_storage_channel_id
from services.subscription_gate import enforce_subscription
from services.downloader import (
    analyze_url, download_video, download_audio, download_image,
    download_album, FileTooLargeError, DownloadImpossibleError,
    is_cdn_rejection, ALBUM_MAX_ITEMS,
)
from services.content_intelligence import render_intelligence_html
from middlewares.rate_limiter import check_rate_limit_detailed, mark_download
from middlewares.concurrency import download_slot, active_global_slots
from middlewares.user_locks import is_user_busy, try_acquire_user_download, release_user_download
from middlewares.cancellation import (
    DownloadCancelledError, request_cancel, clear_cancel,
    is_cancel_requested, check_cancelled,
)
from middlewares.auth import is_banned
from locales import t
from utils.helpers import is_valid_url, is_supported_url, truncate_title, make_progress_bar, format_size, get_platform_emoji, summarize_error
from utils.url_safety import is_public_url
from config.settings import (
    MAX_FILE_SIZE_MB,
    HOURLY_DOWNLOAD_LIMIT,
    DAILY_DOWNLOAD_LIMIT,
    MAX_FILE_SIZE_BYTES,
    AUTO_SPLIT_LARGE_VIDEOS,
    AUDIO_BITRATE,
    AUDIO_BITRATE_HIGH,
    BATCH_MAX_URLS,
    BOT_DISPLAY_NAME,
)
from utils.media_split import split_video_parts
from utils.telegram_safe import safe_edit

logger = logging.getLogger(__name__)

UPLOAD_RETRIES = 3
UPLOAD_RETRY_DELAY = 2
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


# ---- progress trace (owner diagnostics) ------------------------------------
# "The bar is not accurate" cannot be answered from a screenshot: the exact
# numbers the card showed have to be readable. When bot_settings holds a
# ``progress_trace_ids`` list (comma-separated Telegram ids), every card the
# listed users see is recorded — phase, rendered text, percentage, bytes,
# speed, and any edit Telegram rejected. Unset = zero overhead.
_TRACE_IDS: set[int] = set()
_TRACE_READ_AT = 0.0
_TRACE_TABLE_READY = False


def _trace_ids() -> set[int]:
    global _TRACE_IDS, _TRACE_READ_AT
    now = time.monotonic()
    if now - _TRACE_READ_AT < 60:
        return _TRACE_IDS
    _TRACE_READ_AT = now
    try:
        from database.bot_settings import get_setting
        raw = get_setting("progress_trace_ids", "")
        _TRACE_IDS = {int(x) for x in raw.replace(" ", "").split(",") if x.isdigit()}
    except Exception:
        _TRACE_IDS = set()
    return _TRACE_IDS


def _trace_progress(user_id: int, phase: str, text: str, data: dict | None = None,
                    error: str = "") -> None:
    """Queue one trace row without ever blocking the event loop."""
    try:
        if int(user_id) not in _trace_ids():
            return
    except Exception:
        return
    payload = dict(data or {})
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _trace_write(user_id, phase, text, payload, error)
        return
    try:
        loop.run_in_executor(None, _trace_write, user_id, phase, text, payload, error)
    except Exception:
        logger.debug("progress trace dispatch failed", exc_info=True)


def _trace_write(user_id: int, phase: str, text: str, data: dict,
                 error: str = "") -> None:
    global _TRACE_TABLE_READY
    try:
        from database import pg
        if not _TRACE_TABLE_READY:
            pg.execute(
                "CREATE TABLE IF NOT EXISTS progress_trace ("
                "id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, "
                "ts TIMESTAMPTZ NOT NULL DEFAULT now(), phase TEXT, text TEXT, "
                "pct INT, downloaded BIGINT, total BIGINT, speed BIGINT, error TEXT)",
                (),
            )
            _TRACE_TABLE_READY = True
        payload = data or {}
        pg.execute(
            "INSERT INTO progress_trace (user_id, phase, text, pct, downloaded, total, speed, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(user_id), str(phase)[:40], str(text)[:2000],
                int(payload.get("pct") or 0), int(payload.get("downloaded") or 0),
                int(payload.get("total") or 0), int(payload.get("speed") or 0),
                str(error)[:300],
            ),
        )
    except Exception:
        logger.debug("progress trace write failed", exc_info=True)


async def _analyze_with_ticker(status_msg, url, lang):
    """Analyze the link while the status line keeps showing real seconds.

    Analysis is the longest silent step on the production path (a TikTok link
    takes ~8 s on Railway, a YouTube one ~2.5 s), and a frozen
    «🔎 جاري تحليل الرابط...» for that long is what makes the bot feel stuck.
    The line is rewritten every 2 s with the seconds that really elapsed —
    never a made-up percentage.
    """
    base = t(lang, "analyzing")
    started = time.monotonic()
    stop = asyncio.Event()

    async def tick():
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=2.0)
                return
            except asyncio.TimeoutError:
                pass
            elapsed = int(time.monotonic() - started)
            if elapsed < 2 or stop.is_set():
                continue
            await _quiet_edit(
                status_msg.edit_text,
                f"{base}\n⏱ <b>{elapsed}s</b>",
                parse_mode="HTML",
            )

    task = asyncio.create_task(tick())
    try:
        return await analyze_url(url)
    finally:
        stop.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def _quiet_edit(edit_fn, *args, **kwargs):
    """Best-effort status edit: never raise on benign/transient Telegram errors."""
    try:
        return await safe_edit(edit_fn, *args, **kwargs)
    except TelegramError:
        return None


# An explicitly empty inline keyboard is what Telegram treats as "remove the
# inline keyboard". Omitting reply_markup entirely would PRESERVE the 🛑 button
# on terminal cards, letting a stale press reach the next download.
EMPTY_MARKUP = InlineKeyboardMarkup([])


async def _final_edit(edit_fn, text, **kwargs):
    """Edit the action card into a terminal state and drop the 🛑 button.

    Every terminal card (sent / cancelled / busy / too-large / failed) must
    remove the cancel control so no stale 🛑 press can target the user's NEXT
    download.
    """
    kwargs.setdefault("parse_mode", "HTML")
    kwargs["reply_markup"] = EMPTY_MARKUP
    return await _quiet_edit(edit_fn, text, **kwargs)

async def _finish_success_card(status_message, edit_fn, lang):
    """Remove the analysis/progress card after successful media delivery.

    The card may be a thumbnail photo with a caption. Leaving it in the chat
    makes users see an extra image plus the actual downloaded media. Delete it
    on success; retain the old confirmation as a fallback only if Telegram
    refuses deletion.
    """
    try:
        await status_message.delete()
        return True
    except TelegramError:
        await _final_edit(edit_fn, t(lang, "sent"))
        return False


# Telegram rejects edit floods; keep live progress updates at a human-readable
# cadence while every phase transition stays instant (first edit after the
# previous one passes unthrottled because the interval has already elapsed).
_PROGRESS_MIN_INTERVAL = 1.2
# The one frame the user must always see: the transfer finished, with its real
# size and average speed. Allowed sooner than the normal throttle.
_FINAL_FRAME_MIN_INTERVAL = 0.0
# A merge job reports 100% once per stream (video, then audio). Debounce the
# closing frame a little so the card shows the real final size once, instead of
# flashing 2.7 MB and then 3.1 MB.
_FINAL_FRAME_DEBOUNCE = 0.25


def _format_eta(seconds) -> str:
    """Human ETA used in the progress line (e.g. "42s", "3:05", "1:02:03")."""
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return "—"
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}:{secs:02d}"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


class _ProgressUI:
    """Owns the live status card while one download runs.

    * The 🛑 button rides along on EVERY status edit — quiet mode or not — so
      the user always has an escape hatch.
    * Edits are throttled to ``_PROGRESS_MIN_INTERVAL`` because Telegram
      rejects edit floods; the first event after a real gap is sent instantly.
    * Phase transitions (preparing / queue / downloading / processing /
      splitting / uploading / sent) are always shown. The fine-grained
      percentage stream is optional (``show_progress``) and has no effect on
      the cancel button or the phase messages.
    * Progress events are parsed leniently because engines send different
      shapes (dict with missing keys, a bare integer, pct=100 + total=1, or
      ``total=0`` meaning "unknown size").
    * Once ``end_download()`` runs, late progress events are dropped so a
      queued ``pct=100`` can never overwrite the "uploading" message.
    """

    def __init__(self, message, edit_fn, cancel_markup, lang, user_id, *, show_progress=True):
        self.message = message
        self.edit_fn = edit_fn
        self.cancel_markup = cancel_markup
        self.lang = lang
        self.user_id = user_id
        self.show_progress = show_progress
        self.phase = "start"  # start | download | post
        self._finished = False
        self._last_ts = 0.0
        self._last_sig = None
        # The card must never look frozen while the bot is busy with something
        # that has no percentage (link analysis, the audio guard, the Telegram
        # upload). A ticker rewrites the CURRENT phase line with the seconds
        # that really elapsed, and only when no progress event has landed.
        self._phase_text = ""
        self._phase_started = time.monotonic()
        self._ticker = None
        self._pending_final = None
        self._final_task = None
        self._transfer_size = ""
        self._upload_shown = False

    def cancel_check(self):
        """Called from yt-dlp hooks / chunk loops in worker threads."""
        check_cancelled(self.user_id)

    def start_download(self):
        self.phase = "download"

    def end_download(self):
        self.phase = "post"

    def finish(self):
        self._finished = True
        if self._ticker is not None and not self._ticker.done():
            self._ticker.cancel()
        self._ticker = None
        if self._final_task is not None and not self._final_task.done():
            self._final_task.cancel()
        self._final_task = None
        self._pending_final = None

    def start_ticker(self):
        """Keep the card alive during phases that have no percentage."""
        if self._ticker is None or self._ticker.done():
            try:
                self._ticker = asyncio.create_task(self._tick())
            except RuntimeError:
                self._ticker = None

    async def _tick(self):
        try:
            while not self._finished:
                await asyncio.sleep(2.0)
                if self._finished or not self._phase_text:
                    continue
                if (time.monotonic() - self._last_ts) < 2.0:
                    continue  # a real progress edit just landed
                elapsed = int(time.monotonic() - self._phase_started)
                if elapsed < 2:
                    continue
                self._last_ts = time.monotonic()
                await _quiet_edit(
                    self.edit_fn,
                    f"{self._phase_text}\n⏱ <b>{elapsed}s</b>",
                    parse_mode="HTML",
                    reply_markup=self.cancel_markup,
                )
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("phase ticker stopped", exc_info=True)

    def _hold_final(self, text, data):
        """Keep the closing frame for a moment and render the last one."""
        self._pending_final = (text, data)
        if self._final_task is not None and not self._final_task.done():
            self._final_task.cancel()
        try:
            self._final_task = asyncio.create_task(self._flush_final())
        except RuntimeError:
            self._final_task = None

    async def _flush_pending_final(self):
        pending, self._pending_final = self._pending_final, None
        if self._final_task is not None and not self._final_task.done():
            self._final_task.cancel()
        self._final_task = None
        if not pending:
            return
        text, data = pending
        self._last_ts = time.monotonic()
        self._last_sig = "processing"
        self._phase_text = text
        ok = await _quiet_edit(self.edit_fn, text, parse_mode="HTML", reply_markup=self.cancel_markup)
        _trace_progress(self.user_id, "progress:final", text, data,
                        error="" if ok is not None else "edit rejected")

    async def _flush_final(self):
        try:
            await asyncio.sleep(_FINAL_FRAME_DEBOUNCE)
        except asyncio.CancelledError:
            return
        if self._finished:
            return
        await self._flush_pending_final()

    async def status(self, text, signature=None):
        """Show an essential phase line (always includes the 🛑 button)."""
        if self._finished:
            return
        # The transfer's closing frame always lands before the phase that
        # follows it (upload), even when it was still being debounced.
        await self._flush_pending_final()
        if signature and str(signature).startswith("uploading"):
            self._upload_shown = True
        if self._transfer_size and signature and str(signature).startswith("uploading"):
            # The card keeps the size of what was actually downloaded visible
            # while the upload runs, so the number does not vanish in a blink.
            first, sep, rest = text.partition("\n")
            text = f"{first} · {self._transfer_size}{sep}{rest}"
        now = time.monotonic()
        sig = signature or text
        if self._last_sig == sig and (now - self._last_ts) < _PROGRESS_MIN_INTERVAL:
            return
        if text == self._phase_text and (now - self._last_ts) < 0.5:
            return  # the same line twice in a blink is noise, not progress
        self._last_ts = now
        self._last_sig = sig
        self._phase_text = text
        self._phase_started = now
        ok = await _quiet_edit(self.edit_fn, text, parse_mode="HTML", reply_markup=self.cancel_markup)
        _trace_progress(self.user_id, f"status:{self.phase}", text,
                        error="" if ok is not None else "edit rejected")

    @staticmethod
    def _parse(prog):
        """Normalize every progress shape the downloader layers may send."""
        if isinstance(prog, dict):
            def _num(value, default=0.0):
                try:
                    return float(value or 0)
                except (TypeError, ValueError):
                    return default

            return {
                "pct": _num(prog.get("pct", 0)),
                "downloaded": max(0, int(_num(prog.get("downloaded", 0)))),
                "total": max(0, int(_num(prog.get("total", 0)))),
                "speed": max(0.0, _num(prog.get("speed", 0))),
                "eta": max(0, int(_num(prog.get("eta", 0)))),
            }
        try:
            return {"pct": float(prog or 0), "downloaded": 0, "total": 0, "speed": 0.0, "eta": 0}
        except (TypeError, ValueError):
            return None

    async def __call__(self, prog):
        """Progress event scheduled from a downloader worker thread."""
        if self._finished or not self.show_progress:
            return
        data = self._parse(prog)
        if data is None:
            return
        if self.phase != "download":
            # The engine finishes the file and end_download() flips the phase
            # before the queued last progress event is processed. That event is
            # the one carrying 100% and the real size — never drop it, unless
            # the upload line has already replaced the card.
            if not (data["total"] > 0 and int(max(0.0, min(100.0, data["pct"]))) >= 100):
                return
            if self._upload_shown:
                return
        pct = max(0.0, min(100.0, data["pct"]))
        now = time.monotonic()
        # The transfer's LAST frame is the one that must never be dropped: a
        # 1.5 MB TikTok finishes before the throttle window opens, and the user
        # would otherwise jump from "preparing" straight to "uploading" with a
        # single arbitrary percentage in between (or none at all).
        is_final = data["total"] > 0 and int(pct) >= 100
        if (now - self._last_ts) < (_FINAL_FRAME_MIN_INTERVAL if is_final else _PROGRESS_MIN_INTERVAL):
            return

        if data["total"] > 0 and int(pct) >= 100:
            # The closing frame of the transfer: say how much really arrived and
            # how fast, instead of a bare "download complete".
            speed_text = f"{format_size(int(data['speed']))}/s" if data["speed"] > 0 else "—"
            text = t(
                self.lang, "download_complete",
                downloaded=format_size(data["downloaded"]),
                speed=speed_text,
            )
            signature = "processing"
        elif data["total"] > 0:
            bar = make_progress_bar(pct)
            speed_text = f"{format_size(int(data['speed']))}/s" if data["speed"] > 0 else "—"
            text = t(
                self.lang, "downloading",
                bar=bar, percent=int(pct),
                downloaded=format_size(data["downloaded"]),
                total=format_size(data["total"]),
                speed=speed_text,
                eta=_format_eta(data["eta"]),
            )
            signature = f"dl:{int(pct)}"
        else:
            # Content-Length absent: percentage is unknowable — show real bytes
            # downloaded and the current speed, and never fake a % bar.
            speed_text = f"{format_size(int(data['speed']))}/s" if data["speed"] > 0 else "—"
            text = t(
                self.lang, "downloading_unknown_total",
                downloaded=format_size(data["downloaded"]),
                speed=speed_text,
            )
            signature = f"dl-unknown:{data['downloaded'] // (64 * 1024)}"

        if signature == self._last_sig and not is_final:
            return
        if is_final:
            # Debounced so a video+audio merge shows the merged size once.
            self._transfer_size = format_size(int(data["downloaded"]))
            self._hold_final(text, data)
            if self.phase != "download":
                # The transfer is already over: show the closing frame now.
                await self._flush_pending_final()
            return
        self._last_ts = now
        self._last_sig = signature
        self._phase_text = text
        ok = await _quiet_edit(self.edit_fn, text, parse_mode="HTML", reply_markup=self.cancel_markup)
        _trace_progress(self.user_id, "progress", text, data,
                        error="" if ok is not None else "edit rejected")


def _safe_store(fn, *args, **kwargs):
    """Run post-send bookkeeping (cache/DB stats) without failing the download.

    Once the media has been delivered to Telegram, a follow-up failure (cache
    write, stats log, fingerprint index) must NEVER surface as "download
    failed" to the user — the file already arrived.
    """
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        logger.warning("Post-send bookkeeping failed (%s): %s", getattr(fn, "__name__", "fn"), exc)
        return None


async def _safe_vault(context, sent_message):
    """Archive a sent file to the storage channel best-effort.

    A vault failure is cosmetic — it must never mark a delivered file as failed.
    """
    try:
        return await archive_to_vault(context.bot, sent_message)
    except Exception as exc:
        logger.warning("Vault archive failed: %s", exc)
        return None


def _basic_clone_promo_markup(context):
    """Promotion link shown only on completed video deliveries from Basic clones."""
    try:
        pctx = plan_policy.plan_context(context.bot)
        if not pctx.get("is_clone") or str(pctx.get("plan") or "").lower() != plan_policy.PLAN_BASIC:
            return None
        from config.settings import MAIN_BOT_USERNAME
        username = str(MAIN_BOT_USERNAME or "K_J7Bot").strip().lstrip("@")
        if not username:
            return None
        return InlineKeyboardMarkup([[
            inline_button("اصنع بوتك الخاص", url=f"https://t.me/{username}")
        ]])
    except Exception:
        logger.debug("Basic clone promo button unavailable", exc_info=True)
        return None


def _completion_caption(lang: str, settings: dict | None) -> str | None:
    """Completion caption shown on delivered media, honoring ``notify_complete``.

    When the user turns "اكتمال التحميل" off, media is sent with no caption
    instead of the usual brand/completed line.
    """
    if settings and not bool(settings.get("notify_complete", 1)):
        return None
    return t(lang, "completed", bot_name=BOT_DISPLAY_NAME)


def _enforce_user_size(path: str | None, settings: dict | None) -> None:
    """Apply the user's personal max_file_size_mb preference to any media file.

    The global MAX_FILE_SIZE_BYTES cap is enforced inside the downloader; this
    is the per-user limit from Settings -> "الحد الأقصى للحجم", applied uniformly
    to video, audio, image, and every album item before upload.
    """
    if not path or not os.path.exists(path):
        return
    user_max_mb = int((settings or {}).get("max_file_size_mb") or 0)
    if user_max_mb > 0:
        limit_bytes = user_max_mb * 1024 * 1024
        if os.path.getsize(path) > limit_bytes:
            raise FileTooLargeError(os.path.getsize(path), limit_bytes)


def _extract_urls(text: str) -> list[str]:
    """Pull every URL from a message, stripping trailing punctuation."""
    urls = []
    for raw in _URL_RE.findall(text or ""):
        url = raw.strip(".,;:!?)]}>»'\"")
        if is_valid_url(url):
            urls.append(url)
    return urls

async def _upload_with_retry(operation):
    """Run a Telegram upload with retries.

    ``operation`` must be a zero-argument callable returning a fresh awaitable.
    Reusing the same coroutine after a failed await raises runtime errors, so we
    recreate the Telegram request on every retry.
    """
    for attempt in range(UPLOAD_RETRIES):
        try:
            return await operation()
        except (NetworkError, asyncio.TimeoutError) as e:
            if attempt < UPLOAD_RETRIES - 1:
                await asyncio.sleep(UPLOAD_RETRY_DELAY * (attempt + 1))
                continue
            raise e
        except TelegramError:
            raise


async def _upload_cancellable(operation, user_id, poll: float = 0.4):
    """Upload to Telegram, but let 🛑 abort the request that is in flight.

    Telegram reports no upload progress, so this phase only ever shows the
    "uploading" line — but pressing 🛑 there must still do something. The
    upload runs as its own task; a watcher polls the per-user cancel flag and
    cancels the request, so a file the user stopped never lands in the chat.
    A cancel that arrives after the upload already returned changes nothing.
    """
    task = asyncio.create_task(_upload_with_retry(operation))
    try:
        while True:
            done, _pending = await asyncio.wait({task}, timeout=poll)
            if done:
                return task.result()
            if is_cancel_requested(user_id):
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                raise DownloadCancelledError(f"upload cancelled by user {user_id}")
    finally:
        if not task.done():
            task.cancel()


async def process_url(update: Update, context: ContextTypes.DEFAULT_TYPE, user, url: str, msg) -> None:
    """Analyze one URL and present the action card.

    Shared by the normal URL path, /search results, and multi-link messages so
    every entry point behaves identically.
    """
    db_user = get_user(user.id)
    lang = db_user.get("language", "en") if db_user else "en"

    # 🔒 Forced channel subscription — single choke point for single-URL,
    # batch, and search-result analysis. Fail-closed, never bypasses.
    if not await enforce_subscription(update, context, user):
        return

    if is_banned(user.id):
        await msg.reply_text(t(lang, "banned"))
        return

    if not is_valid_url(url):
        await msg.reply_text(t(lang, "invalid_url"))
        return

    # SSRF guard: never let the downloader fetch localhost, cloud metadata or
    # any other internal address. DNS resolution runs in a worker thread, and a
    # slow resolver fails closed (the URL is rejected) rather than blocking.
    try:
        safe_url, _block_reason = await asyncio.wait_for(
            asyncio.to_thread(is_public_url, url), timeout=6
        )
    except asyncio.TimeoutError:
        safe_url = False
    if not safe_url:
        await msg.reply_text(t(lang, "blocked_url"))
        return

    rl = check_rate_limit_detailed(user.id)
    if not rl.allowed:
        if rl.reason == "daily":
            await msg.reply_text(
                t(lang, "rate_limit_daily", limit=DAILY_DOWNLOAD_LIMIT)
            )
        elif rl.reason == "hourly":
            await msg.reply_text(
                t(lang, "rate_limit_hourly", limit=HOURLY_DOWNLOAD_LIMIT)
            )
        else:
            await msg.reply_text(
                t(lang, "rate_limit", seconds=rl.wait_seconds)
            )
        return

    if is_user_busy(user.id):
        await msg.reply_text(t(lang, "queue_full"))
        return

    # 📦 Plan enforcement (Basic vs Pro) — resolved from the RUNNING bot's
    # database row, NEVER from user input. Clone bans and the DB-backed
    # daily counter apply on EVERY entry point (single URL, batch, search).
    pctx = plan_policy.plan_context(context.bot)
    if pctx.get("is_clone"):
        if plan_policy.is_user_banned(pctx["instance_id"], user.id):
            await msg.reply_text(
                "\U0001F6AB تم تعطيل حسابك في هذه النسخة. تواصل مع صاحب النسخة."
            )
            return
        cap = plan_policy.daily_cap(pctx)
        if cap is not None and plan_policy.count_downloads_today(pctx["instance_id"], user.id) >= cap:
            await msg.reply_text(
                f"⏳ وصلت للحد اليومي لخطتك ({cap} تحميلًا). حاول مرة أخرى غدًا."
            )
            return

    status_msg = await msg.reply_text(t(lang, "analyzing"), parse_mode="HTML")
    try:
        info = await _analyze_with_ticker(status_msg, url, lang)
    except Exception as exc:
        logger.exception("URL analysis crashed for %s: %s", url[:120], exc)
        _log_clone_failure(context, user.id, url, summarize_error(exc))
        # Technical reasons are logged server-side only — never shown to users.
        await _quiet_edit(status_msg.edit_text, t(lang, "analysis_failed"), parse_mode="HTML")
        return
    if not info:
        _log_clone_failure(context, user.id, url, "analysis_failed")
        await _quiet_edit(status_msg.edit_text, t(lang, "analysis_failed"), parse_mode="HTML")
        return

    if info.get("error_reason") and not (info.get("downloadable", True) or info.get("album_items")):
        _log_clone_failure(context, user.id, url,
                           str(info.get("user_message_key") or info.get("error_reason")),
                           platform=str(info.get("platform") or ""))
        await _quiet_edit(status_msg.edit_text, _friendly_error(lang, info), parse_mode="HTML")
        return

    context.user_data["current_info"] = info
    token = uuid.uuid4().hex[:10]
    context.user_data[f"info:{token}"] = info
    media_type = info.get("media_type", "video")
    qualities = info.get("qualities", [])
    title = truncate_title(info.get("title", "Unknown"))
    uploader = info.get("uploader", "Unknown")
    duration = info.get("duration", "Unknown")
    platform = info.get("platform", "")
    platform_emoji = get_platform_emoji(platform)

    album_count = len(info.get("album_items") or [])
    keyboard = _build_action_keyboard(media_type, qualities, lang, album_count=album_count, info=info, token=token,
                                      plan=(pctx.get("plan") if pctx.get("is_clone") else None))
    caption = t(lang, "video_info",
                title=escape(title), uploader=escape(uploader),
                duration=escape(duration),
                platform=escape(f"{platform_emoji} {platform}"))
    caption += render_intelligence_html(info.get("intelligence"), lang)
    if media_type == "album" and album_count:
        caption += f"\n📂 <b>Items:</b> {album_count}"

    if info.get("thumbnail"):
        try:
            await msg.reply_photo(
                photo=info["thumbnail"],
                caption=caption,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
            await status_msg.delete()
            return
        except Exception:
            pass

    await _quiet_edit(status_msg.edit_text, caption, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(keyboard))


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = (update.message.text or "").strip()
    urls = _extract_urls(text)
    url = urls[0] if urls else text
    await process_url(update, context, user, url, update.message)


async def handle_batch_urls(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Process multiple URLs from a single message, one card per link."""
    user = update.effective_user
    # 🔒 Forced channel subscription — checked before the batch banner so a
    # non-subscriber never sees partial processing of their message.
    if not await enforce_subscription(update, context, user):
        return
    text = (update.message.text or "").strip()
    # Plan batch cap — server-side, from the RUNNING bot's instance row:
    # Basic 3 links / Pro 10 / main the global setting. Never the raw global.
    pctx = plan_policy.plan_context(context.bot)
    batch_limit = plan_policy.batch_cap(pctx)
    all_urls = _extract_urls(text)
    urls = all_urls[:batch_limit]

    if not urls:
        await process_url(update, context, user, text, update.message)
        return

    db_user = get_user(user.id)
    lang = db_user.get("language", "en") if db_user else "en"

    if is_banned(user.id):
        await update.message.reply_text(t(lang, "banned"))
        return

    if pctx.get("is_clone") and plan_policy.is_user_banned(pctx["instance_id"], user.id):
        await update.message.reply_text("\U0001F6AB تم تعطيل حسابك في هذه النسخة.")
        return

    await update.message.reply_text(
        t(lang, "batch_start", count=len(urls)),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    if len(all_urls) > batch_limit and pctx.get("is_clone"):
        plan_label = plan_policy.PLAN_LABELS.get(pctx["plan"], "")
        await update.message.reply_text(
            f"✂️ خطتك ({plan_label}) تسمح بـ {batch_limit} روابط في الدفعة الواحدة — "
            f"تم تجاهل {len(all_urls) - batch_limit} رابطًا."
        )

    for url in urls:
        if not is_valid_url(url):
            await update.message.reply_text(
                t(lang, "batch_invalid", url=escape(url[:80])),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            continue
        await process_url(update, context, user, url, update.message)

def _log_clone_failure(context, user_id: int, url: str, reason: str,
                       platform: str = "") -> None:
    """Record a failed attempt for the Pro panel's failure stats.

    Clone instances ONLY (instance_id-scoped); the main bot is skipped so the
    table can't grow unbounded there. Stores the platform + a short safe
    reason — NEVER the full URL, tokens, or user content.
    """
    try:
        pctx = plan_policy.plan_context(context.bot)
        if not pctx.get("is_clone"):
            return
        plat = (platform or "").strip()
        if not plat:
            try:
                plat = url.split("/")[2][:40] if "//" in url else ""
            except Exception:
                plat = ""
        plan_policy.log_download_failure(
            int(user_id), int(pctx.get("instance_id") or 0), plat,
            str(reason or "unknown")[:160])
    except Exception:
        logger.debug("clone failure logging skipped", exc_info=True)


def _friendly_error(lang: str, info: dict) -> str:
    reason = info.get("user_message_key") or info.get("error_reason") or "analysis_failed"
    if reason == "spotify_metadata_only":
        return t(lang, "spotify_metadata_only")
    if reason in {"spotify_drm_protected", "private_or_login_required"}:
        return t(lang, "spotify_drm_protected")
    if reason == "login_or_age_or_private_required":
        return (
            "🛡 <b>يوتيوب منع تنزيل هذا المحتوى</b>\n\n"
            "يتطلب الفيديو تسجيل دخول، أو أنه مقيد بعمر/منطقة، أو أنه خاص.\n"
            "جرّب رابطًا آخر — المحتوى العام غير المقيد يعمل مباشرة."
        )
    if reason == "region_or_availability_blocked":
        return t(lang, "region_blocked")
    if reason == "removed_or_not_found":
        return t(lang, "removed_or_not_found")
    if reason == "media_unavailable":
        text = t(lang, "media_unavailable")
        if text and text != "media_unavailable":
            return text
    if reason == "platform_needs_session":
        # Same shape as platform_blocked: one sentence for any platform that
        # only serves media to a signed-in session or in another region.
        return t(lang, "platform_needs_session", platform=info.get("platform") or "الموقع")
    if reason == "platform_blocked":
        # One sentence for any platform that refuses this server, with the name
        # the result carries, so a new walled engine needs no new copy.
        return t(lang, "platform_blocked", platform=info.get("platform") or "الموقع")
    if isinstance(reason, str) and reason.startswith(("tiktok_", "ig_", "fb_", "yt_", "tw_", "pin_", "rd_", "sc_", "th_", "vm_", "vimeo_", "rumble_", "odysee_", "lbry_", "tumblr_", "bilibili_")):
        text = t(lang, reason)
        if text and text != reason:
            return text
    # Unknown/unmapped reasons fall back to a generic friendly message — the
    # raw technical text stays in the logs, never in a user's chat.
    return t(lang, "analysis_failed")


def _safe_upload_name(value: str, limit: int = 50) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in " ._-" else "_" for ch in str(value or "media"))
    cleaned = "_".join(cleaned.split()).strip("._-")
    return (cleaned or "media")[:limit]


def _cleanup_file(path: str | None) -> None:
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.debug("Temp cleanup failed for %s: %s", path, exc)


def _quality_height(label: str) -> int:
    try:
        return int(str(label).lower().replace("p", "").strip())
    except Exception:
        return 0


def _pick_smart_download(info: dict, settings: dict | None = None,
                         max_height: int | None = None) -> tuple[bool, bool, bool, str]:
    """Return (is_audio, is_image, is_album, quality_label) for one-tap smart mode.

    Honors the user's saved preferences: delivery_mode=audio forces MP3
    extraction, video_quality selects a specific default, audio_quality is
    applied by the caller (bitrate mapping).

    ``max_height`` is the PLAN ceiling (Basic: 720). Open-ended choices
    ('best'/'highest') and any specific pick above the ceiling collapse to
    the ceiling label; the engine then takes the best format at-or-below it.
    """
    settings = settings or {}
    media_type = info.get("media_type", "video")
    if media_type == "audio":
        return True, False, False, "audio"
    if media_type == "image":
        return False, True, False, "image"
    if media_type == "album":
        return False, False, True, "album"

    # User chose "استخراج الصوت" as the default delivery for videos.
    if str(settings.get("delivery_mode") or "video") == "audio":
        return True, False, False, "audio"

    vq = str(settings.get("video_quality") or "auto").lower()
    qualities = info.get("qualities") or []
    _cap_label = f"{max_height}p" if max_height else "best"

    if vq in ("highest", "best", "max"):
        return False, False, False, _cap_label

    if vq == "auto":
        intel = info.get("intelligence") or {}
        risk = str(intel.get("risk") or "unknown").lower()
        if risk == "high" or "Long video" in " • ".join(intel.get("badges") or []):
            return True, False, False, "audio"
        if risk == "medium" and qualities:
            safe_quality = None
            for q in sorted(qualities, key=lambda item: _quality_height(item.get("label", "0p")), reverse=True):
                label = q.get("label", "")
                if _quality_height(label) <= (max_height or 720):
                    safe_quality = label
                    break
            if safe_quality:
                return False, False, False, safe_quality
        best_quality = intel.get("best_quality") or "best"
        if not best_quality or best_quality == "best":
            return False, False, False, _cap_label
        bq = str(best_quality)
        if max_height and _quality_height(bq) > max_height:
            bq = f"{max_height}p"
        return False, False, False, bq

    # Specific choices: 360p / 480p / 720p / 1080p — exact match, else the
    # nearest available height under it, else the lowest available. A pick
    # above the plan ceiling is treated as the ceiling itself.
    wanted = _quality_height(vq)
    if max_height and wanted and wanted > max_height:
        wanted = max_height
    exact = next((q.get("label") for q in qualities if str(q.get("label", "")).lower() == vq), None)
    if exact and not (max_height and _quality_height(exact) > max_height):
        return False, False, False, exact
    lower = [q for q in qualities
             if 0 < _quality_height(q.get("label", "")) <= (wanted or 10 ** 9)
             and not (max_height and _quality_height(q.get("label", "")) > max_height)]
    if lower:
        chosen = max(lower, key=lambda q: _quality_height(q.get("label", "0p")))
        return False, False, False, chosen.get("label", _cap_label)
    if qualities:
        allowed = [q for q in qualities
                   if not (max_height and _quality_height(q.get("label", "")) > max_height)] or qualities
        chosen = min(allowed, key=lambda q: (_quality_height(q.get("label", "0p")) or 10 ** 9))
        label = chosen.get("label", _cap_label)
        if max_height and _quality_height(label) > max_height:
            label = f"{max_height}p"
        return False, False, False, label
    return False, False, False, _cap_label


def _resolve_download_choice(data: str, info: dict, settings: dict | None, plan=None) -> tuple[bool, bool, bool, str, str, str]:
    """Decide (is_audio, is_image, is_album, quality_label, audio_bitrate, delivery_mode).

    Pure of the Telegram query so every button mapping is unit-testable:

      * Smart Download honors ``video_quality`` + ``delivery_mode=audio`` +
        the auto-intelligence downgrade logic.
      * Explicit video/image/album buttons are their own quality and are never
        silently converted into MP3 by the delivery-mode default.
      * Audio ``quality_label`` is bitrate-specific (``audio_128``/``audio_192``/
        ``audio_320``) — the cache, history, and content-fingerprint keys all use
        this label, so a 320kbps cached file is never served back to a user who
        has since lowered ``audio_quality``. Without this, the audio-quality
        button would be saved but have NO real effect on cache hits.
    """
    settings = settings or {}
    user_audio_br = str(AUDIO_QUALITY_BITRATE.get(settings.get("audio_quality", "normal"), 192))
    # 🔊 Plan audio ceiling (Basic = 192kbps): a preference saved anywhere —
    # even "high" (320) set on the main bot — is clamped inside a Basic clone.
    user_audio_br = str(plan_policy.clamp_audio_bitrate(user_audio_br, plan))
    preferred_delivery = str(settings.get("delivery_mode") or "video")

    if data == "dl_smart":
        is_audio, is_image, is_album, quality_label = _pick_smart_download(info, settings)
        audio_bitrate = user_audio_br
        delivery_mode = preferred_delivery
        if is_audio:
            quality_label = f"audio_{audio_bitrate}"
        return is_audio, is_image, is_album, quality_label, audio_bitrate, delivery_mode

    is_audio = data in {"dl_audio", "dl_audio_320"}
    is_image = data == "dl_image"
    is_album = data == "dl_album"
    # "إرسال كملف" honored for explicit video choices too; only "استخراج
    # الصوت" stays Smart-Download-only (an explicit video button must never
    # silently turn into an MP3).
    delivery_mode = "video" if preferred_delivery == "audio" else preferred_delivery
    if is_audio:
        audio_bitrate = AUDIO_BITRATE_HIGH if data == "dl_audio_320" else user_audio_br
        # Plan ceiling applies to the EXPLICIT 320 button as well — a stale
        # (pre-downgrade) or forged dl_audio_320 callback can't stream above
        # the plan's cap; the visible button label is clamped to match.
        audio_bitrate = str(plan_policy.clamp_audio_bitrate(audio_bitrate, plan))
        quality_label = f"audio_{audio_bitrate}"
    else:
        quality_label = "image" if is_image else data.replace("dl_video_", "")
        audio_bitrate = user_audio_br
    return is_audio, is_image, is_album, quality_label, audio_bitrate, delivery_mode


def _callback_matches_media(data: str, info: dict) -> bool:
    media_type = info.get("media_type", "video")
    if data in {"dl_unavailable", "dl_cancel"}:
        return True
    if data == "dl_smart":
        return media_type in {"video", "audio", "image", "album"}
    if media_type == "video":
        return data in {"dl_audio", "dl_audio_320"} or data.startswith("dl_video_")
    if media_type == "audio":
        return data == "dl_audio"
    if media_type == "image":
        return data == "dl_image"
    if media_type == "album":
        return data == "dl_album"
    return False


def _build_action_keyboard(
    media_type: str, qualities: list, lang: str, album_count: int = 0, info: dict | None = None,
    token: str | None = None, plan=None,
) -> list:
    """Build clear download actions, including MP3/audio-only for videos."""
    suffix = f"|{token}" if token else ""
    keyboard = []
    if info and info.get("downloadable") is False:
        keyboard.append([inline_button(t(lang, "why_no_download"), callback_data=f"dl_unavailable{suffix}")])
        return keyboard
    if media_type == "video":
        keyboard.append([
            inline_button("⚡ Smart Download", callback_data=f"dl_smart{suffix}"),
        ])
        keyboard.append([
            inline_button(t(lang, "best_quality"), callback_data=f"dl_video_best{suffix}"),
            inline_button("🎧 MP3 / صوت فقط", callback_data=f"dl_audio{suffix}"),
        ])
        _acap = plan_policy.audio_cap(plan)
        _hi_label = (f"🎵 MP3 {_acap}kbps — أعلى نقاء لخطتك"
                     if _acap else "🎵 MP3 320kbps — أعلى نقاء")
        keyboard.append([
            inline_button(_hi_label, callback_data=f"dl_audio_320{suffix}"),
        ])
        real_qualities = [
            q for q in (qualities or [])
            if _quality_height(q.get("label", "")) > 0
        ]
        # Plan ceiling in the OFFERED list too: a Basic clone never sees a
        # 1080p button it can't actually use (the final server-side clamp
        # still guards stale/forged callbacks — this is honest UI on top).
        _vcap = (plan_policy.limits(plan).get("max_video_height") or 0) if plan is not None else 0
        if _vcap:
            real_qualities = [
                q for q in real_qualities
                if _quality_height(q.get("label", "")) <= _vcap
            ]
        for q in real_qualities:
            # Show the real size when the engine measured it, so the choice is
            # informed before the transfer starts (never an invented number).
            label = f"📹 {q['label']}"
            if q.get("filesize_text"):
                label += f" · {q['filesize_text']}"
            keyboard.append([
                inline_button(label, callback_data=f"dl_video_{q['label']}{suffix}"),
            ])
    elif media_type == "audio":
        keyboard.append([inline_button(t(lang, "download_audio"), callback_data=f"dl_audio{suffix}")])
    elif media_type == "image":
        keyboard.append([inline_button(t(lang, "download_image"), callback_data=f"dl_image{suffix}")])
    elif media_type == "album":
        label = t(lang, "download_album")
        if album_count:
            label = f"{label} ({album_count})"
        keyboard.append([inline_button(label, callback_data=f"dl_album{suffix}")])
    return keyboard

async def download_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    db_user = get_user(user.id)
    lang = db_user.get("language", "en") if db_user else "en"
    settings = get_user_settings(user.id)
    data = query.data

    # 🔒 Forced channel subscription — re-verified on every download press too
    # (a stale action card from before the rule changed must not still work).
    if not await enforce_subscription(update, context, user):
        return

    # Batch/search messages embed a per-message token so each inline keyboard
    # binds to its own analysis even when several cards are present.
    token = None
    if "|" in data:
        data, token = data.split("|", 1)

    if data == "dl_cancel":
        await query.answer()
        edit_fn = query.edit_message_caption if query.message.caption else query.edit_message_text
        await _quiet_edit(edit_fn, t(lang, "cancelled"))
        return

    if data.split("|", 1)[0] == "dl_stop":
        # 🛑 pressed while a download is running: flag it so every download
        # loop (yt-dlp hook, CDN chunk loop, fallback matrix, album items)
        # aborts at its next checkpoint. The running task then edits the card
        # to the final "download cancelled" message and cleans temp files.
        #
        # A stale press on a card that already finished must NOT resurrect the
        # cancel flag for the user's NEXT download, so it is rejected here
        # while the per-user lock is free. Repeated presses while the stop is
        # being processed just answer "already stopping" without re-editing.
        if not is_user_busy(user.id):
            await query.answer(t(lang, "no_active_download"), show_alert=True)
            return
        already_flagged = is_cancel_requested(user.id)
        request_cancel(user.id)
        await query.answer(t(lang, "already_cancelling") if already_flagged else t(lang, "cancelling"))
        if not already_flagged:
            edit_fn = query.edit_message_caption if query.message.caption else query.edit_message_text
            await _quiet_edit(edit_fn, t(lang, "cancelling"), parse_mode="HTML")
        return

    if token:
        info = context.user_data.get(f"info:{token}")
    else:
        info = context.user_data.get("current_info")
    if not info:
        await query.answer(t(lang, "session_expired"), show_alert=True)
        return

    if data == "dl_unavailable" or info.get("downloadable") is False:
        await query.answer(t(lang, "spotify_download_unavailable_alert"), show_alert=True)
        edit_fn = query.edit_message_caption if query.message.caption else query.edit_message_text
        await _quiet_edit(edit_fn, _friendly_error(lang, info), parse_mode="HTML")
        return

    if not try_acquire_user_download(user.id):
        await query.answer(t(lang, "queue_full"), show_alert=True)
        return

    rl = check_rate_limit_detailed(user.id)
    if not rl.allowed:
        if rl.reason == "daily":
            await query.answer(t(lang, "rate_limit_daily", limit=DAILY_DOWNLOAD_LIMIT), show_alert=True)
        elif rl.reason == "hourly":
            await query.answer(t(lang, "rate_limit_hourly", limit=HOURLY_DOWNLOAD_LIMIT), show_alert=True)
        else:
            await query.answer(t(lang, "rate_limit", seconds=rl.wait_seconds), show_alert=True)
        release_user_download(user.id)
        return

    # 📦 Plan enforcement on EVERY button press — ban + DB-backed daily
    # counter, resolved from the running bot's instance row.
    pctx = plan_policy.plan_context(context.bot)
    if pctx.get("is_clone"):
        if plan_policy.is_user_banned(pctx["instance_id"], user.id):
            await query.answer("\U0001F6AB تم تعطيل حسابك في هذه النسخة.", show_alert=True)
            release_user_download(user.id)
            return
        cap = plan_policy.daily_cap(pctx)
        if cap is not None and plan_policy.count_downloads_today(pctx["instance_id"], user.id) >= cap:
            await query.answer(f"⏳ وصلت للحد اليومي لخطتك ({cap} تحميلًا).", show_alert=True)
            release_user_download(user.id)
            return
        # Clone-level default quality (set by the Pro owner) applies only
        # when the user hasn't chosen their own preference.
        cdq = plan_policy.get_clone_setting(pctx["instance_id"], "default_quality", "")
        if cdq and cdq != "auto" and str(settings.get("video_quality") or "auto") == "auto":
            settings = dict(settings)
            settings["video_quality"] = cdq
        # Plan ceiling at DOWNLOAD time: a preference saved elsewhere (e.g.
        # 1080p on the main bot) can never lift a Basic clone above 720p —
        # server-side, on every press, regardless of where it was stored.
        _vq = str(settings.get("video_quality") or "auto")
        _clamped = plan_policy.clamp_quality(_vq, pctx["plan"])
        if _clamped != _vq:
            settings = dict(settings)
            settings["video_quality"] = _clamped

    allowed_prefixes = ("dl_video_",)
    allowed_exact = {"dl_smart", "dl_audio", "dl_audio_320", "dl_image", "dl_album", "dl_unavailable"}
    if data not in allowed_exact and not data.startswith(allowed_prefixes):
        await query.answer(t(lang, "session_expired"), show_alert=True)
        release_user_download(user.id)
        return
    if not _callback_matches_media(data, info):
        await query.answer(t(lang, "session_expired"), show_alert=True)
        release_user_download(user.id)
        return

    await query.answer()
    smart_mode = data == "dl_smart"

    # Single source of truth for button -> behavior mapping. The same pure,
    # unit-tested resolver the settings docs describe is used live, so every
    # saved preference is guaranteed to apply:
    #   * audio_quality -> bitrate-specific quality_label (audio_128/192/320),
    #     which keys the cache — changing audio quality can never serve a
    #     stale file rendered at the old bitrate.
    #   * delivery_mode -> "file" sends documents, "audio" drives Smart MP3.
    #   * video_quality -> Smart Download's default quality.
    is_audio, is_image, is_album, quality_label, audio_bitrate, delivery_mode = (
        _resolve_download_choice(data, info, settings,
                                 plan=(pctx.get("plan") if pctx.get("is_clone") else None))
    )

    # Plan quality ceiling — ONE final server-side clamp covering every
    # button path (smart / explicit dl_video_*): Basic never exceeds 720p,
    # even if the card offered a higher format or the callback was forged.
    if pctx.get("is_clone") and not is_audio and not is_image and not is_album:
        _mh = (pctx.get("limits") or {}).get("max_video_height")
        if _mh:
            _qh = _quality_height(quality_label)
            if str(quality_label).lower() in ("best", "highest", "max") or (_qh and _qh > _mh):
                quality_label = f"{_mh}p"

    if smart_mode and not is_audio:
        try:
            edit_fn = query.edit_message_caption if query.message.caption else query.edit_message_text
            chosen = "image" if is_image else ("album" if is_album else f"video {quality_label}")
            await _quiet_edit(edit_fn, f"⚡ <b>Smart Download selected:</b> {chosen}", parse_mode="HTML")
        except Exception:
            pass

    if is_album:
        cached_album = get_cached_album(info["url"])
        if cached_album and len(cached_album) >= 2:
            try:
                edit_fn = query.edit_message_caption if query.message.caption else query.edit_message_text
                await _quiet_edit(edit_fn, t(lang, "from_cache"), parse_mode="HTML")
                media_group = []
                for i, it in enumerate(cached_album[:ALBUM_MAX_ITEMS]):
                    caption = _completion_caption(lang, settings) if i == 0 else None
                    if it.get("type") == "video":
                        media_group.append(InputMediaVideo(media=it["file_id"], caption=caption, parse_mode="HTML" if caption else None, supports_streaming=True))
                    else:
                        media_group.append(InputMediaPhoto(media=it["file_id"], caption=caption, parse_mode="HTML" if caption else None))
                await _upload_with_retry(lambda: query.message.reply_media_group(media=media_group))
                _safe_store(increment_downloads, user.id)
                release_user_download(user.id)
                return
            except TelegramError as e:
                logger.warning("Stale album cache for %s: %s", info["url"][:80], e)
                invalidate_cache(info["url"], "album", "album")

    media_kind = "audio" if is_audio else ("image" if is_image else "video")
    cached = resolve_cached_delivery(
        info["url"], quality_label, media_kind,
        platform=info.get("platform") or "",
        media_id=str(info.get("media_id") or ""),
    )
    if cached and cached.get("file_id"):
        try:
            edit_fn = query.edit_message_caption if query.message.caption else query.edit_message_text
            await _quiet_edit(edit_fn, t(lang, "from_cache"), parse_mode="HTML")
            delivered = False
            # Prefer vault copy_message (durable CDN path)
            if cached.get("vault_chat_id") and cached.get("vault_message_id"):
                try:
                    await deliver_from_vault(
                        context.bot, query.message.chat_id,
                        int(cached["vault_chat_id"]), int(cached["vault_message_id"]),
                    )
                    delivered = True
                except TelegramError as ve:
                    logger.warning("Vault deliver failed, trying file_id: %s", ve)
            if not delivered:
                fid = cached["file_id"]
                brand_caption = _completion_caption(lang, settings)
                if is_audio:
                    await query.message.reply_audio(audio=fid, caption=brand_caption)
                elif is_image:
                    await query.message.reply_photo(photo=fid, caption=brand_caption)
                elif delivery_mode == "file":
                    await query.message.reply_document(document=fid, caption=brand_caption, reply_markup=_basic_clone_promo_markup(context))
                else:
                    await query.message.reply_video(video=fid, caption=brand_caption, reply_markup=_basic_clone_promo_markup(context))
            _safe_store(increment_downloads, user.id)
            release_user_download(user.id)
            return
        except TelegramError as e:
            logger.warning("Stale cache for %s (%s): %s", info["url"][:80], quality_label, e)
            invalidate_cache(info["url"], quality_label, media_kind)

    # Consume rate-limit windows atomically when a real download starts
    # (cache hits do not consume). Closes double-click races.
    if not mark_download(user.id):
        await query.answer(t(lang, "rate_limit", seconds=1), show_alert=True)
        release_user_download(user.id)
        return

    progress_msg = query.message
    file_path = None
    edit_fn = query.edit_message_caption if progress_msg.caption else progress_msg.edit_text

    # 🛑 Cancel support: a cancel button rides along on every status edit while
    # the download runs; pressing it sets the per-user cancel flag that every
    # download loop checks (yt-dlp progress hook, CDN chunk loop, fallback
    # matrix, album items, pre-upload checkpoints).
    cancel_markup = InlineKeyboardMarkup([
        [inline_button(t(lang, "cancel_download_button"), callback_data="dl_stop")]
    ])
    clear_cancel(user.id)

    # Live % updates honour the two "quiet" toggles; essential phase lines and
    # the 🛑 button do NOT — quiet mode must never remove the cancel control.
    show_progress = bool(settings.get("notify_progress", 1)) and not bool(settings.get("quiet_mode"))
    ui = _ProgressUI(progress_msg, edit_fn, cancel_markup, lang, user.id, show_progress=show_progress)
    ui.start_ticker()

    # Distinct phase: preparing the download — shown even in quiet mode so the
    # user knows the job is alive and can cancel it.
    await ui.status(t(lang, "preparing_download"))

    # Global concurrency gate — distinct queue-wait phase, also always shown
    # (with 🛑) because waiting for a slot must not trap the user.
    if bool(settings.get("notify_queue", 1)):
        try:
            in_use, max_slots = active_global_slots()
            if in_use >= max_slots:
                await ui.status(t(lang, "queue_wait", current=in_use, maximum=max_slots))
        except Exception:
            pass

    try:
        async with download_slot(timeout=180):
            # A 🛑 pressed while this job waited for a slot must not start the
            # download at all.
            check_cancelled(user.id)
            await _run_download(query, context, info, user, lang, quality_label,
                                is_audio, is_image, is_album, ui,
                                audio_bitrate=audio_bitrate, delivery_mode=delivery_mode,
                                settings=settings)
        # On success, remove the original thumbnail/action card so the chat
        # contains only the media the user requested (not a second image/card).
        # Deleting also removes the stale 🛑 control.
        await _finish_success_card(progress_msg, edit_fn, lang)
    except DownloadCancelledError:
        logger.info("Download cancelled by user=%s url=%s", user.id, str(info.get("url", ""))[:120])
        await _final_edit(edit_fn, t(lang, "download_cancelled"))
    except asyncio.TimeoutError:
        await _final_edit(edit_fn, t(lang, "server_busy"))
    except FileTooLargeError as exc:
        # Report the limit that ACTUALLY rejected the file: the user's
        # personal max_file_size_mb (from Settings) or Telegram's global cap.
        # Previously the user's limit was shown whenever it was set, even when
        # the global cap was the one that fired — a misleading message.
        user_max = int(settings.get("max_file_size_mb") or 0)
        user_limit_bytes = user_max * 1024 * 1024 if user_max > 0 else 0
        if exc.limit_bytes and user_limit_bytes and exc.limit_bytes == user_limit_bytes:
            limit_text = format_size(exc.limit_bytes)
            await _final_edit(
                edit_fn,
                t(lang, "file_too_large_user", max_size=limit_text),
            )
        else:
            limit_bytes = exc.limit_bytes or MAX_FILE_SIZE_MB * 1024 * 1024
            await _final_edit(
                edit_fn,
                t(lang, "file_too_large", max_size=format_size(limit_bytes)),
            )
    except Exception as e:
        logger.exception("Download error for user=%s url=%s: %s", user.id, str(info.get("url", ""))[:120], e)
        # CDN segment rejection (expired token / geo-block / rate-limit) gets a
        # short, human, actionable message; YouTube bot-checks and unavailable
        # formats get their own clear message; every other failure gets a plain
        # "try again". The FULL technical reason lives only in the server logs
        # and the clone-failure records — NEVER in the user's chat.
        empty_cdn = is_cdn_rejection(e)
        _low = str(e or "").lower()
        bot_check = bool(getattr(e, "bot_check", False)) or any(k in _low for k in (
            "sign in to confirm", "not a bot", "login required",
            "age-restricted", "members-only",
        ))
        format_exhausted = bool(getattr(e, "format_exhausted", False))
        yt_blocked = bot_check or format_exhausted or "requested format is not available" in _low
        reason = (
            "cdn_rejected" if empty_cdn
            else ("yt_bot_check" if bot_check else "yt_unavailable" if yt_blocked else summarize_error(e))
        )
        _log_clone_failure(context, user.id, str(info.get("url") or ""), reason,
                           platform=str(info.get("platform") or ""))
        try:
            if empty_cdn:
                await _final_edit(edit_fn, t(lang, "cdn_rejected"))
            elif yt_blocked:
                # Locale-driven: the YouTube codes now have Arabic/English copy.
                key = "yt_bot_check" if bot_check else "yt_unavailable"
                msg = t(lang, key)
                if not msg or msg == key:
                    msg = (
                        "🛡 <b>يوتيوب طلب تسجيل دخول أو تحقّقًا بشريًا لهذا الفيديو.</b>\n"
                        "البوت لا يستطيع تجاوز هذا الحاجز تلقائيًا. جرّب رابطًا آخر أو أعد المحاولة لاحقًا."
                    )
                await _final_edit(edit_fn, msg)
            else:
                await _final_edit(edit_fn, t(lang, "download_failed"))
        except Exception:
            # Never let a failed status edit mask the original download error.
            try:
                await _final_edit(edit_fn, t(lang, "download_failed"))
            except Exception:
                pass
    finally:
        ui.finish()
        release_user_download(user.id)
        clear_cancel(user.id)
        if file_path and os.path.exists(file_path):
            _cleanup_file(file_path)


async def _run_download(query, context, info, user, lang, quality_label,
                        is_audio, is_image, is_album, ui,
                        audio_bitrate: str | None = None, delivery_mode: str = "video",
                        settings: dict | None = None):
    file_path = None
    complete_caption = _completion_caption(lang, settings)

    try:
        title = info.get("title", "Unknown")
        platform = info.get("platform", "")
        ui.start_download()

        if is_album:
            items = info.get("album_items") or []
            if not items:
                raise Exception("Album has no items")

            async def album_progress(prog):
                try:
                    # Only per-item notifications carry "album_index". The
                    # individual yt-dlp/CND progress events forwarded by
                    # download_video/download_image for the CURRENT item must
                    # be ignored here so they never overwrite the correct
                    # "item X/N" line with a bogus 0/N.
                    if not isinstance(prog, dict) or "album_index" not in prog:
                        return
                    idx = prog.get("album_index", 0)
                    tot = prog.get("album_total", len(items))
                    txt = t(lang, "album_downloading", current=idx, total=tot)
                    await ui.status(txt, signature=f"album:{idx}")
                except Exception:
                    pass

            # Albums download item-by-item; give the item loop the same 🛑
            # semantics as the single-file paths.
            album_progress.cancel_check = ui.cancel_check

            await ui.status(t(lang, "preparing_download"), signature="preparing-album")
            downloaded = await download_album(items, album_progress)
            ui.end_download()
            if not downloaded:
                raise Exception("Album download failed")

            for _item in downloaded:
                _enforce_user_size(_item.get("path"), settings)
            check_cancelled(user.id)

            await ui.status(
                t(lang, "album_uploading", count=len(downloaded)),
                signature="album-uploading",
            )

            # Telegram media groups require 2–10 items. Single item → normal send.
            try:
                if len(downloaded) == 1:
                    item = downloaded[0]
                    safe_title = _safe_upload_name(item.get("title") or title or "media", 40)

                    if item["type"] == "image":
                        async def _send_single_photo():
                            with open(item["path"], "rb") as fh:
                                return await query.message.reply_photo(
                                    photo=InputFile(fh, filename=f"{safe_title}.jpg"),
                                    caption=complete_caption,
                                )

                        sent = await _upload_cancellable(_send_single_photo, user.id)
                        _safe_store(
                            set_cache,
                            info["url"], quality_label, "image",
                            sent.photo[-1].file_id, title, platform,
                        )
                    else:
                        async def _send_single_video():
                            with open(item["path"], "rb") as fh:
                                return await query.message.reply_video(
                                    video=InputFile(fh, filename=f"{safe_title}.mp4"),
                                    caption=complete_caption,
                                    supports_streaming=True,
                                )

                        sent = await _upload_cancellable(_send_single_video, user.id)
                        _safe_store(
                            set_cache,
                            info["url"], quality_label, "video",
                            sent.video.file_id, title, platform,
                        )
                else:
                    async def _send_album_group():
                        open_handles = []
                        try:
                            media_group = []
                            for i, item in enumerate(downloaded[:ALBUM_MAX_ITEMS]):
                                fh = open(item["path"], "rb")
                                open_handles.append(fh)
                                caption = complete_caption if i == 0 else None
                                safe_title = _safe_upload_name(item.get("title") or title or "media", 40)
                                if item["type"] == "image":
                                    media_group.append(
                                        InputMediaPhoto(
                                            media=InputFile(fh, filename=f"{safe_title}_{i + 1}.jpg"),
                                            caption=caption,
                                            parse_mode="HTML" if caption else None,
                                        )
                                    )
                                else:
                                    media_group.append(
                                        InputMediaVideo(
                                            media=InputFile(fh, filename=f"{safe_title}_{i + 1}.mp4"),
                                            caption=caption,
                                            parse_mode="HTML" if caption else None,
                                            supports_streaming=True,
                                        )
                                    )
                            return await query.message.reply_media_group(media=media_group)
                        finally:
                            for fh in open_handles:
                                try:
                                    fh.close()
                                except Exception:
                                    pass

                    sent_msgs = await _upload_cancellable(_send_album_group, user.id)
                    if sent_msgs:
                        album_entries = []
                        for msg in sent_msgs:
                            if msg.photo:
                                album_entries.append({"file_id": msg.photo[-1].file_id, "type": "image"})
                            elif msg.video:
                                album_entries.append({"file_id": msg.video.file_id, "type": "video"})
                        if len(album_entries) >= 2:
                            _safe_store(set_cache_album, info["url"], album_entries, title, platform)
                        elif album_entries:
                            _safe_store(
                                set_cache,
                                info["url"], quality_label, album_entries[0]["type"],
                                album_entries[0]["file_id"], title, platform,
                            )
            finally:
                for item in downloaded:
                    p = item.get("path")
                    if p and os.path.exists(p):
                        _cleanup_file(p)
                file_path = None

        elif is_image:
            await ui.status(t(lang, "preparing_download"), signature="preparing-image")
            file_path = await download_image(info["url"], info.get("image_url"), ui)
            ui.end_download()
            if not file_path: raise Exception("Download failed")
            _enforce_user_size(file_path, settings)
            check_cancelled(user.id)
            await ui.status(t(lang, "uploading"), signature="uploading-image")
            safe_title = _safe_upload_name(title)

            async def _send_photo():
                with open(file_path, "rb") as f:
                    return await query.message.reply_photo(
                        photo=InputFile(f, filename=f"{safe_title}.jpg"),
                        caption=complete_caption,
                    )

            sent = await _upload_cancellable(_send_photo, user.id)
            _fid = sent.photo[-1].file_id
            _vault = await _safe_vault(context, sent)
            _safe_store(
                set_cache_with_meta,
                info["url"], quality_label, "image", _fid,
                title=title, platform=platform,
                media_id=str(info.get("media_id") or ""),
                vault_chat_id=(_vault or {}).get("chat_id"),
                vault_message_id=(_vault or {}).get("message_id"),
            )

        elif is_audio:
            await ui.status(t(lang, "preparing_audio"), signature="preparing-audio")
            file_path = await download_audio(info["url"], ui, bitrate=audio_bitrate)
            ui.end_download()
            if not file_path: raise Exception("Download failed")
            check_cancelled(user.id)
            _enforce_user_size(file_path, settings)
            await ui.status(t(lang, "uploading"), signature="uploading-audio")
            safe_title = _safe_upload_name(title)

            async def _send_audio():
                with open(file_path, "rb") as f:
                    return await query.message.reply_audio(
                        audio=InputFile(f, filename=f"{safe_title}.mp3"),
                        caption=complete_caption,
                    )

            sent = await _upload_cancellable(_send_audio, user.id)
            _fid = sent.audio.file_id
            _vault = await _safe_vault(context, sent)
            _safe_store(
                set_cache_with_meta,
                info["url"], quality_label, "audio", _fid,
                title=title, platform=platform,
                media_id=str(info.get("media_id") or ""),
                vault_chat_id=(_vault or {}).get("chat_id"),
                vault_message_id=(_vault or {}).get("message_id"),
            )

        else:
            # Resolve real yt-dlp format_id from the analyzed qualities list.
            # quality_label is UI text like "best" / "1080p" — not a format id.
            format_id = "best"
            for q in info.get("qualities") or []:
                if str(q.get("label", "")).lower() == str(quality_label).lower():
                    format_id = q.get("format_id") or "best"
                    break
            if str(quality_label).lower() in ("best", "best_quality"):
                format_id = "best"

            await ui.status(t(lang, "preparing_download"), signature="preparing-video")

            # Allow oversized files so they can be split into Telegram-friendly
            # parts instead of being deleted mid-download.
            allow_large = AUTO_SPLIT_LARGE_VIDEOS
            file_path = await download_video(
                info["url"], format_id, quality_label, ui,
                play_url=info.get("play_url"),
                allow_large=allow_large,
            )
            ui.end_download()
            if not file_path:
                raise Exception("Download failed")

            _enforce_user_size(file_path, settings)

            check_cancelled(user.id)
            if AUTO_SPLIT_LARGE_VIDEOS and os.path.getsize(file_path) > MAX_FILE_SIZE_BYTES:
                await ui.status(t(lang, "splitting_video"), signature="splitting-video")
                parts = split_video_parts(file_path, MAX_FILE_SIZE_BYTES)
                if not parts:
                    raise FileTooLargeError(os.path.getsize(file_path), MAX_FILE_SIZE_BYTES)

                total = len(parts)
                safe_title = _safe_upload_name(title)
                # Honor notify_complete: when completion captions are off, split
                # parts are sent silently instead of stamping the brand on every
                # chunk.
                show_brand = complete_caption is not None
                try:
                    for idx, part_path in enumerate(parts, start=1):
                        check_cancelled(user.id)

                        async def _send_part(p=part_path, i=idx):
                            with open(p, "rb") as f:
                                part_label = (
                                    t(lang, "video_part", idx=i, total=total, bot_name=BOT_DISPLAY_NAME)
                                    if show_brand else None
                                )
                                # Honor the user's delivery_mode=file even for
                                # split parts — the preference must apply to
                                # every video surface, not just single files.
                                if delivery_mode == "file":
                                    return await query.message.reply_document(
                                        document=InputFile(f, filename=f"{safe_title}_part{i}.mp4"),
                                        caption=part_label,
                                    )
                                return await query.message.reply_video(
                                    video=InputFile(f, filename=f"{safe_title}_part{i}.mp4"),
                                    caption=part_label,
                                    supports_streaming=True,
                                    reply_markup=_basic_clone_promo_markup(context) if i == total else None,
                                )

                        await _upload_cancellable(_send_part, user.id)
                finally:
                    for part in parts:
                        if part and part != file_path and os.path.exists(part):
                            _cleanup_file(part)
            else:
                await ui.status(t(lang, "uploading"), signature="uploading-video")
                safe_title = _safe_upload_name(title)

                async def _send_video():
                    with open(file_path, "rb") as f:
                        if delivery_mode == "file":
                            return await query.message.reply_document(
                                document=InputFile(f, filename=f"{safe_title}.mp4"),
                                caption=complete_caption,
                                reply_markup=_basic_clone_promo_markup(context),
                            )
                        return await query.message.reply_video(
                            video=InputFile(f, filename=f"{safe_title}.mp4"),
                            caption=complete_caption,
                            supports_streaming=True,
                            reply_markup=_basic_clone_promo_markup(context),
                        )

                sent = await _upload_cancellable(_send_video, user.id)
                _fid = sent.video.file_id if sent.video else sent.document.file_id
                _vault = await _safe_vault(context, sent)
                _safe_store(
                    set_cache_with_meta,
                    info["url"], quality_label, "video", _fid,
                    title=title, platform=platform,
                    media_id=str(info.get("media_id") or ""),
                    vault_chat_id=(_vault or {}).get("chat_id"),
                    vault_message_id=(_vault or {}).get("message_id"),
                )

        _safe_store(increment_downloads, user.id)
        _safe_store(
            log_download,
            user.id, info["url"], title, platform, quality_label,
            "audio" if is_audio else ("image" if is_image else "video"),
            instance_id=plan_policy.plan_context(context.bot).get("instance_id", 0),
        )
    finally:
        if file_path and os.path.exists(file_path):
            _cleanup_file(file_path)
