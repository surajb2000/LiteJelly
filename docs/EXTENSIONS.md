# LiteJelly Extensions Developer Guide

LiteJelly supports modular Aniyomi-style Python extensions that add remote
catalogs, episode lists, subtitles, and streaming sources without adding any
baseline runtime dependencies to the server.

## Quick Overview

```text
Browser / TV Player
   ├── /extensions            → Browse, search, details, library, episodes
   ├── /api/playback?id=ext:… → Server / audio version / quality selection + proxy tokens
   ├── /media/ext/art         → SSRF-safe artwork proxy (cached)
   ├── /media/ext/hls         → M3U8 playlist rewriter + proxy
   ├── /media/ext/hls-asset   → HLS segment / key / init-map proxy
   ├── /media/ext/stream      → Range-aware MP4/WebM/MKV proxy
   └── /media/ext/sub         → Subtitle proxy (.srt/.ass/.ssa → WebVTT)
```

Every extension is a Python package (directory or `.zip`) containing a
`manifest.json` and an entry module with a subclass of
[`AnimeSource`](../litejelly/ext_sdk.py).

## 1. Bundle Layout & `manifest.json`

A minimal extension directory looks like:

```text
my_source/
├── manifest.json
├── source.py
└── icon.png          # optional
```

Example `manifest.json`:

```json
{
  "id": "my_source",
  "name": "My Source",
  "version": "1.0.0",
  "sdk_version": 1,
  "entry": "source.py",
  "class_name": "MySource",
  "lang": "en",
  "nsfw": false,
  "description": "Short description shown in Admin → Extensions.",
  "icon": "icon.png",
  "allowed_hosts": [
    "example.com",
    "cdn.example.net"
  ],
  "required_packages": [
    "beautifulsoup4"
  ]
}
```

### Manifest Field Rules

| Field | Required | Rules |
| --- | --- | --- |
| `id` | Yes | 2–48 chars matching `^[a-z0-9][a-z0-9_-]{1,47}$` (lowercased). |
| `name` | Yes | Non-empty display name (max 80 chars). |
| `entry` | No | Relative path inside the bundle (default `source.py`). Must stay inside the bundle directory. |
| `class_name` | No | Name of the `AnimeSource` subclass. If omitted, LiteJelly picks the first subclass found. |
| `version` | No | Version string (default `1.0.0`, max 32 chars). |
| `sdk_version` | No | Integer SDK version (current: `1`). |
| `lang` | No | Language code (default `en`, max 16 chars). |
| `nsfw` | No | Boolean. NSFW sources are hidden unless `extensions_allow_nsfw` is enabled. |
| `description` | No | Summary text (max 400 chars). |
| `icon` | No | HTTPS URL or relative path inside the bundle. Unsafe paths are ignored. |
| `allowed_hosts` | No | Hostnames your source is known to use (subdomains match automatically). **Advisory by default**: streaming CDNs rotate domains constantly, so — like Aniyomi — LiteJelly does not block undeclared hosts unless `strict_hosts` is `true`. |
| `strict_hosts` | No | Boolean (default `false`). When `true`, scraping, artwork, playlists, segments and subtitles are restricted to `allowed_hosts` (plus `cls.allowed_hosts`). Use it for sources with stable, known hosts. |
| `required_packages` | No | Optional pip packages (`beautifulsoup4`, `cryptography`, etc.). Missing packages block execution with a clear HTTP `424` install hint instead of crashing LiteJelly. |

> **SSRF protection always applies.** Whether or not `strict_hosts` is set, every
> extension request and media proxy request must be `https://` on port 443, resolve
> only to public IP addresses, and pass re-validation on every redirect.

## 2. Implementing an `AnimeSource`

Import models from `litejelly.ext_sdk`:

