"""Books, Manga, and Comics scanner with safe CBZ and EPUB extraction."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
from html.parser import HTMLParser
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import threading
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

log = logging.getLogger("litejelly.books")

BOOK_EXTENSIONS = {".cbz", ".epub", ".pdf"}
EPUB_TEXT_EXTS = {".xhtml", ".html", ".htm", ".xml"}
MAX_EPUB_CHAPTER_BYTES = 4 * 1024 * 1024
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


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if tag else ""


def _resolve_zip_rel(base_file: str, href: str) -> str:
    clean = str(href or "").split("#", 1)[0].split("?", 1)[0].replace("\\", "/")
    base_dir = posixpath.dirname(base_file.replace("\\", "/"))
    joined = posixpath.normpath(posixpath.join(base_dir, clean)) if base_dir else posixpath.normpath(clean)
    return joined.lstrip("/")


def _find_zip_member(zf: zipfile.ZipFile, target_path: str) -> zipfile.ZipInfo | None:
    norm = target_path.replace("\\", "/").lstrip("/")
    exact = None
    low = norm.lower()
    for info in zf.infolist():
        if not _is_safe_zip_member(info):
            continue
        iname = info.filename.replace("\\", "/").lstrip("/")
        if iname == norm:
            exact = info
            break
        if iname.lower() == low and exact is None:
            exact = info
    return exact


def inspect_epub(path: Path) -> tuple[list[str], dict[str, Any]]:
    """Return ``(ordered_chapter_members, meta)`` for an EPUB archive."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            container_info = _find_zip_member(zf, "META-INF/container.xml")
            if container_info is None or container_info.file_size > 256 * 1024:
                return [], {}
            c_root = ET.fromstring(zf.read(container_info))
            opf_path = ""
            for elem in c_root.iter():
                if _local_tag(elem.tag) == "rootfile":
                    cand = (elem.attrib.get("full-path") or "").strip()
                    if cand:
                        opf_path = cand
                        break
            if not opf_path:
                return [], {}
            opf_info = _find_zip_member(zf, opf_path)
            if opf_info is None or opf_info.file_size > 2 * 1024 * 1024:
                return [], {}
            opf = ET.fromstring(zf.read(opf_info))

            meta: dict[str, Any] = {
                "title": "",
                "series": "",
                "author": "",
                "description": "",
                "cover_member": "",
            }
            cover_id = ""
            manifest: dict[str, tuple[str, str, str]] = {}
            spine_ids: list[str] = []

            for elem in opf.iter():
                tag = _local_tag(elem.tag)
                if tag == "title" and not meta["title"] and elem.text:
                    meta["title"] = elem.text.strip()[:300]
                elif tag == "creator" and not meta["author"] and elem.text:
                    meta["author"] = elem.text.strip()[:200]
                elif tag == "description" and not meta["description"] and elem.text:
                    meta["description"] = re.sub(r"<[^>]+>", " ", elem.text).strip()[:1200]
                elif tag == "meta":
                    if (elem.attrib.get("name") or "").lower() == "cover":
                        cover_id = (elem.attrib.get("content") or "").strip()
                    elif (elem.attrib.get("property") or "").lower() == "belongs-to-collection" and elem.text:
                        meta["series"] = elem.text.strip()[:300]
                elif tag == "item":
                    item_id = (elem.attrib.get("id") or "").strip()
                    href = (elem.attrib.get("href") or "").strip()
                    mtype = (elem.attrib.get("media-type") or "").strip().lower()
                    props = (elem.attrib.get("properties") or "").strip().lower()
                    if item_id and href:
                        manifest[item_id] = (_resolve_zip_rel(opf_info.filename, href), mtype, props)
                elif tag == "itemref":
                    idref = (elem.attrib.get("idref") or "").strip()
                    if idref:
                        spine_ids.append(idref)

            chapters: list[str] = []
            for sid in spine_ids:
                entry = manifest.get(sid)
                if not entry:
                    continue
                member_path, mtype, _props = entry
                ext = os.path.splitext(member_path)[1].lower()
                if mtype in ("application/xhtml+xml", "text/html") or ext in EPUB_TEXT_EXTS:
                    info = _find_zip_member(zf, member_path)
                    if info is not None:
                        chapters.append(info.filename)

            # Resolve cover image cleanly
            cover_member = ""
            if cover_id and cover_id in manifest:
                cinfo = _find_zip_member(zf, manifest[cover_id][0])
                if cinfo is not None:
                    cover_member = cinfo.filename
            if not cover_member:
                for member_path, mtype, props in manifest.values():
                    if "cover-image" in props.split() or (
                        mtype.startswith("image/") and "cover" in PurePosixPath(member_path).stem.lower()
                    ):
                        cinfo = _find_zip_member(zf, member_path)
                        if cinfo is not None:
                            cover_member = cinfo.filename
                            break
            meta["cover_member"] = cover_member
            # Derive readable chapter labels from spine href stems (e.g. nav/ncx not required).
            ch_titles = []
            for idx, ch_path in enumerate(chapters, 1):
                stem = PurePosixPath(ch_path).stem.replace("_", " ").replace("-", " ").strip()
                clean = stem.title() if stem and not stem.isdigit() else f"Chapter {idx}"
                ch_titles.append(clean[:120])
            meta["chapter_titles"] = ch_titles
            return chapters, meta
    except (OSError, KeyError, ET.ParseError, zipfile.BadZipFile, ValueError):
        return [], {}


