# Progress and cancel — what the user is shown, platform by platform

Every download must tell the truth twice: the status card may only show numbers
that come from the bytes (or fragments) actually on disk, and the 🛑 button must
stop the work that is running, not just repaint the card.

This file is the contract. It is enforced by
`tests/test_progress_and_cancel_real.py` and by the per-engine tests, and every
number below is produced by code that has been run against a real download.

## The four ways a percentage can be honest

| Technique | Where it is used | What the user sees | Exact? |
|---|---|---|---|
| **Bytes vs Content-Length** | any direct CDN file (TikTok, Instagram, Facebook, X, Reddit, Pinterest, and every embed fallback) | `[bar] 47% · 8.0 MB / 17.0 MB · 4.6 MB/s · 2s` | **exact** — the server declared the size |
| **Bytes vs the whole job** | yt-dlp downloads, including video+audio merges (YouTube) | same line, scaled to the total of every stream in `requested_formats`, so it never hits 100% and restarts | **exact** |
| **Fragment counter** | HLS (`.m3u8`) via yt-dlp's native downloader (X, Reddit, Vimeo, Twitch, Kick, Rutube, and every embed fallback that resolves to HLS) | `[bar] 84% · 500 MB / 590 MB · …` — the bar is `fragment 54 of 64`, the size is derived from it | **exact** — HLS has no file size, but the playlist's fragment count is the download's real position |
| **Time vs playlist duration** | HLS that has to go through ffmpeg (Pinterest split video/audio, playlists the native downloader rejects) | `[bar] 62% · 12.0 MB / 19.3 MB · …` — the bar is `ffmpeg out_time ÷ Σ #EXTINF` | **estimated** — the total size is extrapolated from the duration; the bar is the same one every HLS player draws |

When none of those exist (no Content-Length, no fragments, no playlist
duration) the card deliberately shows **no percentage**: it shows the bytes that
arrived and the speed, with «الحجم الكلي غير معروف». A missing number is honest;
an invented one is not.

## Rules every engine follows

1. **Sampling**: the downloader reports at most twice a second; the card edits at
   most every 1.2 s. The number on screen is never more than ~0.7 s old.
2. **Monotonic**: the bar never goes backwards. A second stream in the same job
   (video then audio) rolls into the total instead of resetting to 0%.
3. **Speed** has one definition everywhere: bytes on disk ÷ elapsed seconds. The
   source's own instantaneous figure is not used (it spikes absurdly with
   concurrent HLS fragments).
4. **Cancel** is checked: on every 256 KB chunk of a direct stream, on every
   yt-dlp fragment, inside every ffmpeg run (every 0.25 s, and the process is
   killed), before every upload, between split parts, after a queued job gets its
   slot, and during the Telegram upload itself.
5. **A cancelled download never delivers**: temp files are deleted and nothing is
   sent.

## Which frames the user actually sees

A short file (a 1.5 MB TikTok clip takes about three seconds) gets very few
edits, so the frames at the edges matter more than the middle:

1. **First frame** — the card is replaced the moment the press lands, with the
   phase («جاري تجهيز التنزيل...»), so the user never stares at a dead button.
   The analysis line («🔎 جاري تحليل الرابط...») carries the same live seconds:
   it is the longest silent step (a TikTok link takes ~8 s on the production
   host, a YouTube one ~2.5 s) and it used to sit still for all of it.
2. **Elapsed ticker** — while a phase has no percentage (analysis, ffmpeg merge,
   upload), the same card is rewritten every 2 s with the real elapsed time
   (`⏱ <b>4s</b>`). Time that passes is shown; nothing is invented.
3. **Closing frame** — the frame that carries 100 % (or the last one before the
   upload starts) is never throttled, and it reports the real transferred size
   and the average speed: `✅ تم تنزيل 17.0 MB · 4.6 MB/s`. Then the card moves
   to the processing/upload phase.

Between those, edits are throttled to 1.2 s; the throttle never applies to the
first frame of a phase or to the closing frame.

## Per-engine table

| Engine (platform) | Download path | Percentage is computed from | Accuracy | 🛑 behaviour |
|---|---|---|---|---|

