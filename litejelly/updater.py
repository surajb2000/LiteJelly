"""Git update checks, platform detection, and dependency inspection helpers.

Pure Python standard library module shared by ``start.py`` and the Admin API's
check-only ``GET /api/admin/updates`` endpoint.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import litejelly

CACHE_TTL_SECONDS = 60.0
GIT_TIMEOUT_SECONDS = 12.0
_VERSION_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']')
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_CHANGELOG_HEAD_RE = re.compile(r"^##\s+v?(\d+\.\d+\.\d+)(?:\s+[—–-]\s+(.+?))?\s*$")

OPTIONAL_PACKAGES: tuple[dict[str, str], ...] = (
    {
        "id": "pillow",
        "module": "PIL",
        "pip": "Pillow",
        "termux": "python-pillow",
        "label": "Pillow",
        "description": "WebP poster/avatar resizing and fast OSD thumbnails",
    },
    {
        "id": "beautifulsoup4",
        "module": "bs4",
        "pip": "beautifulsoup4",
        "termux": "",
        "label": "beautifulsoup4",
        "description": "HTML parsing for Aniyomi-style extensions",
    },
    {
        "id": "cryptography",
        "module": "cryptography",
        "pip": "cryptography",
        "termux": "python-cryptography",
        "label": "cryptography",
        "description": "AES stream decryption for extensions that require it",
    },
    {
        "id": "mutagen",
        "module": "mutagen",
        "pip": "mutagen",
        "termux": "",
        "label": "mutagen",
        "description": "Music cover art, tags, sample rate, and bit depth metadata",
    },
)

_cache_lock = threading.Lock()
_update_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def detect_platform() -> str:
    """Return a coarse OS/package-manager identifier for install instructions."""
    if os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
        return "termux"
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "macos"
    if sys_name == "windows":
        return "windows"
    if sys_name == "linux":
        if shutil.which("apt-get") or shutil.which("apt"):
            return "debian"
        if shutil.which("dnf"):
            return "fedora"
        if shutil.which("pacman"):
            return "arch"
        return "linux"
    return "unknown"


def ffmpeg_install_command(plat: str) -> list[str] | None:
    """Return the platform command to install ffmpeg (which bundles ffprobe)."""
    mapping: dict[str, list[str]] = {
        "termux": ["pkg", "install", "-y", "ffmpeg"],
        "debian": ["sudo", "apt", "install", "-y", "ffmpeg"],
        "fedora": ["sudo", "dnf", "install", "-y", "ffmpeg"],
        "arch": ["sudo", "pacman", "-S", "--needed", "ffmpeg"],
        "macos": ["brew", "install", "ffmpeg"],
        "windows": ["winget", "install", "--id", "Gyan.FFmpeg", "-e"],
    }
    return mapping.get(plat)


def optional_install_command(pkg: dict[str, str], plat: str) -> list[str]:
    """Return the preferred command to install an optional Python package."""
    if plat == "termux" and pkg.get("termux"):
        return ["pkg", "install", "-y", pkg["termux"]]
    return [sys.executable, "-m", "pip", "install", pkg["pip"]]


def find_media_binary(name: str, app_dir: Path | None = None) -> str | None:
    """Check repo root / ``bin/`` and system ``PATH`` for ``ffmpeg`` or ``ffprobe``."""
    suffix = ".exe" if os.name == "nt" else ""
    if app_dir is not None:
        for candidate in (app_dir / f"{name}{suffix}", app_dir / "bin" / f"{name}{suffix}"):
            if candidate.is_file():
                return str(candidate)
    return shutil.which(name)


def check_dependencies(app_dir: Path | None = None) -> dict[str, Any]:
    """Inspect mandatory (``ffmpeg``) and optional Python dependencies."""
    plat = detect_platform()
    ffmpeg_path = find_media_binary("ffmpeg", app_dir)
    ffprobe_path = find_media_binary("ffprobe", app_dir)
    optional: list[dict[str, Any]] = []
    for pkg in OPTIONAL_PACKAGES:
        installed = importlib.util.find_spec(pkg["module"]) is not None
        optional.append({
            **pkg,
            "installed": installed,
            "command": optional_install_command(pkg, plat),
        })
    return {
        "platform": plat,
        "ffmpeg": {
            "installed": bool(ffmpeg_path),
            "path": ffmpeg_path or "",
            "mandatory": True,
            "command": ffmpeg_install_command(plat),
        },
        "ffprobe": {
            "installed": bool(ffprobe_path),
            "path": ffprobe_path or "",
            "mandatory": True,
            "command": ffmpeg_install_command(plat),
        },
        "optional": optional,
    }


def _run_git(repo_dir: Path, args: list[str], *, timeout: float = GIT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )


def _git_available(repo_dir: Path) -> bool:
    return bool(shutil.which("git")) and (repo_dir / ".git").exists()


def parse_semver(version: str) -> tuple[int, int, int] | None:
    """Parse an ``a.b.c`` version string (with optional leading ``v``)."""
    m = _SEMVER_RE.match(str(version or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def parse_version_from_init(text: str) -> str:
    """Extract ``__version__`` from ``litejelly/__init__.py`` text."""
    m = _VERSION_RE.search(str(text or ""))
    return m.group(1).strip() if m else ""


def parse_changelog(text: str) -> list[dict[str, Any]]:
    """Parse ``## a.b.c — date`` sections and bullet notes from ``CHANGELOG.md``."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        head = _CHANGELOG_HEAD_RE.match(line)
        if head:
            if current is not None:
                entries.append(current)
            current = {
                "version": head.group(1),
                "date": (head.group(2) or "").strip(),
                "notes": [],
            }
            continue
        if current is not None and line.startswith(("- ", "* ")):
            note = line[2:].strip()
            if note:
                current["notes"].append(note)
    if current is not None:
        entries.append(current)
    return entries


