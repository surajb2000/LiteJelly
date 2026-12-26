"""T3 behavioral browser tests: capabilities.js, Hero Carousel, and real-FFmpeg HLS seek."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from litejelly.config import Config, MediaDir
from litejelly.web import Application, create_server

ROOT = Path(__file__).resolve().parents[2]


def _find_ffmpeg() -> str | None:
    local = ROOT / "ffmpeg.exe"
    return str(local) if local.is_file() else shutil.which("ffmpeg")


def _make_clip(ffmpeg: str, dest: Path, seconds: int = 24) -> None:
    subprocess.run(
        [
            ffmpeg, "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "24", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart",
            str(dest),
        ],
        stdin=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )


class T3BehavioralTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = _find_ffmpeg()
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(cls.tmp.name)
        movies = root / "movies"
        movies.mkdir(parents=True, exist_ok=True)
        for name in ("Alpha Horizon (2023).mp4", "Beta Drift (2024).mp4", "Gamma Pulse (2025).mp4"):
            if cls.ffmpeg:
                _make_clip(cls.ffmpeg, movies / name, seconds=20 if "Alpha" in name else 4)
            else:
                (movies / name).write_bytes(b"")
        (root / "static").symlink_to(ROOT / "static")
        cfg = Config(
            app_dir=root,
            port=0,
            host="127.0.0.1",
            media_dirs=[MediaDir(path=str(movies), content_type="movies")],
            require_viewer_login=False,
            hls_enabled=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        cls.app = Application(cfg)
        cls.app.library.scan(force=True)
        cls.httpd = create_server(cls.app)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.shutdown()
        cls.tmp.cleanup()

    def test_capabilities_probe_caches_in_session_storage(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 720})
        page = ctx.new_page()
        page.goto(f"{self.base_url}/")
        page.add_script_tag(url=f"{self.base_url}/static/capabilities.js")
        result = page.evaluate("""async () => {
            const first = await window.LiteJelly.capsReady;
            const stored = sessionStorage.getItem('litejelly_caps_v1');
            const second = window.LiteJelly.getCapsParam();
            return { first, stored, second };
        }""")
        valid = {"hevc", "h10", "hdr", "ac3", "eac3", "s51"}
        tokens = [t for t in result["first"].split(",") if t]
        self.assertTrue(all(t in valid for t in tokens), f"Unexpected tokens: {tokens}")
        self.assertEqual(result["first"], result["second"])
        self.assertEqual(result["stored"], result["first"] or "none")
        # Reloading should serve the stored sentinel without re-probing.
        page.reload()
        page.evaluate("sessionStorage.setItem('litejelly_caps_v1', 'hevc,ac3')")
        page.add_script_tag(url=f"{self.base_url}/static/capabilities.js")
        self.assertEqual(page.evaluate("window.LiteJelly.getCapsParam()"), "hevc,ac3")
        ctx.close()

    def test_hero_carousel_navigation_and_dot_jump(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 720})
        page = ctx.new_page()
        page.goto(f"{self.base_url}/")
        expect(page.locator("#hero-carousel-bar")).to_be_visible()
        expect(page.locator("#rails .card").first).to_be_visible()
        page.wait_for_timeout(450)
        dots = page.locator("#hero-dots .hero-dot")
        self.assertEqual(dots.count(), 3)

        def active_idx() -> int:
            for i in range(3):
                if dots.nth(i).get_attribute("aria-selected") == "true":
                    return i
            self.fail("No active hero dot found")

        s1 = active_idx()
        title_1 = page.locator("#hero-title").inner_text()

        page.click("#hero-next")
        expected_next = (s1 + 1) % 3
        expect(dots.nth(expected_next)).to_have_attribute("aria-selected", "true")
        title_2 = page.locator("#hero-title").inner_text()
        self.assertNotEqual(title_1, title_2)
        self.assertIn("is-active", dots.nth(expected_next).get_attribute("class") or "")

        target_idx = (expected_next + 1) % 3
        dots.nth(target_idx).click()
        expect(dots.nth(target_idx)).to_have_attribute("aria-selected", "true")
        self.assertIn("is-active", dots.nth(target_idx).get_attribute("class") or "")

        page.click("#hero-prev")
        expect(dots.nth(expected_next)).to_have_attribute("aria-selected", "true")
        ctx.close()

    def test_real_ffmpeg_hls_seek_and_release(self):
        if not self.ffmpeg:
            self.skipTest("FFmpeg is not available")
        vids = sorted(self.app.library.videos, key=lambda v: v.title)
        alpha = next(v for v in vids if "Alpha" in v.title)

        def fetch_bytes(path: str, method: str = "GET", data: bytes | None = None) -> tuple[int, bytes]:
            req = urllib.request.Request(f"{self.base_url}{path}", data=data, method=method)
            if method == "POST":
                req.add_header("Origin", self.base_url)
                req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read()

        def open_hls(seq: int, ss: float) -> dict:
            code, raw = fetch_bytes(f"/media/hls/session?id={alpha.id}&client=t3test&seq={seq}&ss={ss}")
            self.assertEqual(code, 200)
            payload = json.loads(raw.decode("utf-8"))
            self.assertTrue(payload.get("ok"))
            return payload

        def fetch_first_seg(playlist_url: str) -> bytes:
            p_code, p_bytes = fetch_bytes(playlist_url)
            self.assertEqual(p_code, 200)
            playlist = p_bytes.decode("utf-8")
            self.assertIn("#EXTM3U", playlist)
            base_dir = playlist_url.rsplit("/", 1)[0]
            seg_line = next(ln.strip() for ln in playlist.splitlines() if ln.strip() and not ln.startswith("#"))
            seg_url = seg_line if seg_line.startswith("/") else f"{base_dir}/{seg_line}"
            s_code, s_bytes = fetch_bytes(seg_url)
            self.assertEqual(s_code, 200)
            return s_bytes

        s1 = open_hls(seq=1, ss=0)
        seg1 = fetch_first_seg(s1["playlist_url"])
        self.assertGreater(len(seg1), 512)

        # Seek via seq=2 ss=10 (simulating player seek recovery) and verify a fresh HLS run & segment.
        s2 = open_hls(seq=2, ss=10)
        self.assertNotEqual(s1["run_id"], s2["run_id"])
        seg2 = fetch_first_seg(s2["playlist_url"])
        self.assertGreater(len(seg2), 512)

        rel_code, rel_body = fetch_bytes(
            "/api/hls/release",
            method="POST",
            data=json.dumps({"client": "t3test", "seq": 2}).encode("utf-8"),
        )
        self.assertEqual(rel_code, 200)
        self.assertTrue(json.loads(rel_body.decode("utf-8")).get("ok"))

    def test_pip_button_events_shortcut_and_exit_cleanup(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 720})
        page = ctx.new_page()
        page.goto(f"{self.base_url}/")
        page.add_script_tag(url=f"{self.base_url}/static/doc-pip.js")
        page.wait_for_selector("#player-pip-btn", state="attached")

        # 1. Verify fallback Video PiP toggles aria-pressed and activates browse mode (body.pip-active)
        res = page.evaluate("""() => {
            Object.defineProperty(window, 'documentPictureInPicture', { value: undefined, configurable: true });
            const v = document.getElementById('video-player');
            const btn = document.getElementById('player-pip-btn');
            const calls = { enter: 0, exit: 0 };
            let pipEl = null;
            Object.defineProperty(document, 'pictureInPictureEnabled', { value: true, configurable: true });
            Object.defineProperty(document, 'pictureInPictureElement', { get: () => pipEl, configurable: true });
            Object.defineProperty(v, 'readyState', { value: 4, configurable: true });
            v.requestPictureInPicture = () => {
                calls.enter += 1;
                pipEl = v;
                v.dispatchEvent(new Event('enterpictureinpicture'));
                return Promise.resolve({});
            };
            document.exitPictureInPicture = () => {
                calls.exit += 1;
                pipEl = null;
                v.dispatchEvent(new Event('leavepictureinpicture'));
                return Promise.resolve();
            };
            document.getElementById('player').classList.remove('hidden');
            btn.classList.remove('hidden');
            btn.click();
            const browseOn = document.body.classList.contains('pip-active') && !document.getElementById('library').classList.contains('hidden');
            const pressedOn = btn.getAttribute('aria-pressed');
            const labelOn = btn.getAttribute('aria-label');
            btn.click();
            const pressedOff = btn.getAttribute('aria-pressed');
            const browseOff = !document.body.classList.contains('pip-active');
            return { calls, pressedOn, labelOn, pressedOff, browseOn, browseOff };
        }""")
        self.assertEqual(res["calls"], {"enter": 1, "exit": 1})
        self.assertEqual(res["pressedOn"], "true")
        self.assertEqual(res["labelOn"], "Exit Picture-in-Picture")
        self.assertEqual(res["pressedOff"], "false")
        self.assertTrue(res["browseOn"])
        self.assertTrue(res["browseOff"])

        # 2. Verify Document PiP moves video + subtitle layers into the PiP window and restores them on close
        dp = page.evaluate("""async () => {
            const fakeDoc = document.implementation.createHTMLDocument('PiP');
            const fakeWin = {
                document: fakeDoc,
                closed: false,
                listeners: {},
                addEventListener(ev, fn) { this.listeners[ev] = fn; },
                close() { this.closed = true; if (this.listeners.pagehide) this.listeners.pagehide(); }
            };
            Object.defineProperty(window, 'documentPictureInPicture', { value: { requestWindow: () => Promise.resolve(fakeWin) }, configurable: true });
            const player = document.getElementById('player');
            const v = document.getElementById('video-player');
            const subL = document.getElementById('subtitle-layer');
            const subS = document.getElementById('subtitle-stage');
            await window.LiteJelly.docPip.open({ video: v, player, subtitleLayer: subL, subtitleStage: subS });
            const movedAll = fakeDoc.body.contains(v) && fakeDoc.body.contains(subL) && fakeDoc.body.contains(subS);
            window.LiteJelly.docPip.close(player);
            const restoredAll = player.contains(v) && player.contains(subL) && player.contains(subS);
            return { movedAll, restoredAll };
        }""")
        self.assertTrue(dp["movedAll"])
        self.assertTrue(dp["restoredAll"])
        ctx.close()


if __name__ == "__main__":
    unittest.main()
