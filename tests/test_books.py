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
from litejelly.books import BookLibrary, inspect_cbz, read_cbz_page_bytes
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
        self.assertEqual([i["title"] for i in lib["items"]], ["Hero One"])
        hero_id = lib["items"][0]["id"]
        secret_id = next(b.id for b in self.app.books.items if b.title == "Secret One")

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


if __name__ == "__main__":
    unittest.main()
