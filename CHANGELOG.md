# LiteJelly Changelog

All notable user-facing changes to LiteJelly are recorded here.
Format: `## <major.minor.patch> — <YYYY-MM-DD>` followed by short, user-friendly bullets tagged `[Feature]`, `[Bug]`, `[Improvement]`, or `[Security]` (no internal code or file details).

## 0.24.7 — 2027-01-02
- [Improvement] Combined Admin account and Network settings into one sleek **Server & account** card under Admin → General, with separate **Admin account** (`Update account`) and **Network settings** (`Configure`) rows opening focused modals.
- [Improvement] Removed the redundant "Saves immediately" pills from the Admin account and Backup & restore cards.

## 0.24.6 — 2027-01-01
- [Improvement] In collapsed Admin sidebar mode, the expand toggle now stays hidden behind the LiteJelly logo and smoothly swaps in on hover or keyboard focus so icons stay locked in place during the animation.
- [Bug] Hid the scrollbar on the Admin sidebar navigation rail so it stays clean when collapsed.
- [Improvement] Removed the redundant Open Extensions hub button from the Admin → Extensions header.

## 0.24.5 — 2027-01-01
- [Improvement] Moved Admin account editing, database backup sensitive-section options (now with Select all / Unselect all), OpenSubtitles configuration, Add repository, and Add custom feed into clean focused modals to reduce clutter across Admin settings.
- [Improvement] Simplified the mDNS status display under Admin → General by removing the inline IP address list.
- [Improvement] Moved Forget this show next to the show selector in Admin → Library → Metadata cache so Clear everything stands clearly on its own as a global action.
- [Improvement] Placed Choose File and Install uploaded bundle side by side on one row in Admin → Extensions and removed the redundant upload hint text.

## 0.24.4 — 2027-01-01
- [Improvement] Redesigned the Admin sidebar into a full-height left-edge rail with the LiteJelly logo and a clean panel toggle icon at the top, removing the wasted left margin and redundant desktop top bar.
- [Improvement] Moved Sign out to the bottom of the Admin sidebar and moved Back to library into the bottom Save settings bar.

## 0.24.3 — 2027-01-01
- [Improvement] Merged duplicate TV and Film metadata provider rows under Admin → Integrations into a single **TV & Film** section, while keeping **Anime** focused on AniList and AniSkip.
- [Improvement] Applied the consistent bordered left-label / right-control layout across the remaining Admin sections (Identity & network, Admin account, Scanning & indexing, Identify media, Metadata cache, Watch-progress trackers, OpenSubtitles, Extension repository/feed forms, Logging & rotation, Buffers & cache budgets, Media binaries, and the startup config generator).
- [Improvement] Moved Clear image cache in Admin → Advanced to a trash-icon button beside the Artwork cache limit input to match Clear HLS cache.

## 0.24.2 — 2027-01-01
- [Improvement] Unified all three Playback settings sections (Direct play & streaming, Encoder & transcoding, and Scrub previews) into bordered left-label / right-control groups for consistent scanning and alignment.
- [Improvement] Moved the Clear HLS cache action to a trash-icon button beside the cache limit input and placed Test this encoder directly beside the hardware acceleration selector (stacking cleanly on narrow mobile screens).

## 0.24.1 — 2027-01-01
- [Bug] Switching between Admin settings categories now always scrolls back to the top instead of keeping the previous scroll position.

## 0.24.0 — 2027-01-01
- [Improvement] Added icons to every Admin sidebar section and a collapse toggle so the sidebar folds into a compact icon rail on desktop.
- [Improvement] Simplified the Admin sidebar status card to show active viewer count only, displaying "Local mode" on its own line when bound to localhost.
- [Improvement] Streamlined installed extension cards in Admin to a clean Enable/Disable toggle and an Edit icon opening a modal for viewer access, settings, playback defaults, and a shared Hold-to-uninstall button.
- [Improvement] Rewrote optional extension package descriptions in plain, user-friendly language and removed the redundant header on the Extensions runtime card.
- [Feature] Replaced the static startup config note under Admin → Advanced with an interactive `config.json` generator and one-click Copy button.

