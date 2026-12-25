#!/usr/bin/env python3
"""Interactive LiteJelly launcher with first-run dependency setup and update checks.

Usage:
    python3 start.py                      # Check deps (first run), check updates, launch server
    python3 start.py --setup              # Re-run the interactive dependency installer
    python3 start.py --no-update-check    # Skip checking git remote for updates
    python3 start.py --port 8096 --local  # Extra flags are forwarded to server.py

``server.py`` continues to work directly for services and automated scripts.
"""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
import sys

if sys.version_info < (3, 10):
    sys.exit("LiteJelly needs Python 3.10 or newer; this is Python "
             + sys.version.split()[0] + ".")

ROOT = Path(__file__).resolve().parent
SETUP_MARKER = ROOT / ".litejelly-setup-done"

from litejelly import updater  # noqa: E402
import server  # noqa: E402


def _ask_yes_no(prompt: str, default: bool = False) -> bool:
    suffix = " [Y/n]: " if default else " [y/N]: "
    try:
        answer = input(prompt + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not answer:
        return default
    return answer in ("y", "yes")


def _run_install(cmd: list[str]) -> bool:
    shown = " ".join(shlex.quote(part) for part in cmd)
    print(f"Running: {shown}")
    try:
        proc = subprocess.run(cmd)
        return proc.returncode == 0
    except OSError as exc:
        print(f"Could not run command: {exc}")
        return False


def run_setup_wizard(app_dir: Path, *, force: bool = False) -> None:
    """Interactively check mandatory (ffmpeg) and optional dependencies."""
    info = updater.check_dependencies(app_dir)
    plat = info["platform"]
    missing_ffmpeg = not info["ffmpeg"]["installed"]
    missing_opt = [p for p in info["optional"] if not p["installed"]]

    if not force and not missing_ffmpeg and SETUP_MARKER.exists():
        return
    if not sys.stdin.isatty():
        if missing_ffmpeg:
            print("Warning: ffmpeg is not installed. Transcoding and thumbnails will be disabled.")
        return

    print()
    print("=" * 60)
    print(f"LiteJelly Setup  (detected platform: {plat})")
    print("=" * 60)

    ff = info["ffmpeg"]
    if ff["installed"]:
        print(f"  [OK] ffmpeg (mandatory): {ff['path']}")
    else:
        print("  [MISSING] ffmpeg (mandatory for transcoding, HLS, and thumbnails)")
        cmd = ff.get("command")
        if cmd:
            cmd_str = " ".join(shlex.quote(p) for p in cmd)
            if _ask_yes_no(f"Install ffmpeg now with `{cmd_str}`?", default=True):
                ok = _run_install(cmd)
                if not ok:
                    print("Warning: ffmpeg installation failed. You can install it manually and re-run `python3 start.py --setup`.")
        else:
            print("Please install ffmpeg/ffprobe manually and add them to PATH.")

    if missing_opt:
        print()
        print("Optional enhancements:")
        for pkg in missing_opt:
            cmd = pkg["command"]
            cmd_str = " ".join(shlex.quote(p) for p in cmd)
            print(f"  [MISSING] {pkg['label']} — {pkg['description']}")
            if _ask_yes_no(f"  Install {pkg['label']} with `{cmd_str}`?", default=False):
                if not _run_install(cmd):
                    print(f"  Could not install {pkg['label']} (continuing anyway).")
    else:
        print("  [OK] All optional Python packages are already installed.")

    try:
        SETUP_MARKER.touch()
    except OSError:
        pass
    print()


def maybe_prompt_update(repo_dir: Path, raw_argv: list[str]) -> None:
    """Check git remote for updates and offer an interactive fast-forward pull."""
    if not sys.stdin.isatty():
        return
    print("Checking for updates...")
    status = updater.check_for_updates(repo_dir, force=True)
    if status.get("error"):
        print(f"Update check skipped: {status['error']}")
        return
    if not status.get("update_available"):
        commit = status.get("current_commit") or "unknown"
        print(f"LiteJelly {status['version']} ({commit}) is up to date.")
        return

    cur_ver = status.get("version") or "?"
    rem_ver = status.get("remote_version") or ""
    changes = status.get("changes") or []
    print()
    if rem_ver and rem_ver != cur_ver:
        print(f"Update available: v{cur_ver} -> v{rem_ver}")
    else:
        count = status["behind_count"]
        print(f"Update available ({count} new update{'s' if count != 1 else ''})")

    if changes:
        for entry in changes:
            date_part = f" ({entry['date']})" if entry.get("date") else ""
            print(f"\n  v{entry['version']}{date_part}")
            for note in entry.get("notes", []):
                print(f"    • {note}")
    else:
        for line in status.get("commits", []):
            print(f"  • {line}")
    print()

    if status.get("dirty"):
        print("Local changes detected — commit or stash them before updating.")
        return
    if not status.get("can_auto_update"):
        print("Branch has diverged from upstream — please update manually.")
        return

    if _ask_yes_no("Update now and restart?", default=False):
        ok, message = updater.apply_update(repo_dir)
        if not ok:
            print("Update failed:")
            print(message or "Unknown git error.")
            return
        if rem_ver and rem_ver != cur_ver:
            print(f"Updated to v{rem_ver}. Restarting...\n")
        else:
            print("Update complete. Restarting...\n")
        next_args = [sys.executable, str(Path(__file__).resolve()), "--no-update-check", *raw_argv]
        os.execv(sys.executable, next_args)


def main(argv: list[str] | None = None) -> None:
    raw = list(sys.argv[1:] if argv is None else argv)
    force_setup = False
    skip_update = False
    passthrough: list[str] = []

    for arg in raw:
        if arg == "--setup":
            force_setup = True
        elif arg == "--no-update-check":
            skip_update = True
        else:
            passthrough.append(arg)

    if not any(a in ("-h", "--help", "--version", "--reset-admin") for a in passthrough):
        run_setup_wizard(ROOT, force=force_setup)
        if not skip_update:
            maybe_prompt_update(ROOT, passthrough)

    sys.argv = [str(ROOT / "server.py"), *passthrough]
    server.main()


if __name__ == "__main__":
    main()
