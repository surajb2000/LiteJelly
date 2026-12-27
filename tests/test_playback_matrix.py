"""Real-FFmpeg muxer matrix checks and playback diagnostic ring buffer tests."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from litejelly.admin_routes import AdminRoutes
from litejelly.codecs import PlaybackPlan
from litejelly.config import TranscodeSettings
from litejelly.ffmpeg import FFmpegTools
from litejelly.web import Routes


def _first_tfdt_seconds(seg_bytes: bytes, timescale: int = 90000) -> list[int]:
    """Return every raw tfdt baseMediaDecodeTime found in an fMP4 segment."""
    out: list[int] = []
    pos = 0
    end = len(seg_bytes)

    def walk(start: int, limit: int) -> None:
        idx = start
        while idx + 8 <= limit:
            size = struct.unpack_from(">I", seg_bytes, idx)[0]
            box = seg_bytes[idx + 4:idx + 8]
            hdr = 8
            if size == 1:
                if idx + 16 > limit:
                    break
                size = struct.unpack_from(">Q", seg_bytes, idx + 8)[0]
                hdr = 16
            elif size == 0:
                size = limit - idx
            if size < hdr or idx + size > limit:
                break
            if box == b"tfdt" and idx + hdr + 8 <= idx + size:
                ver = seg_bytes[idx + hdr]
                if ver == 0:
                    out.append(struct.unpack_from(">I", seg_bytes, idx + hdr + 4)[0])
                elif idx + hdr + 12 <= idx + size:
                    out.append(struct.unpack_from(">Q", seg_bytes, idx + hdr + 4)[0])
            elif box in (b"moof", b"traf"):
                walk(idx + hdr, idx + size)
            idx += size

    walk(pos, end)
    return out


class PlaybackDiagRingBufferTests(unittest.TestCase):
    def _fake_handler(self, body=None, is_admin=False, is_viewer=True):
        sent = []
        app = SimpleNamespace(
            playback_diag=deque(maxlen=50),
            playback_diag_lock=threading.Lock(),
        )
        h = SimpleNamespace(
            app=app,
            require_viewer=lambda: (is_viewer, None),
            require_admin=lambda query, write=False: is_admin,
            read_json_body=lambda: body,
            send_json=lambda payload: sent.append(("ok", payload)),
            send_api_error=lambda status, msg: sent.append(("err", status, msg)),
        )
        return h, sent

    def test_diag_endpoint_validates_bounds_and_admin_reads_newest_first(self):
        h, sent = self._fake_handler(
            body={
                "from_mode": "hls",
                "to_mode": "transcode",
                "reason": "bufferAppendingError" + ("x" * 200),
                "codec": "hevc/eac3",
                "resume_sec": 1943.25,
                "ip": "10.0.0.1",  # must be dropped
                "username": "alice",  # must be dropped
            },
            is_admin=True,
        )
        Routes.playback_diag(h, {})
        self.assertEqual(sent[-1], ("ok", {"ok": True}))
        self.assertEqual(len(h.app.playback_diag), 1)
        stored = h.app.playback_diag[0]
        self.assertNotIn("ip", stored)
        self.assertNotIn("username", stored)
        self.assertLessEqual(len(stored["reason"]), 120)
        self.assertEqual(stored["resume_sec"], 1943.2)

        # Ring buffer caps strictly at 50 entries.
        for i in range(60):
            h.read_json_body = lambda i=i: {
                "from_mode": "mse",
                "to_mode": "classic",
                "reason": f"ev-{i}",
                "resume_sec": i,
            }
            Routes.playback_diag(h, {})
        self.assertEqual(len(h.app.playback_diag), 50)

        # Non-admin read is rejected.
        h.require_admin = lambda query, write=False: False
        before = len(sent)
        AdminRoutes.admin_playback_diag(h, {})
        self.assertEqual(len(sent), before)

        # Admin read returns newest first; clear empties the deque.
        h.require_admin = lambda query, write=False: True
        AdminRoutes.admin_playback_diag(h, {})
        events = sent[-1][1]["events"]
        self.assertEqual(len(events), 50)
        self.assertEqual(events[0]["reason"], "ev-59")
        AdminRoutes.admin_playback_diag_clear(h, {})
        self.assertEqual(len(h.app.playback_diag), 0)

    def test_diag_endpoint_rejects_unknown_mode(self):
        h, sent = self._fake_handler(body={"from_mode": "bogus", "to_mode": "classic"})
        Routes.playback_diag(h, {})
        self.assertEqual(sent[-1][0], "err")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe unavailable")
class RealFFmpegMuxerMatrixTests(unittest.TestCase):
    def setUp(self):
        self.tools = FFmpegTools(Path("."))
        self.settings = TranscodeSettings()
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_ffprobe_streams(self, path: Path) -> list[dict]:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "stream=codec_type,codec_tag_string,channel_layout,channels,start_time",
                "-of", "json", str(path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)["streams"]

    def _min_av_delta_ms(self, path: Path) -> float:
        pv = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+0.5",
             "-show_entries", "frame=pts_time", "-of", "json", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        )
        pa = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-read_intervals", "%+0.5",
             "-show_entries", "frame=pts_time", "-of", "json", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        )
        vpts = sorted(float(f["pts_time"]) for f in json.loads(pv.stdout)["frames"][:8] if "pts_time" in f)
        apts = sorted(float(f["pts_time"]) for f in json.loads(pa.stdout)["frames"][:8] if "pts_time" in f)
        return abs(vpts[0] - apts[0]) * 1000.0

    def test_h264_bframes_hls_mse_and_progressive_matrix(self):
        src = self.td / "h264_bf.mkv"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=10:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-bf", "3", "-g", "48", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "2", "-b:a", "128k",
            str(src),
        ], stdin=subprocess.DEVNULL, check=True)
        info = self.tools.probe(src)
        plan = PlaybackPlan("remux", "copy", "copy", "test", False)

        # Split MP4 muxer contract: MSE omits edit list; Progressive keeps edit list.
        mse_cmd = self.tools.build_stream_command(src, plan, self.settings, info=info, mse=True)
        mse_proc = subprocess.run(mse_cmd, stdin=subprocess.DEVNULL, capture_output=True, check=True)
        self.assertNotIn(b"elst", mse_proc.stdout[:65536])

        prog_cmd = self.tools.build_stream_command(src, plan, self.settings, info=info, mse=False)
        prog_proc = subprocess.run(prog_cmd, stdin=subprocess.DEVNULL, capture_output=True, check=True)
        self.assertIn(b"elst", prog_proc.stdout[:65536])

        # HLS output: tight A/V delta and monotonic tfdt across segments.
        out = self.td / "hls_h264"
        out.mkdir()
        hls_cmd = self.tools.build_hls_command(src, plan, self.settings, out, info=info)
        subprocess.run(hls_cmd, stdin=subprocess.DEVNULL, check=True)
        self.assertLess(self._min_av_delta_ms(out / "stream.m3u8"), 100.0)
        seg0 = (out / "seg_00000.m4s").read_bytes()
        seg1 = (out / "seg_00001.m4s").read_bytes()
        init_bytes = (out / "init.mp4").read_bytes()
        from litejelly.hls import parse_fmp4_start_pts
        _vs, _as, av_ms = parse_fmp4_start_pts(init_bytes + seg0)
        self.assertIsNotNone(av_ms)
        self.assertLessEqual(abs(av_ms), 40, f"Expected elst-adjusted V-A <= 40ms, got {av_ms}ms")
        t0 = _first_tfdt_seconds(seg0)
        t1 = _first_tfdt_seconds(seg1)
        self.assertTrue(t0 and t1)
        self.assertGreater(min(t1), min(t0))

    def test_hevc10_opengop_and_eac3_51_matrix(self):
        src = self.td / "hevc10_opengop_eac3.mkv"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=10:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-af", "pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0",
            "-c:v", "libx265", "-preset", "ultrafast",
            "-x265-params", "log-level=error:open-gop=1:bframes=3:keyint=48",
            "-pix_fmt", "yuv420p10le",
            "-c:a", "eac3", "-b:a", "384k",
            str(src),
        ], stdin=subprocess.DEVNULL, check=True)
        info = self.tools.probe(src)
        self.assertTrue(info.is_10bit_hevc)
        plan = PlaybackPlan("remux", "copy", "encode", "test", False)
        out = self.td / "hls_hevc10"
        out.mkdir()
        hls_cmd = self.tools.build_hls_command(
            src, plan, self.settings, out, info=info, caps=frozenset({"hevc10", "s51"}),
        )
        subprocess.run(hls_cmd, stdin=subprocess.DEVNULL, check=True)
        streams = self._run_ffprobe_streams(out / "stream.m3u8")
        v = next(s for s in streams if s["codec_type"] == "video")
        a = next(s for s in streams if s["codec_type"] == "audio")
        self.assertEqual(v["codec_tag_string"], "hvc1")
        self.assertEqual(a["channels"], 6)
        self.assertEqual(a["channel_layout"], "5.1")
        self.assertLess(self._min_av_delta_ms(out / "stream.m3u8"), 100.0)


if __name__ == "__main__":
    unittest.main()