## 0.23.0 — 2027-01-01
- [Improvement] Simplified Admin → Library Media directories to a single Add folder button opening a modal with Browse, Content type, and Label fields.
- [Improvement] Replaced the three redundant directory row buttons with a single Edit icon; clicking any folder row opens the Edit modal with a safety Hold-to-delete button.
- [Improvement] Matched folder icon colors to each directory's content-type pill color for faster scanning.
- [Improvement] Hid the redundant username label in the Admin header on tablet and mobile widths.

## 0.22.0 — 2027-01-01
- [Security] Viewer sign-in is now always mandatory once server setup is complete — removed the optional toggle to turn off login requirements.
- [Bug] Fixed authenticated admin sessions getting rejected when triggering library rescans, live scan updates, or cached image previews.

## 0.21.0 — 2027-01-01
- [Improvement] Active viewer sessions in Admin are now grouped by user; clicking a user opens their active devices with individual Revoke and Revoke all actions.
- [Improvement] Viewer accounts in Admin are now clickable rows that open an Edit modal with all permissions, password reset, and a safety Hold-to-delete button.
- [Improvement] Creating a viewer account now opens a guided 3-step modal (Account, Profile, Access) with clear descriptions of folder access vs. media type filters.
- [Feature] Added an unsaved-changes warning modal when leaving Admin settings or signing out with unsaved edits (plus browser tab-close protection).

## 0.20.0 — 2027-01-01
- [Feature] Added per-extension playback settings on the Extensions page so viewers can set their preferred server, audio version (Sub/Dub/Raw), quality, and direct play vs. proxy mode per source — with a one-click reset back to the extension's own defaults.
- [Feature] Extensions can now declare default playback preferences and automatically seed non-secret setting defaults on first install without overwriting existing custom settings on updates.
- [Improvement] Admin Extensions cards now show a summary when an extension declares custom default playback preferences.

## 0.19.0 — 2027-01-01
- [Improvement] Redesigned the Admin settings console with clear section headers, uniform toggle switches, balanced multi-column forms, instant-save and restart badges, and a compact server status overview at the top of General.
- [Improvement] Reorganized scattered settings into their natural sections: active viewer sessions now have their own card, all transcoding controls live under Playback, log rotation lives under Logs, and Advanced holds only buffers, cache budgets, and binary paths.
- [Feature] Added Admin controls for automatic video deinterlacing and custom transcoding video/audio codecs (security-sensitive proxy and HTTPS certificate paths remain startup-only).
- [Bug] Fixed broken warning box colors on the Extensions tab, missing divider styles, and uneven checkbox/input alignment across Admin forms.

## 0.18.2 — 2027-01-01
- [Improvement] Local server configuration files are now ignored by Git so pulling updates won't conflict with your custom settings.

## 0.18.1 — 2027-01-01
- [Improvement] Skip Intro and Skip Credits buttons now share the same 10-second left-to-right auto-dismiss fill timer as Next episode, using a subtle translucent gray fill bar.
- [Bug] Fixed the Next episode countdown timer staying visible after seeking backward before the end-of-episode window.

## 0.18.0 — 2027-01-01
- [Feature] Added an Activity & Stats dashboard to the User page showing hours watched, completed videos/episodes, active-day streak, books finished/pages read, music playlists/songs, and recent watch/reading history for each profile.

## 0.17.0 — 2027-01-01
- [Feature] Extensions now show live health status dots (healthy, degraded, or unreachable) with average latency and recent error details on source pills.
- [Feature] When an extension server fails to start playback or drops out early, the player now automatically tries the next available server once each before showing an error.

## 0.16.3 — 2027-01-01
- [Improvement] Playback diagnostics in Admin now capture extension ID, server name, and early-end events so flaky streams are easier to spot.
- [Improvement] Extracted video streaming, HLS session, artwork, and trickplay route handlers into their own internal module and updated Admin browser tests (including backup redaction checks).

## 0.16.2 — 2027-01-01
- [Improvement] Simplified the Up Next prompt into a single compact Next episode button matching Skip Credits, with a 10-second left-to-right fill timer that automatically dismisses it.

## 0.16.1 — 2026-12-30
- [Security] Database backups are now redacted by default (stripping login sessions, password hashes, tracker credentials, and extension secret fields, then vacuuming the exported file). Admins can selectively choose which sensitive sections to include or click Download full backup with a warning confirmation.

## 0.16.0 — 2026-12-30
- [Feature] Large video libraries (over 300 titles) now use windowed scrolling in the grid so even 3,000+ videos scroll smoothly with a small, constant number of cards in memory.

