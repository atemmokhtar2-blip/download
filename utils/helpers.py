from __future__ import annotations

import re
from urllib.parse import urlparse

from config.settings import SUPPORTED_DOMAINS


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)
    except Exception:
        return False


def is_supported_url(url: str) -> bool:
    if not is_valid_url(url):
        return False
    host = urlparse(url).netloc.lower().replace("www.", "")
    return any(host == d.replace("www.", "") or host.endswith("." + d.replace("www.", "")) for d in SUPPORTED_DOMAINS)


def truncate_title(title: str, max_len: int = 90) -> str:
    title = re.sub(r"\s+", " ", str(title or "Untitled")).strip()
    return title if len(title) <= max_len else title[: max_len - 1].rstrip() + "…"


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """Return a filesystem-safe filename stem."""
    cleaned = re.sub(r"[^\w.()\- ا-ي]+", "_", str(name or "media"), flags=re.UNICODE)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._ ")
    return (cleaned or "media")[:max_len]


def make_progress_bar(percent: float, width: int = 10) -> str:
    pct = max(0, min(100, int(percent or 0)))
    filled = round(width * pct / 100)
    return "[" + "█" * filled + "░" * (width - filled) + "]"


def format_size(size: int | float | None) -> str:
    if not size:
        return "0 B"
    size = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def format_duration(seconds: int | float | None) -> str:
    """Human-readable duration as ``M:SS`` (or ``H:MM:SS`` over an hour)."""
    try:
        total = int(seconds or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        return "Unknown"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


_BOT_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,50}\b")
_URL_AUTH_RE = re.compile(r"(https?://)([^/@\s]+)@")


# Every failure the user sees is one of these sentences. The raw exception,
# the SQL, the host name and the connection string go to the log only: a
# person cannot act on "psycopg2.OperationalError: connection to server at
# ep-...neon.tech failed", and it leaks infrastructure into a chat.
REASONS = {
    "db": "قاعدة البيانات مش متاحة دلوقتي. جرّب تاني بعد شوية — مفيش حاجة ضاعت.",
    "timeout": "الطلب خد وقت أطول من اللازم. جرّب تاني.",
    "network": "مشكلة اتصال مؤقتة. جرّب تاني بعد لحظة.",
    "telegram": "تليجرام رفض الطلب دلوقتي. جرّب تاني.",
    "disk": "مساحة السيرفر اتملّت مؤقتاً. جرّب تاني بعد شوية.",
    "permission": "العملية دي مش مسموحة.",
    "missing": "الملف أو الحاجة دي مش موجودة دلوقتي.",
    "too_large": "الملف أكبر من الحد المسموح.",
    "rate": "طلبات كتير في وقت قصير. استنى دقيقة وجرّب.",
    "blocked": "المنصة مش بتسمح بالسيرفر ده دلوقتي. جرّب لينك تاني أو بعد شوية.",
    "unknown": "حصل خطأ مؤقت عندنا. جرّب تاني، ولو اتكرر ابعت /start.",
}

# Ordered: the first family whose markers appear wins.
_FAMILIES = (
    ("db", ("psycopg", "operationalerror", "connection to server", "could not connect",
            "connection refused", "terminating connection", "too many connections",
            "database", "postgres", "neon.tech", "quota", "sqlstate", "server closed the connection")),
    ("rate", ("rate limit", "too many requests", "429", "flood")),
    ("disk", ("no space left", "errno 28", "disk full")),
    ("permission", ("permission denied", "not permitted", "forbidden", "unauthorized", "401", "403")),
    ("missing", ("no such file", "not found", "filenotfound", "404")),
    ("too_large", ("too large", "file is too big", "413")),
    ("timeout", ("timeout", "timed out", "timedout")),
    ("telegram", ("telegram", "bad request: chat", "bot was blocked", "chat not found")),
    ("network", ("connection reset", "connection aborted", "ssl", "network is unreachable",
                 "temporary failure in name resolution", "clientconnector", "aiohttp")),
)


def error_family(error) -> str:
    """Classify a failure into one of REASONS without keeping its text."""
    name = type(error).__name__.lower() if isinstance(error, BaseException) else ""
    try:
        text = (str(error) or "").lower()
    except Exception:
        text = ""
    haystack = f"{name} {text}"
    for family, markers in _FAMILIES:
        if any(marker in haystack for marker in markers):
            return family
    return "unknown"


def summarize_error(error, max_len: int = 220) -> str:
    """A short Arabic sentence the user can act on. Never the raw exception.

    ``error`` is inspected only to pick a family; its text is not passed on.
    The technical detail belongs in the logs (see ``log_error``).
    """
    reason = REASONS.get(error_family(error), REASONS["unknown"])
    return reason[:max_len] if max_len else reason


_BOT_TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{20,}")
_URL_AUTH_RE = re.compile(r"(://[^:/\s]+):[^@/\s]+@")


def log_error(logger, error, context: str = "") -> str:
    """Write the technical detail to the log, with credentials redacted.

    Returns the redacted text so a caller can attach it to its own log line.
    """
    try:
        text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
    except Exception:
        text = "unprintable error"
    text = _BOT_TOKEN_RE.sub("<token-redacted>", text)
    text = _URL_AUTH_RE.sub(r"\1:<password-redacted>@", text)
    text = re.sub(r"\s+", " ", text).strip()[:600]
    try:
        logger.error("%s%s", (context + ": ") if context else "", text)
    except Exception:
        pass
    return text


def get_platform_emoji(platform: str) -> str:
    p = (platform or "").lower()
    if "youtube" in p: return "▶️"
    if "tiktok" in p: return "🎵"
    if "instagram" in p: return "📸"
    if "facebook" in p: return "📘"
    if p in {"twitter", "x"} or "twitter" in p: return "𝕏"
    if "soundcloud" in p: return "☁️"
    if "reddit" in p: return "👽"
    if "pinterest" in p: return "📌"
    if "threads" in p: return "🧵"
    if "snapchat" in p: return "👻"
    if "vimeo" in p: return "🎞️"
    if "dailymotion" in p: return "🎬"
    if "telegram" in p: return "✈️"
    if "likee" in p: return "💜"
    if "kwai" in p: return "⚡"
    if "twitch" in p: return "🎮"
    if "bilibili" in p or "b23" in p: return "📺"
    if "vk" in p or "odnoklassniki" in p: return "🅱️"
    if "tumblr" in p: return "🟦"
    if "imgur" in p: return "🖼️"
    if "streamable" in p: return "▶️"
    if "coub" in p: return "🔁"
    if "spotify" in p: return "🎧"
    if "rumble" in p: return "🥊"
    if "odysee" in p: return "🛰️"
    if "niconico" in p or "nico" in p: return "🇯🇵"
    if "douyin" in p: return "🎶"
    if "xiaohongshu" in p or "xhslink" in p: return "📕"
    return "🌐"


def get_display_name(user) -> str:
    first = getattr(user, "first_name", "") or ""
    last = getattr(user, "last_name", "") or ""
    username = getattr(user, "username", "") or ""
    full = (first + " " + last).strip()
    return full or ("@" + username if username else str(getattr(user, "id", "User")))
