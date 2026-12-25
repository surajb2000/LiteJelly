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
        (album / "01 - Horizon.lrc").write_text("[00:00.00]Rise above the skyline\n", encoding="utf-8")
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

        expect(page.locator("#tracks-list")).to_be_visible()
        expect(page.locator("#music-rescan-btn")).to_be_visible()
        header_h = page.locator("#topbar").evaluate("el => Math.round(el.getBoundingClientRect().height)")
        self.assertEqual(header_h, 72)
        body_font = page.evaluate("getComputedStyle(document.body).fontFamily")
        self.assertIn("Inter", body_font)
        overflow_desktop = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_desktop, 0)

        # Default view is Songs sorted A-Z: Horizon comes before Neon.
        song_names = page.locator("#tracks-list .track-name").all_text_contents()
        self.assertEqual(song_names, ["Horizon", "Neon"])

        # Albums tab still groups tracks properly.
        page.click("#tab-albums")
        expect(page.locator("#albums-grid")).to_contain_text("Midnight Drive")
        page.locator("#albums-grid .music-card").first.click()
        expect(page.locator("#detail-title")).to_have_text("Midnight Drive")
        # The fixture MP3 is not playable, and its late error and pause events would
        # undo the ones dispatched below. A request that never answers raises neither.
        page.route("**/media/music?*", lambda route: None)
        page.locator("#detail-tracks .track-row").first.click()
        expect(page.locator("#mini-player")).to_be_visible()
        expect(page.locator("#mp-title")).to_have_text("Horizon")
        # Duration never renders Infinity or NaN even with dummy audio bytes.
        self.assertNotIn("Infinity", page.locator("#mp-duration").text_content() or "")
        self.assertNotIn("NaN", page.locator("#mp-duration").text_content() or "")

        # Verify play/pause SVG icons actually toggle via HTML hidden attribute
        # (SVGElement does not implement HTMLElement.hidden).
        page.evaluate("() => document.getElementById('music-audio').dispatchEvent(new Event('play'))")
        expect(page.locator("#mp-icon-play")).to_be_hidden()
        expect(page.locator("#mp-icon-pause")).to_be_visible()
        expect(page.locator("#mp-play")).to_have_attribute("aria-label", "Pause")
        page.evaluate("() => document.getElementById('music-audio').dispatchEvent(new Event('pause'))")
        expect(page.locator("#mp-icon-play")).to_be_visible()
        expect(page.locator("#mp-icon-pause")).to_be_hidden()
        expect(page.locator("#mp-play")).to_have_attribute("aria-label", "Play")

        # Open YouTube Music-style full-screen Now Playing overlay & switch Up next / Lyrics tabs.
        page.click("#mp-expand-btn")
        expect(page.locator("#np-overlay")).to_be_visible()
        expect(page.locator("#np-title")).to_have_text("Horizon")
        expect(page.locator("#np-queue-list")).to_contain_text("Neon")
        page.evaluate("() => document.getElementById('music-audio').dispatchEvent(new Event('play'))")
        expect(page.locator("#np-icon-play")).to_be_hidden()
        expect(page.locator("#np-icon-pause")).to_be_visible()
        page.evaluate("() => document.getElementById('music-audio').dispatchEvent(new Event('pause'))")
        expect(page.locator("#np-icon-play")).to_be_visible()
        expect(page.locator("#np-icon-pause")).to_be_hidden()
        page.click("#np-tab-lyrics")
        expect(page.locator("#np-lyrics-body")).to_contain_text("Rise above the skyline")
        expect(page.locator("#np-lyrics-body button.lyric-line.is-seekable")).to_have_count(1)
        page.click("#np-close")
        expect(page.locator("#np-overlay")).to_be_hidden()

        # Drawer controls still work.
        page.click("#mp-queue-btn")
        expect(page.locator("#queue-drawer")).to_be_visible()
        expect(page.locator("#queue-list")).to_contain_text("Neon")
        page.click("#queue-close")

        page.click("#mp-lyrics-btn")
        expect(page.locator("#lyrics-drawer")).to_be_visible()
        expect(page.locator("#lyrics-body")).to_contain_text("Rise above the skyline")
        page.click("#lyrics-close")

        # Create playlist, test Play next + add Horizon via + picker, verify in Playlists tab.
        page.click("#tab-playlists")
        page.fill("#playlist-new-name", "Chill Mix")
        page.click("#playlist-create-btn")
        expect(page.locator("#playlists-grid")).to_contain_text("Chill Mix")
        page.click("#tab-tracks")
        page.locator("#tracks-list .track-next-btn").nth(1).click()
        expect(page.locator("#music-toast")).to_contain_text("Playing next: Neon")
        page.locator("#tracks-list .track-row-wrap").first.get_by_role("button", name="Add to playlist").click()
        expect(page.locator("#pl-picker")).to_be_visible()
        page.locator("#pl-picker-list .track-row").first.click()
        expect(page.locator("#pl-picker")).to_be_hidden()
        page.click("#tab-playlists")
        page.locator("#playlists-grid .music-card").first.click()
        expect(page.locator("#pl-detail-title")).to_have_text("Chill Mix")
        expect(page.locator("#pl-detail-tracks")).to_contain_text("Horizon")

        page.set_viewport_size({"width": 375, "height": 812})
        overflow_phone = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_phone, 0)
        page.click("#mp-open-full")
        expect(page.locator("#np-overlay")).to_be_visible()
        overflow_np_phone = page.locator("#np-overlay").evaluate("el => el.scrollWidth - el.clientWidth")
        self.assertLessEqual(overflow_np_phone, 0)

        # Reloading /music restores the last track paused without auto-loading audio.src or autoplaying.
        page.wait_for_timeout(800)
        page.reload()
        expect(page.locator("#mini-player")).to_be_visible()
        expect(page.locator("#mp-title")).to_have_text("Horizon")
        audio_info = page.evaluate("() => { const a = document.getElementById('music-audio'); return { src: a.getAttribute('src') || '', paused: a.paused }; }")
        self.assertEqual(audio_info["src"], "")
        self.assertTrue(audio_info["paused"])
        ctx.close()


if __name__ == "__main__":
    unittest.main()