## 0.15.19 — 2026-12-30
- [Bug] Fixed the mobile bottom navigation bar leaving a 10px gap on the left edge and kept the active pill highlight aligned when a scrollbar appears or the window resizes.
- [Bug] Fixed the video player control bar clipping off-screen in narrow (`<= 600px`) browser windows by matching phone horizontal scrolling.

## 0.15.18 — 2026-12-30
- [Feature] PDF books without an embedded cover image now automatically generate a first-page thumbnail in the browser instead of showing a plain letter badge.
- [Bug] Fixed the floating bottom chapter bar overlapping the last line of text in the EPUB book reader.
- [Improvement] Split database setup and migration logic into its own internal module and removed an unused menu helper for cleaner maintenance.

## 0.15.17 — 2026-12-30
- [Improvement] Hid the Streaming mode (Auto/HLS/MSE/Classic) option during extension playback since extension streams manage their own delivery format, matching the Dialogue option cleanup.

## 0.15.16 — 2026-12-29
- [Bug] Fixed episodes with post-credits scenes showing the Up Next card instead of Skip Credits during the ending credits — Skip Credits now stays available so you can jump straight to the post-credits scene, and Up Next appears near the true end of the episode.

## 0.15.15 — 2026-12-29
- [Improvement] Hid the Dialogue (Boost/Night) option during extension playback since audio leveling only applies to local files, preventing unnecessary stream restarts.

## 0.15.14 — 2026-12-29
- [Bug] Fixed episodes unexpectedly marking themselves watched and jumping to the next episode when playback failed to start or stopped early — the player now attempts to recover where supported or shows an error message instead.

## 0.15.13 — 2026-12-28
- [Bug] Fixed subtitles disappearing after switching extension stream servers — the player now automatically switches to the matching subtitle track on the new server (and keeps subtitles turned off if you had them off).

## 0.15.12 — 2026-12-28
- [Feature] WebVTT and SRT subtitles now support screen positioning (line, position, alignment, regions, and `{\an1}`–`{\an9}` overrides), `<font color>` colors, background highlight colors, and basic `STYLE` color classes using the same layout engine as ASS subtitles.

## 0.15.11 — 2026-12-28
- [Bug] Fixed the player controls and mouse cursor auto-hiding while scrolling through OpenSubtitles search results.
- [Bug] Fixed the Advanced menu tooltip bubble popping up automatically right after opening the menu instead of waiting for you to hover or navigate with the keyboard.

## 0.15.10 — 2026-12-27
- [Feature] OpenSubtitles search now highlights exact file-hash matches first, shows each subtitle's framerate (FPS), and warns when a subtitle's FPS does not match your video file.

## 0.15.9 — 2026-12-27
- [Feature] Expanded the player Advanced Streaming mode pill to Auto, HLS, MSE, and Classic so you can pick a specific delivery mode (with automatic fallback if a file does not support it).

## 0.15.8 — 2026-12-27
- [Improvement] Replaced the always-visible help line in the player Advanced menu with a floating hover tooltip bubble (appearing after a brief pause, with keyboard shortcut badges for Timing and Stats).

## 0.15.7 — 2026-12-27
- [Bug] Fixed the Stats panel reporting an inflated audio/video offset on B-frame streams by accounting for MP4 edit lists (now showing the true decoded sync offset).
- [Improvement] Removed remaining duplicate color-parsing and theme fallback code in favor of the shared UI helpers.
- [Improvement] Split extension stream selection into a dedicated helper for easier maintenance.

## 0.15.6 — 2026-12-27
- [Improvement] Upgraded the player Advanced menu so Speed, Picture, Dialogue, and Streaming use one-click sliding pill controls instead of cycling buttons, with clear descriptions on hover or focus explaining what each option does.
- [Bug] Fixed inconsistent font styling between Timing/Stats and the other rows in the player Advanced menu.

## 0.15.5 — 2026-12-27
- [Improvement] When a direct-play video hits a decode or format error, LiteJelly now switches to compatible H.264/AAC streaming at your current resolution instead of dropping to 720p.
- [Improvement] Consolidated internal stream recovery and failure tracking into a single owner for simpler, more predictable playback behavior.