```python
from __future__ import annotations

from litejelly.ext_sdk import (
    AnimeSource,
    ExtFilter,
    ExtSetting,
    PageResult,
    RemoteAnime,
    RemoteEpisode,
    RemoteSubtitle,
    VideoSource,
)


class MySource(AnimeSource):
    id = "my_source"
    name = "My Source"
    version = "1.0.0"
    lang = "en"
    supports_latest = True
    supports_search = True
    nsfw = False
    allowed_hosts = ("example.com", "cdn.example.net")

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.base_url = self.settings.get("mirror") or "https://example.com"

    def settings_schema(self) -> list[ExtSetting]:
        return [
            ExtSetting(
                key="mirror",
                label="Site mirror",
                kind="select",
                default="https://example.com",
                options=[
                    {"value": "https://example.com", "label": "example.com"},
                    {"value": "https://mirror.example.com", "label": "mirror.example.com"},
                ],
            ),
        ]

    def filters(self) -> list[ExtFilter]:
        return [
            ExtFilter(
                key="sort",
                label="Sort",
                kind="select",
                options=[{"value": "popular", "label": "Popular"}],
                default="popular",
            ),
        ]

    def popular(self, page: int = 1, filters=None) -> PageResult:
        doc = self.http.get_html(f"{self.base_url}/popular?page={page}")
        items = [
            RemoteAnime(
                id="/show/demo",
                title="Demo Show",
                poster_url="https://cdn.example.net/poster.jpg",
            )
            for _ in doc.select("div.card")
        ]
        return PageResult(items=items, has_next=False)

    def latest(self, page: int = 1, filters=None) -> PageResult:
        return self.popular(page=page, filters=filters)

    def search(self, query: str, page: int = 1, filters=None) -> PageResult:
        return PageResult(items=[], has_next=False)

    def details(self, anime_id: str) -> RemoteAnime:
        return RemoteAnime(id=anime_id, title="Demo Show")

    def episodes(self, anime_id: str) -> list[RemoteEpisode]:
        return [
            RemoteEpisode(
                id="ep-1",
                title="Episode 1",
                episode_number=1,
                thumbnail_url="https://cdn.example.net/ep1.jpg",
            ),
        ]

    def video_links(self, episode_id: str) -> list[VideoSource]:
        return [
            VideoSource(
                url="https://cdn.example.net/ep1/master.m3u8",
                quality="Auto",
                server="Primary",
                server_id="primary",
                audio_type="sub",
                format="hls",
                headers={"Referer": f"{self.base_url}/"},
                subtitles=[
                    RemoteSubtitle(
                        url="https://cdn.example.net/ep1/en.vtt",
                        label="English",
                        language="en",
                    ),
                ],
            ),
        ]
```

### Opening a title: what runs and how to keep it fast

Opening a title calls `details(item_id)` and then `episodes(item_id)` back to back, each with the id from the browse listing (not the `id` that `details()` returns). Results are cached for 5 minutes. If both need the same page, remember what the first call learned on the source instance (for example a numeric id found in `details()`) so `episodes()` does not download it again. LiteJelly warms the call when a viewer hovers or focuses a card, so the title page opens instantly; keep both calls free of side effects.

Artwork (`poster_url`, `thumbnail_url`) is fetched through the image proxy and cached on disk. The viewer's browser loads only a few images at a time, so a slow image host delays posters but never blocks opening a title.

### Data Models

- **`RemoteAnime`**: `id`, `title`, `url`, `poster_url`, `banner_url`, `description`, `genres`, `status`, `year`, `media_type`, `external_ids`.
- **`RemoteEpisode`**: `id`, `title`, `episode_number`, `season_number`, `url`, `thumbnail_url`, `duration`, `upload_date`, `scanlator`.
  - When `thumbnail_url` is set, the `/extensions` detail view renders a lazy-loaded 16:9 thumbnail beside the episode title (and hides it automatically on error).
- **`RemoteSubtitle`**: `url`, `label`, `language`, `format` (`vtt`/`srt`/`ass`), `headers`.
- **`SkipSegment`**: `start` (seconds), `end` (seconds), `kind` (`"intro"`, `"op"`, `"opening"`, `"recap"`, `"outro"`, `"ed"`, `"ending"`, `"credits"`), optional `label`.
  - Normalized by LiteJelly into seek-bar markers and skip buttons during playback. Segments shorter than 2 seconds, invalid values, and duplicates are dropped.
