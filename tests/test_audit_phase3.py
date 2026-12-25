"""Regression tests for Phase 3 audit fixes (P1, P2, P3, P4, U2)."""

from __future__ import annotations

import gzip
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

from litejelly.config import Config, TranscodeSettings
from litejelly.ffmpeg import FFmpegTools, MediaInfo, PlaybackPlan
from litejelly.web import Application, create_server


class Phase3AuditFixTests(unittest.TestCase):
    def test_p2_10bit_h264_plans_as_transcode(self):
        tools = FFmpegTools(Path.cwd())
        tools.ffmpeg = "/usr/bin/ffmpeg"
        info = MediaInfo(
            probed=True,
            container="mp4",
            video_codec="h264",
            audio_codec="aac",
            profile="High 10",
            pix_fmt="yuv420p10le",
            width=1920,
            height=1080,
        )
        self.assertTrue(info.is_10bit_h264)
        plan = tools.plan_playback(info)
        self.assertEqual(plan.mode, "transcode")
        self.assertEqual(plan.video_action, "encode")

    def test_p4_hls_forces_keyframes_only_when_encoding(self):
        tools = FFmpegTools(Path.cwd())
        tools.ffmpeg = "/usr/bin/ffmpeg"
        settings = TranscodeSettings()
        enc_plan = PlaybackPlan("transcode", "encode", "encode", "test", False)
        copy_plan = PlaybackPlan("remux", "copy", "copy", "test", False)
        with tempfile.TemporaryDirectory() as tmp:
            enc_cmd = tools.build_hls_command(Path("a.mkv"), enc_plan, settings, Path(tmp), segment_seconds=4)
            self.assertIn("-force_key_frames", enc_cmd)
            self.assertIn("expr:gte(t,n_forced*4)", enc_cmd)
            copy_cmd = tools.build_hls_command(Path("a.mkv"), copy_plan, settings, Path(tmp), segment_seconds=4)
            self.assertNotIn("-force_key_frames", copy_cmd)

    def test_u2_static_files_are_gzip_cached_with_distinct_etags(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp), port=0, host="127.0.0.1")
            app = Application(cfg)
            app.static_dir = Path(__file__).resolve().parent.parent / "static"
            server = create_server(app)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def get(headers: dict[str, str]):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/static/app.js", headers={"Host": f"127.0.0.1:{port}", **headers})
                    resp = conn.getresponse()
                    body = resp.read()
                    hdrs = dict(resp.getheaders())
                    conn.close()
                    return resp.status, hdrs, body

                st_gz, h_gz, body_gz = get({"Accept-Encoding": "gzip"})
                self.assertEqual(st_gz, 200)
                self.assertEqual(h_gz.get("Content-Encoding"), "gzip")
                self.assertEqual(h_gz.get("Vary"), "Accept-Encoding")
                self.assertTrue(h_gz.get("ETag", "").endswith('-gz"'))
                decoded = gzip.decompress(body_gz)
                self.assertLess(len(body_gz), len(decoded))

                st_304, _, _ = get({"Accept-Encoding": "gzip", "If-None-Match": h_gz["ETag"]})
                self.assertEqual(st_304, 304)

                st_raw, h_raw, body_raw = get({"Accept-Encoding": "identity"})
                self.assertEqual(st_raw, 200)
                self.assertNotEqual(h_raw.get("Content-Encoding"), "gzip")
                self.assertNotEqual(h_raw.get("ETag"), h_gz["ETag"])
                self.assertEqual(body_raw, decoded)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                app.shutdown()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_p1_hdr_tonemapping_and_p3_deinterlacing_real_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = FFmpegTools(root)
            settings = TranscodeSettings(preset="ultrafast")
            filters = tools.available_filters()

            # P3: real interlaced H.264 input -> progressive output
            il_in = root / "interlaced.mkv"
            il_out = root / "interlaced_out.mp4"
            subprocess.run([
                tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=25",
                "-flags", "+ilme+ildct", "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", str(il_in),
            ], check=True)
            il_info = MediaInfo(
                probed=True, container="mkv", video_codec="h264",
                field_order="tt", width=320, height=240,
            )
            il_plan = PlaybackPlan("transcode", "encode", "copy", "deinterlace test", False)
            il_cmd = tools.build_stream_command(il_in, il_plan, settings, info=il_info)
            # Replace pipe:1 with a real output file for ffprobe inspection.
            il_cmd = [str(il_out) if arg == "pipe:1" else arg for arg in il_cmd]
            if "bwdif" in filters or "yadif" in filters:
                self.assertTrue(any(f in " ".join(il_cmd) for f in ("bwdif", "yadif")))
            subprocess.run(il_cmd, check=True)
            probe_il = json.loads(subprocess.check_output([
                tools.ffprobe, "-v", "quiet", "-print_format", "json",
                "-show_streams", str(il_out),
            ]))
            out_field = (probe_il["streams"][0].get("field_order") or "").lower()
            self.assertNotIn(out_field, ("tt", "bb", "tb", "bt"))

            # P1: real HDR-tagged input -> BT.709 output when zscale+tonemap are available
            if "zscale" in filters and "tonemap" in filters:
                hdr_in = root / "hdr.mkv"
                hdr_out = root / "hdr_out.mp4"
                subprocess.run([
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=24",
                    "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                    "-x264-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
                    "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
                    str(hdr_in),
                ], check=True, stdin=subprocess.DEVNULL)
                hdr_info = tools.probe(hdr_in)
                self.assertTrue(hdr_info.is_hdr)
                hdr_plan = PlaybackPlan("transcode", "encode", "copy", "hdr test", False)
                hdr_cmd = tools.build_stream_command(hdr_in, hdr_plan, settings, info=hdr_info)
                hdr_cmd = [str(hdr_out) if arg == "pipe:1" else arg for arg in hdr_cmd]
                subprocess.run(hdr_cmd, check=True)
                probe_hdr = json.loads(subprocess.check_output([
                    tools.ffprobe, "-v", "quiet", "-print_format", "json",
                    "-show_streams", str(hdr_out),
                ]))
                vstream = probe_hdr["streams"][0]
                self.assertEqual(vstream.get("color_transfer"), "bt709")
                self.assertEqual(vstream.get("color_primaries"), "bt709")
                self.assertEqual(vstream.get("color_space"), "bt709")


if __name__ == "__main__":
    unittest.main()