## 0.15.4 — 2026-12-27
- [Improvement] Redesigned the player Stats panel to be wider, cleaner, and strictly single-line with no text wrapping (hover any row to see the full details).
- [Improvement] The Stats panel now clearly shows the subtitle format (such as ASS, SRT, WebVTT, or PGS), whether it is embedded or external, and the active renderer, along with separate State, Video, Audio, Buffer, Stream, Health, and Events rows.
- [Bug] Fixed hover tooltips not appearing on the recent playback events row in Stats.

## 0.15.3 — 2026-12-27
- [Improvement] Slow mobile hotspots and congested networks no longer trigger premature stream restarts while video data is still actively arriving.
- [Feature] The player Stats panel now shows the recent playback event timeline (last 20 transitions), and Admin now displays an in-memory list of the last 50 automatic playback fallbacks with no personal data stored.

## 0.15.2 — 2026-12-27
- [Bug] Fixed 10-bit HEVC videos being sent untouched to browsers that only support 8-bit HEVC; LiteJelly now checks 8-bit and 10-bit HEVC (with audio) separately before playing.
- [Improvement] When a remuxed video hits a codec or buffer error, the player now switches straight to compatible H.264/AAC streaming at your current timestamp instead of retrying the broken stream or dropping to classic mode.

## 0.15.1 — 2026-12-27
- [Bug] Fixed playback failures on one episode forcing later, unrelated episodes onto classic streaming until you toggled the setting manually.
- [Improvement] Made playback recovery, seeking, and resume timestamps consistent across every streaming mode so recoveries always pick up at the right spot.
- [Bug] Fixed a background timer leak when closing the player while paused and a retry counter staying stuck after a temporary server-busy response.
- [Bug] Fixed spurious abort errors during buffered stream seeks and reconnects.

## 0.15.0 — 2026-12-27
- [Improvement] Subtitles are now kept reliably in memory instead of tied to the video element, so switching streams, seeking, or recovering from a connection hiccup never wipes or hides your subtitles.
- [Improvement] The player Stats panel now displays the real subtitle format, loading state, errors, and total line count for every subtitle type.
- [Bug] Fixed styled subtitles that actually contained standard web subtitles downloading the same file twice.
- [Bug] Fixed a background timer leak when switching rapidly between episodes.

## 0.14.5 — 2026-12-27
- [Bug] Fixed 5.1 surround-sound videos falling back to classic streaming because the audio channel layout was missing.
- [Bug] Fixed stream fallback restarting videos from the beginning instead of keeping your resume point.
- [Bug] Fixed subtitles disappearing after a stream fallback even though the track was selected.
- [Bug] Fixed a background abort error when switching away from a buffered stream.

## 0.14.4 — 2026-12-27
- [Bug] Fixed episodes sometimes repeating the first 1–2 seconds multiple times when opening or clicking Play Next.
- [Bug] Switching to your saved audio language now happens before playback starts instead of restarting right after the episode begins.

## 0.14.3 — 2026-12-27
- [Bug] Fixed subtitles sometimes failing to load until you refreshed the page.
- [Bug] Subtitles now appear promptly even on videos with embedded fonts that take time to prepare.
- [Bug] Fixed a delay when a subtitle track needed to fall back to standard web subtitles.

## 0.14.2 — 2026-12-26
- [Security] Hardened the built-in PDF reader by disabling script evaluation inside PDF files.
- [Improvement] Long PDFs in continuous scroll mode now load pages as you scroll, using much less memory.
- [Bug] Fixed a race where switching PDFs quickly could show the wrong document.

## 0.14.1 — 2026-12-26
- [Improvement] Faster Home page startup by loading video player features only when you play a video.

## 0.14.0 — 2026-12-26
- [Feature] Built-in PDF reader now works everywhere with no extra tools to install, including single page, two-page book spread, continuous scroll, fit modes, table of contents, bookmarks, and saved reading progress.

## 0.13.2 — 2026-12-26
- [Improvement] Unified navigation bars, search controls, account buttons, hero banners, and spacing across Home, Music, Books, Extensions, User, and Admin pages.
- [Improvement] Standardized top bar heights, collapsed tablet search icons, automatic navigation dividers, wider hero buttons, and placed the Back button consistently inside Music Album and Playlist headers.
- [Feature] PDFs now open inside the built-in LiteJelly reader layout instead of a plain browser frame.

