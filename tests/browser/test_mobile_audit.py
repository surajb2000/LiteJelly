"""Automated mobile viewport regression check (360x740 and 390x844)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional browser tooling
    sync_playwright = None

from litejelly import auth  # noqa: E402
from litejelly.config import Config, MediaDir  # noqa: E402
from litejelly.web import Application, create_server  # noqa: E402

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02"
    b"\x08\x02\x00\x00\x00\xfd\xd4\x9as\x00\x00\x00\x16IDATx\x9cc`\x18\x05"
    b"\xa3`\x14\x8c\x82Q0\nF\xc1(\x18\x05\x00\x00\x18\x00\x01\xa9\x9d\xf5\x8d"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

_AUDIT_JS = """() => {
  const vw = window.innerWidth;
  const docOverflow = document.documentElement.scrollWidth - vw;
  const offscreen = [];
  const clipped = [];
  for (const el of document.querySelectorAll('a, button, input, select, [role="tab"]')) {
    if (el.hidden || el.disabled) continue;
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (el.classList.contains('tap-zone') || el.classList.contains('sr-only')) continue;
    if (r.right > vw + 2) {
      let p = el.parentElement;
      let scrollable = false;
      while (p) {
        const ps = window.getComputedStyle(p);
        if ((ps.overflowX === 'auto' || ps.overflowX === 'scroll') && p.scrollWidth > p.clientWidth + 1) {
          scrollable = true;
          break;
        }
        p = p.parentElement;
      }
      if (!scrollable) {
        offscreen.push((el.id || el.textContent || el.tagName).trim().slice(0, 40));
      }
    }
  }
  for (const bar of document.querySelectorAll('header, .reader-bar, .np-card-top, .queue-head')) {
    const s = window.getComputedStyle(bar);
    if (s.display === 'none' || s.visibility === 'hidden') continue;
    const r = bar.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (bar.scrollWidth > bar.clientWidth + 2) {
      clipped.push(bar.id || bar.className);
    }
  }
  return { docOverflow: Math.round(docOverflow), offscreen, clipped };
}"""


def _write_cbz(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(1, 5):
            zf.writestr(f"{i:02d}.png", _TINY_PNG)
        zf.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Title>Starlight Pilot</Title><Series>Star Manga</Series>"
            "<Number>1</Number><Manga>Yes</Manga></ComicInfo>",
        )


def _write_epub(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Orbit Zero</dc:title><dc:creator>Ada</dc:creator></metadata>'
            '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>',
        )
        zf.writestr("OEBPS/ch1.xhtml", "<html><body><h1>One</h1><p>Orbit text.</p></body></html>")
        zf.writestr("OEBPS/ch2.xhtml", "<html><body><h1>Two</h1><p>Next chapter.</p></body></html>")


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class MobileViewportAuditTests(unittest.TestCase):
    """Ensure every screen and reader toolbar fits cleanly on 360px and 390px phones."""

    def test_no_overflow_offscreen_or_clipped_headers_on_phone(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            movies = root / "movies"
            music = root / "music"
            books = root / "books"
            movies.mkdir()
            music.mkdir()
            books.mkdir()
            (movies / "Sample.Film.2024.mp4").write_bytes(b"\x00" * 512)
            (music / "Artist - Track One.flac").write_bytes(b"fLaC" + b"\x00" * 512)
            _write_cbz(books / "Star Manga" / "Star Manga Ch 1.cbz")
            _write_epub(books / "SciFi" / "Orbit Zero.epub")
            (root / "static").symlink_to(ROOT / "static")

            cfg = Config(
                app_dir=root,
                port=0,
                host="127.0.0.1",
                media_dirs=[
                    MediaDir(path=str(movies), content_type="movies"),
                    MediaDir(path=str(music), content_type="music"),
                    MediaDir(path=str(books), content_type="books"),
                ],
                require_viewer_login=True,
            )
            cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(cfg)
            app.tools.ffmpeg = None
            app.credentials = auth.Credentials(
                username="admin",
                password_hash=auth.hash_password("AdminPass123!", iterations=1000),
            )
            app.progress.create_user(
                "alice", auth.hash_password("AlicePass123!", iterations=1000), role="admin",
            )
            app.library.scan(force=True)
            app.music.scan()
            app.books.scan()
            httpd = create_server(app)
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch()
                    for vp in ({"width": 360, "height": 740}, {"width": 390, "height": 844}):
                        ctx = browser.new_context(viewport=vp, is_mobile=True, has_touch=True)
                        page = ctx.new_page()
                        tag = f"{vp['width']}x{vp['height']}"

                        page.goto(base + "/", wait_until="networkidle")
                        res = page.evaluate(_AUDIT_JS)
                        self.assertEqual(res["docOverflow"], 0, f"{tag} signin overflow: {res}")
                        self.assertEqual(res["offscreen"], [], f"{tag} signin offscreen: {res}")

                        page.fill("#auth-username", "alice")
                        page.fill("#auth-password", "AlicePass123!")
                        page.click('#auth-login-form button[type="submit"]')
                        page.wait_for_selector("#auth-gate", state="hidden", timeout=10000)
                        page.wait_for_selector("#topbar", state="visible", timeout=10000)
                        page.evaluate(
                            """async () => {
                                await fetch('/api/admin/login', {
                                    method: 'POST',
                                    headers: {'Content-Type': 'application/json'},
                                    body: JSON.stringify({username: 'admin', password: 'AdminPass123!'})
                                });
                            }"""
                        )

                        for route in ("/", "/music", "/books", "/extensions", "/user", "/admin"):
                            if route != "/":
                                page.goto(base + route, wait_until="load")
                            page.wait_for_load_state("domcontentloaded")
                            page.wait_for_timeout(350)
                            res = page.evaluate(_AUDIT_JS)
                            self.assertLessEqual(res["docOverflow"], 0, f"{tag} {route} overflow: {res}")
                            self.assertEqual(res["offscreen"], [], f"{tag} {route} offscreen: {res}")
                            self.assertEqual(res["clipped"], [], f"{tag} {route} clipped: {res}")

                        # Check Books CBZ double-page reader + drawer & EPUB reader
                        page.goto(base + "/books", wait_until="load")
                        page.locator(".book-card", has_text="Starlight Pilot").first.wait_for(timeout=5000)
                        page.locator(".book-card", has_text="Starlight Pilot").first.click()
                        page.wait_for_selector("#reader:not([hidden])", timeout=5000)
                        page.select_option("#reader-mode", "double")
                        page.wait_for_timeout(150)
                        res = page.evaluate(_AUDIT_JS)
                        self.assertLessEqual(res["docOverflow"], 0, f"{tag} cbz double overflow: {res}")
                        self.assertEqual(res["offscreen"], [], f"{tag} cbz double offscreen: {res}")
                        self.assertEqual(res["clipped"], [], f"{tag} cbz double clipped: {res}")
                        page.click("#reader-drawer-btn")
                        page.wait_for_selector("#reader-drawer:not([hidden])", timeout=5000)
                        page.click("#reader-close")
                        ctx.close()
                    browser.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
