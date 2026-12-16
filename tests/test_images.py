"""Unit and HTTP tests for optional Pillow server-side image optimization."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import litejelly.images as image_mod
from litejelly.config import load_config
from litejelly.images import ImageService, PILLOW_AVAILABLE, normalize_width
from litejelly.web import Application, create_server


class ImageServiceUnitTests(unittest.TestCase):
    def test_normalize_width_buckets_and_invalid_inputs(self):
        self.assertIsNone(normalize_width(None))
        self.assertIsNone(normalize_width(""))
        self.assertIsNone(normalize_width("abc"))
        self.assertIsNone(normalize_width(0))
        self.assertIsNone(normalize_width(-50))
        self.assertEqual(normalize_width("100"), 160)
        self.assertEqual(normalize_width("160"), 160)
        self.assertEqual(normalize_width("240"), 320)
        self.assertEqual(normalize_width("480"), 480)
        self.assertEqual(normalize_width("800"), 960)
        self.assertEqual(normalize_width("4000"), 1280)

    def test_fallback_returns_none_when_pillow_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            src = Path(tmp) / "poster.png"
            src.write_bytes(b"fake-image-bytes")
            svc = ImageService(cache_dir)
            with mock.patch.object(image_mod, "PILLOW_AVAILABLE", False):
                self.assertIsNone(svc.resize_for(src, 320))

    @unittest.skipUnless(PILLOW_AVAILABLE, "Pillow not installed in this Python interpreter")
    def test_pillow_resizes_and_caches_webp_and_clears(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            src = Path(tmp) / "poster.png"
            # High-res transparent PNG to exercise both scaling and alpha preservation.
            Image.new("RGBA", (1200, 1800), (56, 189, 248, 220)).save(src, format="PNG")

            svc = ImageService(cache_dir, max_cache_bytes=32 * 1024 * 1024)
            self.assertTrue(svc.available)

            first = svc.resize_for(src, 300)
            self.assertIsNotNone(first)
            cached_path, mime = first
            expected_mime = "image/webp" if image_mod.WEBP_AVAILABLE else "image/jpeg"
            self.assertEqual(mime, expected_mime)
            self.assertTrue(cached_path.is_file())
            with Image.open(cached_path) as out_im:
                self.assertEqual(out_im.width, 320)
                self.assertEqual(out_im.height, 480)

            # Second request hits cache cleanly.
            second = svc.resize_for(src, 320)
            self.assertEqual(second, first)

            # Source smaller than bucket must not upscale.
            small = Path(tmp) / "small.png"
            Image.new("RGB", (200, 300), (10, 20, 30)).save(small, format="PNG")
            small_res = svc.resize_for(small, 960)
            self.assertIsNotNone(small_res)
            with Image.open(small_res[0]) as small_im:
                self.assertEqual(small_im.width, 200)

            status = svc.status()
            self.assertTrue(status["available"])
            self.assertGreaterEqual(status["files"], 2)
            self.assertGreater(status["bytes"], 0)

            cleared = svc.clear_cache()
            self.assertEqual(cleared["removed_files"], status["files"])
            self.assertEqual(svc.status()["files"], 0)


class ImageHttpRouteTests(unittest.TestCase):
    @unittest.skipUnless(PILLOW_AVAILABLE, "Pillow not installed in this Python interpreter")
    def test_artwork_endpoint_serves_resized_webp_when_requested(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media" / "Test Movie"
            media.mkdir(parents=True)
            (media / "Test.Movie.2024.mp4").write_bytes(b"\x00" * 2048)
            Image.new("RGB", (1000, 1500), (15, 23, 42)).save(media / "poster.jpg", format="JPEG")
            (root / "config.json").write_text(json.dumps({
                "port": 0,
                "host": "127.0.0.1",
                "media_dirs": [str(root / "media")],
            }), encoding="utf-8")

            config, _ = load_config(root)
            config.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(config)
            app.library.scan(force=True)
            httpd = create_server(app)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                vid = app.library.videos[0].id
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", f"/api/artwork?id={vid}&w=320")
                resp = conn.getresponse()
                body = resp.read()
                ctype = resp.getheader("Content-Type")
                conn.close()

                self.assertEqual(resp.status, 200)
                expected_mime = "image/webp" if image_mod.WEBP_AVAILABLE else "image/jpeg"
                self.assertEqual(ctype, expected_mime)
                self.assertGreater(len(body), 0)
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