## 0.13.1 — 2026-12-26
- [Feature] Added Picture-in-Picture (PiP) support in the video player (button beside Fullscreen or `Shift+P`), including Safari support and clean exit when closing the player.

## 0.13.0 — 2026-12-26
- [Feature] Added optional built-in HTTPS/TLS support so you can serve LiteJelly securely on your network without extra tools, with automatic secure cookies and HTTPS Quick Connect QR codes.
- [Bug] Fixed accidental text selection on video player overlays (Up Next, Skip Intro/Credits, paused screen, and controls) while keeping playback stats copyable.
- [Improvement] Refreshed UI guide screenshots to match the latest Home, Music, and Books designs.

## 0.12.1 — 2026-12-26
- [Feature] Added a realistic diagonal corner-curl page-turn animation in the two-page EPUB reader (bottom-right forward, bottom-left backward), with soft shadows and reduced-motion support.
- [Bug] Fixed chapter turns briefly flashing the new chapter heading or a loading message before the page animation started.
- [Improvement] Two-page EPUB books now flow cleanly across multiple spreads without cropping or collapsing across the center crease at any screen size.
- [Improvement] Kept the top bar above the book and floated the bottom progress pill over the page; tap the center to smoothly expand the book full height, or tap the far left/right edges (or swipe on mobile) to turn pages.

## 0.12.0 — 2026-12-25
- [Feature] Added automatic online lyrics lookup (via LRCLIB, no API key needed) for songs without local or embedded lyrics, cached for offline reuse.
- [Feature] Redesigned the EPUB reader with a minimal top bar, floating Contents & Bookmarks drawer, clickable table of contents links, in-chapter search, appearance controls (font size, Obsidian/Daylight paper, single or two-page spread), and fullscreen reading.
- [Improvement] Much better EPUB chapter detection (including single-file books), inline formatting preservation, and safe inline images.
- [Improvement] Matching dark scrollbars across the app and locked background scrolling while the book reader is open.
- [Feature] Added first-page cover thumbnails and page counts for PDFs.

## 0.11.0 — 2026-12-25
- [Feature] Added a smooth album-art expand/collapse animation when moving between the Music mini-player and full-screen Now Playing, plus drag-to-dismiss on the artwork with live feedback.

## 0.10.1 — 2026-12-25
- [Bug] Fixed update release notes not loading properly on Windows.
- [Improvement] Added a consistent server version and online status footer across Home, Music, Books, Sign-In, Who's Watching, and Admin Setup.
- [Feature] Redesigned the Music hub with a **Listen Now** discovery tab (spotlight banner, quick tracks, recent albums, playlists, top artists) and a dedicated **Songs** tab for the full library.
- [Improvement] Streamlined the Music mini-player (click any open space to expand, flush progress bar, and fixed the volume slider closing on hover) and redesigned mobile Now Playing with dedicated full-screen **Lyrics** and **Up Next** views.
- [Improvement] Improved full-screen Now Playing with stacked synced lyrics and queue, keyboard shortcuts (`ArrowLeft`/`ArrowRight` skip, `ArrowUp`/`ArrowDown` volume, `M` mute), drag-and-drop queue reordering with edge scrolling, and queue persistence across page reloads.
- [Improvement] Cleaned up Music styling with shared buttons, right-aligned format badges, pill-shaped audio settings, full-row highlights, and tighter footer spacing.
- [Feature] Redesigned the Books & Comics hub with a **Bookmarks** tab, 6-column cover grid, sorting, format badges (CBZ, EPUB, PDF), finished indicators, and themed EPUB cards.
- [Improvement] Polished the Home hero carousel slide counter and metadata chips.

## 0.10.0 — 2026-12-25
- [Security] Added a configurable trusted proxy allowlist so forwarded HTTPS headers are only trusted from proxies you explicitly approve.
- [Feature] Added Linux VAAPI and ARM V4L2 M2M hardware video encoding options.
- [Feature] Added an opt-in automatic deinterlacing option for interlaced videos.
- [Improvement] Background tabs pause live update connections automatically and reconnect when you return.
- [Improvement] Large music libraries now load tracks smoothly in chunks as you scroll.
- [Improvement] Added safer shared caching and locking helpers for extensions.