- **`VideoSource`**:
  - `url`: Final playable media URL (`.m3u8`, `.mp4`, `.webm`, `.mkv`) — **not** an HTML embed page.
  - `quality`: `"Auto"` for adaptive HLS playlists, or a real resolution label such as `"1080p"` / `"720p"` when returning separate stream candidates.
  - `server`: Clean display name (e.g. `"HD-2"`, `"Vidstream"`). Do **not** append ` - Sub` or ` - Dub` here when using `audio_type`.
  - `server_id`: Stable slug identifying the server across episodes (e.g. `"hd_2"`). Used for per-viewer server preference matching.
  - `audio_type`: Normalized audio version (`"sub"`, `"dub"`, `"raw"`, or `""`). For older extensions that leave `audio_type` empty, LiteJelly also strips trailing ` - H-Sub`, ` - A-Dub`, ` - Sub`, ` - Dub`, ` - S-Sub`, and ` - Raw` suffixes from `server`.
  - `format`: `"hls"`, `"mp4"`, `"webm"`, or `"mkv"` (inferred from URL path if blank).
  - `headers`: Custom headers required by the CDN (`Referer`, `Origin`, `User-Agent`, `Cookie`, `Authorization`, `Accept`, `Accept-Language`).
  - `subtitles`: List of `RemoteSubtitle` objects.
  - `skip_segments`: Optional list of `SkipSegment` objects (or dicts with `start`, `end`, `kind`/`type`, optional `label`).
  - `direct_ok`: Set `True` only if the browser can load `url` directly with **no** custom headers and permissive CORS. Otherwise leave `False` so LiteJelly proxies it.
- **`ExtSetting`**: Admin-editable setting rendered automatically in **Admin → Extensions**:
  - `kind`: `"text"`, `"url"`, `"password"`, `"toggle"`, or `"select"`.
  - `options`: For `kind="select"`, list of `{"value": "...", "label": "..."}`. Values are whitelisted by LiteJelly on save.
  - `secret`: When `True`, saved values are masked in admin API responses, and submitting a blank value preserves the previously saved secret.
  - `url` settings must start with `https://` when non-empty.

## 3. Built-in Helpers

