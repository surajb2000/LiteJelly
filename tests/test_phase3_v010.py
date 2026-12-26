"""Behavioral tests for v0.10.0 Phase 3 hardening, encoding, and SDK helpers."""

from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from litejelly import codecs, config, ext_sdk, extensions
from litejelly.ffmpeg import FFmpegTools


class Phase3HardeningTests(unittest.TestCase):
    def test_sec2_is_trusted_proxy_matches_exact_ip_and_cidr(self):
        self.assertFalse(config.is_trusted_proxy("192.168.1.50", []))
        self.assertTrue(config.is_trusted_proxy("127.0.0.1", ["127.0.0.1"]))
        self.assertTrue(config.is_trusted_proxy("10.0.0.42", ["10.0.0.0/8"]))
        self.assertFalse(config.is_trusted_proxy("192.168.1.50", ["10.0.0.0/8"]))
        self.assertFalse(config.is_trusted_proxy("not-an-ip", ["10.0.0.0/8"]))

    def test_sec2_tracker_request_origin_ignores_untrusted_forwarded_proto(self):
        from litejelly.tracker_routes import _request_origin
        from litejelly.web import RequestHandler

        def _fake(client_ip, host, fwd_proto, trusted_proxies, is_tls=False):
            req = SimpleNamespace(
                client_address=(client_ip, 12345),
                headers={"Host": host, "X-Forwarded-Proto": fwd_proto},
                server=SimpleNamespace(is_tls=is_tls),
                app=SimpleNamespace(config=SimpleNamespace(port=8000, trusted_proxies=trusted_proxies)),
            )
            req.is_https = lambda: RequestHandler.is_https(req)
            return req

        untrusted = _fake("192.168.1.50", "litejelly.local:8000", "https", ["127.0.0.1"])
        self.assertEqual(_request_origin(untrusted), "http://litejelly.local:8000")

        trusted = _fake("127.0.0.1", "media.example.com", "https", ["127.0.0.1"])
        self.assertEqual(_request_origin(trusted), "https://media.example.com")

        direct_tls = _fake("192.168.1.50", "litejelly.local:8000", "", [], is_tls=True)
        self.assertEqual(_request_origin(direct_tls), "https://litejelly.local:8000")

    def test_xc4_vaapi_and_v4l2m2m_registered_and_vaapi_missing_device_fails_cleanly(self):
        self.assertIn("vaapi", codecs.HWACCELS)
        self.assertIn("v4l2m2m", codecs.HWACCELS)
        self.assertEqual(codecs.HWACCELS["vaapi"][0], "h264_vaapi")
        self.assertEqual(codecs.HWACCELS["v4l2m2m"][0], "h264_v4l2m2m")

        tools = FFmpegTools(Path("."))
        tools.ffmpeg = "/usr/bin/ffmpeg"
        tools.ffprobe = "/usr/bin/ffprobe"
        with mock.patch.object(tools, "listed_encoders", return_value={"h264_vaapi"}), \
             mock.patch("litejelly.ffmpeg.os.path.exists", return_value=False):
            res = tools.test_encoder("vaapi", seconds=2)
        self.assertFalse(res["ok"])
        self.assertIn("renderD128", res["detail"])

    def test_xc3_auto_deinterlace_forces_transcode_only_when_opted_in(self):
        tools = FFmpegTools(Path("."))
        tools.ffmpeg = "/usr/bin/ffmpeg"
        tools.ffprobe = "/usr/bin/ffprobe"
        info = codecs.MediaInfo(
            probed=True,
            container="mp4",
            video_codec="h264",
            audio_codec="aac",
            field_order="tt",
            width=1920,
            height=1080,
        )
        with mock.patch.object(tools, "available_filters", return_value={"bwdif"}):
            default_plan = tools.plan_playback(info, auto_deinterlace=False)
            self.assertEqual(default_plan.mode, "direct")
            self.assertEqual(default_plan.video_action, "copy")

            opt_in_plan = tools.plan_playback(info, auto_deinterlace=True)
            self.assertEqual(opt_in_plan.mode, "transcode")
            self.assertEqual(opt_in_plan.video_action, "encode")
            self.assertEqual(opt_in_plan.reason, "Deinterlaced video")

    def test_t6_ttl_cache_expires_and_serialized_proxy_serializes_calls(self):
        cache = ext_sdk.TTLCache(ttl_seconds=1.0, max_entries=2)
        cache.set("a", 1)
        cache.set("b", 2)
        self.assertEqual(cache.get("a"), 1)
        cache.set("c", 3)
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.get("c"), 3)
        cache.clear()
        self.assertIsNone(cache.get("c"))

        in_flight = 0
        max_concurrent = 0
        guard = threading.Lock()

        class _Source:
            def work(self):
                nonlocal in_flight, max_concurrent
                with guard:
                    in_flight += 1
                    max_concurrent = max(max_concurrent, in_flight)
                time.sleep(0.05)
                with guard:
                    in_flight -= 1
                return "ok"

        proxy = extensions._SerializedSourceProxy(_Source())
        threads = [threading.Thread(target=proxy.work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2)
        self.assertEqual(max_concurrent, 1)


if __name__ == "__main__":
    unittest.main()
