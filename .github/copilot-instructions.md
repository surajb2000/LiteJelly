# Copilot Instructions for LiteJelly

Follow [AGENTS.md](../AGENTS.md), [CONTRIBUTING.md](../CONTRIBUTING.md), and [DESIGN_SYSTEM.md](../DESIGN_SYSTEM.md) for all changes in this repository.

## Quick Guardrails

- **Backend:** Python 3.10+ standard library only (zero required pip dependencies). Respect the module tier DAG and AST-enforced `require_admin()` rules in `tests/test_architecture.py`.
- **Frontend:** Vanilla HTML/CSS/ES6+ JS, zero build step, zero dynamic `innerHTML`, and stay inside the `500 KB` raw / `120 KB` gzipped budget for `static/index.html`.
- **Design System:** Use `static/tokens.css` and shared UI helpers across all pages (`/`, `/music`, `/books`, `/extensions`, `/user`, `/admin`)—do not duplicate topbar, glider, theme, or button implementations. Preserve TV D-pad navigation, `--shadow-focus`, `100svh` full-screen sizing, eased scrim gradients, single-line buttons, and `overflow-x: clip`.
- **Media / A/V Sync:** Preserve `-nostdin`, `MSE_MOVFLAGS` vs `PROGRESSIVE_MOVFLAGS`, `-noaccurate_seek` on stream copies, and HLS `client`/`seq` cleanup. Check real FFmpeg output for sync/codec changes.
- **Validation:** Run targeted `unittest` modules during iteration, check `tools/mutate_*.ps1` targets when touching guarded code, and verify `tests/test_architecture.py` stays green.
