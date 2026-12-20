"""Filesystem containment helpers.

Every path that comes from a request is funnelled through :func:`safe_resolve`,
which resolves symlinks before checking containment so a symlink inside a media
directory cannot be used to escape it.
"""

from __future__ import annotations

import os
from pathlib import Path


def _resolve_one_dir(text: str) -> tuple[Path | None, str | None, str | None]:
    expanded = Path(os.path.expandvars(os.path.expanduser(text)))
    termux_hint = (
        " (on Termux, run 'termux-setup-storage' and grant storage access)"
        if (os.environ.get("TERMUX_VERSION") or text.startswith("/storage/"))
        else ""
    )
    try:
        resolved = expanded.resolve(strict=True)
    except PermissionError:
        try:
            if expanded.is_dir():
                return Path(os.path.abspath(expanded)), None, None
        except OSError:
            pass
        return None, "permission", f"Permission denied: {text}{termux_hint}"
    except FileNotFoundError:
        return None, "missing", f"Not found: {text}"
    except OSError:
        try:
            if expanded.is_dir():
                return Path(os.path.abspath(expanded)), None, None
        except PermissionError:
            return None, "permission", f"Permission denied: {text}{termux_hint}"
        except OSError:
            pass
        return None, "missing", f"Not found: {text}"
    if not resolved.is_dir():
        return None, "not_dir", f"Not a directory: {text}"
    return resolved, None, None


def strip_wrapping_quotes(raw_path: str) -> str:
    """Drop line endings and matching outer quotes while preserving folder spaces."""
    text = str(raw_path or "").strip("\r\n")
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        return text[1:-1]
    trimmed = text.strip()
    if len(trimmed) >= 2 and trimmed[0] == trimmed[-1] and trimmed[0] in ('"', "'"):
        return trimmed[1:-1]
    return text


def resolve_media_dir(raw_path: str) -> tuple[Path | None, str | None, str | None]:
    """Validate and resolve a user-supplied media directory path.

    Returns ``(resolved_path, error_kind, error_message)`` where ``error_kind``
    is ``None``, ``"missing"``, ``"permission"``, or ``"not_dir"``.

    Preserves legitimate leading/trailing spaces in directory names (e.g.
    ``/storage/emulated/0/Songs ``) while falling back to the trimmed form if
    the exact path does not exist. Also handles Android/Termux paths where
    ``Path.resolve(strict=True)`` can raise ``PermissionError`` on an
    intermediate parent directory even though ``is_dir()`` succeeds.
    """
    text = strip_wrapping_quotes(raw_path)
    if not text.strip():
        return None, "missing", "Not found: "
    resolved, kind, err = _resolve_one_dir(text)
    if resolved is not None:
        return resolved, None, None
    trimmed = text.strip()
    if kind == "missing" and trimmed != text:
        fallback, fb_kind, fb_err = _resolve_one_dir(trimmed)
        if fallback is not None:
            return fallback, None, None
        return None, fb_kind, fb_err
    return None, kind, err


def resolve_within(base: Path, relative: str) -> Path | None:
    """Resolve ``relative`` under ``base``, or return None if it escapes."""
    if not relative:
        return None
    if "\x00" in relative:
        return None

    candidate = Path(relative.replace("\\", "/"))
    if candidate.is_absolute() or candidate.drive:
        return None
    if any(part == ".." for part in candidate.parts):
        return None

    try:
        base_real = base.resolve(strict=True)
        target = (base_real / candidate).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None

    if target != base_real and base_real not in target.parents:
        return None
    return target


def safe_resolve(bases: list[str], relative: str, dir_index: int | None = None):
    """Resolve ``relative`` against one or all media roots.

    Returns ``(absolute_path, dir_index)`` or ``(None, None)``.
    """
    if not relative:
        return None, None

    if dir_index is not None:
        if not 0 <= dir_index < len(bases):
            return None, None
        indices = [dir_index]
    else:
        indices = range(len(bases))

    for idx in indices:
        target = resolve_within(Path(bases[idx]), relative)
        if target is not None and target.is_file():
            return target, idx
    return None, None


def is_within(base: Path, target: Path) -> bool:
    try:
        base_real = base.resolve()
        target_real = target.resolve()
    except (OSError, RuntimeError):
        return False
    return target_real == base_real or base_real in target_real.parents


def prune_cache_bytes(root: Path, max_bytes: int,
                      suffixes: tuple[str, ...] = ()) -> int:
    """Evict oldest files under ``root`` until total bytes <= ``max_bytes``."""
    if max_bytes <= 0 or not root.is_dir():
        return 0
    entries: list[tuple[float, int, Path]] = []
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            name = entry.name.lower()
                            if suffixes and not name.endswith(suffixes):
                                continue
                            if ".part" in name or name.endswith(".tmp"):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            entries.append((st.st_mtime, st.st_size, Path(entry.path)))
                            total += st.st_size
                    except OSError:
                        continue
        except OSError:
            continue

    if total <= max_bytes:
        return 0
    entries.sort(key=lambda item: item[0])
    removed = 0
    for _mtime, size, path in entries:
        if total <= max_bytes:
            break
        try:
            path.unlink()
            total -= size
            removed += 1
        except OSError:
            continue
    return removed