class _EpubTextExtractor(HTMLParser):
    """Extract clean, script-free blocks from an EPUB XHTML chapter."""

    _SKIP = {"script", "style", "head", "noscript", "svg"}
    _BLOCK_MAP = {
        "h1": "h", "h2": "h", "h3": "h", "h4": "h", "h5": "h", "h6": "h",
        "blockquote": "quote",
        "p": "p", "li": "p", "div": "p",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.blocks: list[dict[str, str]] = []
        self._skip_depth = 0
        self._in_title = False
        self._active_type: str | None = None
        self._buf: list[str] = []

    def _flush(self) -> None:
        if not self._buf:
            self._active_type = None
            return
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf.clear()
        if text:
            btype = self._active_type or "p"
            self.blocks.append({"type": btype, "text": text})
            if btype == "h" and not self.title:
                self.title = text[:200]
        self._active_type = None

    def handle_starttag(self, tag: str, attrs) -> None:
        del attrs
        t = tag.lower()
        if t in self._SKIP:
            self._skip_depth += 1
            if t == "head":
                return
            return
        if t == "title":
            self._in_title = True
            return
        if self._skip_depth:
            return
        if t == "br":
            self._buf.append("\n")
        elif t == "hr":
            self._flush()
            self.blocks.append({"type": "hr", "text": ""})
        elif t in self._BLOCK_MAP:
            self._flush()
            self._active_type = self._BLOCK_MAP[t]

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            return
        if t in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t in self._BLOCK_MAP:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            clean = data.strip()
            if clean and not self.title:
                self.title = clean[:200]
            return
        if self._skip_depth:
            return
        self._buf.append(data)

    def finalize(self) -> dict[str, Any]:
        self._flush()
        return {"title": self.title, "blocks": self.blocks}


def read_epub_chapter(path: Path, chapter_name: str) -> dict[str, Any] | None:
    """Safely parse one EPUB spine chapter into structured, script-free blocks."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            info = zf.getinfo(chapter_name)
            if not _is_safe_zip_member(info) or info.file_size > MAX_EPUB_CHAPTER_BYTES:
                return None
            with zf.open(info, "r") as src:
                raw = src.read(MAX_EPUB_CHAPTER_BYTES + 1)
            if len(raw) > MAX_EPUB_CHAPTER_BYTES:
                return None
            parser = _EpubTextExtractor()
            parser.feed(raw.decode("utf-8", errors="replace"))
            parser.close()
            return parser.finalize()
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
    cover_member: str = ""
    chapter_titles: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for internal in ("path", "root_path", "pages", "cover_member", "chapter_titles"):
            data.pop(internal, None)
        return data


class BookLibrary:
    """Thread-safe in-memory catalog for CBZ comics/manga and EPUB books."""

    def __init__(self, media_dirs: list, *, cache_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._scan_cv = threading.Condition(threading.Lock())
        self._scanning = False
        self._rescan_pending = False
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
        with self._scan_cv:
            if self._scanning:
                self._rescan_pending = True

    def scan(self, force: bool = False) -> list[BookItem]:
        with self._scan_cv:
            if self._scanning:
                if force:
                    self._rescan_pending = True
                while self._scanning:
                    self._scan_cv.wait()
                return self.items
            self._scanning = True
        try:
            while True:
                items = self._scan_inner()
                with self._scan_cv:
                    if self._rescan_pending:
                        self._rescan_pending = False
                        force = True
                        continue
                    self._scanning = False
                    self._scan_cv.notify_all()
                    return items
        except BaseException:
            with self._scan_cv:
                self._scanning = False
                self._scan_cv.notify_all()
            raise

    def _scan_inner(self) -> list[BookItem]:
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
                        rel = full.relative_to(base).as_posix()
                        fb_series, fb_title, fb_num = _fallback_series_and_title(rel)
                        if ext == ".pdf":
                            found.append(BookItem(
                                id=_make_id(root_key, rel),
                                title=fb_title,
                                series=fb_series,
                                volume="",
                                number=fb_num,
                                author="",
                                description="",
                                format="pdf",
                                kind="book",
                                page_count=1,
                                size=stat_info.st_size,
                                mtime=stat_info.st_mtime,
                                folder=str(Path(rel).parent.as_posix()) if "/" in rel else "",
                                dir_index=index,
                                path=str(full),
                                root_path=root_key,
                                manga_hint=False,
                                has_cover=False,
                                pages=(),
                                cover_member="",
                            ))
                            continue

                        if ext == ".epub":
                            chapters, meta = inspect_epub(full)
                            if not chapters:
                                continue
                            series = meta.get("series") or fb_series
                            title = meta.get("title") or fb_title
                            cover_member = str(meta.get("cover_member") or "")
                            ch_titles = tuple(meta.get("chapter_titles") or ())
                            found.append(BookItem(
                                id=_make_id(root_key, rel),
                                title=title,
                                series=series,
                                volume="",
                                number=fb_num,
                                author=meta.get("author") or "",
                                description=meta.get("description") or "",
                                format="epub",
                                kind="book",
                                page_count=len(chapters),
                                size=stat_info.st_size,
                                mtime=stat_info.st_mtime,
                                folder=str(Path(rel).parent.as_posix()) if "/" in rel else "",
                                dir_index=index,
                                path=str(full),
                                root_path=root_key,
                                manga_hint=False,
                                has_cover=bool(cover_member),
                                pages=tuple(chapters),
                                cover_member=cover_member,
                                chapter_titles=ch_titles,
                            ))
                            continue

                        pages, meta = inspect_cbz(full)
                        if not pages:
                            continue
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
                            cover_member=pages[0],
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
        if book.format != "cbz":
            return None
        idx = int(page_number) - 1
        if idx < 0 or idx >= len(book.pages):
            return None
        return read_cbz_page_bytes(Path(book.path), book.pages[idx])

    def read_chapter(self, book: BookItem, chapter_number: int) -> dict[str, Any] | None:
        """Read a 1-based chapter from an EPUB item."""
        if book.format != "epub":
            return None
        idx = int(chapter_number) - 1
        if idx < 0 or idx >= len(book.pages):
            return None
        data = read_epub_chapter(Path(book.path), book.pages[idx])
        if data is None:
            return None
        return {
            "chapter": chapter_number,
            "total_chapters": len(book.pages),
            "title": data["title"] or f"Chapter {chapter_number}",
            "blocks": data["blocks"],
        }
