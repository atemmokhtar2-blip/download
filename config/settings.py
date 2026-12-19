import os
from dotenv import load_dotenv

load_dotenv()

# Prefer environment variables in production. Never print or expose the token.
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "7631249810").split(",") if x.strip().isdigit()]
OWNER_ID = int(os.getenv("OWNER_ID", "7631249810")) if os.getenv("OWNER_ID", "7631249810").isdigit() else 7631249810

# Where "رسالة إلى الأدمن" contact content is forwarded. Defaults to the owner;
# override with CONTACT_ADMIN_ID to point elsewhere (e.g. a support account).
_CONTACT_ADMIN_RAW = os.getenv("CONTACT_ADMIN_ID", "").strip()
CONTACT_ADMIN_ID = int(_CONTACT_ADMIN_RAW) if _CONTACT_ADMIN_RAW.isdigit() else OWNER_ID
# Master switch for the confirmation-first "رسالة إلى الأدمن" flow.
CONTACT_ADMIN_ENABLED = os.getenv("CONTACT_ADMIN_ENABLED", "1") == "1"

# PostgreSQL is the ONE and ONLY database backend. The DSN is resolved in
# database/pg.py from NEON_DATABASE_URL / POSTGRES_URL / DATABASE_URL
# (postgres:// prefix) and MUST be set — without it the bot fails loudly at
# startup instead of silently degrading. The former SQLite fallback
# (DATABASE_PATH) has been removed completely.
TEMP_DIR = os.path.join(os.getcwd(), "temp")
LOGS_DIR = os.path.join(os.getcwd(), "logs")

MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "50"))
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024

DOWNLOAD_TIMEOUT = int(os.getenv("DOWNLOAD_TIMEOUT", "300"))
# Fast-fail socket/read timeout for EACH individual network operation. A dead
# or stalled connection now aborts in ~60s (then yt-dlp retries) instead of
# blocking a whole download slot for DOWNLOAD_TIMEOUT seconds.
DOWNLOAD_SOCKET_TIMEOUT = min(int(os.getenv("DOWNLOAD_SOCKET_TIMEOUT", "60")), DOWNLOAD_TIMEOUT)
# yt-dlp advanced throughput knobs:
#  - MAX_FRAGMENT_CONCURRENCY: parallel DASH/HLS fragment fetches (higher =
#    faster on modern CDNs; 8 keeps per-IP rate-limit risk low).
#  - HTTP_CHUNK_SIZE_MB: largest single HTTP read chunk for progressive files.
#  - ALBUM_CONCURRENCY: how many album/carousel/gallery items download at once.
MAX_FRAGMENT_CONCURRENCY = max(2, min(int(os.getenv("MAX_FRAGMENT_CONCURRENCY", "8")), 16))
HTTP_CHUNK_SIZE_MB = max(1, min(int(os.getenv("HTTP_CHUNK_SIZE_MB", "16")), 64))
ALBUM_CONCURRENCY = max(1, min(int(os.getenv("ALBUM_CONCURRENCY", "3")), 6))
# Hard cap on simultaneous ffmpeg/ffprobe subprocesses across the WHOLE process.
# Ten concurrent downloads can each spawn a merge + faststart remux + MP3
# transcode (30 processes), which saturates CPU and can trip the kernel OOM
# killer. This semaphore bounds the heavy video/audio tooling so throughput
# stays high without destabilising the host.
FFMPEG_MAX_CONCURRENT = max(1, min(int(os.getenv("FFMPEG_MAX_CONCURRENT", "4")), 8))
# Moving-window cooldown: RATE_LIMIT_BURST hits allowed per RATE_LIMIT_SECONDS.
RATE_LIMIT_SECONDS = int(os.getenv("RATE_LIMIT_SECONDS", "15"))
RATE_LIMIT_BURST = int(os.getenv("RATE_LIMIT_BURST", "2"))
# Moving-window quotas (`limits` library; in-memory backstop without Redis).
HOURLY_DOWNLOAD_LIMIT = int(os.getenv("HOURLY_DOWNLOAD_LIMIT", "30"))
DAILY_DOWNLOAD_LIMIT = int(os.getenv("DAILY_DOWNLOAD_LIMIT", "100"))
# Batch handling: how many URLs may be processed in a single multi-link message.
BATCH_MAX_URLS = min(int(os.getenv("BATCH_MAX_URLS", "10")), 50)
# Audio MP3 extraction bitrate (LAME VBR-style numeric target, e.g. 128/192/320).
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "192").strip() or "192"
AUDIO_BITRATE_HIGH = os.getenv("AUDIO_BITRATE_HIGH", "320").strip() or "320"
# When a video exceeds Telegram's upload limit, split it into parts instead of
# refusing the download. Disable with AUTO_SPLIT_LARGE_VIDEOS=0.
AUTO_SPLIT_LARGE_VIDEOS = os.getenv("AUTO_SPLIT_LARGE_VIDEOS", "1") == "1"
# Optional: redis://[:password]@host:6379/0  (also REDIS_URL / RATE_LIMIT_REDIS_URL)
REDIS_URL = os.getenv("REDIS_URL", os.getenv("RATE_LIMIT_REDIS_URL", "")).strip()
STORAGE_CHANNEL_ID = os.getenv("STORAGE_CHANNEL_ID", os.getenv("MEDIA_VAULT_CHANNEL_ID", "")).strip()
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "5"))

