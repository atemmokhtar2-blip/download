import logging
import re
import sys


_TELEGRAM_BOT_URL = re.compile(
    r"(https?://api\\.telegram\\.org/bot)[^/\\s\\\"']+",
    re.IGNORECASE,
)
_BOT_TOKEN_VALUE = re.compile(
    r"(?i)(bot)[0-9]{6,}:[A-Za-z0-9_-]{20,}"
)
_NAMED_SECRET = re.compile(
    r"(?i)(bot[_-]?token|authorization|secret|token)(\\s*[:=]\\s*)[^\\s,;]+"
)


def redact_secrets(value: str) -> str:
    """Redact Telegram Bot API credentials before any log handler writes them."""
    text = str(value)
    text = _TELEGRAM_BOT_URL.sub(r"\\1[REDACTED]", text)
    text = _BOT_TOKEN_VALUE.sub(r"bot[REDACTED]", text)
    text = _NAMED_SECRET.sub(r"\\1\\2[REDACTED]", text)
    return text


class SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact_secrets(record.getMessage())
            record.args = ()
            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
        except Exception:
            # Logging must never fail because a malformed record could not be
            # normalized. Do not include exception values in this fallback.
            record.msg = "[log message redacted after formatting error]"
            record.args = ()
        return True


class SecretRedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

# Apply to every root handler (including records propagated from httpx/httpcore
# and python-telegram-bot). Formatter-level redaction also covers tracebacks.
for _handler in logging.getLogger().handlers:
    _handler.addFilter(SecretRedactionFilter())
    _handler.setFormatter(SecretRedactingFormatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    ))

system_logger = logging.getLogger("x_downloader")
download_logger = logging.getLogger("x_downloader.download")
error_logger = logging.getLogger("x_downloader.error")
