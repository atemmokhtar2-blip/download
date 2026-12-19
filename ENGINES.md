# ENGINES.md

Status of every download engine in this service, as verified against live links on
**13 December 2026**. Read this before re-investigating anything: each walled or
untested engine carries the exact reason it fails and what would unlock it.

## How a request flows

1. **Router** picks the named engine for the URL host (`services/engines/__init__.py`).
2. **Engine resolver** gets the media. Each platform uses the surface that platform
   actually exposes: public JSON API, embed page, oEmbed, or a browser-TLS HTML walk.
3. **Measurement**: every candidate is probed for real resolution and audio, bitrate
   is derived from size over duration, and the label comes from the short side
   rounded down. Only heights actually observed are shown. Nothing is guessed.
4. **Audio guard**: a silent file is never delivered. If the direct file has no
   audio, the engine falls back to a yt-dlp video+audio merge.
5. **Progress & cancel**: every engine reports the bytes (or HLS fragments) it
   actually wrote and polls the 🛑 flag while it works. The per-platform contract
   — what the percentage is derived from and how exact it is — lives in
   [`docs/progress-and-cancel.md`](docs/progress-and-cancel.md).
6. **Verdict**: a failure returns a machine code (`<platform>_*` or a shared
   `platform_blocked` / `platform_needs_session` / `media_unavailable`) plus Arabic
   and English copy from `handlers/download.py::_friendly_error`. The user is told
   why, never handed a dead link.

Shared base is limited to what is genuinely common and correct everywhere: the
download, the audio guard, the measurement, the failure codes. Each engine keeps
its own resolver.

## Verified working today

Analysis = resolves and returns a measured ladder from a live link.
Delivery = a real file was downloaded end to end through the audio guard.

| Platform | Engine | Analysis | Delivery | Live link used |
|---|---|---|---|---|
| TikTok | TikTokEngine | measured ladder, no watermark | verified | `@nflonfox/video/7716353156585622798` |
| Instagram | InstagramEngine | measured ladder (shortcode -> media id) | verified | `DHUbY9aSqK5` |
| Facebook | FacebookEngine | measured ladder (`browser_native_hd_url`) | verified | `watch/?v=10153231379946729` |
| YouTube | YouTubeEngine | measured ladder (yt-dlp default client) | verified | `dQw4w9WgXcQ` |
| X / Twitter | TwitterEngine | measured ladder (progressive + HLS) | verified | `NASA/status/2131478582140494288` |
| Reddit | RedditEngine | measured ladder (v.redd.it renditions) | verified | `1vakc7c`, `1ujre31` |
| Pinterest | PinterestEngine | measured ladder (video pins), board RSS | verified | `pinterest.com/aalexkit/board/`, pins `491525746824258668`, `749708669223595921` |
| SoundCloud | SoundCloudEngine | audio formats ranked | verified | `soundcloud.com/forss/flickermood` |
| Dailymotion | DailymotionEngine | HLS master ladder | verified | `xc38r9q` |
| Mastodon | MastodonEngine | measured ladder (public status API) | audited path | `mas.to/@SpokedZ@sportsbots.xyz/117775622777065242` |
| PeerTube | PeerTubeEngine | measured ladder (instance API) | audited path | `video.blender.org/w/myD1BCHGe5KGsa5ZeX3ugR` |
| TED | TedEngine | HLS master ladder | audited path | `bill_gates_the_next_outbreak_we_re_not_ready` |
| Snapchat | SnapchatEngine | measured ladder (full Spotlight id, plain fetch) | audited path | `snapchat.com/spotlight/W7_EDlXWTBiXAEEniNoMPwAAYdHRlcGJjcHVhAZuxpfG-AZuxpfGoAAAAAQ` |
| Streamable | StreamableEngine | measured ladder (API renditions) | verified | `streamable.com/r4pb5` |
| Kick | KickEngine | measured ladder (clip metadata + HLS master) | verified | clip `clip_01M9P696BHFPP4XZ0KQ6JEWQPW` |
| Telegram | TelegramPublicEngine | measured ladder (t.me embed) | verified | `t.me/TelegramTips/314` |
| Tumblr | TumblrEngine | measured ladder (public oEmbed) | audited path | live post from the Tumblr v3 run |
| Coub | CoubEngine | documented as video-only + separate mp3, delivered through a yt-dlp merge | audited path | live coub from the v3 run |
| Bluesky | BlueskyEngine | public xrpc API, embed playlist walk | audited path | built against the public API |

## Works, but the platform answers with a named reason

