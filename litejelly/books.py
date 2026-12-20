"""Books, Manga, and Comics scanner with safe CBZ page extraction and ComicInfo.xml parsing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import logging
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

log = logging.getLogger("litejelly.books")

BOOK_EXTENSIONS = {".cbz"}
IMAGE_EXT_MIMES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
}
SKIP_DIRS = {".cache", ".thumbnails", "@eaDir", "$RECYCLE.BIN", "System Volume Information"}
MAX_COMIC_PAGE_BYTES = 24 * 1024 * 1024

_NATURAL_RE = re.compile(r"(\d+)")
_SERIES_NUM_RE = re.compile(r"^(.*?)\s*(?:ch(?:apter)?\.?\s*|vol(?:ume)?\.?\s*|#)(\d+(?:\.\d+)?)\b", re.IGNORECASE)


def _natural_key(name: str) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in _NATURAL_RE.split(name)]


def _make_id(root_key: str, rel_path: str) -> str:
    return hashlib.sha256(f"book\0{root_key}\0{rel_path}".encode("utf-8")).hexdigest()[:16]


def _is_safe_zip_member(info: zipfile.ZipInfo) -> bool:
    norm = info.filename.replace("\\", "/")
    if "\x00" in norm or norm.startswith("/"):
        return False
    posix = PurePosixPath(norm)
    if posix.drive or ".." in posix.parts:
        return False
    unix_mode = (info.external_attr >> 16) & 0o170000
    if unix_mode == stat.S_IFLNK:
        return False
    return not info.is_dir()


def _parse_comic_info(zf: zipfile.ZipFile) -> dict[str, Any]:
    """Safely parse optional ``ComicInfo.xml`` inside a CBZ archive."""
    for info in zf.infolist():
        if not _is_safe_zip_member(info):
            continue
        if PurePosixPath(info.filename.replace("\\", "/")).name.lower() != "comicinfo.xml":
            continue
        if info.file_size > 512 * 1024:
            return {}
        try:
            raw = zf.read(info)
            root = ET.fromstring(raw)
        except (OSError, KeyError, ET.ParseError, zipfile.BadZipFile):
            return {}

        def _text(tag: str) -> str:
            node = root.find(tag)
            if node is None or node.text is None:
                return ""
            return node.text.strip()

        manga_flag = _text("Manga").lower()
        return {
            "title": _text("Title")[:300],
            "series": _text("Series")[:300],
            "volume": _text("Volume")[:32],
            "number": _text("Number")[:32],
            "author": (_text("Writer") or _text("Penciller"))[:200],
            "description": _text("Summary")[:1200],
            "manga_hint": manga_flag in ("yes", "yesandrighttoleft", "righttoleft"),
        }
    return {}


def inspect_cbz(path: Path) -> tuple[list[str], dict[str, Any]]:
    """Return ``(ordered_page_names, comic_info)`` for a CBZ archive."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            pages: list[str] = []
            for info in zf.infolist():
                if not _is_safe_zip_member(info):
                    continue
                norm = info.filename.replace("\\", "/")
                name = PurePosixPath(norm).name
                if name.startswith(".") or "__MACOSX" in norm:
                    continue
                ext = os.path.splitext(name)[1].lower()
                if ext in IMAGE_EXT_MIMES:
                    pages.append(info.filename)
            pages.sort(key=_natural_key)
            meta = _parse_comic_info(zf)
            return pages, meta
    except (OSError, zipfile.BadZipFile, ValueError):
        return [], {}


def read_cbz_page_bytes(path: Path, page_name: str) -> tuple[bytes, str] | None:
    """Safely read one validated image member from a CBZ archive."""
    ext = os.path.splitext(page_name)[1].lower()
    mime = IMAGE_EXT_MIMES.get(ext)
    if not mime:
        return None
    try:
        with zipfile.ZipFile(path, "r") as zf:
            info = zf.getinfo(page_name)
            if not _is_safe_zip_member(info) or info.file_size > MAX_COMIC_PAGE_BYTES:
                return None
            with zf.open(info, "r") as src:
                data = src.read(MAX_COMIC_PAGE_BYTES + 1)
            if len(data) > MAX_COMIC_PAGE_BYTES:
                return None
            return data, mime
    except (OSError, KeyError, zipfile.BadZipFile, ValueError):
        return None


