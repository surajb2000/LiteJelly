# LiteJelly Changelog

All notable user-facing changes to LiteJelly are recorded here.
Format: `## <major.minor.patch> — <YYYY-MM-DD>` followed by bullet items.

## 0.14.4 — 2026-12-27
- Fixed repeated opening 1–2s playback loops on episode start / Play Next:
  - Stop `FRAG_LOADED` in `static/hls-player.js` from resetting `hls.sessionRecoveries` until playback has genuinely progressed past `recoveryStartAt + 3s`, preventing repeated restarts from `t=0` when segment 0 downloads cleanly but fails to decode/play.
  - Fall back immediately on unrecoverable `bufferIncompatibleCodecsError` / `manifestIncompatibleCodecsError` instead of restarting HLS 3 times back-to-back, and preserve `onHlsLevels` across HLS recovery.
  - Apply remembered audio language selection in `startPlayback()` *before* calling `loadSource()`, preventing the first 1–2s from playing on the wrong track and immediately restarting from `0`.

## 0.14.3 — 2026-12-27
- Fixed subtitles sometimes failing to load until a page refresh:
  - Always attach subtitle tracks on HLS start and recovery (`startHlsStream`), instead of skipping attachment when `initial` is `false`.
  - Clear finished/exhausted `session.operations['subtitle:...']` entries and check real `<track>` readiness (`readyState === 2` or actively loading) so toggling or re-attaching self-heals failed or reset tracks instead of staying stuck.
  - Stop cold-cache embedded font extraction (`/api/subtitle/fonts`) from blocking JASSUB ASS subtitle startup indefinitely (`2.5s` wait cap), and reset `jassubState.loading` on cancelled init returns.
  - Fall back immediately to WebVTT `<track>` when a track labeled ASS returns `text/vtt` / `WEBVTT` instead of retrying for `46s`.
  - Write cached `.vtt`, `.ass`, and `.json` subtitle conversions atomically via temp file + `os.replace` so concurrent requests never read truncated/empty files.

## 0.14.2 — 2026-12-26
- **PDF reader security (`CVE-2024-4367`):** disabled dynamic JS evaluation in `pdf.js` (`isEvalSupported: false`) when opening PDFs.
- **PDF Webtoon memory virtualization:** replaced eager rendering of every PDF page with `IntersectionObserver`-driven virtualized placeholder slots (`.reader-pdf-slot`) that render pages sequentially on demand, cap live canvases at `10`, and release off-screen canvas backing stores (`width = height = 0`) without jumping scroll height.
- **PDF document lifecycle safety:** deduplicated concurrent same-book loads, added a generation counter (`docSeq`) and `loadingTask.destroy()` cancellation on book switches or reader close, and ensured late-resolving superseded documents are immediately destroyed instead of overwriting the active PDF.
- Added a Playwright regression test in `tests/browser/test_books.py` verifying `isEvalSupported: false`, Webtoon virtualization/eviction bounds on a 20-page PDF, and concurrent load cancellation/dedup.

