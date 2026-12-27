"""Unit tests for F1 (client capability probing / 5.1 / HDR / HEVC / 10-bit) and F7 (ReplayGain)."""

from __future__ import annotations

import types
import unittest
from pathlib import Path

from litejelly.codecs import AudioStream, MediaInfo, parse_client_caps
from litejelly.ffmpeg import FFmpegTools, _stream_audio_args
from litejelly.music import _parse_replaygain_db, _parse_replaygain_peak


class F1CapabilitiesTests(unittest.TestCase):
    def _tools(self) -> FFmpegTools:
        t = FFmpegTools.__new__(FFmpegTools)
        t.ffmpeg = "ffmpeg"
        t.ffprobe = "ffprobe"
        t._stop = None
        t._filters = {"zscale", "tonemap", "bwdif", "yadif"}
        return t

    def test_parse_client_caps_allowlists_and_normalizes(self):
        caps = parse_client_caps("HEVC, hevc10, h10, evil_flag, ac3, s51, hdr")
        self.assertEqual(caps, frozenset({"hevc", "hevc10", "h10", "ac3", "s51", "hdr"}))
        self.assertEqual(parse_client_caps(""), frozenset())

    def test_hevc_10bit_requires_hevc10_cap_not_8bit_hevc(self):
        tools = self._tools()
        hevc10 = MediaInfo(
            probed=True, container="mkv", video_codec="hevc",
            profile="Main 10", pix_fmt="yuv420p10le", audio_codec="aac",
            audios=[AudioStream(index=1, codec="aac", channels=2, default=True)],
        )
        # 8-bit HEVC cap alone MUST NOT remux/copy 10-bit HEVC Main 10.
        plan_8bit = tools.plan_playback(hevc10, caps=frozenset({"hevc"}))
        self.assertEqual(plan_8bit.mode, "transcode")
        self.assertIn("10-bit hevc", plan_8bit.reason)
        # With explicit hevc10 cap, remux copy is allowed.
        plan_10bit = tools.plan_playback(hevc10, caps=frozenset({"hevc", "hevc10"}))
        self.assertEqual(plan_10bit.mode, "remux")
        self.assertEqual(plan_10bit.video_action, "copy")
        # 8-bit HEVC continues to work with either hevc or hevc10.
        hevc8 = MediaInfo(
            probed=True, container="mkv", video_codec="hevc",
            profile="Main", pix_fmt="yuv420p", audio_codec="aac",
            audios=[AudioStream(index=1, codec="aac", channels=2, default=True)],
        )
        self.assertEqual(tools.plan_playback(hevc8, caps=frozenset({"hevc"})).mode, "remux")

    def test_compat_query_forces_h264_aac_transcode_and_propagates_param(self):
        from litejelly import playback
        from litejelly.config import Config
        from litejelly.library import Video
        tools = self._tools()
        hevc = MediaInfo(
            probed=True, container="mkv", video_codec="hevc",
            profile="Main 10", pix_fmt="yuv420p10le", audio_codec="aac",
            width=1920, height=1080, duration=60.0,
            audios=[AudioStream(index=0, codec="aac", channels=2, default=True)],
        )
        tools.probe = lambda _path: hevc
        cfg = Config()
        cfg.allow_hevc_direct = True
        video = types.SimpleNamespace(
            id="v1", title="Test", name="Test", filename="test.mkv",
            size=100, modified=0.0, extension="mkv", category="movies",
        )
        query = {"caps": ["hevc,hevc10"], "compat": ["1"]}
        payload = playback.build_payload(tools, cfg, video, Path("test.mkv"), query)
        self.assertEqual(payload["mode"], "transcode")
        self.assertEqual(payload["video_action"], "encode")
        self.assertEqual(payload["audio_action"], "encode")
        self.assertIn("compat=1", payload["url"])
        self.assertIn("compat=1", payload["hls_url"])

    def test_hevc_10bit_and_ac3_direct_play_when_client_declares_caps(self):
        tools = self._tools()
        hevc_ac3 = MediaInfo(
            probed=True, container="mp4", video_codec="hevc", audio_codec="ac3",
            audios=[AudioStream(index=1, codec="ac3", channels=6, default=True)],
        )
        # Without caps: transcode video + encode audio.
        plan_no_caps = tools.plan_playback(hevc_ac3)
        self.assertEqual(plan_no_caps.mode, "transcode")
        # With hevc + ac3 caps: direct play.
        plan_caps = tools.plan_playback(hevc_ac3, caps=frozenset({"hevc", "ac3"}))
        self.assertEqual(plan_caps.mode, "direct")

        h10 = MediaInfo(
            probed=True, container="mp4", video_codec="h264", profile="High 10",
            pix_fmt="yuv420p10le", audio_codec="aac",
            audios=[AudioStream(index=1, codec="aac", channels=2, default=True)],
        )
        self.assertEqual(tools.plan_playback(h10).mode, "transcode")
        self.assertEqual(tools.plan_playback(h10, caps=frozenset({"h10"})).mode, "direct")

    def test_hdr_always_tonemaps_for_8bit_and_preserves_tags_when_not_8bit(self):
        tools = self._tools()
        hdr_info = MediaInfo(
            probed=True, video_codec="hevc",
            color_transfer="smpte2084", color_primaries="bt2020", color_space="bt2020nc",
        )
        # XC1: 8-bit yuv420p output must ALWAYS tone-map to bt709 even if client declares hdr.
        f8, t8 = tools._video_prep_filters(hdr_info, caps=frozenset({"hdr"}), output_8bit=True)
        self.assertTrue(any("tonemap=" in f for f in f8))
        self.assertIn("bt709", t8)
        self.assertNotIn("smpte2084", t8)

        # Non-8bit output may preserve HDR tags for HDR-capable clients.
        f10, t10 = tools._video_prep_filters(hdr_info, caps=frozenset({"hdr"}), output_8bit=False)
        self.assertFalse(any("tonemap=" in f for f in f10))
        self.assertIn("smpte2084", t10)
        self.assertIn("bt2020", t10)

    def test_xc2_hdr_hevc_forces_transcode_on_sdr_clients(self):
        tools = self._tools()
        hdr_hevc = MediaInfo(
            probed=True, container="mp4", video_codec="hevc",
            color_transfer="smpte2084", color_primaries="bt2020",
            audio_codec="aac",
            audios=[AudioStream(index=1, codec="aac", channels=2, default=True)],
        )
        sdr_plan = tools.plan_playback(hdr_hevc, caps=frozenset({"hevc"}))
        self.assertEqual(sdr_plan.mode, "transcode")
        self.assertIn("HDR", sdr_plan.reason)

        hdr_plan = tools.plan_playback(hdr_hevc, caps=frozenset({"hevc", "hdr"}))
        self.assertEqual(hdr_plan.mode, "direct")

    def test_preserve_channels_omits_stereo_downmix_and_clamps_7_1_to_6(self):
        settings = types.SimpleNamespace(audio_codec="aac", audio_bitrate="128k")
        plan = types.SimpleNamespace(audio_action="encode")

        stereo = _stream_audio_args(plan, settings, False, 0.0, "off", preserve_channels=False)
        self.assertIn("-ac", stereo)
        self.assertIn("2", stereo)
        self.assertIn("128k", stereo)

        surround_51 = _stream_audio_args(
            plan, settings, False, 0.0, "off", preserve_channels=True, source_channels=6,
        )
        self.assertNotIn("-ac", surround_51)
        self.assertIn("384k", surround_51)
        self.assertIn("aformat=channel_layouts=5.1", surround_51[surround_51.index("-af") + 1])

        surround_71 = _stream_audio_args(
            plan, settings, False, 0.0, "off", preserve_channels=True, source_channels=8,
        )
        ac_idx = surround_71.index("-ac")
        self.assertEqual(surround_71[ac_idx + 1], "6")
        self.assertIn("384k", surround_71)
        self.assertIn("aformat=channel_layouts=5.1", surround_71[surround_71.index("-af") + 1])

        import shutil
        import subprocess
        import tempfile
        from pathlib import Path
        if shutil.which("ffmpeg") and shutil.which("ffprobe"):
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "src.mkv"
                out = Path(tmp) / "out.mp4"
                subprocess.run([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-c:a", "eac3", "-ac", "6", "-b:a", "192k", str(src),
                ], check=True)
                subprocess.run([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-i", str(src), *surround_51, "-movflags", "empty_moov+frag_keyframe", str(out),
                ], check=True)
                probe = subprocess.run([
                    "ffprobe", "-v", "error", "-show_entries", "stream=channels,channel_layout",
                    "-of", "csv=p=0", str(out),
                ], capture_output=True, text=True, check=True)
                self.assertEqual(probe.stdout.strip(), "6,5.1")

    def test_st2_scan_coalescing_and_st3_ext_proxy_cap(self):
        import threading
        from http import HTTPStatus
        from litejelly import ext_proxy
        from litejelly.music import MusicLibrary
        from litejelly.books import BookLibrary

        ml = MusicLibrary([])
        started = threading.Event()
        release = threading.Event()
        calls = 0

        def _fake_music_scan(force=False):
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=2)
            with ml._lock:
                ml._tracks = ["track-1"]
                return list(ml._tracks)

        ml._scan_inner = _fake_music_scan
        results = []
        t1 = threading.Thread(target=lambda: results.append(ml.scan()))
        t2 = threading.Thread(target=lambda: results.append(ml.scan()))
        t1.start()
        self.assertTrue(started.wait(timeout=2))
        t2.start()
        release.set()
        t1.join(timeout=2)
        t2.join(timeout=2)
        self.assertEqual(calls, 1)
        self.assertEqual(results, [["track-1"], ["track-1"]])

        bl = BookLibrary([])
        b_started = threading.Event()
        b_release = threading.Event()
        b_calls = 0

        def _fake_book_scan():
            nonlocal b_calls
            b_calls += 1
            b_started.set()
            b_release.wait(timeout=2)
            with bl._lock:
                bl._items = ["book-1"]
                return list(bl._items)

        bl._scan_inner = _fake_book_scan
        b_results = []
        bt1 = threading.Thread(target=lambda: b_results.append(bl.scan()))
        bt2 = threading.Thread(target=lambda: b_results.append(bl.scan()))
        bt1.start()
        self.assertTrue(b_started.wait(timeout=2))
        bt2.start()
        b_release.set()
        bt1.join(timeout=2)
        bt2.join(timeout=2)
        self.assertEqual(b_calls, 1)
        self.assertEqual(b_results, [["book-1"], ["book-1"]])

        errors = []
        class _Sink:
            def send_api_error(self, status, message):
                errors.append((status, message))

        locked_sem = threading.BoundedSemaphore(1)
        locked_sem.acquire()
        orig = ext_proxy._EXT_PROXY_SEM
        ext_proxy._EXT_PROXY_SEM = locked_sem
        try:
            ext_proxy.proxy_stream(_Sink(), {}, "https://example.invalid/a.mp4")
            ext_proxy.proxy_hls_asset(_Sink(), "https://example.invalid/s.ts")
        finally:
            ext_proxy._EXT_PROXY_SEM = orig
        self.assertEqual(len(errors), 2)
        self.assertEqual(errors[0][0], HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(errors[1][0], HTTPStatus.SERVICE_UNAVAILABLE)


class F7ReplayGainTests(unittest.TestCase):
    def test_parse_replaygain_db_and_peak(self):
        self.assertEqual(_parse_replaygain_db("-6.25 dB"), -6.25)
        self.assertEqual(_parse_replaygain_db("+2.5dB"), 2.5)
        self.assertEqual(_parse_replaygain_db("-40 dB"), -24.0)
        self.assertEqual(_parse_replaygain_db("40 dB"), 24.0)
        self.assertIsNone(_parse_replaygain_db(""))
        self.assertIsNone(_parse_replaygain_db("n/a"))

        self.assertEqual(_parse_replaygain_peak("0.9854"), 0.9854)
        self.assertEqual(_parse_replaygain_peak("3.5"), 2.0)
        self.assertIsNone(_parse_replaygain_peak("0"))
        self.assertIsNone(_parse_replaygain_peak("-0.5"))


if __name__ == "__main__":
    unittest.main()
