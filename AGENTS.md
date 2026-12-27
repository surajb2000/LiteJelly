# LiteJelly — AI Agent Instructions

Read this file alongside [CONTRIBUTING.md](CONTRIBUTING.md) and [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md) before changing code.

## Non-Negotiable Constraints

1. **Zero runtime pip dependencies.** The server must run on standard Python 3.10+ stdlib only. Optional enhancements (`Pillow`, `beautifulsoup4`, `cryptography`, `mutagen`) must degrade gracefully when absent. Never add required packages to `requirements.txt`.
2. **Zero frontend build step.** Vanilla HTML5, CSS3, and ES6+ JS only—no npm, no bundlers, no frameworks. Target modern evergreen browsers (Chrome/Edge 90+, Firefox 90+, Safari 15+).
3. **Strict frontend payload budget.** Assets loaded by `static/index.html` must stay within `500 KB` raw and `120 KB` gzipped (enforced by `tests/test_architecture.py`). Put non-initial UI features in lazily loaded scripts.
4. **Module tier DAG & security guards.** Every module in `litejelly/` has an explicit tier in `tests/test_architecture.py`. Lower tiers must never import higher tiers; handler modules must never import `web.py`; every admin route in `admin_routes.py` must call `require_admin()` first (`write=True` on mutations).
5. **Zero dynamic `innerHTML`.** Never inject dynamic/untrusted data with `innerHTML`, `outerHTML`, or `insertAdjacentHTML`. Build DOM via `document.createElement`, `<template>` cloning, and `.textContent`.
6. **Ask before installing** any tool, package, browser, or virtual environment on a developer's machine.

## Playback, FFmpeg & A/V Sync Rules

* Always pass `-nostdin` and `stdin=subprocess.DEVNULL` so FFmpeg never leaves terminals in no-echo mode. On Windows use `CREATE_NO_WINDOW`.
* Always wrap subprocesses in `try ... finally` and clean up with `streaming.terminate_process`.
* **Never break the split MP4 muxer contract:**
  * MediaSource requests (`mse=1`) use `MSE_MOVFLAGS` (`empty_moov+frag_discont+negative_cts_offsets`) + `make_non_negative`.
  * Progressive `<video src>` requests use `PROGRESSIVE_MOVFLAGS` (`delay_moov`) + `make_zero`.
* Pass `-noaccurate_seek` whenever video is stream-copied; keep accurate seek when re-encoding video. Never snap `-ss` to an unverified open-GOP keyframe.
* Every HLS request must send `client` and `seq`, and release on player exit/pagehide.
* Never encode 8-bit `yuv420p` H.264 with HDR transfer tags (`smpte2084`); always tone-map to BT.709 when outputting 8-bit video.
* Verify A/V sync and transcode changes against **real FFmpeg output**, not argument-string assertions alone.

## UI, Design System & Shared Code Rules

* **Single source of truth:** Consume tokens from `static/tokens.css` and follow [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md) ("Cinema Obsidian"). Do not hard-code surface colors or invent one-off button/topbar classes per page.
* **No cross-page duplication:** Reuse shared helpers for theming, pill gliding, topbar navigation, toasts, and account menus across `/`, `/music`, `/books`, `/extensions`, `/user`, and `/admin`.
* **10-foot TV & accessibility first:** Every interactive element must work with keyboard and TV remote D-pad (Arrows + Enter + Back), preserve `--shadow-focus`, respect `@media (prefers-reduced-motion: reduce)`, wrap hover-only rules in `@media (hover: hover)`, and use `overscroll-behavior: contain` inside scrollable overlays.
* **UI craft checklist:** Fewer alignment lines; same-hue neutral shades per theme; single-line buttons (`white-space: nowrap`); multi-stop eased scrim gradients; `slashed-zero tabular-nums` on monospace diagnostics/codes; fade overlapping layers as a group (`isolation: isolate`); `1px` inset image outlines; zero page-level horizontal scroll (`overflow-x: clip`); no thin small text; calm action-first copy; `100svh` (with `100vh` fallback) on full-screen views; hue-tinted shadows on colored surfaces.
* **Screenshot sync:** When changing visible UI, update affected screenshots in `docs/ui-guide/` (and matching embeds in `README.md`).

## Verification & Workflow

```bash
python3 -m unittest discover -s tests              # full stdlib unit suite (~50s)
python3 -m unittest tests.test_architecture -v     # DAG, route guards, API contracts, bundle budget
python3 -m unittest discover -s tests/browser -v   # Playwright E2E (when venv/Playwright is present)
python3 tools/pre_commit.py                        # staged syntax, JSON, secret/size guard
```

* Before editing lines in core modules, search `tools/mutate_*.ps1` for matching targets and update the target if you refactor a guarded line so CI mutation checks stay valid.
* Prefer behavioral tests over source-string assertions.
* Never skip, weaken, or delete a failing test to get green.
* Bump `litejelly/__init__.py` (`__version__`) and prepend a plain, user-friendly entry to `CHANGELOG.md` for pushed releases. Prefix each bullet with `[Feature]`, `[Bug]`, or `[Improvement]` (or `[Security]` when applicable) and describe only what changed for the user—omit internal file names, function names, test names, and implementation jargon.
