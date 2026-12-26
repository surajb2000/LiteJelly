"""HTTP route handlers for the Books & Comics library and CBZ manga/comic reader."""

from __future__ import annotations

import hashlib
from http import HTTPStatus
from pathlib import Path

from .books import pdf_renderer_available, read_cbz_page_bytes, render_pdf_cover
from .paths import prune_cache_bytes, resolve_within
from .streaming import content_disposition_attachment, serve_file_range

BOOK_COVER_CACHE_BYTES = 128 * 1024 * 1024


def _viewer_allows_book(viewer: dict | None, book) -> bool:
    if viewer is None or book is None:
        return True
    if viewer.get("allow_all_dirs", True):
        return True
    allowed = viewer.get("allowed_roots") or []
    return bool(allowed) and book.root_path in allowed


def _attach_series_links(items: list[dict]) -> None:
    """Populate prev_id / next_id links across books sharing a series."""
    by_series: dict[str, list[dict]] = {}
    for data in items:
        s_key = str(data.get("series") or "").strip().lower()
        if s_key:
            by_series.setdefault(s_key, []).append(data)
    for group in by_series.values():
        if len(group) < 2:
            continue
        for idx, data in enumerate(group):
            data["prev_id"] = group[idx - 1]["id"] if idx > 0 else ""
            data["next_id"] = group[idx + 1]["id"] if idx + 1 < len(group) else ""


