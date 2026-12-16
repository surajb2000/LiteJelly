"""Optional server-side image resizing and WebP cache (graceful stdlib fallback)."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import threading
from pathlib import Path

from .paths import prune_cache_bytes

try:
    from PIL import Image, ImageOps, __version__ as PILLOW_VERSION, features as _pil_features

    PILLOW_AVAILABLE = True
    WEBP_AVAILABLE = bool(_pil_features.check("webp"))
except ImportError:
    Image = None
    ImageOps = None
    PILLOW_VERSION = ""
    PILLOW_AVAILABLE = False
    WEBP_AVAILABLE = False

log = logging.getLogger("litejelly.images")

# Snapped width buckets prevent unbounded cache permutations per image.
ALLOWED_WIDTHS = (160, 320, 480, 960, 1280)
DEFAULT_IMAGE_QUALITY = 82
MIN_CACHE_BYTES = 16 * 1024 * 1024


def normalize_width(raw) -> int | None:
    """Snap a requested width to an approved preset bucket, or None if invalid."""
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    for bucket in ALLOWED_WIDTHS:
        if value <= bucket:
            return bucket
    return ALLOWED_WIDTHS[-1]


class ImageService:
    """Thread-safe single-flight image optimizer with LRU WebP/JPEG disk cache."""

    def __init__(self, cache_dir: Path, max_cache_bytes: int = 256 * 1024 * 1024):
        self.cache_dir = cache_dir / "images"
        self.max_cache_bytes = max(MIN_CACHE_BYTES, int(max_cache_bytes))
        self._lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}

    @property
    def available(self) -> bool:
        return PILLOW_AVAILABLE

    def update_quota(self, max_cache_bytes: int) -> None:
        self.max_cache_bytes = max(MIN_CACHE_BYTES, int(max_cache_bytes))
        prune_cache_bytes(self.cache_dir, self.max_cache_bytes, (".webp", ".jpg"))

    def status(self) -> dict:
        total_bytes = 0
        file_count = 0
        if self.cache_dir.is_dir():
            for entry in self.cache_dir.iterdir():
                if entry.is_file() and entry.suffix.lower() in (".webp", ".jpg"):
                    try:
                        total_bytes += entry.stat().st_size
                        file_count += 1
                    except OSError:
                        pass
        return {
            "available": PILLOW_AVAILABLE,
            "webp": WEBP_AVAILABLE,
            "version": PILLOW_VERSION,
            "bytes": total_bytes,
            "max_bytes": self.max_cache_bytes,
            "files": file_count,
        }

    def clear_cache(self) -> dict:
        removed_files = 0
        removed_bytes = 0
        if self.cache_dir.is_dir():
            for entry in list(self.cache_dir.iterdir()):
                if not entry.is_file():
                    continue
                try:
                    size = entry.stat().st_size
                    entry.unlink()
                    removed_files += 1
                    removed_bytes += size
                except OSError:
                    pass
        return {"removed_files": removed_files, "removed_bytes": removed_bytes}

    def resize_for(self, source: Path, raw_width, fmt: str = "webp") -> tuple[Path, str] | None:
        """Return (cached_path, mime_type) for a resized image, or None to use original."""
        if not PILLOW_AVAILABLE:
            return None
        bucket = normalize_width(raw_width)
        if bucket is None:
            return None
        try:
            stat = source.stat()
        except OSError:
            return None
        if stat.st_size <= 0:
            return None

        use_webp = WEBP_AVAILABLE and str(fmt or "webp").strip().lower() != "jpeg"
        ext = ".webp" if use_webp else ".jpg"
        mime = "image/webp" if use_webp else "image/jpeg"

        key_src = f"v1|{source.resolve()}|{stat.st_mtime_ns}|{stat.st_size}|{bucket}|{ext}"
        digest = hashlib.sha1(key_src.encode("utf-8")).hexdigest()
        cache_path = self.cache_dir / f"{digest}{ext}"

        if self._is_cached(cache_path):
            return cache_path, mime

        waiter: threading.Event | None = None
        leader = False
        with self._lock:
            if self._is_cached(cache_path):
                return cache_path, mime
            existing = self._inflight.get(digest)
            if existing is not None:
                waiter = existing
            else:
                waiter = threading.Event()
                self._inflight[digest] = waiter
                leader = True

        if not leader:
            waiter.wait(timeout=15.0)
            if self._is_cached(cache_path):
                return cache_path, mime
            return None

        try:
            if self._build_resized(source, cache_path, bucket, use_webp):
                return cache_path, mime
            return None
        finally:
            with self._lock:
                self._inflight.pop(digest, None)
                waiter.set()

    @staticmethod
    def _is_cached(path: Path) -> bool:
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def _build_resized(self, source: Path, target: Path, max_width: int, use_webp: bool) -> bool:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            handle, tmp_name = tempfile.mkstemp(
                dir=self.cache_dir, prefix=target.stem, suffix=f".part{target.suffix}"
            )
            os.close(handle)
        except OSError as exc:
            log.debug("Cannot allocate image cache file: %s", exc)
            return False

        partial = Path(tmp_name)
        try:
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
            with Image.open(source) as raw_im:
                im = ImageOps.exif_transpose(raw_im)
                if im.width > max_width and im.width > 0:
                    new_height = max(1, round(im.height * (max_width / im.width)))
                    im = im.resize((max_width, new_height), resample)
                if use_webp:
                    if im.mode not in ("RGB", "RGBA"):
                        im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                    im.save(partial, format="WEBP", quality=DEFAULT_IMAGE_QUALITY, method=4)
                else:
                    if im.mode != "RGB":
                        if "A" in im.getbands():
                            bg = Image.new("RGB", im.size, (15, 20, 24))
                            rgba = im.convert("RGBA")
                            bg.paste(rgba, mask=rgba.split()[3])
                            im = bg
                        else:
                            im = im.convert("RGB")
                    im.save(partial, format="JPEG", quality=DEFAULT_IMAGE_QUALITY, optimize=True)

            if partial.is_file() and partial.stat().st_size > 0:
                partial.replace(target)
                prune_cache_bytes(self.cache_dir, self.max_cache_bytes, (".webp", ".jpg"))
                return True
            return False
        except Exception as exc:
            log.debug("Image optimization skipped for %s: %s", source.name, exc)
            return False
        finally:
            partial.unlink(missing_ok=True)