def changes_between(
    entries: list[dict[str, Any]],
    current_version: str,
    remote_version: str = "",
) -> list[dict[str, Any]]:
    """Return changelog entries strictly newer than ``current_version`` (up to ``remote_version``)."""
    cur = parse_semver(current_version)
    rem = parse_semver(remote_version) if remote_version else None
    matched: list[dict[str, Any]] = []
    for entry in entries:
        ver = parse_semver(entry.get("version", ""))
        if ver is None:
            continue
        if cur is not None and ver <= cur:
            continue
        if rem is not None and ver > rem:
            continue
        matched.append(entry)
    matched.sort(key=lambda e: parse_semver(e["version"]) or (0, 0, 0), reverse=True)
    return matched


def _base_status(repo_dir: Path) -> dict[str, Any]:
    return {
        "version": litejelly.__version__,
        "remote_version": "",
        "checked_at": time.time(),
        "is_git_repo": _git_available(repo_dir),
        "branch": "",
        "current_commit": "",
        "upstream": "",
        "remote_commit": "",
        "update_available": False,
        "behind_count": 0,
        "ahead_count": 0,
        "dirty": False,
        "changes": [],
        "commits": [],
        "can_auto_update": False,
        "error": "",
    }


def check_for_updates(
    repo_dir: Path,
    *,
    force: bool = False,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Read-only check against the git upstream tracking branch.

    Never modifies the working tree. Safe to call from both ``start.py`` and
    the Admin API.
    """
    key = str(Path(repo_dir).resolve())
    now = time.time()
    if not force:
        with _cache_lock:
            cached = _update_cache.get(key)
            if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
                return dict(cached[1])

    result = _base_status(Path(repo_dir))
    if not result["is_git_repo"]:
        result["error"] = "Not a git checkout (or git is not installed)."
        return _store_cache(key, result)

    try:
        head_proc = _run_git(repo_dir, ["rev-parse", "--short", "HEAD"], timeout=timeout)
        if head_proc.returncode == 0:
            result["current_commit"] = head_proc.stdout.strip()

        branch_proc = _run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=timeout)
        if branch_proc.returncode == 0:
            result["branch"] = branch_proc.stdout.strip()

        dirty_proc = _run_git(repo_dir, ["status", "--porcelain", "--untracked-files=no"], timeout=timeout)
        result["dirty"] = bool(dirty_proc.returncode == 0 and dirty_proc.stdout.strip())

        up_proc = _run_git(repo_dir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=timeout)
        if up_proc.returncode != 0 or not up_proc.stdout.strip():
            result["error"] = "No upstream tracking branch configured."
            return _store_cache(key, result)
        upstream = up_proc.stdout.strip()
        result["upstream"] = upstream

        remote_name = upstream.split("/", 1)[0]
        fetch_proc = _run_git(repo_dir, ["fetch", "--quiet", remote_name], timeout=timeout)
        if fetch_proc.returncode != 0:
            raw_err = (fetch_proc.stderr or fetch_proc.stdout or "git fetch failed").strip()
            low_err = raw_err.lower()
            if any(tok in low_err for tok in (
                "terminal prompts disabled",
                "could not read username",
                "authentication failed",
                "permission denied",
            )):
                result["error"] = (
                    "Remote repository requires git credentials. "
                    "Configure SSH or a credential helper, then retry."
                )
            else:
                detail = raw_err.splitlines()
                result["error"] = detail[0][:200] if detail else "Could not reach remote repository."
            return _store_cache(key, result)

        remote_head = _run_git(repo_dir, ["rev-parse", "--short", upstream], timeout=timeout)
        if remote_head.returncode == 0:
            result["remote_commit"] = remote_head.stdout.strip()

        counts_proc = _run_git(repo_dir, ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], timeout=timeout)
        if counts_proc.returncode == 0:
            parts = counts_proc.stdout.strip().split()
            if len(parts) == 2:
                result["ahead_count"] = int(parts[0])
                result["behind_count"] = int(parts[1])

        if result["behind_count"] > 0:
            result["update_available"] = True
            ver_proc = _run_git(repo_dir, ["show", f"{upstream}:litejelly/__init__.py"], timeout=timeout)
            if ver_proc.returncode == 0:
                result["remote_version"] = parse_version_from_init(ver_proc.stdout)
            cl_proc = _run_git(repo_dir, ["show", f"{upstream}:CHANGELOG.md"], timeout=timeout)
            if cl_proc.returncode == 0:
                entries = parse_changelog(cl_proc.stdout)
                result["changes"] = changes_between(
                    entries, result["version"], result["remote_version"],
                )
            log_proc = _run_git(
                repo_dir,
                ["log", "--oneline", "--no-decorate", "-n", "10", f"HEAD..{upstream}"],
                timeout=timeout,
            )
            if log_proc.returncode == 0:
                result["commits"] = [line.strip() for line in log_proc.stdout.splitlines() if line.strip()]
            result["can_auto_update"] = not result["dirty"] and result["ahead_count"] == 0
    except subprocess.TimeoutExpired:
        result["error"] = "Timed out checking remote repository for updates."
    except OSError as exc:
        result["error"] = f"Could not run git: {exc}"

    return _store_cache(key, result)


def _store_cache(key: str, result: dict[str, Any]) -> dict[str, Any]:
    with _cache_lock:
        _update_cache[key] = (time.time(), dict(result))
    return result


def apply_update(repo_dir: Path, *, timeout: float = 60.0) -> tuple[bool, str]:
    """Fast-forward update via ``git pull --ff-only`` when the worktree is clean."""
    if not _git_available(repo_dir):
        return False, "Not a git checkout (or git is not installed)."

    dirty_proc = _run_git(repo_dir, ["status", "--porcelain", "--untracked-files=no"], timeout=GIT_TIMEOUT_SECONDS)
    if dirty_proc.returncode == 0 and dirty_proc.stdout.strip():
        return False, "Working tree has local modifications. Commit or stash them before updating."

    try:
        pull_proc = _run_git(repo_dir, ["pull", "--ff-only"], timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "Timed out running git pull."
    except OSError as exc:
        return False, f"Could not run git pull: {exc}"

    if pull_proc.returncode != 0:
        msg = (pull_proc.stderr or pull_proc.stdout or "git pull failed").strip()
        return False, msg

    with _cache_lock:
        _update_cache.pop(str(Path(repo_dir).resolve()), None)
    return True, ""