def _fallback_series_and_title(rel_path: str) -> tuple[str, str, str]:
    p = Path(rel_path)
    stem = p.stem.replace("_", " ").strip()
    series = p.parts[-2].strip() if len(p.parts) >= 2 else ""
    number = ""
    m = _SERIES_NUM_RE.match(stem)
    if m:
        if not series and m.group(1).strip():
            series = m.group(1).strip(" -–_")
        number = m.group(2)
    return series or stem, stem, number


@dataclass
class BookItem:
    id: str
    title: str
    series: str
    volume: str
    number: str
    author: str
    description: str
    format: str
    kind: str  # comic | book
    page_count: int
    size: int
    mtime: float
    folder: str
    dir_index: int
    path: str
    root_path: str
    manga_hint: bool = False
    has_cover: bool = False
    pages: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for internal in ("path", "root_path", "pages"):
            data.pop(internal, None)
        return data


class BookLibrary:
    """Thread-safe in-memory catalog for CBZ comics/manga (and future EPUB/PDF)."""

    def __init__(self, media_dirs: list, *, cache_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.media_dirs = list(media_dirs or [])
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._items: list[BookItem] = []
        self._by_id: dict[str, BookItem] = {}

    @property
    def has_dirs(self) -> bool:
        return any(getattr(d, "content_type", "") in ("books", "comics") for d in self.media_dirs)

    @property
    def items(self) -> list[BookItem]:
        with self._lock:
            return list(self._items)

    def get(self, book_id: str) -> BookItem | None:
        with self._lock:
            return self._by_id.get(str(book_id or ""))

    def reconfigure(self, media_dirs: list, *, cache_dir: Path | None = None) -> None:
        with self._lock:
            self.media_dirs = list(media_dirs or [])
            self.cache_dir = Path(cache_dir) if cache_dir else None

    def scan(self) -> list[BookItem]:
        with self._lock:
            dirs = list(self.media_dirs)
        found: list[BookItem] = []
        for index, entry in enumerate(dirs):
            ctype = getattr(entry, "content_type", "")
            if ctype not in ("books", "comics"):
                continue
            base = Path(entry.path)
            if not base.is_dir():
                continue
            root_key = os.path.normcase(str(base.resolve()))
            try:
                for root, subdirs, files in os.walk(base):
                    subdirs[:] = sorted(d for d in subdirs if d not in SKIP_DIRS and not d.startswith("."))
                    for filename in sorted(files):
                        ext = os.path.splitext(filename)[1].lower()
                        if ext not in BOOK_EXTENSIONS:
                            continue
                        full = Path(root) / filename
                        try:
                            stat_info = full.stat()
                        except OSError:
                            continue
                        if stat_info.st_size <= 0:
                            continue
                        pages, meta = inspect_cbz(full)
                        if not pages:
                            continue
                        rel = full.relative_to(base).as_posix()
                        fb_series, fb_title, fb_num = _fallback_series_and_title(rel)
                        series = meta.get("series") or fb_series
                        title = meta.get("title") or fb_title
                        number = meta.get("number") or fb_num
                        manga_hint = bool(meta.get("manga_hint")) or ("manga" in rel.lower())
                        found.append(BookItem(
                            id=_make_id(root_key, rel),
                            title=title,
                            series=series,
                            volume=meta.get("volume") or "",
                            number=number,
                            author=meta.get("author") or "",
                            description=meta.get("description") or "",
                            format=ext.lstrip("."),
                            kind="comic",
                            page_count=len(pages),
                            size=stat_info.st_size,
                            mtime=stat_info.st_mtime,
                            folder=str(Path(rel).parent.as_posix()) if "/" in rel else "",
                            dir_index=index,
                            path=str(full),
                            root_path=root_key,
                            manga_hint=manga_hint,
                            has_cover=True,
                            pages=tuple(pages),
                        ))
            except OSError as exc:
                log.warning("Could not scan books directory %s: %s", entry.path, exc)

        found.sort(key=lambda b: (b.series.lower(), _natural_key(b.number or b.title)))
        with self._lock:
            self._items = found
            self._by_id = {b.id: b for b in found}
        if found:
            log.info("Indexed %d books/comics", len(found))
        return found

    def read_page(self, book: BookItem, page_number: int) -> tuple[bytes, str] | None:
        """Read a 1-based page number from a CBZ item."""
        idx = int(page_number) - 1
        if idx < 0 or idx >= len(book.pages):
            return None
        return read_cbz_page_bytes(Path(book.path), book.pages[idx])