| **YouTube** | yt-dlp (video+audio merge) | bytes on disk vs requested_formats total | exact | hook + postprocessor + ffmpeg poll |
| **TikTok** | direct no-watermark CDN stream | bytes written vs Content-Length | exact | per chunk + per candidate |
| **Instagram** | direct CDN stream | bytes written vs Content-Length | exact | per chunk |
| **Facebook** | direct CDN stream (progressive) | bytes written vs Content-Length | exact | per chunk |
| **Twitter** | direct CDN + HLS | bytes / HLS fragment counter | exact | per chunk / per fragment |
| **Reddit** | direct CDN + HLS | bytes / HLS fragment counter | exact | per chunk / per fragment |
| **Pinterest** | direct CDN + split HLS (ffmpeg) | bytes / bytes+playlist duration | exact / estimated | per chunk / ffmpeg kill |
| **Threads** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Snapchat** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Vimeo** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Dailymotion** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **TelegramPublic** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **SoundCloud** | yt-dlp audio extractor | bytes on disk vs total | exact | hook |
| **Spotify** | no download (metadata only) | - | - | - |
| **Likee** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Kwai** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Twitch** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Kick** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Bilibili** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Bluesky** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Vk** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Tumblr** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Imgur** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Streamable** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Coub** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Odnoklassniki** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Rumble** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Rutube** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Odysee** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Niconico** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Douyin** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Xiaohongshu** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Kuaishou** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **NaverTV** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **NaverBlog** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **NaverCafe** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **NaverPost** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **KakaoTV** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Chzzk** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **AfreecaTV** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Mastodon** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Weibo** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **NineGag** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Lemon8** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Dzen** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Ted** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Mixcloud** | yt-dlp audio extractor | bytes on disk vs total | exact | hook |
| **Bandcamp** | yt-dlp audio extractor | bytes on disk vs total | exact | hook |
| **Aparat** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **FC2Video** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **BitChute** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **TVer** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Openrec** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **IQiyi** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **TencentVideo** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Youku** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **MangoTV** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **ShareChat** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Moj** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Namasha** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **Audiomack** | yt-dlp audio extractor | bytes on disk vs total | exact | hook |
| **Deezer** | yt-dlp audio extractor | bytes on disk vs total | exact | hook |
| **PeerTube** | direct CDN → HLS → yt-dlp | bytes / fragment counter / duration | exact (CDN, fragments) · estimated (ffmpeg HLS) | per chunk / per fragment / ffmpeg kill |
| **UniversalEngine (any other site)** | yt-dlp | bytes on disk vs total | exact | hook |

Engines in the `EmbedFallbackEngine` family (the long list above) share one
pipeline: the platform resolver returns direct candidates, each candidate is
downloaded with the technique its URL needs (progressive → bytes, `.m3u8` →
fragments, ffmpeg only when neither works), and yt-dlp is the last resort. The
per-platform resolver is what stays distinct — the progress and cancel contract
is identical, which is what makes it testable once.

## How this is verified

- `tests/test_progress_and_cancel_real.py` — real streams, real fragments, real
  ffmpeg: byte progress, fragment progress, mid-stream cancel, upload cancel,
  no-upload-after-cancel, monotonic bar, playlist duration parsing.
- `tests/test_progress_ui.py` — card rendering, ETA formatting, unknown-size
  mode, cancel button lifecycle.
- `tests/test_cancel_responsiveness.py` — postprocessor hooks and ffmpeg kill.
- Live checks (documented in the commit that added this file): a real 20 MB MP4
  through the full handler, a real public HLS stream (fragment counter + cancel
  0.2 s after the press), and a real 20 MB direct CDN stream (cancel 0.01 s after
  the press).

## Adding a new engine

An engine that downloads its own way must pass `progress` and `cancel_check`
down to the bytes:

```python
path = await loop.run_in_executor(
    get_executor(),
    partial(
        my_platform_download, url, out_path,
        progress=progress_callback, loop=loop,
        cancel_check=getattr(progress_callback, "cancel_check", None),
    ),
)
```

and its worker must call `cancel_check()` per chunk and report
`{"pct", "downloaded", "total", "speed", "eta"}` with the bytes it wrote. Any
engine that cannot do that must say so here, with the reason.
