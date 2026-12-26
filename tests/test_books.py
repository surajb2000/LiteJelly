"""Unit and HTTP tests for LiteJelly's Books & Comics scanner, CBZ safety, and reader APIs."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
import zipfile

from litejelly.auth import hash_password
from litejelly.books import BookLibrary, inspect_cbz, inspect_epub, read_cbz_page_bytes, read_epub_chapter
from litejelly.config import Config, MediaDir
from litejelly.library import Library
from litejelly.web import Application, create_server

# Minimal valid 1x1 PNG bytes
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _write_cbz(path: Path, pages: dict[str, bytes], *, comic_info: str = "", extra: list[tuple[str, bytes, int | None]] = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in pages.items():
            zf.writestr(name, data)
        if comic_info:
            zf.writestr("ComicInfo.xml", comic_info.encode("utf-8"))
        for name, data, mode in extra:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.external_attr = mode << 16
            zf.writestr(info, data)


def _write_epub(path: Path, *, title: str = "Test Novel", author: str = "Grace", chapters: list[tuple[str, str]] | None = None, cover: bytes | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    chs = chapters or [
        ("ch1.xhtml", "<html><head><title>One</title><style>body{color:red}</style></head><body><h1>Chapter One</h1><script>alert(1)</script><p>First paragraph.</p><blockquote>A quote.</blockquote></body></html>"),
        ("ch2.xhtml", "<html><body><h2>Chapter Two</h2><p>Second paragraph.</p><hr/><p>After break.</p></body></html>"),
    ]
    manifest_items = [
        f'<item id="c{i}" href="{name}" media-type="application/xhtml+xml"/>'
        for i, (name, _html) in enumerate(chs, 1)
    ]
    spine_items = [f'<itemref idref="c{i}"/>' for i in range(1, len(chs) + 1)]
    meta_cover = ""
    if cover is not None:
        manifest_items.append('<item id="cover-img" href="images/cover.png" media-type="image/png" properties="cover-image"/>')
        meta_cover = '<meta name="cover" content="cover-img"/>'
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{title}</dc:title><dc:creator>{author}</dc:creator>{meta_cover}</metadata>'
        f'<manifest>{"".join(manifest_items)}</manifest>'
        f'<spine>{"".join(spine_items)}</spine>'
        '</package>'
    )
    container = (
        '<?xml version="1.0"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        '</container>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", container.encode("utf-8"))
        zf.writestr("OEBPS/content.opf", opf.encode("utf-8"))
        for name, body in chs:
            zf.writestr(f"OEBPS/{name}", body.encode("utf-8"))
        if cover is not None:
            zf.writestr("OEBPS/images/cover.png", cover)


class BooksScannerTests(unittest.TestCase):
    def test_natural_sort_comicinfo_safety_and_video_scanner_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cbz = root / "comics" / "Manga" / "One Test Ch 01.cbz"
            _write_cbz(
                cbz,
                {
                    "page_10.png": _TINY_PNG + b"10",
                    "page_2.png": _TINY_PNG + b"2",
                    "page_1.png": _TINY_PNG + b"1",
                    "__MACOSX/._page_1.png": b"junk",
                    ".hidden.png": b"junk",
                },
                comic_info=(
                    "<ComicInfo>"
                    "<Title>Dawn of Tests</Title>"
                    "<Series>One Test</Series>"
                    "<Volume>1</Volume>"
                    "<Number>1</Number>"
                    "<Writer>Ada</Writer>"
                    "<Summary>A test manga chapter.</Summary>"
                    "<Manga>Yes</Manga>"
                    "</ComicInfo>"
                ),
                extra=[
                    ("../escape.png", _TINY_PNG, None),
                    ("/abs.png", _TINY_PNG, None),
                    ("sym.png", b"target", stat.S_IFLNK | 0o777),
                ],
            )

            pages, meta = inspect_cbz(cbz)
            self.assertEqual(pages, ["page_1.png", "page_2.png", "page_10.png"])
            self.assertEqual(meta["title"], "Dawn of Tests")
            self.assertEqual(meta["series"], "One Test")
            self.assertEqual(meta["volume"], "1")
            self.assertEqual(meta["number"], "1")
            self.assertEqual(meta["author"], "Ada")
            self.assertEqual(meta["description"], "A test manga chapter.")
            self.assertTrue(meta["manga_hint"])

            # Direct read rejects traversal/symlink names
            self.assertIsNone(read_cbz_page_bytes(cbz, "../escape.png"))
            self.assertIsNone(read_cbz_page_bytes(cbz, "/abs.png"))
            self.assertIsNone(read_cbz_page_bytes(cbz, "sym.png"))

            dirs = [
                MediaDir(path=str(root / "comics"), content_type="comics"),
                MediaDir(path=str(root / "books"), content_type="books"),
            ]
            (root / "books").mkdir()
            lib = BookLibrary(dirs, cache_dir=root / "cache")
            items = lib.scan()
            self.assertEqual(len(items), 1)
            item = items[0]
            self.assertEqual(item.page_count, 3)
            self.assertTrue(item.manga_hint)
            public = item.to_dict()
            self.assertNotIn("path", public)
            self.assertNotIn("root_path", public)
            self.assertNotIn("pages", public)

            # 1-based page reads & out-of-bounds checks
            p2 = lib.read_page(item, 2)
            self.assertIsNotNone(p2)
            self.assertEqual(p2[1], "image/png")
            self.assertTrue(p2[0].endswith(b"2"))
            self.assertIsNone(lib.read_page(item, 0))
            self.assertIsNone(lib.read_page(item, 4))

            # Video scanner skips both books and comics folders
            vlib = Library(dirs)
            self.assertEqual(vlib.scan(force=True), [])

    def test_epub_inspection_strips_scripts_and_resolves_cover(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            epub = root / "books" / "SciFi" / "Orbit.epub"
            _write_epub(epub, title="Orbit Zero", author="Grace Hopper", cover=_TINY_PNG)
            chapters, meta = inspect_epub(epub)
            self.assertEqual(len(chapters), 2)
            self.assertEqual(meta["title"], "Orbit Zero")
            self.assertEqual(meta["author"], "Grace Hopper")
            self.assertEqual(meta["cover_member"], "OEBPS/images/cover.png")

            ch1 = read_epub_chapter(epub, chapters[0])
            self.assertIsNotNone(ch1)
            self.assertEqual(ch1["title"], "One")
            texts = " ".join(b["text"] for b in ch1["blocks"])
            self.assertIn("First paragraph.", texts)
            self.assertIn("A quote.", texts)
            self.assertNotIn("alert(1)", texts)
            self.assertNotIn("color:red", texts)

            lib = BookLibrary([MediaDir(path=str(root / "books"), content_type="books")], cache_dir=root / "cache")
            items = lib.scan()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].format, "epub")
            self.assertEqual(items[0].kind, "book")
            self.assertTrue(items[0].has_cover)
            ch2 = lib.read_chapter(items[0], 2)
            self.assertIsNotNone(ch2)
            self.assertEqual(ch2["chapter"], 2)
            self.assertEqual(ch2["total_chapters"], 2)
            self.assertTrue(any(b["type"] == "hr" for b in ch2["blocks"]))
            self.assertIsNone(lib.read_chapter(items[0], 3))


class BooksHttpRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        _write_cbz(
            root / "comics_a" / "Hero" / "Hero Ch 1.cbz",
            {"01.png": _TINY_PNG + b"A1", "02.png": _TINY_PNG + b"A2", "03.png": _TINY_PNG + b"A3"},
            comic_info="<ComicInfo><Title>Hero One</Title><Series>Hero</Series><Number>1</Number></ComicInfo>",
        )
        _write_cbz(
            root / "comics_a" / "Hero" / "Hero Ch 2.cbz",
            {"01.png": _TINY_PNG + b"C1"},
            comic_info="<ComicInfo><Title>Hero Two</Title><Series>Hero</Series><Number>2</Number></ComicInfo>",
        )
        _write_epub(
            root / "comics_a" / "Novels" / "Star Novel.epub",
            title="Star Novel",
            author="Ada",
            cover=_TINY_PNG + b"EP",
        )
        pdf_path = root / "comics_a" / "Guides" / "Manual.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n")
        _write_cbz(
            root / "comics_b" / "Secret" / "Secret Ch 1.cbz",
            {"01.png": _TINY_PNG + b"B1"},
            comic_info="<ComicInfo><Title>Secret One</Title><Series>Secret</Series><Number>1</Number></ComicInfo>",
        )
        static_src = Path(__file__).resolve().parent.parent / "static"
        (root / "static").symlink_to(static_src)

        cfg = Config(
            app_dir=root,
            port=0,
            host="127.0.0.1",
            media_dirs=[
                MediaDir(path=str(root / "comics_a"), content_type="comics"),
                MediaDir(path=str(root / "comics_b"), content_type="comics"),
            ],
            require_viewer_login=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.books.scan()
        self.app.progress.create_user(
            "alice", hash_password("PassAlice1!"),
            allow_all_dirs=False, allowed_roots=[str((root / "comics_a").resolve())],
        )
        self.httpd = create_server(self.app)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, *, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            res = conn.getresponse()
            raw = res.read()
            cookie = (res.getheader("Set-Cookie") or "").split(";", 1)[0]
            return res.status, dict(res.getheaders()), raw, cookie
        finally:
            conn.close()

    def test_books_auth_isolation_cover_pages_and_progress(self):
        st, _h, raw, _c = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["has_books"])

        st, _h, _raw, _c = self._req("GET", "/api/books/library")
        self.assertEqual(st, 401)

        st, _h, _raw, _c = self._req("GET", "/books")
        self.assertEqual(st, 200)

        origin = f"http://127.0.0.1:{self.port}"
        st, _h, _raw, alice_cookie = self._req(
            "POST", "/api/auth/login",
            body=json.dumps({"username": "alice", "password": "PassAlice1!"}),
            headers={"Content-Type": "application/json", "Origin": origin},
        )
        self.assertEqual(st, 200)
        auth = {"Cookie": alice_cookie}

        # Alice only sees comics_a, never comics_b.
        st, _h, raw, _c = self._req("GET", "/api/books/library", headers=auth)
        self.assertEqual(st, 200)
        lib = json.loads(raw)
        self.assertEqual([i["title"] for i in lib["items"]], ["Manual", "Hero One", "Hero Two", "Star Novel"])
        pdf_item = lib["items"][0]
        hero_item = lib["items"][1]
        hero_two = lib["items"][2]
        novel_item = lib["items"][3]
        self.assertEqual(pdf_item["format"], "pdf")
        self.assertIn("pdf_render_available", pdf_item)
        # PDF page endpoint returns clean 503 when no renderer is installed (never 500)
        from unittest import mock
        with mock.patch("litejelly.book_routes.pdf_renderer_available", return_value=False):
            st, _h, raw, _c = self._req("GET", f"/api/books/comic/page?id={pdf_item['id']}&page=1", headers=auth)
            self.assertEqual(st, 503)
        # PDF page endpoint caches rendered PNG bytes when a renderer succeeds
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        with (
            mock.patch("litejelly.book_routes.pdf_renderer_available", return_value=True),
            mock.patch("litejelly.books.render_pdf_page", return_value=(fake_png, "image/png")) as render_mock,
        ):
            st1, hdrs1, raw1, _c = self._req("GET", f"/api/books/comic/page?id={pdf_item['id']}&page=1", headers=auth)
            self.assertEqual(st1, 200)
            self.assertEqual(hdrs1.get("Content-Type"), "image/png")
            self.assertEqual(raw1, fake_png)
            # Second fetch hits disk cache without re-rendering
            st2, _h2, raw2, _c = self._req("GET", f"/api/books/comic/page?id={pdf_item['id']}&page=1", headers=auth)
            self.assertEqual(st2, 200)
            self.assertEqual(raw2, fake_png)
            self.assertEqual(render_mock.call_count, 1)
        # PDF streams with Range support
        st, hdrs, raw, _c = self._req(
            "GET", f"/media/book/file?id={pdf_item['id']}",
            headers={**auth, "Range": "bytes=0-7"},
        )
        self.assertEqual(st, 206)
        self.assertEqual(hdrs.get("Content-Type"), "application/pdf")
        self.assertEqual(raw, b"%PDF-1.4")
        # Non-PDF inline rejected, ?download=1 allowed with attachment header
        st, _h, _raw, _c = self._req("GET", f"/media/book/file?id={hero_item['id']}", headers=auth)
        self.assertEqual(st, 404)
        st, hdrs, _raw, _c = self._req("GET", f"/media/book/file?id={hero_item['id']}&download=1", headers=auth)
        self.assertEqual(st, 200)
        self.assertIn("attachment; filename=", hdrs.get("Content-Disposition") or "")
        # EPUB info includes TOC and bookmarks work with add/list/delete
        st, _h, raw, _c = self._req("GET", f"/api/books/info?id={novel_item['id']}", headers=auth)
        self.assertEqual(st, 200)
        info = json.loads(raw)
        self.assertEqual(len(info["toc"]), 2)
        st, _h, raw, _c = self._req(
            "POST", "/api/books/bookmarks",
            body=json.dumps({"action": "add", "book_id": novel_item["id"], "page_number": 2, "label": "Ch Two"}),
            headers={**auth, "Content-Type": "application/json", "Origin": origin},
        )
        self.assertEqual(st, 200)
        bm_data = json.loads(raw)
        self.assertEqual(len(bm_data["bookmarks"]), 1)
        bm_id = bm_data["bookmarks"][0]["id"]
        st, _h, raw, _c = self._req("GET", f"/api/books/bookmarks?id={novel_item['id']}", headers=auth)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["bookmarks"][0]["label"], "Ch Two")
        st, _h, raw, _c = self._req(
            "POST", "/api/books/bookmarks",
            body=json.dumps({"action": "delete", "id": bm_id}),
            headers={**auth, "Content-Type": "application/json", "Origin": origin},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["ok"])
        st, _h, raw, _c = self._req("GET", f"/api/books/bookmarks?id={novel_item['id']}", headers=auth)
        self.assertEqual(json.loads(raw)["bookmarks"], [])
        hero_id = hero_item["id"]
        self.assertEqual(hero_item["next_id"], hero_two["id"])
        self.assertEqual(hero_two["prev_id"], hero_id)
        secret_id = next(b.id for b in self.app.books.items if b.title == "Secret One")

        # EPUB chapter & cover routes work safely
        st, hdrs, raw, _c = self._req("GET", f"/api/books/cover?id={novel_item['id']}", headers=auth)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Content-Type"), "image/png")
        st, _h, raw, _c = self._req("GET", f"/api/books/epub/chapter?id={novel_item['id']}&chapter=1", headers=auth)
        self.assertEqual(st, 200)
        ch = json.loads(raw)
        self.assertEqual(ch["total_chapters"], 2)
        self.assertFalse(any("alert(1)" in b["text"] for b in ch["blocks"]))
        st, _h, _raw, _c = self._req("GET", f"/api/books/epub/chapter?id={hero_id}&chapter=1", headers=auth)
        self.assertEqual(st, 404)

        # Disallowed book returns 404 across endpoints.
        for path in (
            f"/api/books/info?id={secret_id}",
            f"/api/books/cover?id={secret_id}",
            f"/api/books/comic/page?id={secret_id}&page=1",
        ):
            st, _h, _raw, _c = self._req("GET", path, headers=auth)
            self.assertEqual(st, 404, path)

        # Cover returns PNG bytes.
        st, hdrs, raw, _c = self._req("GET", f"/api/books/cover?id={hero_id}", headers=auth)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Content-Type"), "image/png")
        self.assertTrue(raw.startswith(b"\x89PNG"))

        # Page endpoint returns exact page and handles bad/missing pages.
        st, _h, raw, _c = self._req("GET", f"/api/books/comic/page?id={hero_id}&page=2", headers=auth)
        self.assertEqual(st, 200)
        self.assertTrue(raw.endswith(b"A2"))
        st, _h, _raw, _c = self._req("GET", f"/api/books/comic/page?id={hero_id}&page=abc", headers=auth)
        self.assertEqual(st, 400)
        st, _h, _raw, _c = self._req("GET", f"/api/books/comic/page?id={hero_id}&page=9", headers=auth)
        self.assertEqual(st, 404)

        # Save reading progress and verify continue_reading + info reflection.
        st, _h, raw, _c = self._req(
            "POST", "/api/books/progress",
            body=json.dumps({
                "book_id": hero_id,
                "page_number": 2,
                "reading_mode": "double",
                "direction": "rtl",
            }),
            headers={**auth, "Content-Type": "application/json", "Origin": origin},
        )
        self.assertEqual(st, 200)
        prog = json.loads(raw)["progress"]
        self.assertEqual(prog["page_number"], 2)
        self.assertEqual(prog["reading_mode"], "double")
        self.assertEqual(prog["direction"], "rtl")
        self.assertFalse(prog["finished"])

        st, _h, raw, _c = self._req("GET", "/api/books/library", headers=auth)
        lib = json.loads(raw)
        self.assertEqual([i["id"] for i in lib["continue_reading"]], [hero_id])

        st, _h, raw, _c = self._req("GET", f"/api/books/info?id={hero_id}", headers=auth)
        info = json.loads(raw)
        self.assertEqual(info["progress"]["page_number"], 2)

    def test_epub_nav_titles_formatting_images_and_pdf_thumbnail_fallback(self):
        import io
        from PIL import Image
        from litejelly.books import estimate_pdf_pages, render_pdf_cover

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # EPUB 3 with nav TOC, bold/italic/code/list formatting, and inline PNG image
            epub_path = root / "books" / "Dune Messiah.epub"
            epub_path.parent.mkdir(parents=True)
            container = (
                '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
            )
            opf = (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/opf" version="3.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Dune Messiah</dc:title><dc:creator>Frank Herbert</dc:creator></metadata>'
                '<manifest>'
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                '<item id="c1" href="text/p1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="c2" href="text/p2.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="fig1" href="images/map.png" media-type="image/png"/>'
                '</manifest>'
                '<spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>'
            )
            nav_doc = (
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                '<nav epub:type="toc"><ol>'
                '<li><a href="text/p1.xhtml">The Stone Burner</a></li>'
                '<li><a href="text/p2.xhtml">Desert Keep</a></li>'
                '</ol></nav></body></html>'
            )
            ch1 = (
                '<html><body><h1>Chapter I</h1>'
                '<p>Hello <strong>bold</strong> and <em>italic</em> with <code>code</code>.</p>'
                '<ul><li>First item</li><li>Second item</li></ul>'
                '<img src="../images/map.png" alt="Arrakeen map"/>'
                '</body></html>'
            )
            ch2 = '<html><body><p>Second chapter text.</p></body></html>'
            with zipfile.ZipFile(epub_path, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", container)
                zf.writestr("OEBPS/content.opf", opf)
                zf.writestr("OEBPS/nav.xhtml", nav_doc)
                zf.writestr("OEBPS/text/p1.xhtml", ch1)
                zf.writestr("OEBPS/text/p2.xhtml", ch2)
                zf.writestr("OEBPS/images/map.png", _TINY_PNG)

            chapters, meta = inspect_epub(epub_path)
            self.assertEqual(len(chapters), 2)
            self.assertEqual(meta["chapter_titles"], ["The Stone Burner", "Desert Keep"])
            parsed = read_epub_chapter(epub_path, chapters[0])
            self.assertIsNotNone(parsed)
            p_block = next(b for b in parsed["blocks"] if b["type"] == "p")
            self.assertIn("runs", p_block)
            self.assertTrue(any(r.get("b") and "bold" in r["text"] for r in p_block["runs"]))
            self.assertTrue(any(r.get("i") and "italic" in r["text"] for r in p_block["runs"]))
            self.assertTrue(any(r.get("code") and "code" in r["text"] for r in p_block["runs"]))
            img_block = next(b for b in parsed["blocks"] if b["type"] == "img")
            self.assertEqual(img_block["member"], "OEBPS/images/map.png")
            self.assertEqual(img_block["alt"], "Arrakeen map")
            li_blocks = [b for b in parsed["blocks"] if b["type"] == "li"]
            self.assertEqual(len(li_blocks), 2)

            # PDF with embedded JPEG cover stream and 3 /Type /Page objects
            buf = io.BytesIO()
            Image.new("RGB", (240, 360), (20, 90, 140)).save(buf, format="JPEG", quality=85)
            jpg_bytes = buf.getvalue()
            pdf_path = root / "books" / "Manual.pdf"
            pdf_bytes = (
                b"%PDF-1.4\n"
                b"1 0 obj << /Type /Pages /Count 3 >> endobj\n"
                b"2 0 obj << /Type /Page >> endobj\n"
                b"3 0 obj << /Type /Page >> endobj\n"
                b"4 0 obj << /Type /Page >> endobj\n"
                b"5 0 obj << /Type /XObject /Subtype /Image /Filter /DCTDecode >> stream\n"
                + jpg_bytes
                + b"\nendstream endobj\n%%EOF\n"
            )
            pdf_path.write_bytes(pdf_bytes)
            self.assertEqual(estimate_pdf_pages(pdf_path), 3)
            cov = render_pdf_cover(pdf_path)
            self.assertIsNotNone(cov)
            self.assertEqual(cov[1], "image/jpeg")
            self.assertTrue(cov[0].startswith(b"\xff\xd8"))

    def test_single_file_epub_splits_by_ncx_anchors_and_serves_slices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            epub_path = root / "books" / "SingleFile.epub"
            epub_path.parent.mkdir(parents=True)
            container = (
                '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
            )
            opf = (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/opf" version="2.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Single File Book</dc:title></metadata>'
                '<manifest>'
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                '<item id="cover" href="Text/cover_page.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="part0" href="Text/part0000.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest>'
                '<spine toc="ncx"><itemref idref="cover" linear="no"/><itemref idref="part0"/></spine></package>'
            )
            ncx = (
                '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                '<navMap>'
                '<navPoint id="np1"><navLabel><text>Introduction</text></navLabel><content src="Text/part0000.xhtml#ch1"/></navPoint>'
                '<navPoint id="np2"><navLabel><text>First Conversation</text></navLabel><content src="Text/part0000.xhtml#ch2"/></navPoint>'
                '<navPoint id="np3"><navLabel><text>Closing Thoughts</text></navLabel><content src="Text/part0000.xhtml#ch3"/></navPoint>'
                '</navMap></ncx>'
            )
            part0 = (
                '<html><head><title>Book</title></head><body>'
                '<h2 id="ch1">Introduction</h2><p>Jump to <a href="#ch2">First Conversation</a> now.</p>'
                '<h2 id="ch2">First Conversation</h2><p>Talk with confidence.</p>'
                '<h2 id="ch3">Closing Thoughts</h2><p>Good luck out there.</p>'
                '</body></html>'
            )
            with zipfile.ZipFile(epub_path, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", container)
                zf.writestr("OEBPS/content.opf", opf)
                zf.writestr("OEBPS/toc.ncx", ncx)
                zf.writestr("OEBPS/Text/cover_page.xhtml", "<html><body><img src='../cover.jpg'/></body></html>")
                zf.writestr("OEBPS/Text/part0000.xhtml", part0)

            chapters, meta = inspect_epub(epub_path)
            self.assertEqual(len(chapters), 3)
            self.assertEqual(meta["chapter_titles"], ["Introduction", "First Conversation", "Closing Thoughts"])
            lib = BookLibrary([MediaDir(path=str(root / "books"), content_type="books")])
            items = lib.scan()
            self.assertEqual(len(items), 1)
            book = items[0]
            self.assertEqual(book.page_count, 3)
            ch1 = lib.read_chapter(book, 1)
            self.assertIsNotNone(ch1)
            p_runs = next(b["runs"] for b in ch1["blocks"] if b.get("runs"))
            self.assertTrue(any(r.get("ch") == 2 and "First Conversation" in r["text"] for r in p_runs))
            ch2 = lib.read_chapter(book, 2)
            self.assertIsNotNone(ch2)
            self.assertEqual(ch2["title"], "First Conversation")
            joined = " ".join(b["text"] for b in ch2["blocks"])
            self.assertIn("Talk with confidence.", joined)
            self.assertNotIn("Jump to First Conversation", joined)
            self.assertNotIn("Good luck out there.", joined)


if __name__ == "__main__":
    unittest.main()