## 0.14.1 — 2026-12-26
- **Faster Home startup & payload headroom:** lazy-loaded `transport.js`, `player-menus.js`, and `subtitles.js` on first video play instead of loading them on every Home page visit (freeing ~`90 KB` raw / ~`21 KB` gzipped of initial `/` payload budget).
- Cleaned up shared frontend helpers: removed 5 redundant manual `Origin` headers in Books in favor of `window.LiteJelly.shell.apiPost()` (`X-LiteJelly-Request: 1`), stripped dead local helper fallbacks across Music, Books, Extensions, User, and Admin (keeping Admin's dedicated `X-LiteJelly-Admin: 1` CSRF header separate), and documented the `ui-shell.js` contract.
- Added a top-5 per-asset raw/gzip breakdown to `FrontendBudgetTests` failure messages.

## 0.14.0 — 2026-12-26
- Upgraded the integrated **PDF reader** to client-side **pdf.js** (Apache-2.0 `pdfjs-dist@3.11.174`, vendored under `static/vendor/pdfjs/` and lazy-loaded only when opening a PDF). PDFs now render natively as crisp HiDPI vector pages inside the Cinema Obsidian reader across all platforms with zero server-side tool installs required, supporting **Single page**, **Double spread** (with cover offset and `LTR`/`RTL`), **Webtoon** vertical scroll, fit modes, real page counts, PDF outline **Table of Contents**, bookmarks, bottom scrubber, and progress sync.
- Removed the unused server-side PDF page-rendering cache/503 fallback route (`render_pdf_cover()` remains for grid cover thumbnails).

## 0.13.2 — 2026-12-26
- Unified the shared app shell (`#topbar`, nav capsule, search, avatar button, pill glider, view transitions) in `static/tokens.css`, moved shared hub primitives into `static/hub.css`, and consolidated `clear`, `setText`, `apiGet`, and `apiPost` helpers into `static/ui-shell.js`, eliminating duplicated CSS/JS across `/`, `/music`, `/books`, `/extensions`, `/user`, and `/admin`.
- Standardized topbar heights (`40px`), collapsed tablet search icon styling, automatic nav separators (`Music` / `Books` / `Extensions`), centered avatar-only account button, wider `148×44` hero action buttons, unified `.lj-detail-hero` banner with the back button inside Music Album & Playlist heroes, and tighter footer spacing.
- Replaced the raw browser `<iframe>` PDF viewer with LiteJelly's integrated Books reader chrome (backed by optional server-side page rendering and caching with a calm inline setup notice when no renderer is installed).

## 0.13.1 — 2026-12-26
- Added **Picture-in-Picture (PiP)** support in the video player (`#player-pip-btn` beside Fullscreen, shortcut `Shift+P`). Supports both the standard Picture-in-Picture API and Safari WebKit presentation mode, auto-hides on unsupported devices, updates `aria-pressed` / labels on enter and leave events, and exits cleanly when closing the player.

## 0.13.0 — 2026-12-26
- Added **optional stdlib HTTPS/TLS (`SEC1`)**: configure `tls_cert` and `tls_key` in `config.json` (or `--tls-cert` / `--tls-key` CLI flags) to serve LiteJelly directly over TLS 1.2+ with zero extra dependencies. Session cookies automatically include the `Secure` flag when served over TLS or behind a trusted HTTPS reverse proxy, Quick Connect QR codes use `https://`, and certificate file paths are never exposed in `/api/config`.
- Fixed stray blue text selection on video player overlays (**Up Next**, **Skip Intro/Credits**, **Paused screensaver**, and **OSD**) while keeping playback diagnostics copyable.
- Refreshed `docs/ui-guide/` screenshots (`04-home-desktop`, `05-home-phone`, `31-music-songs`, `32-music-fullscreen-player`, `33-music-phone`, `34-books-hub`, and `36-books-epub-reader`) to match the current Cinema Obsidian / Stitch UI.

## 0.12.1 — 2026-12-26
- Added a **Google Books–style diagonal corner-curl page turn** in the EPUB two-page spread reader: turning forward peels from the **bottom-right corner** and turning backward mirrors from the **bottom-left corner**, keeping text crisp vector DOM with a curved crease sheen, cast shadow, and warm Daylight parchment shading (honoring `prefers-reduced-motion`). The landed incoming page stays fully opaque while shadows dissolve softly, preventing snaps or ghost words on blank pages.
- Fixed **chapter transitions** to snapshot the outgoing spread before fetching the next chapter, keeping the current page visible until the curl starts so the new chapter heading and `"Loading chapter…"` never briefly flash.
- Upgraded the **two-page book spread** to true multi-spread horizontal pagination (`column-count: 2` with `overflow-wrap: break-word` and a `1240px` max spread width) so long chapters flow cleanly across `Page 1–2 of N` without cropping or collapsing across the spine at any viewport size or DPI scale, and turning backward past Spread 1 lands on the previous chapter's last spread.
- Refined the **EPUB reader chrome & controls**: kept the top bar cleanly above the book while floating the bottom chapter pill bar over the bottom of the book, smoothly expanding the book upward when tapping the center to hide the bars; removed side arrow buttons in favor of tapping the outer left/right margin edges of the book itself (plus touch swipe on mobile).

## 0.12.0 — 2026-12-25
- Added **`F7` online lyrics fallback** via **LRCLIB** (free, no API key required): tracks without sidecar `.lrc` or embedded lyrics automatically fetch synced/plain lyrics from LRCLIB (`/api/get` with `/api/search` fallback) and cache hits persistently locally (7-day negative miss cache; offline failures never cached).
- Redesigned the **EPUB reader** to match the Stitch *Book Reader — Dune Messiah* desktop and mobile screens: minimal topbar (`EPUB` badge, author · chapter subtitle, no download button), floating **Contents & Bookmarks** drawer, clickable in-book Table of Contents links, inline **Search in chapter** bar with match highlighting, **Appearance (`Aa`)** popover (`A-`/`A+`, `Obsidian`/`Daylight` paper surface, `Auto`/`Single`/`Spread` layout defaulting to 2-page book spread on landscape screens and single page on portrait), full-height page card even for short chapters, subtle center spine crease, 3D book page-flip animation on chapter turns, fullscreen toggle, and a slim bottom chapter scrubber bar.
- Upgraded **EPUB parsing & chapter detection**: resolves real chapter titles from EPUB 3 `nav` and EPUB 2 `NCX` tables of contents (falling back to headings then cleaned filenames), splits single-file EPUBs cleanly by `#fragment` TOC anchors (or `<h1>`/`<h2>` headings for large files), skips non-linear wrapper items, preserves inline formatting (`bold`, `italic`, `code`, `underline`, `sup`/`sub`, bullet lists), and safely renders inline EPUB images via `/api/books/epub/asset`.
- Moved Cinema Obsidian scrollbar styling into shared `tokens.css` and locked `html`/`body` scroll while the Books reader is open (eliminating the harsh grey background scrollbar next to the reader).
- Added **PDF first-page cover thumbnails** (cached in `book_covers/` using optional `pypdfium2`, `fitz`, `pdftoppm`, `gs`, or `mutool` with a pure-stdlib embedded JPEG cover fallback), estimated PDF page counts, and an offline-friendly **Open / Download PDF** bar inside the PDF reader.

## 0.11.0 — 2026-12-25
- Added a shared-element album art **FLIP morph animation** when expanding from the Music mini-player to full-screen **Now Playing** and collapsing back (matching cover position, scale, border radius, and shadow on a GPU-composited ghost layer while the sheet fades and slides smoothly).
- Extended drag-to-dismiss gestures onto the **Now Playing** album artwork with subtle live shrink feedback, velocity-aware flick dismissal, smooth spring-back on short pulls, and seamless release-to-mini-player morphing (all skipped cleanly when `prefers-reduced-motion: reduce` is enabled).

## 0.10.1 — 2026-12-25
- Fixed update changelog parsing on Windows by reading `git` command output explicitly as UTF-8 instead of the system code page.
- Added the shared bottom server footer (`LiteJelly v<version>` + `● Server online` status pill) across Home, Music, Books, Sign-In, Who's Watching, and Admin Setup, replacing the raw host/IP string on Sign-In.
- Completed the Stitch **Music Hub (`/music`)** & **Now Playing** redesign:
  - Added `Listen Now` discovery tab (Recently Added filter, spotlight banner, elevated **Quick tracks** capped at 4 songs, Recently Added Albums rail, Playlists & Mixes 2×2 mosaic rail with `+ New playlist` card, Top Artists circular rail) and a dedicated **Songs** tab for the full A–Z chunked track list.
  - Cleaned up the floating mini-player bar (removed Lyrics, Queue, and Expand buttons; clicking any open space opens Now Playing; clipped the top progress bar flush inside the border) and fixed the hover vertical volume popover closing when moving toward the slider.
  - Upgraded full-screen **Now Playing** to stack **Synced Lyrics** and **Up Next** alongside the cover stage and live spectrum visualizer, removed the outer `NOW PLAYING` topbar and moved collapse/like/playlist/settings actions inside the top of the cover card for more vertical room, removed the download button, redundant Up Next/Lyrics pill toggle, and hardcoded `LRC` badge, and replaced native `<select>` dropdowns in the `tune` popover with segmented Cinema Obsidian pill selectors (`Crossfade`, `Normalize`, `Visualizer`).
  - Added a zero-scroll mobile **Now Playing** layout (`<= 820px`) with a bottom **Lyrics** / **Up Next** bar that opens each section as its own full-screen view with a back button and tap-again toggle.
  - Matched Stitch transport icons (`replay_10`, `forward_10`, `volume_up`), fixed synced lyrics highlighting and smooth center-scrolling (including `[mm:ss:xx]` LRC timestamps), and enabled keyboard shortcuts even while controls have focus (`ArrowLeft`/`ArrowRight` ±10 s, `ArrowUp`/`ArrowDown` ±5 % volume, `M` mute).
  - Replaced queue numbers in **Up Next** with the 6-dot drag handle (`drag_indicator`) featuring smooth live sibling shifting, automatic edge scrolling, and keyboard `ArrowUp`/`ArrowDown` reordering; persisted the active play queue order in `localStorage` across page reloads (restored paused without autoplaying).
  - Shared `.hero-play` / `.hero-browse` button styles via `tokens.css`, removed circular borders from row action buttons, right-aligned compact `FLAC` format pills, stretched full-row selection highlights, removed excess bottom padding above the `/music` footer, and added sleek theme-matched custom scrollbars.
- Completed the Stitch **Books & Comics Hub (`/books`)** & **EPUB reader** redesign: added the profile-wide **Bookmarks** tab (`Library` / `Series` / `Bookmarks`), moved sorting into the `All books & comics` header above a 6-column 2:3 cover grid, added format badges to CBZ as well as EPUB/PDF, green finished indicators, 2-line titles, and themed the EPUB reader with Cinema Obsidian cards and hanging-punctuation blockquotes.
- Refined the **Home Hero Carousel** eyebrow (`Slide X of Y`) and metadata chips, and deduplicated Music album/artist/playlist card builders.

## 0.10.0 — 2026-12-25
- Added `trusted_proxies` IP/CIDR allowlist in `config.json` so `X-Forwarded-Proto` is only honored from configured reverse proxies (Quick Connect QR URLs and OAuth redirect URIs).
- Added Linux **VAAPI** (`h264_vaapi` via `/dev/dri/renderD128`) and ARM **V4L2 M2M** (`h264_v4l2m2m`) hardware encoder support with safe device checks and timed self-testing.
- Added opt-in `auto_deinterlace` in `config.json` to transcode and deinterlace interlaced H.264 streams (`bwdif`/`yadif`) instead of stream-copying.
- Closed background-tab and `pagehide` SSE `EventSource` connections automatically and reconnected on visibility return.
- Added chunked track list rendering (`120` tracks per chunk with scroll-load + Show more button) on `/music` for large audio libraries.
- Added thread-safe `TTLCache` helper in `ext_sdk.py` and opt-in `serialized: true` locking for extension sources.

## 0.9.2 — 2026-12-25
- Wired the shared `static/ui-shell.js` helper across all pages (`/`, `/music`, `/books`, `/extensions`, `/user`, `/admin`) and moved the Theme Studio dialog to lazy-loaded `theme-studio.js`/`theme-studio.css` (reclaiming raw payload headroom on `/`).
- Added the full account dropdown menu (`Home`, `User settings`, `Admin panel`, `Sign out`) across `/music`, `/books`, and `/extensions` via shared `user-menu.js` and `tokens.css`.
- Added in-flight OSD feedback (`"Applying audio offset…"`) when changing audio delay triggers a stream restart.
- Switched external series metadata polling to a lightweight `?meta_only=1` request so waiting on ratings/synopses transfers under 1 KB instead of re-sending full episode lists.

## 0.9.1 — 2026-12-25
- Fixed HDR video transcoding so 8-bit `yuv420p` H.264 output always tone-maps to BT.709 (never tagged as PQ/BT.2020 even if the client reports HDR display support).
- Forced HDR-to-SDR tone mapping instead of direct play/remux when an SDR client plays HDR HEVC (when `zscale` and `tonemap` are available).
- Clamped 7.1 surround audio encodes to 5.1 (`-ac 6`) when the client reports 6-channel support.
- Pre-warmed client media capability probing on idle (with a `'none'` sentinel and brief 150 ms wait) so the very first playback in a new tab gets the right codec/audio plan.
- Coalesced overlapping Music/Books background scans and capped concurrent external media proxy streams (`12` max) to keep local LAN playback responsive.

## 0.9.0 — 2026-12-25
- Replaced the single daily Home spotlight with a **6-slide Home Hero Carousel** mixing recently added and unwatched titles, with previous/next arrows, slide progress dots, a shuffle button, eased scrim gradients, and auto-rotation paused on hover, focus, or reduced motion.
- Redesigned the **Music Hub (`/music`)** and full-screen **Now Playing** overlay with a Featured Album spotlight banner, Hi-Res/Lossless filter chips, 40 px track thumbnails, animated 3-bar playing equalizer bars, 2×2 playlist cover mosaics, ambient album detail headers, a live 24-bar spectrum visualizer, and a quick Like button.
- Upgraded Music playback to use the **Web Audio API** (`GainNode` + safety limiter) so positive ReplayGain volume boosts and equal-power crossfading work reliably across desktop browsers and iOS Safari.
- Redesigned the **Books & Comics Hub (`/books`)** with horizontal Continue Reading spotlight cards, format filter pills (`All`, `Manga / CBZ`, `EPUB`, `PDF`), and sorting (`Recently added`, `Title A–Z`, `Reading progress`).
- Self-hosted **Mulish**, **Instrument Sans**, and **Spline Sans Mono** variable WOFF2 fonts (SIL OFL 1.1), extracted the shared `static/ui-shell.js` helper (bringing unified theming, pill gliding, and TV D-pad spatial navigation across hubs), and ported Cinema Obsidian polish (dual ambient glow, specular card hairlines, `● Server online` footer, `100svh` full-screen views, and `overflow-x: clip`) to Sign-In, First-Time Setup, and Who's Watching.
- Fixed the chunked library grid scroll-loading regression so browsing large libraries loads additional cards reliably as you scroll.
- Refreshed `README.md`, `DESIGN_SYSTEM.md`, `CONTRIBUTING.md`, and added `AGENTS.md` + `.github/copilot-instructions.md`.

## 0.8.4 — 2026-12-25
- Removed the thumbnail box from the player's **Up next** card (for both external and local media) so it stays compact and never shows a blank box when an episode has no still.

## 0.8.3 — 2026-12-25
- Fixed the player's paused screensaver overlay for external episodes so it now displays the **season/episode code**, **episode title**, and **episode description** (from extension data or cached TVmaze/AniList metadata, falling back to the show synopsis).

## 0.8.2 — 2026-12-25
- Moved episode range pills to a sticky **vertical sidebar on the left** of the episode list (collapsing to a horizontal strip on phones) so episode ranges and horizontal Season tabs stay clearly separated.
- Fixed episode range labels to reflect actual episode numbers in each slice (e.g. `1180–1131` instead of `1–50` for newest-first anime like *One Piece*).
- Prefetched online metadata (without unused artwork downloads) when adding an external title to Library, added a bounded in-memory LRU cache to `MetadataProviders.cached_series()`, and showed a subtle `Loading rating…` shimmer while `meta_pending` is active.
- Ensured TVmaze is queried only when show metadata or per-episode synopses are actually missing from AniList.

## 0.8.1 — 2026-12-25
- Fixed Back navigation when opening an external show/episode from **Home**: exiting the player lands on series details, and pressing **Back** again returns straight to **Home** (`/`) instead of dropping into the Extensions page (coming from Extensions still returns to Extensions).

## 0.8.0 — 2026-12-25
- Added Crunchyroll / Hotstar-style **50-episode range pills** (`1–50`, `51–100`, …, auto-selecting the range containing your current/next episode) on both local and external series pages so long anime like *One Piece* (1,000+ episodes) render instantly.
- Sped up external metadata enrichment by running 2 background lookup workers, skipping unused cast/poster image downloads for external titles, and backing off detail polling intervals (`1.5s → 2.5s → 4s → 5s`).
- Consolidated remaining duplicate UI rules (`.card-status`, `.card-progress`, `.card-progress-fill`, `.episode-range-bar`) into `tokens.css` and reused `.series-back` in Books.

## 0.7.3 — 2026-12-25
- Fixed external media metadata enrichment silently skipping AniList and TVmaze lookups (`ext_routes.py` looked for `app.providers` / `app.enrich` instead of `Application`'s real `app.metadata` / `app.enricher` attributes). Ratings, genres, year, banner, and episode descriptions now populate automatically for external anime and shows when Online metadata is enabled.
- Consolidated shared `.series-back` and `.meta-rating` styles into `tokens.css` so Home, Extensions, and Music share the exact same Back button and rating styling without duplicating CSS.

## 0.7.2 — 2026-12-25
- Extracted shared series/episode watch controls (`static/series-ui.js` and `tokens.css`) so local and external series detail pages use the exact same watched/in-progress/not-started SVG icons, colors, tooltips, and progress bars.
- Added an honest inline note on external detail pages when **Online metadata** is disabled in **Admin → Library** (explaining why ratings and episode descriptions are empty).

## 0.7.1 — 2026-12-25
- Added series completion progress bars (`X / Y watched`) on local Shows & Anime series cards and inside the local series **Episodes** header, while keeping episode completion bars on episode rows and Continue Watching cards.
- Redesigned external media detail pages (`/extensions?ext=...&item=...`) to match the local series detail design language (cinema hero scrim, larger shadowed poster, Back button inside hero, bold rounded-rect action buttons, star rating highlight, clamped synopsis, and unified Obsidian episode cards with inline watch toggle and episode progress bars).
- Fixed anime metadata enrichment for titles with a `Season N` suffix (e.g. `Black Clover Season 2`) so TVmaze fallback queries the base show title and matches season-specific episode synopses and missing ratings/genres.
- Bumped the online metadata cache schema (`CACHE_VERSION = 3`) so older cached AniList entries automatically refresh `rating`, `year`, `genres`, `description`, and `banner` fields.

## 0.7.0 — 2026-12-25
- Added device media capability probing (lazy-loaded) so compatible TVs and browsers can direct-play HEVC, 10-bit H.264, AC-3/EAC-3, keep HDR metadata without unnecessary tone-mapping, and preserve 5.1 surround audio (when dialogue levelling is off).
- Added dual-audio gapless track preloading and selectable **Crossfade** (`Off`, `2s`, `4s`, `6s`, `8s`) in the full-screen music player using an equal-power curve.
- Added **ReplayGain** volume normalization (`Off`, `Track`, `Album`) in Music using embedded track/album gain and peak tags (works with both `mutagen` and `ffprobe`).

## 0.6.1 — 2026-12-25
- Added a **Migrate this title** quick action when an extension detail page fails to load (broken/dead URL recovery), plus keyboard focus trapping and focus restore for the Migrate modal.
- Preserved previously cached extension episodes if a background or manual refresh transiently returns an empty episode list.
- Improved update-check error messages when a remote git repository requires authentication credentials.

## 0.6.0 — 2026-12-25
- Added chunked grid rendering (60 cards per batch with automatic scroll and D-pad arrow expansion) so large libraries (3,000+ videos) paint quickly and stay responsive.
- Fixed empty-library button spacing, replaced the emoji empty-state icon with an inline SVG (avoids missing glyphs on TVs), and standardized pages to a single `<h1>` heading.
- Aligned posterless cards and skeleton hero heights to eliminate blank space above frames and reduce first-load layout shift.

## 0.5.0 — 2026-12-25
- Added HDR-to-SDR (BT.709) tone mapping when transcoding HDR10/HLG video on FFmpeg builds with `zscale` and `tonemap` support.
- Transcoded 10-bit H.264 files automatically for TV compatibility, and added a one-time automatic transcode fallback if a direct-play file fails to decode in the browser.
- Added automatic deinterlacing (`bwdif` / `yadif`) when re-encoding interlaced video.
- Forced 4-second keyframes on transcoded HLS streams so segment lengths stay responsive instead of jumping to ~10 s.
- Enabled cached gzip compression for static assets (JS, CSS, SVG, JSON, WASM) with `Vary: Accept-Encoding` and distinct ETags (cuts JASSUB WASM and main JS/CSS transfer sizes sharply).

## 0.4.0 — 2026-12-25
- Preserved unplugged or temporarily unavailable media folders when saving Admin settings, marked them **Unavailable** in Admin, and automatically picks them back up on rescan once reconnected.
- Added graceful `SIGTERM` shutdown on Linux/macOS/Termux so FFmpeg child processes stop cleanly under systemd or Docker.
- Added a dedicated concurrency limit and shared stream buffering/cleanup for music transcodes so audio never starves video transcodes and disconnects stop FFmpeg immediately.
- Added a shorter initial header read timeout and per-IP connection cap so idle connections cannot lock out other viewers.
- Added an explicit confirmation warning before installing remote extensions that do not provide a SHA-256 checksum.
- Fixed concurrent requests for the same HLS segment spawning duplicate encoders, and retried briefly on HTTP `503` busy responses instead of immediately leaving HLS.
- Fixed external/extension episodes not showing **Up next** or advancing to the next episode when finished.
- Fixed **Continue watching · Online** cards showing the series completion bar on unstarted **Up next** episodes (progress bar now reflects the episode itself only).

## 0.3.2 — 2026-12-25
- Fixed downloads with non-Latin filenames (music and books) so filenames and file bytes transfer intact.
- Fixed admin sign-in errors when using non-ASCII usernames.
- Hardened viewer sign-in timing so unknown usernames take the same password-hash time as valid ones.
- Fixed extension subtitle-list errors returning proper status codes (`403` / `404` / `424` / `502`) instead of `500`.
- Fixed non-finite audio delay values (like `NaN`) resetting cleanly to `0 ms`, and matched the player's audio delay menu range to the server's ±5000 ms limit.
- Clarified README notes for hardware encoding (removed VAAPI claim) and Screen Wake Lock (HTTPS / `localhost` only).

## 0.3.1 — 2026-12-25
- Update notifications in `start.py` and **Admin → Updates** now compare versions (`a.b.c`) and show release notes from `CHANGELOG.md` instead of raw git commits.
- `start.py` now keeps update success messages concise and prints git output only if an update fails.
- Documented the `a.b.c` SemVer bump rule and changelog workflow in `CONTRIBUTING.md`.

## 0.3.0 — 2026-12-25
- Added Aniyomi-style **Migrate** for extension titles to transfer library entries, episode watch progress, and tracker links across changed IDs or sources.
- Added per-episode watched/unwatched toggles and **Mark all watched / unwatched** bulk controls on Extensions.
- Added persistent episode/details caching with background refresh and a manual **Refresh** button on Extensions.
- Fixed online **Continue watching** so finishing an episode advances to the next unwatched episode and deduplicates legacy keys cleanly.
- Added watched-episode progress bars across Home, Extensions Browse/Search, Library, and Detail views.
- Enriched extension title details with ratings, descriptions, genres, year, and episode synopses from cached metadata providers (AniList / TVmaze).
- Added interactive `start.py` launcher with OS-aware first-run dependency setup, git update prompts, and **Admin → General → Updates** check button.
- Continue Watching titles now open the series page and set `?series=...&watch=...` in the URL so Back returns to the series page.
- Removed the legacy Chrome 55–84 floor and dead polyfills (`replaceChildren`, `padStart`, `Element.remove`, `no-flex-gap`).
