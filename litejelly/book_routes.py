"""HTTP route handlers for the Books & Comics library and CBZ manga/comic reader."""

from __future__ import annotations

import hashlib
from http import HTTPStatus
from pathlib import Path

from .books import read_cbz_page_bytes
from .paths import prune_cache_bytes, resolve_within

BOOK_COVER_CACHE_BYTES = 128 * 1024 * 1024


def _viewer_allows_book(viewer: dict | None, book) -> bool:
    if viewer is None or book is None:
        return True
    if viewer.get("allow_all_dirs", True):
        return True
    allowed = viewer.get("allowed_roots") or []
    return bool(allowed) and book.root_path in allowed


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
        for book in allowed:
            data = book.to_dict()
            prog = progress_map.get(book.id)
            data["progress"] = prog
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
        h.send_json(data)

    @staticmethod
    def cover(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        book_id = str(query.get("id", [""])[0] or "").strip()
        book = h.app.books.get(book_id)
        if book is None or not _viewer_allows_book(viewer, book) or not book.pages:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Cover not found")
            return
        cache_dir = h.app.config.cache_dir / "book_covers"
        digest = hashlib.sha256(f"{book.id}:{book.mtime}".encode("utf-8")).hexdigest()[:24]
        cached_bin = cache_dir / f"{digest}.bin"
        cached_mime = cache_dir / f"{digest}.mime"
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

        res = read_cbz_page_bytes(Path(book.path), book.pages[0])
        if res is None:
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
        res = h.app.books.read_page(book, page_num)
        if res is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Page not found")
            return
        payload, mime = res
        h.send_bytes(payload, content_type=mime, cache_control="private, max-age=3600")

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
