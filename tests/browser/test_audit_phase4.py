"""Browser regression tests for Phase 4 audit fixes (U1, U3, U4, U5, U6)."""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright

from litejelly.config import load_config
from litejelly.web import Application, create_server

for name in ("litejelly", "litejelly.web", "litejelly.streaming", "litejelly.library"):
    logging.getLogger(name).setLevel(logging.CRITICAL)


class Phase4BrowserAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception as exc:
            cls.playwright.stop()
            raise unittest.SkipTest(f"Playwright Chromium unavailable: {exc}")

        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(cls._tmp.name)
        media = root / "media"
        media.mkdir()
        for idx in range(1, 136):
            (media / f"Sample Movie {idx:03d} (2020).mp4").write_bytes(b"x" * 2048)
        (root / "config.json").write_text(json.dumps({
            "port": 0, "host": "127.0.0.1", "media_dirs": [str(media)],
        }), encoding="utf-8")
        config, _ = load_config(root)
        import subprocess
        config.cache_dir.mkdir(parents=True, exist_ok=True)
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

    def test_u1_chunked_grid_rendering_and_scroll_load(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 720})
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/")
        page.wait_for_selector(".rail-card, #video-grid .card")
        # Open the Films/Movies grid view (either top-bar nav pill or category chip).
        btn = page.locator("[data-category='movies']:visible").first
        btn.click()
        page.wait_for_selector("#video-grid", state="visible")
        page.wait_for_function("""() => {
            const s = document.querySelector('#video-grid .grid-sentinel');
            return document.querySelectorAll('#video-grid .card').length === 60
                && !!s && s.getBoundingClientRect().top > 0;
        }""")

        initial = page.evaluate("""() => ({
            cards: document.querySelectorAll('#video-grid .card').length,
            hasSentinel: !!document.querySelector('#video-grid .grid-sentinel')
        })""")
        self.assertEqual(initial["cards"], 60)
        self.assertTrue(initial["hasSentinel"])

        page.evaluate("() => document.querySelector('#video-grid .grid-sentinel').scrollIntoView({ behavior: 'instant', block: 'end' })")
        page.wait_for_function("() => document.querySelectorAll('#video-grid .card').length > 60")

        after_one = page.evaluate("() => document.querySelectorAll('#video-grid .card').length")
        self.assertEqual(after_one, 120)

        page.evaluate("() => document.querySelector('#video-grid .grid-sentinel').scrollIntoView({ behavior: 'instant', block: 'end' })")
        page.wait_for_function("() => document.querySelectorAll('#video-grid .card').length === 135")
        self.assertIsNone(page.locator("#video-grid .grid-sentinel").element_handle()
                          if page.locator("#video-grid .grid-sentinel").count() else None)

    def test_u3_u4_u5_u6_headings_sr_only_alignment_and_empty_svg(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 720})
        self.addCleanup(context.close)
        page = context.new_page()

        for path in ("/", "/admin", "/user"):
            page.goto(f"http://127.0.0.1:{self.port}{path}")
            page.wait_for_load_state("domcontentloaded")
            info = page.evaluate("""() => {
                const h1s = Array.from(document.querySelectorAll('h1'));
                return {
                    count: h1s.length,
                    widths: h1s.map(el => getComputedStyle(el).width),
                    isSrOnly: h1s.map(el => el.classList.contains('sr-only')),
                };
            }""")
            self.assertEqual(info["count"], 1, f"{path} should have exactly one <h1>")
            if path in ("/admin", "/user"):
                self.assertTrue(info["isSrOnly"][0], f"{path} h1 should be sr-only")
                self.assertEqual(info["widths"][0], "1px", f"{path} sr-only h1 must be visually hidden")

        page.goto(f"http://127.0.0.1:{self.port}/")
        page.wait_for_selector("#video-grid", state="attached")
        layout = page.evaluate("""() => {
            const gridStyle = getComputedStyle(document.querySelector('#video-grid'));
            const rail = document.querySelector('.rail');
            const skelHero = document.querySelector('.skeleton-hero');
            const emptySvg = document.querySelector('#empty-state .empty-icon svg');
            const emptyHint = document.querySelector('#empty-state .hint');
            return {
                gridAlign: gridStyle.alignItems,
                railAlign: rail ? getComputedStyle(rail).alignItems : 'none',
                skelHeroMinH: skelHero ? getComputedStyle(skelHero).minHeight : '',
                hasEmptySvg: !!emptySvg,
                emptyHintMb: emptyHint ? parseFloat(getComputedStyle(emptyHint).marginBottom) : 0,
            };
        }""")
        self.assertEqual(layout["gridAlign"], "start")
        if layout["railAlign"] != "none":
            self.assertEqual(layout["railAlign"], "flex-start")
        self.assertEqual(layout["skelHeroMinH"], "380px")
        self.assertTrue(layout["hasEmptySvg"])
        self.assertGreaterEqual(layout["emptyHintMb"], 12.0)


if __name__ == "__main__":
    unittest.main()
