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
        caps = parse_client_caps("HEVC, h10, evil_flag, ac3, s51, hdr")
        self.assertEqual(caps, frozenset({"hevc", "h10", "ac3", "s51", "hdr"}))
        self.assertEqual(parse_client_caps(""), frozenset())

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

    def test_hdr_skips_tonemap_when_client_supports_hdr(self):
        tools = self._tools()
        hdr_info = MediaInfo(
            probed=True, video_codec="hevc",
            color_transfer="smpte2084", color_primaries="bt2020", color_space="bt2020nc",
        )
        sdr_filters, sdr_tags = tools._video_prep_filters(hdr_info, caps=frozenset())
        self.assertTrue(any("tonemap=" in f for f in sdr_filters))
        self.assertIn("bt709", sdr_tags)

        hdr_filters, hdr_tags = tools._video_prep_filters(hdr_info, caps=frozenset({"hdr"}))
        self.assertFalse(any("tonemap=" in f for f in hdr_filters))
        self.assertIn("smpte2084", hdr_tags)
        self.assertIn("bt2020", hdr_tags)

    def test_preserve_channels_omits_stereo_downmix_and_bumps_bitrate(self):
        settings = types.SimpleNamespace(audio_codec="aac", audio_bitrate="128k")
        plan = types.SimpleNamespace(audio_action="encode")

        stereo = _stream_audio_args(plan, settings, False, 0.0, "off", preserve_channels=False)
        self.assertIn("-ac", stereo)
        self.assertIn("2", stereo)
        self.assertIn("128k", stereo)

        surround = _stream_audio_args(plan, settings, False, 0.0, "off", preserve_channels=True)
        self.assertNotIn("-ac", surround)
        self.assertIn("384k", surround)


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
