"""Real Chrome, real FFmpeg: a stream the server keeps cutting must not freeze playback.

Audio boost forces the FFmpeg pipe and the buffered (MediaSource) player. The player stops
reading once it has buffered ahead, and before the fix the server dropped the idle pipe after
15 s; the player then reconnected once and froze on the second cut.

Needs the repository's ffmpeg.exe (or one on PATH) and an installed Chrome; skips otherwise.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright

from litejelly.config import load_config
from litejelly.web import Application, create_server

for name in ("litejelly", "litejelly.web", "litejelly.streaming", "litejelly.library"):
    logging.getLogger(name).setLevel(logging.CRITICAL)

CLIP_SECONDS = 120
# Far more data than socket buffers can hold once the player stops reading.
CLIP_ARGS = ["-t", str(CLIP_SECONDS), "-c:v", "libx264", "-preset", "ultrafast", "-g", "20",
             "-pix_fmt", "yuv420p", "-b:v", "3000k", "-minrate", "3000k", "-maxrate", "3000k",
             "-bufsize", "3000k", "-x264-params", "nal-hrd=cbr", "-c:a", "aac", "-b:a", "64k",
             "-movflags", "+faststart"]
# The player idles after buffering 90 s ahead and resumes at 30 s; shrunk so a short clip cycles.
# STREAM_WRITE_TIMEOUT is scaled 15 s -> 1 s below, so RECONNECT_QUICK_MS scales proportionally.
THRESHOLDS = (("const MSE_AHEAD_MAX = 90;", "const MSE_AHEAD_MAX = 20;"),
              ("const MSE_AHEAD_RESUME = 30;", "const MSE_AHEAD_RESUME = 8;"),
              ("const RECONNECT_QUICK_MS = 5000;", "const RECONNECT_QUICK_MS = 350;"))
SAMPLE = """() => {
  const v = document.querySelector('#video-player');
  return { t: v.currentTime, paused: v.paused };
}"""


def find_ffmpeg() -> str | None:
    chosen = os.environ.get("LITEJELLY_TEST_FFMPEG")
    if chosen and Path(chosen).is_file():
        return chosen
    local = ROOT / "ffmpeg.exe"
    return str(local) if local.is_file() else shutil.which("ffmpeg")


class StreamRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise unittest.SkipTest("FFmpeg is not available")
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(
                channel="chrome", headless=True,
                args=["--autoplay-policy=no-user-gesture-required"])
        except Exception as exc:
            cls.playwright.stop()
            raise unittest.SkipTest(f"Installed Chrome is not available: {exc}")

        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(cls._tmp.name)
        media = root / "media"
        media.mkdir()
        subprocess.run([ffmpeg, "-v", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                        *CLIP_ARGS, str(media / "Recovery Clip.mp4")], check=True, timeout=180)
        (root / "config.json").write_text(json.dumps({
            "port": 0, "host": "127.0.0.1", "media_dirs": [str(media)],
            "stream_buffer_mb": 1, "hls_enabled": False,
            "ffmpeg_path": ffmpeg,
            "ffprobe_path": str(Path(ffmpeg).with_name("ffprobe.exe")) if Path(ffmpeg).name == "ffmpeg.exe"
            else "",
        }), encoding="utf-8")
        config, _ = load_config(root)
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        # A junction, not a copy, so the test always serves the client under test.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "static"), str(ROOT / "static")],
                       check=True, capture_output=True) if sys.platform == "win32" \
            else (root / "static").symlink_to(ROOT / "static", target_is_directory=True)
        cls.app = Application(config)
        cls.app.library.scan(force=True)
        cls.httpd = create_server(cls.app)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.shutdown()
        cls.browser.close()
        cls.playwright.stop()
        cls._tmp.cleanup()

    def test_playback_continues_while_the_server_keeps_cutting_the_stream(self):
        context = self.browser.new_context(viewport={"width": 960, "height": 600}, bypass_csp=True)
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('litejelly_audio_level', 'boost');")
        page = context.new_page()
        page.set_default_timeout(30000)
        streams = []
        errors = []
        page.on("request", lambda r: streams.append(r.url) if "/media/transcode" in r.url else None)
        page.on("pageerror", lambda e: errors.append(str(e)))

        def shrink_thresholds(route):
            source = route.fetch().text()
            for before, after in THRESHOLDS:
                self.assertEqual(source.count(before), 1, f"transport.js no longer contains {before!r}")
                source = source.replace(before, after)
            route.fulfill(body=source, content_type="application/javascript")

        page.route("**/static/transport.js", shrink_thresholds)
        # The old 15 s request timeout, scaled down: a paused reader is cut after one second.
        with mock.patch("litejelly.streaming.STREAM_WRITE_TIMEOUT", 1.0):
            page.goto(f"http://127.0.0.1:{self.port}/")
            page.locator("#hero-play").click()
            page.wait_for_function("document.querySelector('#video-player').readyState >= 2")
            # Faster than real time so the run is short, but slower than the download, so the
            # player reaches its buffering limit and stops reading.
            page.evaluate("document.querySelector('#video-player').playbackRate = 4")

            deadline = time.time() + 90
            last, moved_at = -1.0, time.time()
            frozen = None
            reached = 0.0
            while time.time() < deadline:
                sample = page.evaluate(SAMPLE)
                reached = max(reached, sample["t"])
                if reached >= CLIP_SECONDS - 12:
                    break
                if sample["paused"] or abs(sample["t"] - last) > 0.05:
                    last, moved_at = sample["t"], time.time()
                elif time.time() - moved_at > 12:
                    frozen = sample["t"]
                    break
                page.wait_for_timeout(250)

        self.assertEqual(errors, [])
        self.assertIsNone(frozen, f"playback froze at {frozen}s after {len(streams)} stream requests")
        self.assertGreaterEqual(reached, CLIP_SECONDS - 12, "playback never reached the end of the clip")
        self.assertGreaterEqual(len(streams), 3, "the server never cut the stream, so nothing was tested")

    def test_stats_show_measured_fmp4_and_paused_stream_does_not_churn(self):
        context = self.browser.new_context(viewport={"width": 960, "height": 600}, bypass_csp=True)
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('litejelly_audio_level', 'boost');")
        page = context.new_page()
        page.set_default_timeout(30000)
        streams = []
        errors = []
        page.on("request", lambda r: streams.append(r.url) if "/media/transcode" in r.url else None)
        page.on("pageerror", lambda e: errors.append(str(e)))

        def shrink_thresholds(route):
            source = route.fetch().text()
            for before, after in THRESHOLDS:
                source = source.replace(before, after)
            route.fulfill(body=source, content_type="application/javascript")

        page.route("**/static/transport.js", shrink_thresholds)
        with mock.patch("litejelly.streaming.STREAM_WRITE_TIMEOUT", 1.0):
            video_id = self.app.library.videos[0].id
            page.goto(f"http://127.0.0.1:{self.port}/?watch={video_id}")
            page.wait_for_function("document.querySelector('#video-player').currentTime >= 1.5")

            # Wait until MSE buffer is comfortably above MSE_AHEAD_RESUME before pausing.
            page.wait_for_function("""() => {
              const v = document.querySelector('#video-player');
              return v.buffered.length > 0 && (v.buffered.end(0) - v.currentTime) > 10;
            }""")
            page.evaluate("document.querySelector('#video-player').pause()")
            count_at_pause = len(streams)
            page.wait_for_timeout(2500)
            count_after_idle = len(streams)

            page.locator("#btn-options").click()
            page.locator("#btn-stats").click()
            page.wait_for_function(
                "() => !document.querySelector('#player-stats').classList.contains('hidden')")
            stats_rows = page.evaluate("""() => {
              const out = {};
              const dts = document.querySelectorAll('#stats-grid dt');
              const dds = document.querySelectorAll('#stats-grid dd');
              for (let i = 0; i < dts.length; i++) out[dts[i].textContent] = dds[i].textContent;
              return out;
            }""")

            page.evaluate("document.querySelector('#video-player').play()")
            page.wait_for_function("document.querySelector('#video-player').currentTime >= 3.0")

        self.assertEqual(errors, [])
        self.assertEqual(count_after_idle, count_at_pause,
                         "paused MSE with > MSE_AHEAD_RESUME buffered should not churn reconnects")
        self.assertIn("Video", stats_rows)
        self.assertIn("fMP4 v0", stats_rows["Video"])
        self.assertNotIn("seek ", stats_rows["Video"])
        self.assertIn("Audio", stats_rows)
        self.assertIn("fMP4 a0", stats_rows["Audio"])
        self.assertNotIn("seek ", stats_rows["Audio"])
        self.assertIn("Sync", stats_rows)
        self.assertIn("fMP4 V−A", stats_rows["Sync"])
        self.assertIn("MSE offset", stats_rows["Sync"])


if __name__ == "__main__":
    unittest.main()
