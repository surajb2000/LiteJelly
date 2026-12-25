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
        cbz2_path = root / "comics" / "Star Manga" / "Star Manga Ch 02.cbz"
        with zipfile.ZipFile(cbz2_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("01.png", _TINY_PNG)
            zf.writestr(
                "ComicInfo.xml",
                (
                    "<ComicInfo>"
                    "<Title>Starlight Next</Title>"
                    "<Series>Star Manga</Series>"
                    "<Number>2</Number>"
                    "<Manga>Yes</Manga>"
                    "</ComicInfo>"
                ).encode("utf-8"),
            )
        epub_path = root / "comics" / "Novels" / "Orbit.epub"
        epub_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(epub_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("mimetype", "application/epub+zip")
            zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
            zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Orbit Story</dc:title></metadata><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
            zf.writestr("ch1.xhtml", "<html><body><h1>Arrival</h1><p>Hello from Orbit.</p></body></html>")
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
        page.locator("#books-grid .book-card", has_text="Starlight Pilot").click()
        expect(page.locator("#reader")).to_be_visible()
        expect(page.locator("#reader-title")).to_have_text("Starlight Pilot")
        expect(page.locator("#reader-dir")).to_have_text("RTL")
        expect(page.locator("#reader-page-label")).to_have_text("Page 1 / 3")

        # Advance to page 2 and switch modes (double -> webtoon) and fit mode
        page.click("#reader-next")
        expect(page.locator("#reader-page-label")).to_have_text("Page 2 / 3")
        page.select_option("#reader-fit", "width")
        expect(page.locator("#reader")).to_have_class("reader fit-width")
        page.select_option("#reader-fit", "screen")
        page.select_option("#reader-mode", "double")
        expect(page.locator("#reader")).to_have_class("reader mode-double")
        self.assertEqual(page.locator("#reader-pages img").count(), 2)
        # Allow debounced progress save to persist page 2 before switching issues
        page.wait_for_timeout(500)
        # Advancing past the last spread auto-opens the next issue in series
        page.click("#reader-next")
        expect(page.locator("#reader-title")).to_have_text("Starlight Next")
        page.click("#reader-prev-book")
        expect(page.locator("#reader-title")).to_have_text("Starlight Pilot")
        expect(page.locator("#reader-page-label")).to_have_text("Page 2 / 3")
        page.select_option("#reader-mode", "webtoon")
        expect(page.locator("#reader")).to_have_class("reader mode-webtoon")
        self.assertEqual(page.locator("#reader-pages img").count(), 3)

        # Allow debounced progress save (350ms) to persist
        page.wait_for_timeout(600)
        page.click("#reader-close")
        expect(page.locator("#reader")).to_be_hidden()

        expect(page.locator("#continue-section")).to_be_visible()
        expect(page.locator("#continue-grid")).to_contain_text("Page 2 / 3")

        # Series filter shows active banner and EPUB opens in typography reader
        page.click("#tab-series")
        page.locator("#series-grid .book-card", has_text="Star Manga").click()
        expect(page.locator("#series-banner")).to_be_visible()
        expect(page.locator("#series-banner-name")).to_have_text("Star Manga")
        page.click("#series-back-btn")
        expect(page.locator("#panel-series")).to_be_visible()
        page.click("#tab-all")
        page.locator("#books-grid .book-card", has_text="Orbit Story").click()
        expect(page.locator("#reader")).to_have_class("reader is-epub")
        expect(page.locator("#reader")).to_have_attribute("data-epub-layout", "spread")
        self.assertEqual(page.locator("#reader-download").count(), 0)
        expect(page.locator(".reader-epub-body")).to_contain_text("Hello from Orbit.")
        sheet_h = page.locator(".reader-epub-body").evaluate("el => el.getBoundingClientRect().height")
        self.assertGreaterEqual(sheet_h, 700)
        page.click("#reader-appearance-btn")
        expect(page.locator("#reader-appearance-pop")).to_be_visible()
        page.click("#reader-font-inc")
        expect(page.locator("#reader-fs-label")).to_have_text("20px")
        page.click("[data-rsurface='daylight']")
        expect(page.locator("#reader")).to_have_attribute("data-reader-surface", "daylight")
        page.click("[data-rsurface='obsidian']")
        page.click("#reader-drawer-btn")
        expect(page.locator("#reader-drawer")).to_be_visible()
        page.click("#reader-search-btn")
        expect(page.locator("#reader-search-bar")).to_be_visible()
        page.fill("#reader-search-input", "Orbit")
        expect(page.locator("#reader-search-count")).to_contain_text("1 /")
        page.click("#reader-search-close")
        # Reloading /books?read=... keeps the open book open instead of returning to the hub.
        self.assertIn("read=", page.url)
        page.reload()
        expect(page.locator("#reader")).to_be_visible()
        expect(page.locator(".reader-epub-body")).to_contain_text("Hello from Orbit.")
        page.click("#reader-close")
        self.assertNotIn("read=", page.url)

        # Check phone viewport has zero horizontal overflow
        page.set_viewport_size({"width": 375, "height": 812})
        overflow_phone = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_phone, 0)
        ctx.close()


if __name__ == "__main__":
    unittest.main()
