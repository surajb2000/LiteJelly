"""Playwright E2E test for LiteJelly /books hub, CBZ reader modes, progress, and mobile layout."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest
import zipfile

from playwright.sync_api import expect, sync_playwright

from litejelly.auth import hash_password
from litejelly.config import Config, MediaDir
from litejelly.web import Application, create_server

ROOT = Path(__file__).resolve().parents[2]

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class BooksBrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cbz_path = root / "comics" / "Star Manga" / "Star Manga Ch 01.cbz"
        cbz_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(cbz_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("01.png", _TINY_PNG)
            zf.writestr("02.png", _TINY_PNG)
            zf.writestr("03.png", _TINY_PNG)
            zf.writestr(
                "ComicInfo.xml",
                (
                    "<ComicInfo>"
                    "<Title>Starlight Pilot</Title>"
                    "<Series>Star Manga</Series>"
                    "<Number>1</Number>"
                    "<Manga>Yes</Manga>"
                    "</ComicInfo>"
                ).encode("utf-8"),
            )
        (root / "static").symlink_to(ROOT / "static")

        cfg = Config(
            app_dir=root,
            port=0,
            host="127.0.0.1",
            media_dirs=[MediaDir(path=str(root / "comics"), content_type="comics")],
            require_viewer_login=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.books.scan()
        self.app.progress.create_user("alice", hash_password("PassAlice1!"))
        self.httpd = create_server(self.app)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch()

    def tearDown(self):
        self.browser.close()
        self.pw.stop()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self.tmp.cleanup()

    def test_books_hub_cbz_reader_modes_progress_and_mobile_layout(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.goto(f"{self.base_url}/")
        page.fill("#auth-username", "alice")
        page.fill("#auth-password", "PassAlice1!")
        page.click("#auth-submit")
        expect(page.locator("#nav-books")).to_be_visible()
        page.click("#nav-books")
        page.wait_for_url("**/books**")

        expect(page.locator("#books-grid")).to_contain_text("Starlight Pilot")
        expect(page.locator("#books-rescan-btn")).to_be_visible()
        header_h = page.locator("#topbar").evaluate("el => Math.round(el.getBoundingClientRect().height)")
        self.assertEqual(header_h, 72)
        body_font = page.evaluate("getComputedStyle(document.body).fontFamily")
        self.assertIn("Inter", body_font)
        overflow_desktop = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_desktop, 0)

        # Open reader; Manga=Yes defaults direction to RTL
        page.locator("#books-grid .book-card").first.click()
        expect(page.locator("#reader")).to_be_visible()
        expect(page.locator("#reader-title")).to_have_text("Starlight Pilot")
        expect(page.locator("#reader-dir")).to_have_text("RTL")
        expect(page.locator("#reader-page-label")).to_have_text("Page 1 / 3")

        # Advance to page 2 and switch modes (double -> webtoon)
        page.click("#reader-next")
        expect(page.locator("#reader-page-label")).to_have_text("Page 2 / 3")
        page.select_option("#reader-mode", "double")
        expect(page.locator("#reader")).to_have_class("reader mode-double")
        self.assertEqual(page.locator("#reader-pages img").count(), 2)
        page.select_option("#reader-mode", "webtoon")
        expect(page.locator("#reader")).to_have_class("reader mode-webtoon")
        self.assertEqual(page.locator("#reader-pages img").count(), 3)

        # Allow debounced progress save (350ms) to persist
        page.wait_for_timeout(600)
        page.click("#reader-close")
        expect(page.locator("#reader")).to_be_hidden()

        expect(page.locator("#continue-section")).to_be_visible()
        expect(page.locator("#continue-grid")).to_contain_text("Page 2 / 3")

        # Check phone viewport has zero horizontal overflow
        page.set_viewport_size({"width": 375, "height": 812})
        overflow_phone = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_phone, 0)
        ctx.close()


if __name__ == "__main__":
    unittest.main()