- **`self.http` (`HttpClient`)**: SSRF-protected client routed through `litejelly.net.open_remote`.
  - Methods: `request()`, `get()`, `post()`, `get_json()`, `get_html()` (returns `ExtDocument`, using BeautifulSoup4 if installed or LiteJelly's zero-dependency stdlib CSS selector parser).
  - Keeps a per-source cookie jar (session cookies set by a site are sent back automatically) and transparently decodes `gzip`/`deflate` responses (capped at 32 MiB decoded).
- **`default_headers()`**: Override to return headers merged into every request from your source (Aniyomi's `headersBuilder()`), e.g. `{"Referer": f"{self.base_url}/"}`. Evaluated per request, so it may use attributes set after `super().__init__()`.
- **`image_headers()`**: Headers LiteJelly sends when proxying your posters, banners and episode thumbnails (defaults to `default_headers()`). Use it for hotlink-protected image CDNs.
- **`resolve_parallel(fn, items, max_workers=4, timeout=30.0)`**: Runs `fn(item)` concurrently and returns `(results_in_input_order, [(item, exception), ...])`. Use it in `video_links()` to resolve several servers at once so one slow mirror cannot stall playback.
- **`self.hosters` (`BaseHosterRegistry`)**: Dispatches embed URLs to registered hoster extractors with a generic HTML5/M3U8 fallback.
  - Always match custom extractors by verified **hostname** (never by server display label or loose path substrings like `"/stream/"`).
- **`litejelly.ext_crypto`**: Optional `cryptography`-backed AES helpers. Raises `ExtensionDependencyError` with an install hint when missing.

## 4. Stream Controls & Per-Viewer Preferences

LiteJelly separates three independent choices during extension playback:

1. **Server** (`#btn-server`): Switches between providers (`HD-1`, `HD-2`, etc.) using stable `server_id`.
2. **Audio version** (inside `#btn-server` when ≥ 2 versions exist): Switches between `Sub`, `Dub`, `Raw`.
3. **Quality** (`#btn-quality`):
   - For adaptive HLS streams (`ext_hls_vod`), LiteJelly reads real `hls.js` `MANIFEST_PARSED` levels and switches `currentLevel` without restarting playback.
   - For sources that return multiple distinct resolution candidates for the same `(server_id, audio_type)`, selecting a quality restarts playback with that variant.
   - For a single `Auto` source with no variant levels, LiteJelly honestly shows `Auto (Adaptive / source default)` instead of inventing resolutions.

Preferences are stored per `(profile_id, ext_id)` in SQLite (`ext_stream_preferences`) via `GET`/`POST /api/extensions/preferences` (supporting `server_id`, `audio_type`, `quality`, and `direct_play`: `"auto"`, `"proxy"`, or `"direct"`, plus `reset: true`). Viewers can edit them from **Extensions → Source settings**; blank options fall back to optional defaults declared on the `AnimeSource` class (`default_server`, `default_audio_type`, `default_quality`, `default_direct_play`). Non-secret `ExtSetting` schema defaults are also seeded into `ext_installed.settings` on first install. They are **separate** from local transcoder quality (`localStorage.litejelly_quality`) and from admin-level extension `settings` (such as site mirrors). If a saved preference isn't offered for an episode, LiteJelly falls back to the first available option and shows a fallback note.

To keep the TV/library initial payload under LiteJelly's 480 KB budget, extension player controls live in the lazy-loaded `static/ext-controls.js` module and only load when playing an `ext:` video.

**Servers are discovered per episode.** `video_links()` runs every time an episode is played (cached for 15 minutes), so the Server menu lists exactly the servers that resolved for that episode. A server the site offers but your extension cannot extract simply doesn't appear; log those partial failures (provider, stage, host only) so they show up in Admin → Logs instead of disappearing silently.

### Library titles in Anime, Shows and Films

**+ Add to library** on an extension title saves it per viewer (`ext_library`). Saved titles then appear alongside local media, fetched lazily by `static/ext-home.js` from `GET /api/extensions/library`:

- **In their own category**: `media_type` picks the place — `anime` → Anime, `movie` → Films, anything else → Shows. They show up in that Home rail, on the category page (nav tab), and in library search, sorted with local items. An **External** badge in the top-right corner of the poster marks them, and selecting one opens the title in the Extensions hub. Watched/genre filters leave them out, since they have no local watch state or genres.
- **Continue watching · Online** (Home): the most recent unfinished episode per show (or next unwatched episode when the last one is finished), with its progress bar; selecting it resumes playback.
- **Watched toggles & bulk marking**: toggle individual episode watched circles or use **Mark all watched / unwatched** on the title page (`POST /api/progress` and `POST /api/progress/bulk`).
- **Migrate**: if a source changes an entry's ID/URL or you want to switch sources, click **Migrate** on the title page to search installed extensions and atomically transfer the library entry, episode watch progress (matched by season/episode number), and tracker links (`POST /api/extensions/migrate`).

Home and the category tabs appear even when the viewer has only extension titles and no local videos. Titles from disabled extensions, or extensions the viewer no longer has access to, are hidden. Nothing loads when extensions are turned off.

## 5. Installing & Publishing Extensions

All installation actions are admin-only (**Admin → Extensions**):

1. **Repository JSON index**: Add an HTTPS URL pointing to a JSON index:

   ```json
   {
     "name": "My Extension Repo",
     "packages": [
       {
         "id": "my_source",
         "name": "My Source",
         "version": "1.0.0",
         "lang": "en",
         "nsfw": false,
         "description": "Catalog source.",
         "required_packages": ["beautifulsoup4"],
         "sha256": "<64-char lowercase sha256 of zip>",
         "download_url": "https://repo.example.com/my_source-1.0.0.zip"
       }
     ]
   }
   ```

   If `sha256` is supplied, LiteJelly refuses to install mismatched archives.

2. **ZIP upload (sideload)**: Upload a `.zip` containing `manifest.json` and `source.py` (either at the archive root or inside a single top-level directory).
3. **Local folder**: Point to an extension directory on the LiteJelly host.
4. **Built-in Custom Feed**: Configure an HTTPS `.m3u` / `.m3u8` / `.json` feed directly without writing Python.

### Per-User Access Control

- Newly installed extensions are enabled for **existing** profiles by default (unless explicit `allowed_profile_ids` are chosen during install).
- Profiles created **after** an extension is installed have **no access** until an admin grants it.
- Uninstalling an extension removes its `ext_user_access`, `ext_library`, `ext_episode_index`, `ext_progress`, and `ext_stream_preferences` rows.

## 6. Security & Network Rules

- **Strict SSRF Protection**: Outbound requests (`HttpClient` and `/media/ext/*` proxies) go through `litejelly.net.open_remote`:
  - `https://` only, port `443` only, no embedded URL credentials.
  - Every DNS resolution must be a globally routable public IP (no loopback, RFC 1918 LAN, link-local, or multicast addresses).
  - Every HTTP redirect is re-validated, and credential headers (`Authorization`, `API-Key`) are not forwarded across hosts.
  - Environment HTTP proxies are ignored.
- **Header Sanitization**: Media proxies only forward allowlisted headers (`Referer`, `Origin`, `User-Agent`, `Cookie`, `Authorization`, `Accept`, `Accept-Language`) with CR/LF stripped.
- **ZIP Extraction Safety**: Archives reject `..` traversal, absolute paths, drive prefixes, and symlinks, and cap total bundle size at 10 MiB (`manifest.json` at 2 MiB).
- **No Secret Logging**: Never include signed URLs, query strings, cookies, or tokens in raised error messages. Report only `(provider, stage, hostname, HTTP status / exception type)`.
- **No Python Sandbox**: Extensions execute as normal Python modules inside the LiteJelly server process. **Only install extensions you trust and have reviewed.**

## 7. Known Limitations

- **HTTPS public origins only**: Local HTTP media servers, LAN IPs, and non-443 ports are blocked by `validate_remote_url`.
- **No automated runtime sandbox**: Extensions share the server process and Python environment.
- **Disguised HLS segments**: Some CDNs serve MPEG-TS segments labelled as images or text. The segment proxy only passes through `video/*`, `audio/*` and `application/octet-stream`; anything else is served as `video/mp2t` (or `video/iso.segment` for `.m4s`/`.mp4`).
- **Proxy size caps**:
  - Playlists (`.m3u8`): 4 MiB max
  - Subtitles: 4 MiB max
  - Artwork: 4 MiB max (64 MiB bounded disk cache under `.cache/ext_art`)
  - HLS segments/keys: 64 MiB max
- **Token & cache TTLs**:
  - Catalog cache: 5 minutes
  - Resolved `video_links()` cache: 15 minutes
  - Media proxy tokens: 1 hour (in-memory; server restart invalidates active tokens)
- **Optional dependencies**: Extensions requiring `beautifulsoup4` or `cryptography` remain blocked until those packages are installed in the Python environment running LiteJelly.
- **Upstream anti-bot / WAF**: LiteJelly uses Python's `urllib` with TLS verification and does not run a headless browser or bypass Cloudflare challenges. Sites blocking non-browser TLS fingerprints or requiring JavaScript challenges will return HTTP `403`.
- **HLS quality switching on native HLS (Safari/some TVs)**: Manual level selection via `#btn-quality` requires `hls.js` (`MediaSource`). Browsers falling back to native HLS only expose adaptive `Auto`.
- **TV frontend budget**: Keep changes to core player files (`static/app.js`, `static/index.html`, `static/transport.js`) minimal so `tests.test_architecture` stays within the 480 KB raw / 120 KB gzip budget; place extension-only player logic in `static/ext-controls.js`.

## 8. Troubleshooting Checklist

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| Posters or streams return `502: Remote destination is not allowed` | URL is `http://`, uses a non-443 port, resolves to a private/LAN address, or the manifest sets `strict_hosts: true` and the host is not in `allowed_hosts` | Use HTTPS public hosts; with `strict_hosts`, add the exact host to `allowed_hosts` and reinstall. |
| `424 Failed Dependency` | Missing optional pip package listed in `required_packages` | Install the reported package in LiteJelly's Python environment and retry. |
| Player toast `Stream failed: Failed to fetch HLS playlist (<host>): ...` | The CDN rejected or could not serve the playlist | The host in the message is the failing CDN; check the reason (HTTP status, TLS, `strict_hosts`) and try another server from the Server menu. |
| `502` with `HTTP 403` | Upstream rejected `urllib` request, missing `Referer`/`Origin`, or anti-bot challenge | Verify which stage failed (`embed_lookup`, `embed_fetch`, `get_sources`, `hoster_resolve`) and check headers/mirror. |
| Quality menu only shows `Auto` | Source returned a single `Auto` HLS/MP4 URL and `hls.js` has not parsed multiple levels (or native HLS is active) | Normal for single-bitrate streams; if the master playlist has variants, verify `hls.js` is used. |
| Changes to an installed extension don't appear | Server is running cached module/results | Reinstall the ZIP/folder in Admin → Extensions (which clears caches) and restart LiteJelly if needed. |