# Brand shown on every delivered media caption ("downloaded by …").
BOT_DISPLAY_NAME = os.getenv("BOT_DISPLAY_NAME", "〆 𝑿𝑬𝑳𝑽𝑶𝑹").strip()

# Advanced download engine knobs. Leave empty unless needed.
# YTDLP_COOKIES_FILE: path to Netscape cookies.txt for Instagram/Facebook/YouTube restricted media.
# YTDLP_COOKIES_FROM_BROWSER: e.g. chrome, firefox, edge (only works where browser profiles exist).
# DOWNLOAD_PROXY: http/socks proxy for regions where a platform blocks the server IP.
YTDLP_COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE", "cookies.txt").strip()
YTDLP_COOKIES_FROM_BROWSER = os.getenv("YTDLP_COOKIES_FROM_BROWSER", "").strip()
DOWNLOAD_PROXY = os.getenv("DOWNLOAD_PROXY", "").strip()
YTDLP_CLIENT = os.getenv("YTDLP_CLIENT", "android").strip()

CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "86400"))
CACHE_MAX_SIZE = int(os.getenv("CACHE_MAX_SIZE", "1000"))

# ---- Referral network & clone instances ------------------------------------
# MAIN_BOT_USERNAME: the official bot's @username (no @). Used for referral
# deep links and the "العودة إلى البوت الأساسي" button inside every clone.
# HARD FALLBACK "K_J7Bot" (the product's real main bot) — this value must
# NEVER be empty: is_clone_bot() returns False for an empty main username,
# which silently turns EVERY clone into "the main bot" (clone users get the
# main settings menu, plan caps stop enforcing, the back-to-main button
# disappears). The env var still overrides for any other deployment.
MAIN_BOT_USERNAME = os.getenv("MAIN_BOT_USERNAME", "").strip().lstrip("@") or "K_J7Bot"
# Qualified referrals required to earn a clone instance.
REFERRAL_TARGET = int(os.getenv("REFERRAL_TARGET", "70"))
# CLONE_REFERRAL_GATE: does the referral target still gate «🎁 اكسب نسختك من
# البوت»? OFF (the default since Dec 19, 2026) means tapping that button only
# asks for a bot token — no progress states, no eligibility check — while the
# referral engine keeps counting in the background for when it comes back.
# Set CLONE_REFERRAL_GATE=1 to require the referral target again before the
# token step opens.
CLONE_REFERRAL_GATE = os.getenv("CLONE_REFERRAL_GATE", "0").strip().lower() in ("1", "true", "yes", "on")
# Encryption key for stored clone bot tokens (any long random string).
# If empty, a key is derived from TELEGRAM_BOT_TOKEN — setting this explicitly
# is strongly recommended in production.
BOT_SECRETS_KEY = os.getenv("BOT_SECRETS_KEY", "").strip()
# Master switch for running earned clone instances in this process.
ENABLE_CLONE_INSTANCES = os.getenv("ENABLE_CLONE_INSTANCES", "1") == "1"