class BookRoutes:
    """Handlers for /books and /api/books/*."""

    @staticmethod
    def books_page(h, query):
        del query
        target = resolve_within(h.app.static_dir, "books.html")
        if target is None or not target.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "Books UI missing")
            return
        h.serve_static_file(target)

    @staticmethod
    def library(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        allowed = [b for b in h.app.books.items if _viewer_allows_book(viewer, b)]
        progress_map = h.app.progress.all_book_progress(profile)
        items = []
        series_map: dict[str, dict] = {}
        continue_reading = []
        pdf_ok = pdf_renderer_available() if any(b.format == "pdf" for b in allowed) else False
        for book in allowed:
            data = book.to_dict()
            prog = progress_map.get(book.id)
            data["progress"] = prog
            if book.format == "pdf":
                data["pdf_render_available"] = pdf_ok
            items.append(data)
            if prog and not prog.get("finished") and prog.get("page_number", 0) > 0:
                continue_reading.append(data)
            s_key = book.series.strip().lower()
            grp = series_map.get(s_key)
            if grp is None:
                grp = {
                    "name": book.series,
                    "count": 0,
                    "cover_book_id": book.id,
                    "manga_hint": book.manga_hint,
                    "kind": book.kind,
                }
                series_map[s_key] = grp
            grp["count"] += 1
        continue_reading.sort(key=lambda d: (d.get("progress") or {}).get("updated_at") or 0, reverse=True)
        _attach_series_links(items)
        series = sorted(series_map.values(), key=lambda s: s["name"].lower())
        h.send_json({
            "items": items,
            "series": series,
            "continue_reading": continue_reading[:12],
            "has_book_dirs": h.app.books.has_dirs,
        })

    @staticmethod
    def info(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        data = book.to_dict()
        data["progress"] = h.app.progress.get_book_progress(profile, book.id)
        data["bookmarks"] = h.app.progress.list_book_bookmarks(profile, book.id)
        if book.format == "pdf":
            data["pdf_render_available"] = pdf_renderer_available()
        if book.format == "epub":
            titles = list(getattr(book, "chapter_titles", ()) or ())
            data["toc"] = [
                {"chapter": idx, "title": titles[idx - 1] if idx - 1 < len(titles) else f"Chapter {idx}"}
                for idx in range(1, book.page_count + 1)
            ]
        siblings = [
            b for b in h.app.books.items
            if _viewer_allows_book(viewer, b) and b.series.strip().lower() == book.series.strip().lower()
        ]
        idx = next((i for i, b in enumerate(siblings) if b.id == book.id), -1)
        data["prev_id"] = siblings[idx - 1].id if idx > 0 else ""
        data["next_id"] = siblings[idx + 1].id if 0 <= idx < len(siblings) - 1 else ""
        h.send_json(data)

    @staticmethod
    def cover(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Cover not found")
            return
        is_pdf = book.format == "pdf"
        cover_member = "" if is_pdf else (getattr(book, "cover_member", "") or (book.pages[0] if book.format == "cbz" and book.pages else ""))
        if not is_pdf and not cover_member:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Cover not found")
            return
        cache_dir = h.app.config.cache_dir / "book_covers"
        digest = hashlib.sha256(f"{book.id}:{book.mtime}".encode("utf-8")).hexdigest()[:24]
        cached_bin = cache_dir / f"{digest}.bin"
        cached_mime = cache_dir / f"{digest}.mime"
        cached_miss = cache_dir / f"{digest}.miss"
        if is_pdf and cached_miss.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "Cover unavailable")
            return
        if cached_bin.is_file() and cached_mime.is_file():
            raw_width = query.get("w", [""])[0]
            if raw_width and getattr(h.app, "images", None) is not None:
                resized = h.app.images.resize_for(cached_bin, raw_width, fmt=query.get("fmt", ["webp"])[0])
                if resized is not None:
                    h.serve_static_file(resized[0], cache_control="public, max-age=604800", content_type=resized[1])
                    return
            mime = cached_mime.read_text(encoding="utf-8").strip() or "image/jpeg"
            h.serve_static_file(cached_bin, cache_control="public, max-age=604800", content_type=mime)
            return

        res = render_pdf_cover(Path(book.path)) if is_pdf else read_cbz_page_bytes(Path(book.path), cover_member)
        if res is None:
            if is_pdf:
                try:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    cached_miss.write_text("1", encoding="utf-8")
                except OSError:
                    pass
            h.send_api_error(HTTPStatus.NOT_FOUND, "Cover unavailable")
            return
        payload, mime = res
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_bin.write_bytes(payload)
            cached_mime.write_text(mime, encoding="utf-8")
            prune_cache_bytes(cache_dir, BOOK_COVER_CACHE_BYTES)
        except OSError:
            pass
        h.send_bytes(payload, content_type=mime, cache_control="public, max-age=604800")

    @staticmethod
    def epub_asset(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        member = str(query.get("member", [""])[0] or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book) or book.format != "epub" or not member:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Asset not found")
            return
        res = read_cbz_page_bytes(Path(book.path), member)
        if res is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Asset not found")
            return
        payload, mime = res
        h.send_bytes(payload, content_type=mime, cache_control="private, max-age=86400")

    @staticmethod
    def comic_page(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        try:
            page_num = int(query.get("page", ["1"])[0] or 1)
        except ValueError:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Invalid page number")
            return
        if book.format == "pdf":
            cache_dir = h.app.config.cache_dir / "book_pages"
            cached_png = cache_dir / f"{book.id}_{page_num}.png"
            if cached_png.is_file():
                try:
                    h.send_bytes(cached_png.read_bytes(), content_type="image/png", cache_control="private, max-age=86400")
                    return
                except OSError:
                    pass
            if not pdf_renderer_available():
                h.send_api_error(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "No PDF renderer installed on the server. Install poppler-utils (pdftoppm), pypdfium2, or PyMuPDF.",
                )
                return
            res = h.app.books.read_page(book, page_num)
            if res is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Page not found")
                return
            payload, mime = res
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                cached_png.write_bytes(payload)
                prune_cache_bytes(cache_dir, BOOK_COVER_CACHE_BYTES)
            except OSError:
                pass
            h.send_bytes(payload, content_type=mime, cache_control="private, max-age=86400")
            return
        res = h.app.books.read_page(book, page_num)
        if res is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Page not found")
            return
        payload, mime = res
        h.send_bytes(payload, content_type=mime, cache_control="private, max-age=3600")

    @staticmethod
    def epub_chapter(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book) or book.format != "epub":
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        raw_ch = query.get("chapter", query.get("page", ["1"]))[0] or "1"
        try:
            chapter_num = int(raw_ch)
        except ValueError:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Invalid chapter number")
            return
        chapter = h.app.books.read_chapter(book, chapter_num)
        if chapter is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Chapter not found")
            return
        h.send_json(chapter)

    @staticmethod
    def progress_post(h, query):
        del query
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = h.resolve_profile(body.get("profile"), viewer=viewer)
        if profile is None:
            return
        book_id = str(body.get("book_id") or body.get("id") or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        try:
            page_num = int(body.get("page_number") or 1)
        except (TypeError, ValueError):
            page_num = 1
        finished = bool(body["finished"]) if "finished" in body else None
        saved = h.app.progress.save_book_progress(
            profile,
            book.id,
            page_number=page_num,
            total_pages=book.page_count,
            reading_mode=str(body.get("reading_mode") or "single"),
            direction=str(body.get("direction") or "ltr"),
            finished=finished,
        )
        h.send_json({"ok": True, "progress": saved})

    @staticmethod
    def file(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        book = h.app.books.get(book_id)
        download = str(query.get("download", [""])[0] or "").strip() in ("1", "true")
        if book is None or not _viewer_allows_book(viewer, book):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        if not download and book.format != "pdf":
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        target = Path(book.path)
        if not target.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "File missing")
            return
        mime_map = {
            "pdf": "application/pdf",
            "epub": "application/epub+zip",
            "cbz": "application/vnd.comicbook+zip",
        }
        extra = None
        if download:
            extra = {"Content-Disposition": content_disposition_attachment(target.name)}
        serve_file_range(h, target, content_type=mime_map.get(book.format, "application/octet-stream"), extra_headers=extra)

    @staticmethod
    def bookmarks_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        if not book_id:
            allowed_ids = {b.id for b in h.app.books.items if _viewer_allows_book(viewer, b)}
            rows = [bm for bm in h.app.progress.list_book_bookmarks(profile) if bm.get("book_id") in allowed_ids]
            h.send_json({"bookmarks": rows})
            return
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        h.send_json({"bookmarks": h.app.progress.list_book_bookmarks(profile, book.id)})

    @staticmethod
    def bookmarks_post(h, query):
        del query
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = h.resolve_profile(body.get("profile"), viewer=viewer)
        if profile is None:
            return
        action = str(body.get("action") or "add").strip().lower()
        if action == "delete":
            try:
                bm_id = int(body.get("id"))
            except (TypeError, ValueError):
                h.send_api_error(HTTPStatus.BAD_REQUEST, "Valid bookmark id is required")
                return
            deleted = h.app.progress.delete_book_bookmark(profile, bm_id)
            h.send_json({"ok": deleted})
            return
        book_id = str(body.get("book_id") or body.get("id") or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Book not found")
            return
        try:
            page_num = int(body.get("page_number") or 1)
        except (TypeError, ValueError):
            page_num = 1
        page_num = max(1, min(page_num, max(1, book.page_count)))
        bm = h.app.progress.add_book_bookmark(
            profile, book.id, page_num, str(body.get("label") or ""),
        )
        h.send_json({"ok": True, "bookmark": bm, "bookmarks": h.app.progress.list_book_bookmarks(profile, book.id)})