## 0.9.2 — 2026-12-25
- [Improvement] Faster page loads by loading the Theme Studio only when opened, with unified styling and helpers across all pages.
- [Feature] Added the full account menu (Home, User settings, Admin panel, Sign out) on Music, Books, and Extensions pages.
- [Improvement] Added on-screen feedback while applying an audio delay change.
- [Improvement] Faster, lighter background checks when waiting for online ratings and episode descriptions on external shows.

## 0.9.1 — 2026-12-25
- [Bug] Fixed HDR videos showing washed-out or incorrectly tagged colors when transcoded to standard 8-bit video.
- [Improvement] HDR videos now automatically tone-map to SDR on displays that don't support HDR, and 7.1 surround audio scales cleanly down to 5.1 when needed.
- [Improvement] First video playback starts with the right video and audio format immediately by checking device capabilities in the background.
- [Improvement] Background music and book scans no longer overlap, and external streaming connections are capped so local playback stays smooth.

## 0.9.0 — 2026-12-25
- [Feature] Replaced the single Home spotlight with a 6-slide hero carousel featuring recently added and unwatched titles, arrow controls, dots, shuffle, and auto-rotation.
- [Feature] Redesigned the Music hub and full-screen Now Playing view with a featured album banner, Hi-Res/Lossless filters, animated equalizer bars, 2×2 playlist mosaics, live visualizer, and quick Like button.
- [Improvement] Upgraded Music audio playback so ReplayGain boosts and smooth crossfading work reliably across desktop browsers and iOS Safari.
- [Feature] Redesigned the Books & Comics hub with Continue Reading cards, format filters (All, Manga / CBZ, EPUB, PDF), and sorting options.
- [Improvement] Bundled self-hosted fonts and unified the dark obsidian look, navigation, and TV remote support across Sign-In, Setup, and Who's Watching screens.
- [Bug] Fixed large video libraries stopping from loading more cards when scrolling down.
- [Improvement] Refreshed project documentation, design guidelines, and contributor instructions.

## 0.8.4 — 2026-12-25
- [Improvement] Removed the blank thumbnail box from the player's **Up next** card for both local and external episodes.

## 0.8.3 — 2026-12-25
- [Bug] Fixed the paused screen for external episodes so it now shows the season/episode number, title, and description.

## 0.8.2 — 2026-12-25
- [Improvement] Moved episode range pills into a vertical left sidebar (horizontal strip on phones) so they stay clearly separate from Season tabs.
- [Bug] Fixed episode range labels to show the actual episode numbers in reverse-ordered long anime (e.g. `1180–1131` instead of `1–50`).
- [Improvement] Added a subtle loading shimmer while ratings load, prefetched metadata when adding external titles to your library, and only queried fallback sources when info is missing.

## 0.8.1 — 2026-12-25
- [Bug] Fixed Back navigation from Home → external show → player so pressing Back returns you to Home instead of dropping into Extensions.

## 0.8.0 — 2026-12-25
- [Feature] Added 50-episode range pills on local and external series pages (auto-selecting your current episode) so shows with 1,000+ episodes open instantly.
- [Improvement] Sped up online metadata loading for external titles and reduced unnecessary background artwork downloads.
- [Improvement] Unified shared progress bars, watch badges, and Back buttons across pages.

## 0.7.3 — 2026-12-25
- [Bug] Fixed external media ratings, genres, year, banners, and episode descriptions not loading when Online metadata was enabled in Admin settings.
- [Improvement] Standardized Back button and rating styles across Home, Extensions, and Music.

## 0.7.2 — 2026-12-25
- [Improvement] Unified watched, in-progress, and unwatched icons, colors, tooltips, and progress bars between local and external series pages.
- [Improvement] Added a helpful note on external detail pages when Online metadata is turned off in Admin settings.

## 0.7.1 — 2026-12-25
- [Feature] Added series completion progress bars (`X / Y watched`) on Shows & Anime cards and series headers, while keeping per-episode progress on episode rows and Continue Watching.
- [Improvement] Redesigned external show detail pages to match the local series page look and feel.
- [Bug] Fixed anime metadata lookups for titles with a `Season N` suffix so ratings and episode descriptions match correctly.
- [Improvement] Older cached AniList metadata automatically refreshes to pick up missing ratings, years, genres, descriptions, and banners.