# ---- Clone plans & validity -------------------------------------------------
# Every clone runs on a time-limited plan:
#   🆓 basic = CLONE_PLAN_BASIC_DAYS days   👑 pro = CLONE_PLAN_PRO_DAYS days.
# Pro is earned automatically at activation by reaching CLONE_PRO_TARGET_MULTIPLIER
# × the referral target in QUALIFIED referrals. When a clone's validity window
# ends it is stopped automatically and marked 'expired'; it NEVER boots again
# until an owner-approved renewal/extension (owner panel → إدارة النسخ).
CLONE_PLAN_BASIC_DAYS = int(os.getenv("CLONE_PLAN_BASIC_DAYS", "30"))
CLONE_PLAN_PRO_DAYS = int(os.getenv("CLONE_PLAN_PRO_DAYS", "40"))
CLONE_PRO_TARGET_MULTIPLIER = float(os.getenv("CLONE_PRO_TARGET_MULTIPLIER", "2"))
# The PostgreSQL DSN (NEON_DATABASE_URL / POSTGRES_URL / DATABASE_URL with a
# postgres:// prefix) is resolved in database/pg.py — the referral tables
# live in the same PostgreSQL database as the rest of the bot.

SUPPORTED_DOMAINS = [
    "youtube.com", "youtu.be", "youtube-nocookie.com", "m.youtube.com", "music.youtube.com",
    "tiktok.com", "vm.tiktok.com", "vt.tiktok.com", "m.tiktok.com",
    "instagram.com", "instagr.am", "l.instagram.com", "cdninstagram.com",
    "facebook.com", "fb.watch", "fb.com", "m.facebook.com", "mobile.facebook.com", "facebookreel.com",
    "twitter.com", "x.com", "t.co", "nitter.net", "fixupx.com", "fxtwitter.com",
    "threads.net", "www.threads.net",
    "reddit.com", "redd.it", "v.redd.it", "old.reddit.com",
    "pinterest.com", "pin.it", "pinterest.fr", "pinterest.co.uk",
    "pinterest.de", "pinterest.jp", "pinterest.ca", "pinterest.es",
    "pinterest.it", "pinterest.com.au", "pinterest.com.mx",
    "pinterest.ca", "pinterest.nz",
    "snapchat.com", "story.snapchat.com",
    "vimeo.com", "player.vimeo.com",
    "dailymotion.com", "dai.ly", "www.dailymotion.com",
    "soundcloud.com", "m.soundcloud.com",
    "spotify.com", "open.spotify.com", "play.spotify.com",
    "t.me", "telegram.me", "telegram.org",
    "likee.video", "likee.com", "l.likee.video", "mobile.likee.video",
    "kwai.com", "kw.ai", "s.kw.ai", "m.kwai.com", "kwai-video.com",
    "twitch.tv", "clips.twitch.tv", "m.twitch.tv", "player.twitch.tv",
    "bilibili.com", "b23.tv", "bilibili.tv", "m.bilibili.com",
    "vk.com", "vkvideo.ru", "vk.cc", "m.vk.com", "vkvideo.cc",
    "tumblr.com", "at.tumblr.com", "tmblr.co",
    "imgur.com", "i.imgur.com", "m.imgur.com", "stack.imgur.com",
    "streamable.com",
    "coub.com",
    "ok.ru", "m.ok.ru", "odnoklassniki.ru", "m.odnoklassniki.ru",
    "rumble.com", "www.rumble.com",
    "odysee.com", "www.odysee.com",
    "nicovideo.jp", "nico.ms", "www.nicovideo.jp",
    "douyin.com", "v.douyin.com", "www.douyin.com", "m.douyin.com",
    "xiaohongshu.com", "xhslink.com", "www.xiaohongshu.com", "m.xiaohongshu.com",
]

os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)

# HTTPS URL of the Telegram Mini App admin frontend (set to the deployed host's /mini-admin path).
ADMIN_WEBAPP_URL = os.getenv("ADMIN_WEBAPP_URL", "").strip()
