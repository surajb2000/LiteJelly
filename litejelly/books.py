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
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

log = logging.getLogger("litejelly.books")

BOOK_EXTENSIONS = {".cbz", ".epub", ".pdf"}
EPUB_TEXT_EXTS = {".xhtml", ".html", ".htm", ".xml"}
MAX_EPUB_CHAPTER_BYTES = 4 * 1024 * 1024
MAX_PDF_SCAN_BYTES = 16 * 1024 * 1024
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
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
    try:
        from urllib.parse import unquote
        clean = unquote(clean)
    except Exception:
        pass
    base_dir = posixpath.dirname(base_file.replace("\\", "/"))
    joined = posixpath.normpath(posixpath.join(base_dir, clean)) if base_dir else posixpath.normpath(clean)
    return joined.lstrip("/")


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read (width, height) from a raw JPEG byte stream using stdlib only."""
    if not data.startswith(b"\xff\xd8"):
        return None
    i = 2
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            return None
        seg_len = struct.unpack(">H", data[i:i + 2])[0]
        if seg_len < 2 or i + seg_len > n:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 7 <= n:
                h, w = struct.unpack(">HH", data[i + 3:i + 7])
                if w > 0 and h > 0:
                    return w, h
            return None
        i += seg_len
    return None


def _extract_embedded_pdf_jpeg(pdf_bytes: bytes) -> tuple[bytes, str] | None:
    """Pure-stdlib fallback: extract the first sizable embedded JPEG image from a PDF."""
    pos = 0
    best: tuple[int, bytes] | None = None
    for _ in range(16):
        start = pdf_bytes.find(b"\xff\xd8\xff", pos)
        if start == -1:
            break
        end = pdf_bytes.find(b"\xff\xd9", start + 3)
        if end == -1:
            break
        cand = pdf_bytes[start:end + 2]
        pos = end + 2
        if len(cand) < 512 or len(cand) > 12 * 1024 * 1024:
            continue
        dims = _jpeg_dimensions(cand)
        if not dims:
            continue
        w, h = dims
        if w < 120 or h < 120:
            continue
        ratio = w / float(h)
        if ratio < 0.35 or ratio > 2.5:
            continue
        area = w * h
        if best is None or area > best[0]:
            best = (area, cand)
            # First large portrait/cover-like image wins immediately
            if h >= w * 0.9 and area >= 150000:
                return cand, "image/jpeg"
    if best is not None:
        return best[1], "image/jpeg"
    return None


def estimate_pdf_pages(path: Path) -> int:
    """Estimate PDF page count via stdlib byte scan (graceful fallback to 1)."""
    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_PDF_SCAN_BYTES)
    except OSError:
        return 1
    # Count /Type /Page objects excluding /Type /Pages dictionaries
    matches = re.findall(rb"/Type\s*/Page(?!s)\b", data)
    return max(1, len(matches)) if matches else 1


def pdf_renderer_available() -> bool:
    """Return True if an optional PDF page renderer (Python lib or CLI tool) is available."""
    for mod in ("pypdfium2", "fitz"):
        try:
            __import__(mod)
            return True
        except ImportError:
            continue
    return any(shutil.which(cmd) for cmd in ("pdftoppm", "gs", "mutool"))


def get_pdf_page_count(path: Path) -> int:
    """Return exact PDF page count via pypdfium2/fitz when available, else stdlib estimate."""
    if path.is_file():
        try:
            import pypdfium2 as pdfium  # type: ignore[import-not-found]
            doc = pdfium.PdfDocument(str(path))
            try:
                return max(1, len(doc))
            finally:
                doc.close()
        except Exception:
            pass
        try:
            import fitz  # type: ignore[import-not-found]
            doc = fitz.open(str(path))
            try:
                return max(1, len(doc))
            finally:
                doc.close()
        except Exception:
            pass
    return estimate_pdf_pages(path)


def render_pdf_page(pdf_path: Path, page_number: int = 1, max_dim: int = 1400) -> tuple[bytes, str] | None:
    """Render a 1-based PDF page to PNG bytes using the best available optional renderer."""
    if not pdf_path.is_file() or page_number < 1:
        return None
    idx = page_number - 1
    # 1. Optional pypdfium2
    try:
        import io
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            if idx < len(doc):
                page = doc[idx]
                pw, ph = page.get_size()
                scale = max(0.5, min(2.4, float(max_dim) / max(1.0, float(max(pw, ph)))))
                bmp = page.render(scale=scale)
                pil_img = bmp.to_pil()
                buf = io.BytesIO()
                pil_img.save(buf, format="PNG")
                return buf.getvalue(), "image/png"
        finally:
            doc.close()
    except Exception:
        pass
    # 2. Optional PyMuPDF (fitz)
    try:
        import fitz  # type: ignore[import-not-found]
        doc = fitz.open(str(pdf_path))
        try:
            if idx < len(doc):
                dpi = 144 if max_dim >= 1000 else 110
                pix = doc[idx].get_pixmap(dpi=dpi)
                return pix.tobytes("png"), "image/png"
        finally:
            doc.close()
    except Exception:
        pass
    # 3. CLI renderers: pdftoppm, gs, mutool
    pdftoppm = shutil.which("pdftoppm")
    gs = shutil.which("gs")
    mutool = shutil.which("mutool")
    if pdftoppm or gs or mutool:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out_png = Path(tmp) / "page.png"
                p_str = str(page_number)
                dpi = "144" if max_dim >= 1000 else "110"
                if pdftoppm:
                    prefix = str(Path(tmp) / "page")
                    subprocess.run(
                        [pdftoppm, "-png", "-f", p_str, "-l", p_str, "-singlefile", "-scale-to", str(max_dim), str(pdf_path), prefix],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=20,
                        creationflags=_NO_WINDOW,
                        check=False,
                    )
                elif gs:
                    subprocess.run(
                        [gs, "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=png16m",
                         f"-dFirstPage={p_str}", f"-dLastPage={p_str}", f"-r{dpi}", f"-sOutputFile={out_png}", str(pdf_path)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=20,
                        creationflags=_NO_WINDOW,
                        check=False,
                    )
                elif mutool:
                    subprocess.run(
                        [mutool, "draw", "-o", str(out_png), "-r", dpi, str(pdf_path), p_str],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=20,
                        creationflags=_NO_WINDOW,
                        check=False,
                    )
                if out_png.is_file() and out_png.stat().st_size > 128:
                    return out_png.read_bytes(), "image/png"
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def render_pdf_cover(pdf_path: Path) -> tuple[bytes, str] | None:
    """Render page 1 of a PDF to PNG/JPEG using the best available tool, or embedded JPEG fallback."""
    rendered = render_pdf_page(pdf_path, 1, max_dim=560)
    if rendered is not None:
        return rendered
    if not pdf_path.is_file():
        return None
    # Pure-stdlib embedded JPEG cover stream fallback
    try:
        with pdf_path.open("rb") as fh:
            head = fh.read(MAX_PDF_SCAN_BYTES)
        return _extract_embedded_pdf_jpeg(head)
    except OSError:
        return None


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


def _parse_epub_nav_entries(
    zf: zipfile.ZipFile,
    manifest: dict[str, tuple[str, str, str]],
    toc_id: str,
) -> list[tuple[str, str, str]]:
    """Return ordered ``[(member_path_lower, fragment, label), ...]`` from EPUB3 nav or EPUB2 NCX."""
    entries: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _record(base_file: str, raw_href: str, label: str) -> None:
        clean_label = re.sub(r"\s+", " ", str(label or "")).strip()[:160]
        if not raw_href or not clean_label:
            return
        frag = ""
        if "#" in raw_href:
            frag = raw_href.split("#", 1)[1].split("?", 1)[0].strip()
            try:
                from urllib.parse import unquote
                frag = unquote(frag)
            except Exception:
                pass
        resolved = _resolve_zip_rel(base_file, raw_href).lower()
        key = (resolved, frag)
        if resolved and key not in seen:
            seen.add(key)
            entries.append((resolved, frag, clean_label))

    # 1. EPUB 3 nav document (properties="nav")
    for member_path, mtype, props in manifest.values():
        if "nav" not in props.split() or mtype not in ("application/xhtml+xml", "text/html"):
            continue
        nav_info = _find_zip_member(zf, member_path)
        if nav_info is None or nav_info.file_size > 2 * 1024 * 1024:
            continue
        try:
            nav_root = ET.fromstring(zf.read(nav_info))
            for nav in nav_root.iter():
                if _local_tag(nav.tag) != "nav":
                    continue
                nav_type = " ".join(v for k, v in nav.attrib.items() if _local_tag(k) == "type").lower()
                if nav_type and "toc" not in nav_type.split():
                    continue
                for a in nav.iter():
                    if _local_tag(a.tag) == "a":
                        href = (a.attrib.get("href") or "").strip()
                        lbl = "".join(a.itertext())
                        _record(nav_info.filename, href, lbl)
                if entries:
                    return entries
        except (OSError, KeyError, ET.ParseError, zipfile.BadZipFile):
            pass

    # 2. EPUB 2 NCX document
    ncx_entry = manifest.get(toc_id) if toc_id else None
    if not ncx_entry:
        for entry in manifest.values():
            if entry[1] == "application/x-dtbncx+xml" or entry[0].lower().endswith(".ncx"):
                ncx_entry = entry
                break
    if ncx_entry:
        ncx_info = _find_zip_member(zf, ncx_entry[0])
        if ncx_info is not None and ncx_info.file_size <= 2 * 1024 * 1024:
            try:
                ncx_root = ET.fromstring(zf.read(ncx_info))
                for np in ncx_root.iter():
                    if _local_tag(np.tag) != "navpoint":
                        continue
                    label = ""
                    href = ""
                    for child in np:
                        ctag = _local_tag(child.tag)
                        if ctag == "navlabel":
                            for sub in child:
                                if _local_tag(sub.tag) == "text" and sub.text:
                                    label = sub.text
                                    break
                        elif ctag == "content":
                            href = (child.attrib.get("src") or "").strip()
                    _record(ncx_info.filename, href, label)
            except (OSError, KeyError, ET.ParseError, zipfile.BadZipFile):
                pass
    return entries


def _parse_epub_nav_titles(
    zf: zipfile.ZipFile,
    manifest: dict[str, tuple[str, str, str]],
    toc_id: str,
) -> dict[str, str]:
    """Build ``{normalized_member_path_lower: title}`` from EPUB3 nav or EPUB2 NCX."""
    titles: dict[str, str] = {}
    for resolved, _frag, label in _parse_epub_nav_entries(zf, manifest, toc_id):
        if resolved not in titles:
            titles[resolved] = label
    return titles


def _split_xhtml_by_anchors(
    html_text: str,
    member_name: str,
    toc_anchors: list[tuple[str, str]],
) -> list[tuple[str, int, int, str, str]]:
    """Split a large single-file XHTML chapter into ``(member, start, end, title, anchor)`` slices."""
    body_m = re.search(r"<body[^>]*>", html_text, re.IGNORECASE)
    body_start = body_m.end() if body_m else 0
    body_end_m = re.search(r"</body\s*>", html_text, re.IGNORECASE)
    body_end = body_end_m.start() if body_end_m else len(html_text)

    found: list[tuple[int, str, str]] = []
    seen_pos: set[int] = set()
    # 1. Try explicit TOC #fragment anchors first (handles Calibre/NCX single-file EPUBs).
    for frag, label in toc_anchors:
        if not frag:
            continue
        pat = re.compile(rf'\b(?:id|name)\s*=\s*["\']{re.escape(frag)}["\']', re.IGNORECASE)
        m = pat.search(html_text, body_start, body_end)
        if not m:
            continue
        tag_open = html_text.rfind("<", body_start, m.start())
        pos = tag_open if tag_open >= body_start else m.start()
        if pos not in seen_pos:
            seen_pos.add(pos)
            found.append((pos, label, frag))

    # 2. Fallback: split large single-file EPUBs (>= 40 KB) on <h1>/<h2> headings.
    if len(found) < 2 and (body_end - body_start) >= 40 * 1024:
        found.clear()
        seen_pos.clear()
        for m in re.finditer(r"<(h[12])\b([^>]*)>(.*?)</\1>", html_text[body_start:body_end], re.IGNORECASE | re.DOTALL):
            txt = re.sub(r"<[^>]+>", " ", m.group(3))
            txt = re.sub(r"\s+", " ", txt).strip()[:120]
            if not txt or txt.isdigit():
                continue
            pos = body_start + m.start()
            id_m = re.search(r'\bid\s*=\s*["\']([^"\']+)["\']', m.group(2) or "", re.IGNORECASE)
            if pos not in seen_pos:
                seen_pos.add(pos)
                found.append((pos, txt, id_m.group(1).strip() if id_m else ""))

    if len(found) < 2:
        return []

    found.sort(key=lambda item: item[0])
    slices: list[tuple[str, int, int, str, str]] = []
    # Include substantial leading frontmatter before the first anchor/heading.
    if found[0][0] - body_start > 500:
        lead_text = re.sub(r"<[^>]+>", " ", html_text[body_start:found[0][0]]).strip()
        if len(lead_text) > 120:
            slices.append((member_name, body_start, found[0][0], "Front Matter", ""))
    for idx, (pos, label, frag) in enumerate(found):
        end = found[idx + 1][0] if idx + 1 < len(found) else body_end
        if end > pos:
            slices.append((member_name, pos, end, label, frag))
    return slices


_GENERIC_TITLES = {"", "cover", "title", "untitled", "index", "contents", "toc", "start", "chapter", "page"}


def _peek_xhtml_title(zf: zipfile.ZipFile, member_name: str) -> str:
    """Quickly extract first meaningful heading (h1-h3) or title from an EPUB chapter."""
    try:
        info = zf.getinfo(member_name)
        if not _is_safe_zip_member(info):
            return ""
        with zf.open(info, "r") as src:
            snippet = src.read(64 * 1024).decode("utf-8", errors="replace")
    except (OSError, KeyError, zipfile.BadZipFile, ValueError):
        return ""
    for pat in (
        r"<h1[^>]*>(.*?)</h1>",
        r"<h2[^>]*>(.*?)</h2>",
        r"<h3[^>]*>(.*?)</h3>",
        r"<title[^>]*>(.*?)</title>",
    ):
        m = re.search(pat, snippet, re.IGNORECASE | re.DOTALL)
        if m:
            txt = re.sub(r"<[^>]+>", " ", m.group(1))
            txt = re.sub(r"\s+", " ", txt).strip()
            if txt and txt.lower() not in _GENERIC_TITLES and not txt.isdigit():
                return txt[:120]
    return ""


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
            toc_id = ""
            manifest: dict[str, tuple[str, str, str]] = {}
            spine_refs: list[tuple[str, bool]] = []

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
                elif tag == "spine":
                    toc_id = (elem.attrib.get("toc") or "").strip()
                elif tag == "itemref":
                    idref = (elem.attrib.get("idref") or "").strip()
                    if idref:
                        is_linear = (elem.attrib.get("linear") or "yes").strip().lower() != "no"
                        spine_refs.append((idref, is_linear))

            linear_chapters: list[str] = []
            all_chapters: list[str] = []
            for sid, is_linear in spine_refs:
                entry = manifest.get(sid)
                if not entry:
                    continue
                member_path, mtype, props = entry
                if "nav" in props.split():
                    continue
                ext = os.path.splitext(member_path)[1].lower()
                if mtype in ("application/xhtml+xml", "text/html") or ext in EPUB_TEXT_EXTS:
                    info = _find_zip_member(zf, member_path)
                    if info is not None:
                        all_chapters.append(info.filename)
                        if is_linear:
                            linear_chapters.append(info.filename)
            chapters = linear_chapters or all_chapters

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

            # Resolve real chapter titles AND split single-file EPUBs by #fragment TOC anchors (or headings).
            nav_entries = _parse_epub_nav_entries(zf, manifest, toc_id)
            nav_titles: dict[str, str] = {}
            anchors_by_file: dict[str, list[tuple[str, str]]] = {}
            for resolved, frag, label in nav_entries:
                if resolved not in nav_titles:
                    nav_titles[resolved] = label
                if frag:
                    anchors_by_file.setdefault(resolved, []).append((frag, label))

            expanded_chapters: list[str] = []
            ch_titles: list[str] = []
            ch_slices: list[tuple[str, int, int]] = []
            ch_anchors: list[str] = []
            for idx, ch_path in enumerate(chapters, 1):
                norm_key = ch_path.replace("\\", "/").lstrip("/").lower()
                file_anchors = anchors_by_file.get(norm_key, [])
                should_try_split = len(file_anchors) >= 2 or len(chapters) <= 2
                split_parts: list[tuple[str, int, int, str, str]] = []
                if should_try_split:
                    try:
                        zinfo = zf.getinfo(ch_path)
                        if _is_safe_zip_member(zinfo) and zinfo.file_size <= MAX_EPUB_CHAPTER_BYTES:
                            html_text = zf.read(zinfo).decode("utf-8", errors="replace")
                            split_parts = _split_xhtml_by_anchors(html_text, ch_path, file_anchors)
                    except (OSError, KeyError, zipfile.BadZipFile, ValueError):
                        split_parts = []
                if split_parts:
                    for m_name, start_off, end_off, lbl, frag in split_parts:
                        expanded_chapters.append(m_name)
                        ch_titles.append(lbl[:120])
                        ch_slices.append((m_name, start_off, end_off))
                        ch_anchors.append(frag)
                    continue
                expanded_chapters.append(ch_path)
                ch_slices.append((ch_path, 0, 0))
                ch_anchors.append("")
                title = nav_titles.get(norm_key, "")
                if not title:
                    title = _peek_xhtml_title(zf, ch_path)
                if not title:
                    stem = PurePosixPath(ch_path).stem.replace("_", " ").replace("-", " ").strip()
                    title = stem.title() if stem and not stem.isdigit() and stem.lower() not in _GENERIC_TITLES else f"Chapter {idx}"
                ch_titles.append(title[:120])
            meta["chapter_titles"] = ch_titles
            meta["chapter_slices"] = ch_slices
            meta["chapter_anchors"] = ch_anchors
            return expanded_chapters, meta
    except (OSError, KeyError, ET.ParseError, zipfile.BadZipFile, ValueError):
        return [], {}


class _EpubTextExtractor(HTMLParser):
    """Extract clean, script-free structured blocks with inline formatting and images."""

    _SKIP = {"script", "style", "head", "noscript"}
    _BLOCK_MAP = {
        "h1": "h", "h2": "h", "h3": "h", "h4": "h", "h5": "h", "h6": "h",
        "blockquote": "quote",
        "p": "p", "li": "li", "div": "p",
    }
    _INLINE_FLAGS = {
        "b": "b", "strong": "b",
        "i": "i", "em": "i", "cite": "i",
        "u": "u", "ins": "u",
        "code": "code", "kbd": "code", "samp": "code",
        "sup": "sup", "sub": "sub",
    }

    def __init__(
        self,
        chapter_member: str = "",
        valid_images: set[str] | None = None,
        member_lookup: dict[str, str] | None = None,
        link_map: dict[str, int] | None = None,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.chapter_member = chapter_member
        self.chapter_member_lower = chapter_member.replace("\\", "/").lstrip("/").lower()
        self.valid_images = valid_images or set()
        self.member_lookup = member_lookup or {}
        self.link_map = link_map or {}
        self.title = ""
        self.blocks: list[dict[str, Any]] = []
        self._skip_depth = 0
        self._in_title = False
        self._active_type: str | None = None
        self._active_level = 2
        self._fmt_counts: dict[str, int] = {}
        self._active_ch_stack: list[int | None] = []
        self._runs: list[dict[str, Any]] = []

    def _current_link_ch(self) -> int | None:
        for ch in reversed(self._active_ch_stack):
            if ch is not None:
                return ch
        return None

    def _resolve_chapter_link(self, raw_href: str) -> int | None:
        href = str(raw_href or "").strip()
        if not href or not self.link_map:
            return None
        low = href.lower()
        if low.startswith(("http://", "https://", "mailto:", "javascript:", "tel:", "data:")):
            return None
        frag = ""
        if "#" in href:
            path_part, frag = href.split("#", 1)
            frag = frag.split("?", 1)[0].strip()
            try:
                from urllib.parse import unquote
                frag = unquote(frag)
            except Exception:
                pass
        else:
            path_part = href
        if path_part.strip():
            resolved_member = _resolve_zip_rel(self.chapter_member, path_part).lower()
        else:
            resolved_member = self.chapter_member_lower
        if frag:
            exact = self.link_map.get(f"{resolved_member}#{frag.lower()}")
            if exact is not None:
                return exact
        return self.link_map.get(resolved_member)

    def _active_flags(self) -> dict[str, Any]:
        flags: dict[str, Any] = {k: True for k, v in self._fmt_counts.items() if v > 0}
        ch = self._current_link_ch()
        if ch is not None:
            flags["ch"] = ch
        return flags

    def _append_text(self, raw: str) -> None:
        if not raw:
            return
        flags = self._active_flags()
        if self._runs:
            prev = self._runs[-1]
            prev_flags: dict[str, Any] = {k: True for k in self._INLINE_FLAGS.values() if prev.get(k)}
            if prev.get("ch") is not None:
                prev_flags["ch"] = prev["ch"]
            if prev_flags == flags:
                prev["text"] += raw
                return
        entry: dict[str, Any] = {"text": raw}
        entry.update(flags)
        self._runs.append(entry)

    def _flush(self) -> None:
        if not self._runs:
            self._active_type = None
            return
        # Collapse whitespace while preserving single inter-run spaces cleanly.
        normalized: list[dict[str, Any]] = []
        prev_ended_space = True
        for run in self._runs:
            txt = run["text"].replace("\r", " ")
            txt = re.sub(r"[ \t\f\v]+", " ", txt)
            txt = re.sub(r" *\n *", "\n", txt)
            if prev_ended_space:
                txt = txt.lstrip(" ")
            if not txt:
                continue
            prev_ended_space = txt.endswith((" ", "\n"))
            new_run: dict[str, Any] = {"text": txt}
            for k in ("b", "i", "u", "code", "sup", "sub"):
                if run.get(k):
                    new_run[k] = True
            if run.get("ch") is not None:
                new_run["ch"] = int(run["ch"])
            normalized.append(new_run)
        self._runs.clear()
        while normalized and not normalized[-1]["text"].rstrip(" "):
            normalized.pop()
        if normalized:
            normalized[-1]["text"] = normalized[-1]["text"].rstrip(" ")
        full_text = "".join(r["text"] for r in normalized).strip()
        if full_text:
            btype = self._active_type or "p"
            has_fmt = any(
                r.get("ch") is not None or any(r.get(k) for k in ("b", "i", "u", "code", "sup", "sub"))
                for r in normalized
            )
            block: dict[str, Any] = {"type": btype, "text": full_text}
            if btype == "h":
                block["level"] = self._active_level
                if not self.title:
                    self.title = full_text[:200]
            if has_fmt:
                block["runs"] = normalized
            self.blocks.append(block)
        self._active_type = None
        self._active_level = 2

    def _record_image(self, raw_src: str, alt: str) -> None:
        if not raw_src or raw_src.lower().startswith(("http://", "https://", "data:", "javascript:")):
            return
        resolved = _resolve_zip_rel(self.chapter_member, raw_src)
        member = self.member_lookup.get(resolved.lower())
        if not member or member not in self.valid_images:
            return
        self._flush()
        self.blocks.append({"type": "img", "text": alt.strip()[:200], "member": member, "alt": alt.strip()[:200]})

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in self._SKIP:
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
            return
        if self._skip_depth:
            return
        attr_map = {str(k or "").lower(): str(v or "") for k, v in (attrs or [])}
        if t == "img":
            self._record_image(attr_map.get("src", ""), attr_map.get("alt", ""))
            return
        if t == "image":
            src = attr_map.get("xlink:href") or attr_map.get("href") or ""
            self._record_image(src, attr_map.get("aria-label", ""))
            return
        if t == "a":
            self._active_ch_stack.append(self._resolve_chapter_link(attr_map.get("href", "")))
            return
        if t == "br":
            self._append_text("\n")
        elif t == "hr":
            self._flush()
            self.blocks.append({"type": "hr", "text": ""})
        elif t in self._BLOCK_MAP:
            self._flush()
            self._active_type = self._BLOCK_MAP[t]
            if t.startswith("h") and len(t) == 2 and t[1].isdigit():
                self._active_level = int(t[1])
        elif t in self._INLINE_FLAGS:
            flag = self._INLINE_FLAGS[t]
            self._fmt_counts[flag] = self._fmt_counts.get(flag, 0) + 1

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
        if t == "a":
            if self._active_ch_stack:
                self._active_ch_stack.pop()
            return
        if t in self._INLINE_FLAGS:
            flag = self._INLINE_FLAGS[t]
            if self._fmt_counts.get(flag, 0) > 0:
                self._fmt_counts[flag] -= 1
        elif t in self._BLOCK_MAP:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            clean = data.strip()
            if clean and not self.title:
                self.title = clean[:200]
            return
        if self._skip_depth:
            return
        self._append_text(data)

    def finalize(self) -> dict[str, Any]:
        self._flush()
        return {"title": self.title, "blocks": self.blocks}


def read_epub_chapter(
    path: Path,
    chapter_name: str,
    *,
    char_slice: tuple[int, int] | None = None,
    link_map: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """Safely parse one EPUB spine chapter (or anchor slice) into structured, script-free blocks."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            info = zf.getinfo(chapter_name)
            if not _is_safe_zip_member(info) or info.file_size > MAX_EPUB_CHAPTER_BYTES:
                return None
            valid_images: set[str] = set()
            member_lookup: dict[str, str] = {}
            for zinfo in zf.infolist():
                if not _is_safe_zip_member(zinfo):
                    continue
                ext = os.path.splitext(zinfo.filename)[1].lower()
                if ext in IMAGE_EXT_MIMES:
                    valid_images.add(zinfo.filename)
                    member_lookup[zinfo.filename.replace("\\", "/").lstrip("/").lower()] = zinfo.filename
            with zf.open(info, "r") as src:
                raw = src.read(MAX_EPUB_CHAPTER_BYTES + 1)
            if len(raw) > MAX_EPUB_CHAPTER_BYTES:
                return None
            html_text = raw.decode("utf-8", errors="replace")
            if char_slice is not None and (char_slice[0] > 0 or char_slice[1] > 0):
                s_off, e_off = char_slice
                html_text = html_text[max(0, s_off):e_off if e_off > 0 else len(html_text)]
            parser = _EpubTextExtractor(
                chapter_member=info.filename,
                valid_images=valid_images,
                member_lookup=member_lookup,
                link_map=link_map,
            )
            parser.feed(html_text)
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
    chapter_slices: tuple[tuple[str, int, int], ...] = ()
    chapter_anchors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for internal in ("path", "root_path", "pages", "cover_member", "chapter_titles", "chapter_slices", "chapter_anchors"):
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
                                page_count=get_pdf_page_count(full),
                                size=stat_info.st_size,
                                mtime=stat_info.st_mtime,
                                folder=str(Path(rel).parent.as_posix()) if "/" in rel else "",
                                dir_index=index,
                                path=str(full),
                                root_path=root_key,
                                manga_hint=False,
                                has_cover=True,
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
                            ch_slices = tuple(meta.get("chapter_slices") or ())
                            ch_anchors = tuple(meta.get("chapter_anchors") or ())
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
                                chapter_slices=ch_slices,
                                chapter_anchors=ch_anchors,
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
        """Read a 1-based page number from a CBZ or PDF item."""
        if book.format == "pdf":
            if int(page_number) < 1 or int(page_number) > max(1, book.page_count):
                return None
            return render_pdf_page(Path(book.path), int(page_number))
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
        char_slice = None
        if idx < len(book.chapter_slices):
            _m, s_off, e_off = book.chapter_slices[idx]
            if s_off > 0 or e_off > 0:
                char_slice = (s_off, e_off)
        link_map: dict[str, int] = {}
        for i, m_path in enumerate(book.pages):
            m_low = m_path.replace("\\", "/").lstrip("/").lower()
            if m_low not in link_map:
                link_map[m_low] = i + 1
            if i < len(book.chapter_anchors) and book.chapter_anchors[i]:
                link_map[f"{m_low}#{book.chapter_anchors[i].lower()}"] = i + 1
        data = read_epub_chapter(
            Path(book.path),
            book.pages[idx],
            char_slice=char_slice,
            link_map=link_map,
        )
        if data is None:
            return None
        fallback_title = (
            book.chapter_titles[idx]
            if idx < len(book.chapter_titles) and book.chapter_titles[idx]
            else f"Chapter {chapter_number}"
        )
        return {
            "chapter": chapter_number,
            "total_chapters": len(book.pages),
            "title": data["title"] or fallback_title,
            "blocks": data["blocks"],
        }
