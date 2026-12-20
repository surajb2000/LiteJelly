"""Playwright E2E test for LiteJelly /music UI and responsive layout."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from playwright.sync_api import expect, sync_playwright

from litejelly.auth import hash_password
from litejelly.config import Config, MediaDir
from litejelly.web import Application, create_server

ROOT = Path(__file__).resolve().parents[2]


class MusicBrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        album = root / "music" / "Synth" / "Midnight Drive"
        album.mkdir(parents=True)
        (album / "01 - Horizon.mp3").write_bytes(b"ID3" + b"\x00" * 1024)
        (album / "02 - Neon.mp3").write_bytes(b"ID3" + b"\x00" * 1024)
        (root / "static").symlink_to(ROOT / "static")

        cfg = Config(
            app_dir=root,
            port=0,
            host="127.0.0.1",
            media_dirs=[MediaDir(path=str(root / "music"), content_type="music")],
            require_viewer_login=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.music.scan()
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

    def test_music_hub_album_detail_queue_and_mobile_layout(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.goto(f"{self.base_url}/")
        page.fill("#auth-username", "alice")
        page.fill("#auth-password", "PassAlice1!")
        page.click("#auth-submit")
        expect(page.locator("#nav-music")).to_be_visible()
        page.click("#nav-music")
        page.wait_for_url("**/music**")

        expect(page.locator("#albums-grid")).to_contain_text("Midnight Drive")
        overflow_desktop = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_desktop, 0)

        page.locator("#albums-grid .music-card").first.click()
        expect(page.locator("#detail-title")).to_have_text("Midnight Drive")
        page.locator("#detail-tracks .track-row").first.click()
        expect(page.locator("#mini-player")).to_be_visible()
        expect(page.locator("#mp-title")).to_have_text("Horizon")

        page.click("#mp-queue-btn")
        expect(page.locator("#queue-drawer")).to_be_visible()
        expect(page.locator("#queue-list")).to_contain_text("Neon")
        page.click("#queue-close")

        page.set_viewport_size({"width": 375, "height": 812})
        overflow_phone = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_phone, 0)
        ctx.close()


if __name__ == "__main__":
    unittest.main()
