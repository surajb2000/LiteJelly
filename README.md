# LiteJelly

A lightweight, self-hosted personal media server for **movies, shows, anime, music, books, and comics**—built to run fast on budget smart TVs, phones, laptops, and low-power home servers (including Android Termux) with **zero required Python packages** and **no frontend build step**.

---

## Why LiteJelly

Full-featured media servers like Plex or Jellyfin ship multi-megabyte web clients that lag or crash on budget smart TVs with 512 MB–1 GB RAM. LiteJelly keeps both ends small and predictable:

* **Zero required dependencies:** Runs on standard Python 3.10+ using only the standard library. Optional packages (`Pillow`, `mutagen`, `beautifulsoup4`, `cryptography`) add WebP resizing, rich music metadata, and extension helpers—and degrade cleanly when omitted.
* **Lightweight web UI:** Under 500 KB raw (~115 KB gzipped) of vanilla HTML, CSS, and JavaScript for the entire library and video player, with self-hosted fonts and zero external CDNs.
* **Built for 10-foot TVs and phones:** Scales layout, typography, hit targets, and 5% TV overscan padding automatically based on what the screen and pointer can do, with full D-pad spatial navigation and QR Quick Connect sign-in.
* **Smart playback & A/V sync:** Direct-plays browser-native files, remuxes compatible video with audio conversion, or transcodes on the fly via FFmpeg with segmented fMP4 HLS, MediaSource buffering, HDR tone mapping, deinterlacing, and hardware encoder self-testing.

---

## Screenshots

See the **[Full Visual UI Guide (28 screenshots)](docs/ui-guide/README.md)** for every page, theme, and settings tab.

| Desktop Home | Series Detail & Trackers |
| :---: | :---: |
| ![Desktop Home](docs/ui-guide/04-home-desktop.png) | ![Series Detail](docs/ui-guide/09-series-detail.png) |

| Player OSD & Subtitles | Live Playback Stats HUD |
| :---: | :---: |
| ![Player OSD](docs/ui-guide/14-player-osd.png) | ![Playback Stats HUD](docs/ui-guide/18-player-stats-hud.png) |

| TV Quick Connect Sign-In | Mobile Home |
| :---: | :---: |
| ![TV Quick Connect](docs/ui-guide/02-signin-tv-quick-connect.png) | ![Phone Home](docs/ui-guide/05-home-phone.png) |

---

## What It Supports

* **Video Library (`/`):** Movies, TV shows, and anime grouped automatically into seasons and episodes, with Continue Watching, Up Next, Skip Intro/Credits (chapters, AniSkip, TheIntroDB), seek-bar scrub previews, dialogue boost/night levelling, audio/subtitle delay controls, and per-series track memory.
* **Subtitles:** Automatic discovery of sidecar `.srt`, `.vtt`, `.ass`/`.ssa` files (plus `Subs/` folders), embedded subtitle extraction, full styled ASS rendering via bundled JASSUB WebAssembly, PGS/VobSub burn-in, in-player subtitle upload, and optional OpenSubtitles search.
* **Music (`/music`):** Tracks, albums, artists, and per-profile playlists with lossless/Hi-Res badges, synced `.lrc` & embedded lyrics, ReplayGain normalization, crossfade, and automatic transcoding for non-native formats (`wma`, `ape`, `dsf`, `aiff`).
* **Books & Comics (`/books`):** CBZ comic/manga reader (single, double-page, webtoon, RTL manga mode), EPUB chapter reader, PDF support, per-profile reading progress, and bookmarks.
* **Optional Extensions (`/extensions`):** Self-hosted Aniyomi-style extension sources with per-profile libraries, episode caching, watched toggles, and source migration. See [docs/EXTENSIONS.md](docs/EXTENSIONS.md).
* **Profiles & Watch Trackers (`/user`):** Per-viewer accounts with folder/category permissions, custom themes (Obsidian, OLED, Slate, Daylight + Material You accent seeds), and per-viewer two-way sync for **AniList**, **MyAnimeList**, and **Trakt.tv**.

---

## Quick Start

### Recommended launcher (`start.py`)

Clone the repo and run `start.py`. On first launch it detects your OS, checks for `ffmpeg` and optional Python packages, asks before installing anything, checks for updates, and starts the server:

```bash
git clone https://github.com/surajb2000/LiteJelly.git
cd LiteJelly
python3 start.py
```

Useful launcher flags:
```bash
python3 start.py --setup            # Re-run the dependency wizard
python3 start.py --no-update-check  # Skip the git update check
python3 start.py --port 8096        # Forward any server.py flag
```

### Platform setup

<details>
<summary><strong>Linux (Ubuntu/Debian, Fedora, Arch)</strong></summary>

```bash
# Ubuntu / Debian
sudo apt update && sudo apt install -y python3 python3-venv python3-pip ffmpeg git

# Fedora
sudo dnf install -y python3 ffmpeg git

# Arch Linux
sudo pacman -S --needed python python-pip ffmpeg git
```

If `ufw` is active, open your server port on the LAN: `sudo ufw allow 8000/tcp`.
</details>

<details>
<summary><strong>macOS</strong></summary>

```bash
brew install python ffmpeg git
python3 start.py
```

Approve the macOS firewall prompt if asked so TVs and phones on your Wi-Fi can connect.
</details>

<details>
<summary><strong>Android (Termux)</strong></summary>

