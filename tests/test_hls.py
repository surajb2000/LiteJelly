"""Tests for bounded-cache HLS session management, playlist filtering, and HTTP routes."""

from __future__ import annotations

import http.client
import json
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from litejelly import auth  # noqa: E402
from litejelly.config import TranscodeSettings, load_config  # noqa: E402
from litejelly.ffmpeg import FFmpegTools, MediaInfo, PlaybackPlan  # noqa: E402
from litejelly.hls import (  # noqa: E402
    HlsManager,
    _filter_playlist,
    parse_fmp4_start_pts,
)
from litejelly.web import Application, create_server  # noqa: E402


def _box(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + tag + payload


def _full_box(tag: bytes, version: int, flags: int, payload: bytes) -> bytes:
    hdr = bytes([version, (flags >> 16) & 255, (flags >> 8) & 255, flags & 255])
    return _box(tag, hdr + payload)


def _synthetic_fmp4(video_pts_ms: int = 83, audio_pts_ms: int = 0) -> bytes:
    def _trak(track_id: int, handler: bytes, timescale: int) -> bytes:
        tkhd = _full_box(b"tkhd", 0, 1, b"\x00" * 8 + struct.pack(">I", track_id) + b"\x00" * 16)
        mdhd = _full_box(b"mdhd", 0, 0, b"\x00" * 8 + struct.pack(">I", timescale) + b"\x00" * 8)
        hdlr = _full_box(b"hdlr", 0, 0, b"\x00" * 4 + handler + b"\x00" * 16)
        return _box(b"trak", tkhd + _box(b"mdia", mdhd + hdlr))

    moov = _box(b"moov", _trak(1, b"vide", 1000) + _trak(2, b"soun", 1000))

    def _traf(track_id: int, base_ms: int, cts_ms: int) -> bytes:
        tfhd = _full_box(b"tfhd", 0, 0x08, struct.pack(">II", track_id, 40))
        tfdt = _full_box(b"tfdt", 0, 0, struct.pack(">I", base_ms))
        trun = _full_box(b"trun", 1, 0x900, struct.pack(">IIi", 1, 40, cts_ms))
        return _box(b"traf", tfhd + tfdt + trun)

    moof = _box(b"moof", _traf(1, 0, video_pts_ms) + _traf(2, audio_pts_ms, 0))
    return moov + moof


class _FakeProc:
    def __init__(self, target_dir: Path, fail: bool = False, hang: bool = False):
        self.stdout = None
        self.stderr = None
        self._done = threading.Event()
        self._cancelled = False
        self.returncode = None
        if not fail:
            (target_dir / "init.mp4").write_bytes(b"init" * 16)
            (target_dir / "seg_00000.m4s").write_bytes(b"seg0" * 64)
            (target_dir / "seg_00001.m4s").write_bytes(b"seg1" * 64)
            m3u8 = (
                "#EXTM3U\n"
                "#EXT-X-VERSION:7\n"
                "#EXT-X-TARGETDURATION:4\n"
                "#EXT-X-MEDIA-SEQUENCE:0\n"
                "#EXT-X-PLAYLIST-TYPE:EVENT\n"
                "#EXT-X-INDEPENDENT-SEGMENTS\n"
                '#EXT-X-MAP:URI="init.mp4"\n'
                "#EXTINF:4.000000,\nseg_00000.m4s\n"
                "#EXTINF:4.000000,\nseg_00001.m4s\n"
            )
            if not hang:
                m3u8 += "#EXT-X-ENDLIST\n"
            (target_dir / "stream.m3u8").write_text(m3u8, encoding="utf-8")
        if not hang:
            self.returncode = 1 if fail else 0
            self._done.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self._done.wait(timeout=timeout)
        if self.returncode is None and self._cancelled:
            self.returncode = -15
        return self.returncode

    def terminate(self):
        self._cancelled = True
        self.returncode = -15
        self._done.set()

    def kill(self):
        self._cancelled = True
        self.returncode = -9
        self._done.set()


class HlsUnitTests(unittest.TestCase):
    """Pure-Python playlist filtering, fMP4 PTS parsing, command builder, and cache limits."""

    def test_parse_fmp4_start_pts_reads_video_and_audio_offsets(self):
        v0, a0, delta = parse_fmp4_start_pts(_synthetic_fmp4(video_pts_ms=83, audio_pts_ms=0))
        self.assertAlmostEqual(v0, 0.083, places=3)
        self.assertAlmostEqual(a0, 0.0, places=3)
        self.assertEqual(delta, 83)

    def test_filter_playlist_updates_sequence_after_trimming_old_segments(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "init.mp4").write_bytes(b"init")
            (out / "seg_00002.m4s").write_bytes(b"s2")
            (out / "seg_00003.m4s").write_bytes(b"s3")
            raw = (
                "#EXTM3U\n"
                "#EXT-X-VERSION:7\n"
                "#EXT-X-TARGETDURATION:4\n"
                "#EXT-X-MEDIA-SEQUENCE:0\n"
                '#EXT-X-MAP:URI="init.mp4"\n'
                "#EXTINF:4.0,\nseg_00000.m4s\n"
                "#EXTINF:4.0,\nseg_00001.m4s\n"
                "#EXTINF:4.0,\nseg_00002.m4s\n"
                "#EXTINF:4.0,\nseg_00003.m4s\n"
                "#EXT-X-ENDLIST\n"
            )
            filtered, count = _filter_playlist(raw, out)
            self.assertEqual(count, 2)
            self.assertIn("#EXT-X-MEDIA-SEQUENCE:2", filtered)
            self.assertNotIn("seg_00000.m4s", filtered)
            self.assertNotIn("seg_00001.m4s", filtered)
            self.assertIn("seg_00002.m4s", filtered)
            self.assertIn("#EXT-X-ENDLIST", filtered)

    def test_build_hls_command_uses_atomic_fmp4_segments(self):
        tools = FFmpegTools(ROOT)
        tools.ffmpeg = "/usr/bin/ffmpeg"
        plan = PlaybackPlan(
            mode="remux", video_action="copy", audio_action="encode",
            reason="remux", seekable=True,
        )
        info = MediaInfo(duration=600.0, container="matroska", video_codec="h264", audio_codec="eac3", probed=True)
        with tempfile.TemporaryDirectory() as td:
            cmd = tools.build_hls_command(
                Path("movie.mkv"), plan, TranscodeSettings(), Path(td),
                start=12.5, info=info, segment_seconds=4,
            )
        self.assertIn("-f", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "hls")
        self.assertEqual(cmd[cmd.index("-hls_segment_type") + 1], "fmp4")
        self.assertEqual(cmd[cmd.index("-hls_fmp4_init_filename") + 1], "init.mp4")
        self.assertEqual(cmd[cmd.index("-hls_segment_options") + 1], "movflags=+skip_sidx")
        self.assertIn("temp_file", cmd[cmd.index("-hls_flags") + 1])

    def test_build_hls_command_preserves_monotonic_pts_on_open_gop_segments(self):
        import shutil
        import subprocess

        tools = FFmpegTools(ROOT)
        if not tools.available or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe not available")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "open_gop.mkv"
            probe_enc = subprocess.run(
                [
                    tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24000/1001:duration=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=10",
                    "-c:v", "libx264", "-preset", "veryfast",
                    "-x264-params", "open-gop=1:bframes=3:b-pyramid=normal:keyint=96:min-keyint=48",
                    "-c:a", "aac", "-b:a", "96k",
                    str(src),
                ],
                capture_output=True, text=True,
            )
            if probe_enc.returncode != 0:
                self.skipTest(f"libx264 encoder unavailable: {probe_enc.stderr.strip()}")
            out_dir = root / "hls"
            out_dir.mkdir()
            plan = PlaybackPlan(
                mode="remux", video_action="copy", audio_action="copy",
                reason="remux", seekable=True,
            )
            info = MediaInfo(
                duration=10.0, container="matroska", video_codec="h264",
                audio_codec="aac", has_b_frames=3, fps=24000 / 1001, probed=True,
            )
            cmd = tools.build_hls_command(
                src, plan, TranscodeSettings(), out_dir,
                start=0.0, info=info, segment_seconds=4,
            )
            subprocess.run(cmd, check=True)
            segs = sorted(out_dir.glob("seg_*.m4s"))
            self.assertGreaterEqual(len(segs), 2)
            combined = root / "combined.mp4"
            combined.write_bytes(
                (out_dir / "init.mp4").read_bytes()
                + b"".join(seg.read_bytes() for seg in segs)
            )
            out = subprocess.check_output(
                [
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "frame=pts_time", "-of", "json", str(combined),
                ],
                text=True,
            )
            pts = [float(f["pts_time"]) for f in json.loads(out)["frames"] if "pts_time" in f]
            self.assertGreater(len(pts), 200)
            frame_dur = 1001 / 24000
            bad = [
                (i, round((pts[i] - pts[i - 1]) * 1000, 1))
                for i in range(1, len(pts))
                if abs((pts[i] - pts[i - 1]) - frame_dur) > 0.008
            ]
            self.assertEqual(bad, [], f"Non-uniform frame PTS across HLS segments: {bad}")

    def test_hls_manager_evicts_inactive_lru_and_behind_playhead_segments(self):
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            tools = FFmpegTools(ROOT)
            tools.ffmpeg = "/usr/bin/ffmpeg"
            mgr = HlsManager(cache_dir, tools, max_cache_bytes=64 * 1024 * 1024)
            # Lower budget intentionally for exact test deterministic eviction.
            mgr.max_cache_bytes = 5000

            def _fake_popen(cmd, **_kwargs):
                out_dir = Path(cmd[-1]).parent
                return _FakeProc(out_dir, hang=False)

            with mock.patch("litejelly.hls.popen_quiet", side_effect=_fake_popen):
                s1 = mgr.ensure_session("vid1", "key1", 0.0, lambda d: ["ffmpeg", str(d / "stream.m3u8")])
                mgr.wait_playlist(s1.run_id, timeout=2.0)
                s1.last_access = time.time() - 100.0
                # Stuff an extra large segment into s1 so s1 exceeds 5000 B when s2 starts.
                (s1.output_dir / "seg_00002.m4s").write_bytes(b"x" * 6000)

                s2 = mgr.ensure_session("vid2", "key2", 0.0, lambda d: ["ffmpeg", str(d / "stream.m3u8")])
                mgr.wait_playlist(s2.run_id, timeout=2.0)
                time.sleep(0.05)

            self.assertFalse(s1.output_dir.exists())
            self.assertTrue(s2.output_dir.exists())

            # Test behind-playhead active trimming.
            active_dir = mgr.hls_dir / mgr.make_run_id("vid3", "key3", 0.0)
            active_dir.mkdir(parents=True, exist_ok=True)
            fake_active = _FakeProc(active_dir, hang=True)
            with mock.patch("litejelly.hls.popen_quiet", return_value=fake_active):
                s3 = mgr.ensure_session("vid3", "key3", 0.0, lambda d: ["ffmpeg", str(d / "stream.m3u8")])
            s3.latest_requested_seg = 15
            for idx in range(18):
                (s3.output_dir / f"seg_{idx:05d}.m4s").write_bytes(b"z" * 1024)
            mgr._enforce_quota()
            self.assertFalse((s3.output_dir / "seg_00000.m4s").exists())
            self.assertTrue((s3.output_dir / "seg_00015.m4s").exists())
            cleared = mgr.clear_cache()
            self.assertGreaterEqual(cleared["removed_sessions"], 1)
            mgr.close()

    def test_hls_ensure_session_spawns_real_subprocess_with_stderr_pipe(self):
        with tempfile.TemporaryDirectory() as td:
            tools = FFmpegTools(ROOT)
            tools.ffmpeg = "ffmpeg"  # The commands below are Python stand-ins.
            mgr = HlsManager(Path(td), tools, max_cache_bytes=64 * 1024 * 1024)
            ok_script = (
                "import sys, pathlib; "
                "d = pathlib.Path(sys.argv[1]); "
                "(d / 'init.mp4').write_bytes(b'ftyp'); "
                "(d / 'seg_00000.m4s').write_bytes(b'seg'); "
                "(d / 'stream.m3u8').write_text('#EXTM3U\\n#EXTINF:2.0,\\nseg_00000.m4s\\n#EXT-X-ENDLIST\\n')"
            )
            sess = mgr.ensure_session(
                "vid-real", "key-real", 0.0,
                lambda d: [sys.executable, "-c", ok_script, str(d)],
            )
            _, playlist = mgr.wait_playlist(sess.run_id, timeout=3.0)
            self.assertIsNotNone(playlist)
            deadline = time.time() + 3.0
            while not sess.done and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(sess.done)
            self.assertFalse(sess.failed)

            fail_script = "import sys; sys.stderr.write('hls-boom\\n'); sys.exit(2)"
            bad = mgr.ensure_session(
                "vid-fail", "key-fail", 0.0,
                lambda d: [sys.executable, "-c", fail_script],
            )
            _, bad_playlist = mgr.wait_playlist(bad.run_id, timeout=3.0)
            self.assertIsNone(bad_playlist)
            self.assertTrue(bad.failed)
            self.assertIn("hls-boom", bad.error)

            # Truncated / killed session (wrote m3u8 then died mid-stream) must not be reused.
            mid_dir = mgr.hls_dir / mgr.make_run_id("vid-mid", "key-mid", 0.0)
            mid_dir.mkdir(parents=True, exist_ok=True)
            killed_proc = _FakeProc(mid_dir, hang=True)
            with mock.patch("litejelly.hls.popen_quiet", return_value=killed_proc):
                mid1 = mgr.ensure_session("vid-mid", "key-mid", 0.0, lambda d: ["ffmpeg", str(d / "stream.m3u8")])
            mgr._stop_session_process(mid1, reason="test kill")
            deadline = time.time() + 3.0
            while not mid1.done and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(mid1.failed)
            self.assertFalse(mid1.complete)
            _, gone_playlist = mgr.wait_playlist(mid1.run_id, timeout=1.0)
            self.assertIsNone(gone_playlist)

            fresh_proc = _FakeProc(mid_dir, hang=False)
            with mock.patch("litejelly.hls.popen_quiet", return_value=fresh_proc):
                mid2 = mgr.ensure_session("vid-mid", "key-mid", 0.0, lambda d: ["ffmpeg", str(d / "stream.m3u8")])
            deadline = time.time() + 3.0
            while not mid2.done and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(mid2.complete)
            self.assertFalse(mid2.failed)
            mgr.close()


class HlsSlotTests(unittest.TestCase):
    """An encode nobody is watching must not keep its transcode slot."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tools = FFmpegTools(ROOT, transcode_slots=2)
        tools.ffmpeg = "/usr/bin/ffmpeg"
        self.mgr = HlsManager(Path(folder.name), tools)
        self.addCleanup(self.mgr.close)
        self.procs = []
        patcher = mock.patch("litejelly.hls.popen_quiet", side_effect=self._spawn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _spawn(self, cmd, **_kwargs):
        self.procs.append(_FakeProc(Path(cmd[-1]).parent, hang=True))
        return self.procs[-1]

    def _play(self, key, client, seq, anchor=0.0):
        return self.mgr.ensure_session(
            "vid", key, anchor, lambda d: ["ffmpeg", str(d / "stream.m3u8")],
            client=client, seq=seq)

    def _running(self):
        return [proc.poll() is None for proc in self.procs]

    def test_changing_quality_repeatedly_never_runs_out_of_slots(self):
        for seq, quality in enumerate(("720p", "480p", "360p", "720p"), start=1):
            session = self._play(quality, "viewer01", seq)
        self.assertEqual(self._running(), [False, False, False, True])
        self.assertTrue(session.is_active())

    def test_a_shared_encode_stops_only_when_its_last_viewer_leaves(self):
        self._play("720p", "viewer01", 1)
        self._play("720p", "viewer02", 1)
        self.mgr.release("viewer01", 1)
        self.assertEqual(self._running(), [True])
        self.mgr.release("viewer02", 1)
        self.assertEqual(self._running(), [False])

    def test_two_viewers_of_one_film_do_not_stop_each_other(self):
        self._play("720p", "viewer01", 1, anchor=0.0)
        self._play("720p", "viewer02", 1, anchor=600.0)
        self.assertEqual(self._running(), [True, True])

    def test_a_late_release_cannot_stop_a_newer_stream(self):
        self._play("720p", "viewer01", 1)
        self._play("480p", "viewer01", 2)
        self.mgr.release("viewer01", 1)
        self.assertEqual(self._running(), [False, True])

    def test_a_request_overtaken_by_its_release_starts_nothing(self):
        self.mgr.release("viewer01", 1)
        with self.assertRaises(RuntimeError):
            self._play("720p", "viewer01", 1)
        self.assertEqual(self.procs, [])

    def test_a_vanished_viewers_encode_is_reclaimed_when_slots_run_out(self):
        gone = self._play("720p", "viewer01", 1)
        self._play("480p", "viewer02", 1)
        gone.last_access -= 120
        self._play("360p", "viewer03", 1)
        self.assertEqual(self._running(), [False, True, True])


class HlsHttpTests(unittest.TestCase):
    """HTTP contract, permissions, and Admin cache settings tests."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.anime_dir = self.root / "anime"
        self.films_dir = self.root / "films"
        self.anime_dir.mkdir()
        self.films_dir.mkdir()
        (self.anime_dir / "Show - 01.mkv").write_bytes(b"mkv" * 256)
        (self.films_dir / "Movie.2020.mkv").write_bytes(b"mkv" * 256)
        (self.root / "config.json").write_text(json.dumps({
            "port": 0,
            "host": "127.0.0.1",
            "media_dirs": [
                {"path": str(self.anime_dir), "content_type": "anime"},
                {"path": str(self.films_dir), "content_type": "movies"},
            ],
        }), encoding="utf-8")
        config, _ = load_config(self.root)
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(config)
        self.app.tools.ffmpeg = "/usr/bin/ffmpeg"
        self.app.tools.ffprobe = None
        self.app.credentials = auth.Credentials(
            username="admin",
            password_hash=auth.hash_password("AdminPass123!", iterations=1000),
        )
        self.app.library.scan(force=True)
        self.anime_video = next(v for v in self.app.library.videos if v.category == "anime")
        self.film_video = next(v for v in self.app.library.videos if v.category == "movies")
        self.httpd = create_server(self.app)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None, cookie: str = "", write_hdr: bool = False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if write_hdr or body is not None:
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
            headers["X-LiteJelly-Request"] = "1"
        raw = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body)
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        sc = resp.getheader("Set-Cookie") or ""
        conn.close()
        return resp.status, data, sc

    def test_hls_endpoints_permissions_and_admin_cache_controls(self):
        # Create viewer restricted to anime only.
        st, _, sc = self._req(
            "POST", "/api/admin/login",
            {"username": "admin", "password": "AdminPass123!"},
        )
        self.assertEqual(st, 200)
        admin_cookie = sc.split(";")[0]

        st, _, _ = self._req(
            "POST", "/api/admin/users",
            {
                "username": "alice", "display_name": "Alice",
                "password": "AlicePassword1!", "role": "member",
                "allow_all_dirs": False, "allowed_roots": [str(self.anime_dir)],
                "allowed_categories": ["anime"],
            },
            cookie=admin_cookie, write_hdr=True,
        )
        self.assertEqual(st, 200)

        # Unauthenticated requests rejected.
        st, _, _ = self._req("GET", f"/media/hls/session?id={self.anime_video.id}")
        self.assertEqual(st, 401)
        st, _, _ = self._req("POST", "/api/admin/hls/clear", {})
        self.assertEqual(st, 401)

        st, _, vsc = self._req(
            "POST", "/api/auth/login",
            {"username": "alice", "password": "AlicePassword1!"},
        )
        self.assertEqual(st, 200)
        viewer_cookie = vsc.split(";")[0]

        # Playback plan exposes hls_url by default for non-direct MKV streams.
        st, raw_play, _ = self._req("GET", f"/api/playback?id={self.anime_video.id}", cookie=viewer_cookie)
        self.assertEqual(st, 200)
        play = json.loads(raw_play.decode("utf-8"))
        self.assertTrue(play.get("hls_url"))

        # Restricted movie returns 404.
        st, _, _ = self._req("GET", f"/media/hls/session?id={self.film_video.id}", cookie=viewer_cookie)
        self.assertEqual(st, 404)

        def _fake_popen(cmd, **_kwargs):
            out_dir = Path(cmd[-1]).parent
            return _FakeProc(out_dir, hang=False)

        fake_info = MediaInfo(duration=600.0, container="matroska", video_codec="h264", audio_codec="eac3", probed=True)
        with mock.patch.object(self.app.tools, "probe", return_value=fake_info), \
             mock.patch("litejelly.hls.popen_quiet", side_effect=_fake_popen):
            st, sess_raw, _ = self._req(
                "GET", f"/media/hls/session?id={self.anime_video.id}", cookie=viewer_cookie,
            )
            self.assertEqual(st, 200)
            sess = json.loads(sess_raw.decode("utf-8"))
            self.assertTrue(sess["ok"])
            playlist_url = sess["playlist_url"]

            st, m3u8_bytes, _ = self._req("GET", playlist_url, cookie=viewer_cookie)
            self.assertEqual(st, 200)
            self.assertIn(b"seg_00000.m4s", m3u8_bytes)

            seg_url = playlist_url.replace("stream.m3u8", "seg_00000.m4s")
            st, seg_bytes, _ = self._req("GET", seg_url, cookie=viewer_cookie)
            self.assertEqual(st, 200)
            self.assertGreater(len(seg_bytes), 0)

            # Path traversal outside segment whitelist fails cleanly.
            bad_url = playlist_url.replace("stream.m3u8", "../config.json")
            st, _, _ = self._req("GET", bad_url, cookie=viewer_cookie)
            self.assertEqual(st, 404)

        # Admin sees non-zero cache usage and can clear + resize cache budget live.
        st, cfg_raw, _ = self._req("GET", "/api/admin/settings", cookie=admin_cookie)
        self.assertEqual(st, 200)
        cfg_data = json.loads(cfg_raw.decode("utf-8"))
        self.assertGreater(cfg_data["hls"]["bytes"], 0)
        self.assertEqual(cfg_data["settings"]["hls_max_cache_mb"], 1024)

        st, clr_raw, _ = self._req("POST", "/api/admin/hls/clear", {}, cookie=admin_cookie)
        self.assertEqual(st, 200)
        clr = json.loads(clr_raw.decode("utf-8"))
        self.assertEqual(clr["hls"]["bytes"], 0)

        # Setting invalid hls_max_cache_mb (< 128) fails validation cleanly.
        st, _, _ = self._req(
            "POST", "/api/admin/settings",
            {"hls_max_cache_mb": 10}, cookie=admin_cookie,
        )
        self.assertEqual(st, 400)

        # Disabling hls_enabled disables /media/hls/session immediately.
        st, _, _ = self._req(
            "POST", "/api/admin/settings",
            {"hls_enabled": False, "hls_max_cache_mb": 2048}, cookie=admin_cookie,
        )
        self.assertEqual(st, 200)
        self.assertEqual(self.app.config.hls_max_cache_mb, 2048)
        st, _, _ = self._req("GET", f"/media/hls/session?id={self.anime_video.id}", cookie=viewer_cookie)
        self.assertEqual(st, 404)

        # Re-enable HLS and verify a stopped/failed session returns 410 Gone on assets/playlist.
        st, _, _ = self._req("POST", "/api/admin/settings", {"hls_enabled": True}, cookie=admin_cookie)
        self.assertEqual(st, 200)
        # Saving settings rebuilt the tools, which drops the fake binary on a machine without one.
        self.app.tools.ffmpeg = "/usr/bin/ffmpeg"
        self.app.tools.ffprobe = None
        hung = []

        def _fake_hung(cmd, **_kwargs):
            proc = _FakeProc(Path(cmd[-1]).parent, hang=True)
            hung.append(proc)
            return proc

        with mock.patch.object(self.app.tools, "probe", return_value=fake_info), \
             mock.patch("litejelly.hls.popen_quiet", side_effect=_fake_hung):
            st, sess_raw, _ = self._req(
                "GET", f"/media/hls/session?id={self.anime_video.id}&ss=10&anchor=10", cookie=viewer_cookie,
            )
            self.assertEqual(st, 200)
            sess_hung = json.loads(sess_raw.decode("utf-8"))
            self.app.hls._stop_session_process(
                self.app.hls.get_session(sess_hung["run_id"]), reason="cache budget",
            )
            deadline = time.time() + 2.0
            while not self.app.hls.get_session(sess_hung["run_id"]).done and time.time() < deadline:
                time.sleep(0.02)
            st, _, _ = self._req("GET", sess_hung["playlist_url"], cookie=viewer_cookie)
            self.assertEqual(st, 410)
            st, _, _ = self._req(
                "GET", sess_hung["playlist_url"].replace("stream.m3u8", "seg_00099.m4s"),
                cookie=viewer_cookie,
            )
            self.assertEqual(st, 410)

        # A player leaving releases its encoder, and only a same-origin request may.
        with mock.patch.object(self.app.tools, "probe", return_value=fake_info), \
             mock.patch("litejelly.hls.popen_quiet", side_effect=_fake_hung):
            st, _, _ = self._req(
                "GET", f"/media/hls/session?id={self.anime_video.id}&ss=20&anchor=20"
                "&client=tabviewer1&seq=1", cookie=viewer_cookie,
            )
            self.assertEqual(st, 200)
        self.assertIsNone(hung[-1].poll())
        st, _, _ = self._req("POST", "/api/hls/release", {"client": "tabviewer1", "seq": 1})
        self.assertEqual(st, 401)
        st, _, _ = self._req(
            "POST", "/api/hls/release", {"client": "tabviewer1", "seq": 1}, cookie=viewer_cookie,
        )
        self.assertEqual(st, 200)
        self.assertIsNotNone(hung[-1].poll())

        # Replaying the released sequence returns 409 Conflict (superseded), not 503.
        with mock.patch.object(self.app.tools, "probe", return_value=fake_info):
            st, _, _ = self._req(
                "GET", f"/media/hls/session?id={self.anime_video.id}&ss=20&anchor=20"
                "&client=tabviewer1&seq=1", cookie=viewer_cookie,
            )
            self.assertEqual(st, 409)


if __name__ == "__main__":
    unittest.main()