## 0.7.0 — 2026-12-25
- [Feature] Added automatic device capability detection so compatible TVs and browsers can direct-play HEVC, 10-bit video, HDR, AC-3/EAC-3, and 5.1 surround audio without unnecessary conversion.
- [Feature] Added gapless preloading and selectable **Crossfade** (`Off`, `2s`, `4s`, `6s`, `8s`) in the Music player.
- [Feature] Added **ReplayGain** volume normalization (`Off`, `Track`, `Album`) for Music playback.

## 0.6.1 — 2026-12-25
- [Feature] Added a **Migrate this title** shortcut when an external title fails to load, with full keyboard navigation support in the modal.
- [Bug] Preserved cached episode lists if a refresh temporarily returns empty results.
- [Improvement] Clearer update-check error messages when a remote repository requires login credentials.

## 0.6.0 — 2026-12-25
- [Improvement] Large video libraries (3,000+ titles) now load smoothly in batches as you scroll or use TV remote arrow keys.
- [Bug] Fixed empty-library button spacing, replaced emoji icons that could go blank on TVs, and improved heading accessibility.
- [Improvement] Aligned card and loading-skeleton heights to reduce layout shifting on first load.

## 0.5.0 — 2026-12-25
- [Feature] Added HDR-to-SDR tone mapping when converting HDR10/HLG videos for standard displays.
- [Feature] Added automatic conversion for 10-bit H.264 videos for TV compatibility, with automatic fallback if direct play fails to decode.
- [Feature] Added automatic deinterlacing when re-encoding interlaced video.
- [Improvement] Faster seeking and segment startup on transcoded streams, plus compressed static assets for quicker page loads.

## 0.4.0 — 2026-12-25
- [Improvement] Unplugged or temporarily unavailable media folders are kept in Admin settings, marked **Unavailable**, and picked up automatically once reconnected.
- [Improvement] Cleaner server shutdown on Linux, macOS, and Termux so background video conversions stop immediately.
- [Improvement] Music conversions now have their own separate limit so audio never blocks video playback, and stop immediately when you disconnect.
- [Security] Added stricter idle connection timeouts and per-IP connection limits so stalled clients cannot lock out other viewers.
- [Security] Added a confirmation warning before installing external extensions that don't include a checksum.
- [Bug] Fixed duplicate encoders starting on simultaneous requests and added brief retries when the server is temporarily busy.
- [Bug] Fixed external episodes not showing **Up next** or auto-advancing when finished.
- [Bug] Fixed online **Continue watching** cards showing the whole series progress bar instead of the current episode's progress.

## 0.3.2 — 2026-12-25
- [Bug] Fixed Music and Book downloads with non-Latin characters in filenames.
- [Bug] Fixed Admin sign-in errors with non-ASCII usernames.
- [Security] Hardened viewer sign-in timing so invalid usernames cannot be guessed by response speed.
- [Bug] Fixed extension subtitle errors returning clearer error codes.
- [Bug] Fixed invalid audio delay values resetting cleanly to `0 ms` and aligned the menu range with the server's ±5000 ms limit.
- [Improvement] Clarified README documentation for hardware encoding and Screen Wake Lock requirements.

## 0.3.1 — 2026-12-25
- [Improvement] Update notifications in the launcher and **Admin → Updates** now show version numbers and plain release notes instead of raw commit logs.
- [Improvement] Kept launcher update output concise unless something goes wrong.
- [Improvement] Clarified versioning and changelog instructions for contributors.

## 0.3.0 — 2026-12-25
- [Feature] Added **Migrate** for extension titles to move your library entry, watch progress, and tracker links to a new source or URL.
- [Feature] Added per-episode watched toggles and **Mark all watched / unwatched** buttons on Extensions.
- [Feature] Added saved episode caching with background refresh and a manual **Refresh** button on Extensions.
- [Bug] Fixed online **Continue watching** so finishing an episode advances to the next unwatched episode.
- [Feature] Added watched-episode progress bars across Home, Extensions Browse/Search, Library, and Detail views.
- [Feature] Added online ratings, descriptions, genres, release years, and episode synopses to external titles.
- [Feature] Added an interactive launcher script with first-run setup, update prompts, and an **Admin → General → Updates** check button.
- [Improvement] Continue Watching now opens the series page first so pressing Back returns you there.
- [Improvement] Cleaned up legacy browser compatibility code for modern browsers.