Install the F-Droid or GitHub build of [Termux](https://termux.dev), then run:

```bash
termux-setup-storage
pkg update && pkg upgrade -y
pkg install -y python ffmpeg python-pillow git
git clone https://github.com/surajb2000/LiteJelly.git
cd LiteJelly
termux-wake-lock
python server.py --host 0.0.0.0 --port 8000
```

LiteJelly automatically lowers background thumbnail workers on Termux to prevent thermal throttling. Browse media under `/storage/emulated/0/...`.
</details>

<details>
<summary><strong>Windows</strong></summary>

Install **Python 3.10+**, place `ffmpeg.exe` and `ffprobe.exe` next to `server.py` (or on `PATH`), and run:

```powershell
python start.py
```
</details>

### First-time setup

1. On the **same machine** running LiteJelly, open `http://127.0.0.1:8000/admin`.
2. Complete the 3-step setup wizard: create your admin account, add your media folders (`movies`, `shows`, `anime`, `music`, `books`, `comics`, or `mixed`), and create viewer accounts if desired.
3. Open the **Network URL** printed at startup (for example `http://192.168.1.50:8000` or `http://litejelly.local:8000` via built-in mDNS) on your TV, phone, or browser. On a TV, scan the **Quick Connect** QR code from a signed-in phone to sign in without typing with a remote.

### Direct `server.py` options

For scripts or background services, run `server.py` directly:

```bash
python3 server.py                      # Start using defaults and saved settings.json (plus optional config.json)
python3 server.py --port 8096          # Listen on a different port
python3 server.py --local              # Bind to 127.0.0.1 only
python3 server.py --dir "/path/Media"  # Serve temporary folder(s) for this run only
python3 server.py --verbose            # Debug logging for this run
python3 server.py --reset-admin        # Reset forgotten admin credentials locally
```

---

## TV Remote & Keyboard Controls

| Key / Remote Button | Library View | Video Player |
| :--- | :--- | :--- |
| **Arrow keys (D-pad)** | Move focus spatially to nearest control | Left/Right seek 10s · Up/Down volume |
| **Enter / OK / Space** | Open or play item | Play / Pause |
| **Back / Escape** | Clear search or go back | Exit player |
| **N / P** | — | Next / previous episode |
| **S** | — | Skip intro or credits (when shown) |
| **C / B / Q / A** | — | Subtitles / Audio track / Quality / A/V Timing |
| **`[` / `]` / `\`** | — | Nudge subtitle timing -100 ms / +100 ms / reset |
| **M / F / I** | — | Mute / Fullscreen / Live playback stats HUD |

---

## Metadata & Artwork

LiteJelly reads local sidecars first with no network required:
* Kodi `.nfo` files (`Episode.S01E01.nfo`, `tvshow.nfo`, `movie.nfo`)
* Local artwork (`poster.jpg`, `folder.jpg`, `cover.jpg`, `fanart.jpg`, `backdrop.jpg`, `*-thumb.jpg`)

Optional online metadata (**Admin → Library → Online metadata**, off by default) fills missing plots, ratings, genres, cast, and artwork in the background using **TVmaze**, **AniList**, **AniSkip**, **TheIntroDB**, and optional free keys for **TMDb** and **OMDb**. Downloaded artwork is cached locally so your library keeps working offline.

> Show metadata from [TVmaze](https://www.tvmaze.com) (CC BY-SA). Film metadata from [TMDb](https://www.themoviedb.org) (not endorsed or certified by TMDb).

---

## Configuration, Storage & Security

* **Settings:** Changes made in `/admin` save to `settings.json` and apply live (except `host`, `port`, and file-logging limits, which require a restart). An optional git-ignored `config.json` can be created beside `server.py` for startup-only overrides (`trusted_hosts`, `trusted_proxies`, `tls_cert`, `tls_key`, `auto_deinterlace`, and `transcode.video_codec`/`audio_codec`). If you previously pulled a tracked `config.json`, back up any custom values before pulling the update that untracks it.
* **Data vs. Cache:** Watch history, viewer accounts, playlists, and tracker links live in `data/litejelly.db` (SQLite WAL). Everything in `.cache/` (thumbnails, trickplay sprites, resized images, HLS segments, metadata cache) is disposable and safe to clear.
* **Security model:** LiteJelly is designed for a **trusted home LAN** (or private VPN like Tailscale/WireGuard).
  * First-time admin creation is loopback-only (`127.0.0.1`).
  * Passwords use salted PBKDF2-SHA256 with per-IP login lockout and `HttpOnly`, `SameSite=Strict` cookies.
  * Requests with unknown public `Host` headers are rejected (`421`) to block DNS rebinding; add custom domains via `"trusted_hosts"` in `config.json`.
  * Traffic is currently plain HTTP on the LAN (meaning browsers disable `navigator.wakeLock` on non-localhost HTTP origins). Do not expose the port directly to the public internet.

---

## Documentation

| Guide | Who it's for |
| --- | --- |
| [Visual UI Guide](docs/ui-guide/README.md) | Walkthrough of every page, player menu, theme, and settings screen |
| [Extensions Guide](docs/EXTENSIONS.md) | Installing, configuring, writing, and securing extensions |
| [Design System](DESIGN_SYSTEM.md) | Designers & frontend contributors — Cinema Obsidian tokens, typography, and UI craft rules |
| [Contributing & Architecture](CONTRIBUTING.md) | Developers — module tiers, A/V sync rules, security boundaries, testing, and mutation checks |
| [AI Agent Instructions](AGENTS.md) | AI coding assistants (also wired in [.github/copilot-instructions.md](.github/copilot-instructions.md)) |
| [Changelog](CHANGELOG.md) | Release history and upgrade notes |

---

## Running Tests

```bash
python3 -m unittest discover -s tests             # Full stdlib unit suite
python3 -m unittest discover -s tests/browser -v  # Optional Playwright browser tests
```

---

## License

MIT License. Built for personal, private home network media streaming.