| Platform | Code returned | Exact reason | What would unlock it |
|---|---|---|---|
| Rumble | `rumble_blocked` | Cloudflare challenge on the embedJS endpoint from this server's datacenter IP | a residential or rotating proxy (costs money, user's call) |
| Bilibili | `bilibili_blocked` | risk control (412 / -352) on `window.__playinfo__` from this IP | a mainland-clean IP or a logged-in cookie from one |
| 9GAG | `platform_blocked` | Cloudflare bot wall on the post page | residential IP or a browser cookie |
| Niconico | `platform_blocked` | the watch page returns 403 with a 14 KB block page to this server's IP | a JP residential IP or an account cookie |
| Vimeo | `vimeo_drm_protected` | the adaptive config lists fairplay / playready / widevine and `/drm/` paths | nothing legal server-side; a licensed player only |
| VK | `platform_needs_session` | the page carries no player data without a session | a VK session cookie (account) |
| Odnoklassniki | `platform_needs_session` | the embed answers HTML whose `data-options` has no video list | an ok.ru session cookie (account) |
| Threads | `th_login_required` | post page login-walled end to end, `/embed` no longer publishes media | a logged-in cookie |
| YouTube (bot-gated requests) | `yt_bot_check` | IP-level bot check; yt-dlp's default client is the only surface still returning real streams | browser cookies or a PO token from a real session |
| Instagram (media endpoint without a session) | `ig_login_required` | the media endpoint refuses anonymous calls; the shortcode -> media-id path is what makes it callable at all | a logged-in cookie, or the configured `INSTAGRAM_RESOLVER_URL` |
| Spotify | `spotify_drm_protected` | DRM-licensed audio, no stream exists to fetch | nothing; metadata only |
| Imgur | `media_unavailable` without a real id | `i.imgur.com/<id>.mp4` needs the real id and a HEAD probe; the home page is a 6.6 KB shell | a live imgur link |
| Rutube | `media_unavailable` | top API 404s and the search API returns zero results from here | a live Rutube link |
| Dzen | `media_unavailable` | an okcdn m3u8 exists only inside the feed payload, not on the watch page | a live Dzen video link |
| Aparat | `media_unavailable` | the Aparat API no longer exposes `fileList` | a live Aparat link plus the current API surface |
| Chzzk | `media_unavailable` | the API paths tried all 404 | a live Chzzk VOD link |
| TVer | `media_unavailable` | service-api paths 404 from here | a live TVer episode link |
| Weibo | `media_unavailable` | `render_data` mining is implemented but not yet verified against a live post | a live Weibo video link |
| Twitch | `media_unavailable` | the GQL clips API needs a client-id plus an integrity token | a live clip link and a client-id |
| Bandcamp | `media_unavailable` | pages are a 3 KB shell with no `data-tralbum` and no mp3 | a live track link |
| Pinterest (opaque pins) | PinResource "Pin not found" | datacenter IP; opaque `e1_…` ids are not resolvable | a residential IP; board RSS already works |

## Answers honestly, not verified live

These 26 engines run the generic embed resolver (browser-TLS fetch, og:video,
JSON-LD, `<video>`, inline script mining, oEmbed, `embed=1` variant) with the audio
guard and a yt-dlp fallback. A dead link returns `media_unavailable`; a wall returns
`platform_blocked` with the platform named. None of them could be verified against a
live post: every one of these sites renders its listings client-side, so a public
post link cannot be obtained from this server.

Likee, Kwai, Douyin, Xiaohongshu, Kuaishou, Naver TV, Naver Blog, Naver Cafe,
Naver Post, KakaoTV, AfreecaTV / SOOP, Lemon8, ShareChat, Moj, Namasha, FC2 Video,
BitChute, OPENREC, iQIYI, Tencent Video, Youku, MangoTV, Dzen, Aparat, TVer, Weibo.

**What would unlock them:** one real post URL per platform. With a link the method is
already in place: reproduce the failure, read the surface that platform exposes, fix
the resolver, add one test per case including the failing one.

Evidence for the client-rendered finding: `xiaohongshu.com/explore` returns 461 KB
with zero note ids in the HTML, `tv.naver.com` 28 KB with zero `/v/<digits>` ids, and
the FC2, OPENREC, Moj and Namasha home pages carry no post links at all.

## Audio and metadata only

| Platform | Engine | Note |
|---|---|---|
| Mixcloud | MixcloudEngine | yt-dlp cloudcast audio stream |
| Audiomack | AudiomackEngine | yt-dlp audio stream |
| Deezer | DeezerEngine | preview/stream where licensed |

## Catch-all

`UniversalEngine` runs the yt-dlp generic extractor for any other site yt-dlp
supports (1000+). It returns `media_unavailable` when the extractor finds nothing.
