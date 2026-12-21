# LiteJelly Full Visual UI Guide

Every page, responsive device profile (`desktop`, `phone`, `tv`), dropdown menu, theme preset, modal dialog, video player popup, `/user` page, and `/admin` settings tab in LiteJelly is cataloged here.

> **Maintenance rule:** Whenever any UI screen, button, dropdown, modal, theme, or Admin/User setting changes, update the matching screenshots in `docs/ui-guide/` (and any sample references in the root [README.md](../../README.md)) in the same commit.

---

## Table of Contents
1. [Authentication & Multi-User Profiles](#1-authentication--multi-user-profiles)
2. [Home, Responsive Layouts, Search & Identification](#2-home-responsive-layouts-search--identification)
3. [Series Detail, Trackers, User Menu & Themes](#3-series-detail-trackers-user-menu--themes)
4. [Video Player, Menus, Sync Adjuster & Diagnostics](#4-video-player-menus-sync-adjuster--diagnostics)
5. [User Settings (`/user`)](#5-user-settings-user)
6. [Admin Settings Panel (`/admin`)](#6-admin-settings-panel-admin)
7. [Music, Books & Extensions Hubs](#7-music-books--extensions-hubs)

---

## 1. Authentication & Multi-User Profiles

| Screen | Preview | Notes |
| :--- | :--- | :--- |
| **First-Time Setup Wizard** | ![First-Time Setup](00-first-time-setup.png) | Three-step local onboarding stepper (`Server & Admin`, `Media Folders`, `Viewer Profiles`) with faceted prism brand mark. |
| **Sign-in (Desktop)** | ![Sign-in Desktop](01-signin-desktop.png) | Full-screen viewer login (username + password toggle; master admin stays isolated to `/admin`). |
| **Sign-in (TV Quick Connect)** | ![TV Sign-in & Quick Connect](02-signin-tv-quick-connect.png) | Displays a scannable QR code and 6-character Quick Connect code on TVs (`?ui=tv` / non-hover displays). |
| **Who's Watching?** | ![Who's Watching](03-whos-watching.png) | Netflix-style saved browser session tiles with per-user theme accents, `+ Add account`, and `Sign out all`. |

---

## 2. Home, Responsive Layouts, Search & Identification

| Screen | Preview | Notes |
| :--- | :--- | :--- |
| **Home (Desktop)** | ![Home Desktop](04-home-desktop.png) | Cleaned topbar (`Home / Shows / Anime / Films / Unrecognized`, `#search-input`, `#rescan-btn`, User chip), Hero spotlight, and `Continue watching` rail. |
| **Home (Phone `390x844`)** | ![Home Phone](05-home-phone.png) | Mobile layout (`data-profile="phone"`) with wrapped topbar controls and 48x48px touch targets. |
| **Home (TV 10-Foot UI)** | ![Home TV](06-home-tv.png) | Scaled typography, overscan safe area, and geometric D-pad spatial focus rings (`data-profile="tv"`). |
| **Search & Filter Chips** | ![Search & Filters](07-search-and-filters.png) | Live filtering across titles with inline result badge (`2 items`), watch-state chips, genre dropdown, and sort options. |
| **Identify Media Modal** | ![Identify Media Modal](08-unrecognized-identify.png) | Match unrecognized files to TMDb/TVmaze/AniList (`Film / Show / Anime`) or enter manual title/year. |

---

## 3. Series Detail, Trackers, User Menu & Themes

| Screen | Preview | Notes |
| :--- | :--- | :--- |
| **Series Detail** | ![Series Detail](09-series-detail.png) | Poster, backdrop, rating/genres/plot, Resume button, `Trackers` match trigger, and episode rows with watched checkmarks. |
| **Tracker Match Modal** | ![Tracker Match Modal](10-tracker-match-modal.png) | Streamlined per-title matching for AniList, MyAnimeList, and Trakt.tv (`Manage accounts` links to `/user#trackers`). |
| **User Dropdown Menu** | ![User Dropdown](11-user-dropdown.png) | Rightmost user pill opens `Themes`, `User settings`, `Admin panel` (hidden on TV), `Switch user`, and `Sign out`. |
| **Theme & Colors Modal** | ![Theme Modal](12-theme-modal-daylight.png) | Two-column Themes Studio with wireframe surface cards (`Obsidian`, `OLED Black`, `Cinema Slate`, `Daylight`), accent seeds, and live preview saved per user. |
| **Home in Daylight Theme** | ![Daylight Home](13-theme-daylight-home.png) | Live Daylight surface paired with Sakura Rose accent colors across topbar, hero, cards, and progress bars. |

---

## 4. Video Player, Menus, Sync Adjuster & Diagnostics

| Screen | Preview | Notes |
| :--- | :--- | :--- |
| **Player & OSD Dock** | ![Player OSD](14-player-osd.png) | On-screen controls (`Play/Pause`, `±10s`, `Prev/Next episode`, seek bar, `Quality`, `Subtitles`, `Advanced`, `Fullscreen`) with synced subtitle cue. |
| **Paused Idle Overlay** | ![Paused Idle Overlay](14b-player-paused-overlay.png) | Netflix-style dimmed showcase overlay shown after pausing idle; dismisses on click, key, or mouse move back to paused OSD. |
| **Subtitles Popup** | ![Subtitles Menu](15-player-subtitles-menu.png) | Track count badge, switch tracks (`File` / `Embedded`), upload local `.srt`/`.vtt`/`.ass` files, or search OpenSubtitles directly from the player. |
| **Advanced Options Popup** | ![Advanced Options](16-player-advanced-options.png) | Playback `Speed`, `Picture` (Fit/Fill), `Dialogue` leveling, `Streaming` (`Auto` / `Classic`), `Timing`, and `Stats`. |
| **Timing Adjuster** | ![Timing Menu](17-player-timing-menu.png) | Instant browser-side subtitle delay (`±1/10/50/250/1000 ms`) and FFmpeg audio offset (`±50 ms`). |
| **Playback Stats HUD** | ![Stats HUD](18-player-stats-hud.png) | Real-time health verdict, buffer ranges, codec actions (`copy`/`encode`), `fMP4 v0`/`a0`/`V-A`, delivery mode, latency, and stability counters. |

---

## 5. User Settings (`/user`)

| Screen | Preview | Notes |
| :--- | :--- | :--- |
| **Account & Appearance** | ![User Settings Top](19-user-settings-top.png) | Two-column Obsidian sidebar workspace with self-service display name, password rotation, and Material You theme customization. |
| **Trackers & Link a TV** | ![User Settings Lower](20-user-settings-trackers-tv.png) | Per-user AniList/MyAnimeList/Trakt.tv account linking + 6-character Quick Connect TV code approval (`/?pair=CODE`). |

---

## 6. Admin Settings Panel (`/admin`)

| Screen | Preview | Notes |
| :--- | :--- | :--- |
| **Admin Sign-In** | ![Admin Sign-in](21-admin-signin.png) | Dedicated server admin gate isolated from viewer browsing accounts. |
| **General** | ![Admin General](22-admin-general.png) | Sticky left sidebar console with system status, server name & network port/bind settings, admin password rotation, and sticky Save/Discard bar. |
| **Users** | ![Admin Users](23-admin-users.png) | Global `Require login` toggle, viewer account creation with per-folder and per-category access control, disable/delete actions, and local profiles. |
| **Library** | ![Admin Library](24-admin-library.png) | Collapsible Media Directory cards with color-tinted content-type pills (`Shows`, `Music`, `Comics`), per-row Edit/Browse/Remove/Chevron icon actions, online metadata API keys, suggested edits queue, and metadata cache controls. |
| **Directory Picker Modal** | ![Directory Picker](24b-admin-dir-picker.png) | Folder picker with `Roots` shortcut, direct path jump bar, empty/error status reporting, and `Use this directory`. |
| **Integrations** | ![Admin Integrations](25-admin-integrations.png) | OpenSubtitles account configuration + server-wide AniList/MAL/Trakt developer Client IDs/Secrets and auto-scrobble percentage. |
| **Playback (with HLS Cache)** | ![Admin Playback](26-admin-playback.png) | HEVC direct-play toggle, default transcode resolution, **Segmented HLS streaming + disk cache limit (MB) + live usage/Clear**, encoder benchmark, and trickplay previews. |
| **Logs** | ![Admin Logs](27-admin-logs.png) | Live verbosity level (`info`/`debug`/`trace`), filterable rotating log tail, and log clearing. |
| **Advanced** | ![Admin Advanced](28-admin-advanced.png) | FFmpeg preset/CRF/bitrates/concurrency, memory stream buffer, thumbnail cache budget, log rotation, custom FFmpeg paths, and settings export/import. |

---

## 7. Music, Books & Extensions Hubs

| Screen | Preview | Notes |
| :--- | :--- | :--- |
| **Music — Songs (A–Z)** | ![Music Songs](31-music-songs.png) | Cinema Obsidian `/music` hub separated from video tabs (`Home \| Music · Books · Extensions`), default **Songs** A–Z view, format/`HI-RES` pills, **Play next**, `+` playlist button, and topbar Rescan. |
| **Music — Full-Screen Player** | ![Music Full-Screen Player](32-music-fullscreen-player.png) | YouTube Music–inspired **Now playing** overlay with blurred album-art backdrop, working play/pause SVG toggle, seek bar, `-10`/`+10` skip, transport/volume controls, drag-to-dismiss handle, and tabbed **Up next** / **Lyrics** panel (sidecar `.lrc` + embedded tags, tap-to-seek). |
| **Music — Phone (`390×844`)** | ![Music Phone](33-music-phone.png) | Bottom tab bar stays anchored identically to Home/Extensions with the compact mini-player stacked cleanly above it (Shuffle/Repeat live in the full-screen view). |
| **Books & Comics Hub** | ![Books Hub](34-books-hub.png) | `/books` hub with Continue Reading rail, All/Series tabs with active series banner, `EPUB` format badges, progress bars, and Cinema Obsidian topbar/Rescan. |
| **CBZ Manga/Comic Reader** | ![Books Reader](35-books-reader.png) | Full-screen `.cbz` reader with Single/Double/Webtoon modes, Fit screen/Fit width/Original modes, LTR/RTL toggle (auto-defaulting from `ComicInfo.xml` `Manga=Yes`), tap zones, auto-advance to next issue, and page slider. |
| **EPUB Book Reader** | ![EPUB Reader](36-books-epub-reader.png) | Script-free typography reader for `.epub` books with chapter slider, `A-`/`A+` font scaling, progress saving, and prev/next chapter controls. |
| **Extensions Hub** | ![Extensions Hub](29-extensions-sources.png) | Browse enabled extension sources with unified `Home \| Music · Books · Extensions` nav bar. |
| **Extensions Detail** | ![Extensions Detail](30-extensions-detail.png) | Source title detail, episodes, and tracker matching. |
