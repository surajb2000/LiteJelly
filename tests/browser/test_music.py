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

        # Default Listen Now view shows capped Quick tracks sorted A-Z, and Songs tab has the full list.
        song_names = page.locator("#tracks-list .track-name").all_text_contents()
        self.assertEqual(song_names, ["Horizon", "Neon"])
        page.click("#tab-songs")
        expect(page.locator("#songs-list")).to_be_visible()
        self.assertEqual(page.locator("#songs-list .track-name").all_text_contents(), ["Horizon", "Neon"])
        page.click("#tab-tracks")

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

        # Compact bottom bar omits removed controls; progress bar stays flush inside its border.
        self.assertEqual(page.locator("#mp-lyrics-btn, #mp-queue-btn, #mp-expand-btn").count(), 0)
        mp_box = page.locator("#mini-player").bounding_box()
        prog_box = page.locator(".mp-top-progress").bounding_box()
        self.assertGreaterEqual(prog_box["x"], mp_box["x"])
        self.assertGreaterEqual(prog_box["y"], mp_box["y"])
        self.assertLessEqual(prog_box["x"] + prog_box["width"], mp_box["x"] + mp_box["width"] + 0.5)

        # Hovering the mini-player mute icon and moving smoothly up across the top seek
        # bar must keep the vertical volume popover open and allow changing volume.
        mute_box = page.locator("#mp-mute").bounding_box()
        page.mouse.move(mute_box["x"] + mute_box["width"] / 2, mute_box["y"] + mute_box["height"] / 2)
        expect(page.locator(".mp-vol-pop")).to_be_visible()
        vol_slider = page.locator("#mp-volume")
        slider_box = vol_slider.bounding_box()
        # Step through the gap above the mute button and across the top seek strip.
        page.mouse.move(
            slider_box["x"] + slider_box["width"] / 2,
            slider_box["y"] + slider_box["height"] / 2,
            steps=12,
        )
        expect(page.locator(".mp-vol-pop")).to_be_visible()
        page.mouse.click(slider_box["x"] + slider_box["width"] / 2, slider_box["y"] + slider_box["height"] * 0.65)
        self.assertLess(float(vol_slider.input_value()), 0.8)
        expect(page.locator("#np-overlay")).to_be_hidden()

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

        # Clicking open space on the bottom mini-player opens full-screen Now Playing.
        page.locator(".mp-bar-inner").click(position={"x": mp_box["width"] * 0.25, "y": 24})
        expect(page.locator("#np-overlay")).to_be_visible()
        expect(page.locator("#np-title")).to_have_text("Horizon")
        # Both Synced Lyrics and Up Next are visible with no download button or pill toggle.
        self.assertEqual(page.locator("#np-download, #np-tab-queue, #np-tab-lyrics").count(), 0)
        expect(page.locator("#np-queue-list")).to_contain_text("Neon")
        # Queue rows use grab handles instead of numbers and support drag/keyboard reordering.
        self.assertEqual(page.locator("#np-queue-list .queue-drag-handle").count(), 2)
        self.assertEqual(page.locator("#np-queue-list .queue-row-wrap .track-name").all_text_contents(), ["Horizon", "Neon"])
        page.locator("#np-queue-list .queue-drag-handle").nth(1).focus()
        page.keyboard.press("ArrowUp")
        self.assertEqual(page.locator("#np-queue-list .queue-row-wrap .track-name").all_text_contents(), ["Neon", "Horizon"])
        expect(page.locator("#np-queue-list .queue-row-wrap.is-playing .track-name")).to_have_text("Horizon")
        # Drag back down via pointer events on the grab handle once overlay entrance settles.
        page.wait_for_timeout(350)
        h0 = page.locator("#np-queue-list .queue-drag-handle").nth(0).bounding_box()
        r1 = page.locator("#np-queue-list .queue-row-wrap").nth(1).bounding_box()
        page.mouse.move(h0["x"] + h0["width"] / 2, h0["y"] + h0["height"] / 2)
        page.mouse.down()
        page.mouse.move(h0["x"] + h0["width"] / 2, r1["y"] + r1["height"] - 4, steps=6)
        page.mouse.up()
        expect(page.locator("#np-queue-list .queue-row-wrap .track-name").first).to_have_text("Horizon")
        self.assertEqual(page.locator("#np-queue-list .queue-row-wrap .track-name").all_text_contents(), ["Horizon", "Neon"])
        expect(page.locator("#np-queue-list .queue-row-wrap.is-playing .track-name")).to_have_text("Horizon")
        expect(page.locator("#np-lyrics-body")).to_contain_text("Rise above the skyline")
        expect(page.locator("#np-lyrics-body button.lyric-line.is-seekable")).to_have_count(1)
        # Active synced lyric highlights immediately in Now Playing (no hidden tab gate).
        expect(page.locator("#np-lyrics-body .lyric-line.is-active")).to_contain_text("Rise above the skyline")
        # Full-screen keyboard controls work even when a button has focus: Volume ±5%, Mute, Seek ±10s.
        page.locator("#np-play").focus()
        start_vol = float(page.locator("#np-volume").input_value())
        page.keyboard.press("ArrowDown")
        self.assertAlmostEqual(float(page.locator("#np-volume").input_value()), max(0.0, round(start_vol - 0.05, 2)), places=2)
        page.keyboard.press("ArrowUp")
        self.assertAlmostEqual(float(page.locator("#np-volume").input_value()), start_vol, places=2)
        page.keyboard.press("ArrowRight")
        expect(page.locator("#music-toast")).to_contain_text("+10s")
        page.keyboard.press("ArrowLeft")
        expect(page.locator("#music-toast")).to_contain_text("-10s")
        page.keyboard.press("m")
        expect(page.locator("#np-mute")).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("m")
        expect(page.locator("#np-mute")).to_have_attribute("aria-pressed", "false")
        page.evaluate("() => document.getElementById('music-audio').dispatchEvent(new Event('play'))")
        expect(page.locator("#np-icon-play")).to_be_hidden()
        expect(page.locator("#np-icon-pause")).to_be_visible()
        page.evaluate("() => document.getElementById('music-audio').dispatchEvent(new Event('pause'))")
        expect(page.locator("#np-icon-play")).to_be_visible()
        expect(page.locator("#np-icon-pause")).to_be_hidden()

        # Verify Now Playing stage fits cleanly on a 1280x720 laptop screen without clipping volume.
        page.set_viewport_size({"width": 1280, "height": 720})
        page.wait_for_timeout(120)
        ov_box = page.locator("#np-overlay").bounding_box()
        vol_box = page.locator("#np-volume").bounding_box()
        self.assertLessEqual(vol_box["y"] + vol_box["height"], ov_box["y"] + ov_box["height"])
        page.set_viewport_size({"width": 1280, "height": 900})

        # Audio settings popover toggles from the tune button and updates segmented chips cleanly.
        page.click("#np-settings-btn")
        expect(page.locator("#np-settings-pop")).to_be_visible()
        page.click("#np-crossfade-group button[data-cf='4']")
        expect(page.locator("#np-crossfade-group button[data-cf='4']")).to_have_attribute("aria-checked", "true")
        page.click("#np-replaygain-group button[data-rg='album']")
        expect(page.locator("#np-replaygain-group button[data-rg='album']")).to_have_attribute("aria-checked", "true")
        page.click("#np-viz-toggle")
        expect(page.locator("#np-viz-toggle")).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#np-settings-pop")).to_be_visible()
        page.click("#np-settings-btn")
        expect(page.locator("#np-settings-pop")).to_be_hidden()

        page.click("#np-close")
        expect(page.locator("#np-overlay")).to_be_hidden()

        # Create playlist, test Play next + add Horizon via picker, verify in Playlists tab.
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
        v_overflow_np_phone = page.locator("#np-overlay").evaluate("el => el.scrollHeight - el.clientHeight")
        self.assertLessEqual(overflow_np_phone, 0)
        self.assertLessEqual(v_overflow_np_phone, 0)
        expect(page.locator("#np-mob-lyrics")).to_be_visible()
        expect(page.locator("#np-mob-queue")).to_be_visible()
        page.click("#np-mob-lyrics")
        expect(page.locator("#np-lyrics-panel")).to_be_visible()
        expect(page.locator("#np-queue-panel")).to_be_hidden()
        expect(page.locator(".np-stage-card")).to_be_hidden()
        page.click("#np-mob-queue")
        expect(page.locator("#np-queue-panel")).to_be_visible()
        expect(page.locator("#np-lyrics-panel")).to_be_hidden()
        expect(page.locator(".np-stage-card")).to_be_hidden()
        page.locator("#np-queue-panel [data-np-back]").click()
        expect(page.locator(".np-stage-card")).to_be_visible()
        expect(page.locator("#np-queue-panel")).to_be_hidden()

        # Reloading /music restores the full queue order paused without auto-loading audio.src or autoplaying.
        page.wait_for_timeout(800)
        page.reload()
        expect(page.locator("#mini-player")).to_be_visible()
        expect(page.locator("#mp-title")).to_have_text("Horizon")
        audio_info = page.evaluate("() => { const a = document.getElementById('music-audio'); return { src: a.getAttribute('src') || '', paused: a.paused }; }")
        self.assertEqual(audio_info["src"], "")
        self.assertTrue(audio_info["paused"])
        page.click("#mp-open-full")
        expect(page.locator("#np-overlay")).to_be_visible()
        reloaded_queue = page.locator("#np-queue-list .queue-row-wrap .track-name").all_text_contents()
        self.assertGreaterEqual(len(reloaded_queue), 2)
        self.assertIn("Horizon", reloaded_queue)
        self.assertIn("Neon", reloaded_queue)
        ctx.close()


if __name__ == "__main__":
    unittest.main()
