"""Unit and HTTP tests for LiteJelly's Music library, tag cache, covers, and Range streaming."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from litejelly.auth import hash_password
from litejelly.config import Config, MediaDir
from litejelly.library import Library
from litejelly.music import MusicLibrary, build_music_payload
from litejelly.web import Application, create_server


class MusicScannerTests(unittest.TestCase):
    def test_filename_fallback_cover_detection_and_video_library_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album_dir = root / "music" / "Daft Punk" / "Discovery"
            album_dir.mkdir(parents=True)
            (album_dir / "01 - One More Time.mp3").write_bytes(b"ID3" + b"\x00" * 128)
            (album_dir / "02 - Aerodynamic.flac").write_bytes(b"fLaC" + b"\x00" * 128)
            (album_dir / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
            (album_dir / "notes.txt").write_text("ignore", encoding="utf-8")

            dirs = [MediaDir(path=str(root / "music"), content_type="music")]
            music = MusicLibrary(dirs, cache_dir=root / "cache")
            tracks = music.scan()
            self.assertEqual(len(tracks), 2)
            self.assertEqual(tracks[0].title, "One More Time")
            self.assertEqual(tracks[0].artist, "Daft Punk")
            self.assertEqual(tracks[0].album, "Discovery")
            self.assertEqual(tracks[0].track_no, 1)
            self.assertTrue(tracks[0].has_cover)
            self.assertNotIn("path", tracks[0].to_dict())
            self.assertNotIn("cover_path", tracks[0].to_dict())

            payload = build_music_payload(tracks)
            self.assertEqual(len(payload["albums"]), 1)
            self.assertEqual(payload["albums"][0]["track_count"], 2)
            self.assertEqual(len(payload["artists"]), 1)

            # Video scanner skips music folders completely.
            vlib = Library(dirs)
            self.assertEqual(vlib.scan(force=True), [])

    def test_ffprobe_tags_are_parsed_and_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mdir = root / "music"
            mdir.mkdir()
            (mdir / "song.mp3").write_bytes(b"ID3" + b"\x00" * 64)

            probe_json = json.dumps({
                "format": {
                    "duration": "215.4",
                    "tags": {
                        "TITLE": "Nightcall",
                        "ARTIST": "Kavinsky",
                        "ALBUM": "OutRun",
                        "TRACK": "3/13",
                        "DATE": "2013-02-22",
                        "GENRE": "Synthwave",
                    },
                }
            })
            fake_proc = subprocess.CompletedProcess(args=["ffprobe"], returncode=0, stdout=probe_json, stderr="")
            dirs = [MediaDir(path=str(mdir), content_type="music")]
            music = MusicLibrary(dirs, cache_dir=root / "cache", ffprobe_bin="/usr/bin/ffprobe")
            with mock.patch("litejelly.music.subprocess.run", return_value=fake_proc) as run_mock:
                tracks = music.scan()
                self.assertEqual(run_mock.call_count, 1)
                self.assertEqual(tracks[0].title, "Nightcall")
                self.assertEqual(tracks[0].artist, "Kavinsky")
                self.assertEqual(tracks[0].album, "OutRun")
                self.assertEqual(tracks[0].track_no, 3)
                self.assertEqual(tracks[0].year, 2013)
                self.assertAlmostEqual(tracks[0].duration, 215.4, places=1)

                # Rescanning unchanged file uses the cached tags without calling ffprobe.
                music.scan()
                self.assertEqual(run_mock.call_count, 1)


class MusicHttpRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        m1 = root / "music_a" / "Artist A" / "Album A"
        m2 = root / "music_b" / "Artist B" / "Album B"
        m1.mkdir(parents=True)
        m2.mkdir(parents=True)
        (m1 / "01 - Alpha.mp3").write_bytes(b"0123456789" * 100)
        (m1 / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        (m2 / "01 - Beta.mp3").write_bytes(b"abcdefghij" * 100)

        static_src = Path(__file__).resolve().parent.parent / "static"
        (root / "static").symlink_to(static_src)

        cfg = Config(
            app_dir=root,
            port=0,
            host="127.0.0.1",
            media_dirs=[
                MediaDir(path=str(root / "music_a"), content_type="music"),
                MediaDir(path=str(root / "music_b"), content_type="music"),
            ],
            require_viewer_login=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.music.scan()
        self.alice = self.app.progress.create_user(
            "alice", hash_password("PassAlice1!"),
            allow_all_dirs=False, allowed_roots=[str((root / "music_a").resolve())],
        )
        self.httpd = create_server(self.app)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, *, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            res = conn.getresponse()
            raw = res.read()
            cookie = (res.getheader("Set-Cookie") or "").split(";", 1)[0]
            return res.status, dict(res.getheaders()), raw, cookie
        finally:
            conn.close()

    def test_music_auth_isolation_cover_range_stream_and_config(self):
        st, _h, raw, _c = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["has_music"])

        st, _h, _raw, _c = self._req("GET", "/api/music/library")
        self.assertEqual(st, 401)

        st, _h, _raw, _c = self._req("GET", "/music")
        self.assertEqual(st, 200)

        st, _h, _raw, alice_cookie = self._req(
            "POST", "/api/auth/login",
            body=json.dumps({"username": "alice", "password": "PassAlice1!"}),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        self.assertEqual(st, 200)
        auth = {"Cookie": alice_cookie}

        # Alice only sees music_a, never music_b.
        st, _h, raw, _c = self._req("GET", "/api/music/library", headers=auth)
        self.assertEqual(st, 200)
        lib = json.loads(raw)
        self.assertEqual([t["title"] for t in lib["tracks"]], ["Alpha"])
        alpha_id = lib["tracks"][0]["id"]
        beta_id = next(t.id for t in self.app.music.tracks if t.title == "Beta")

        # Disallowed track returns 404.
        st, _h, _raw, _c = self._req("GET", f"/media/music?id={beta_id}", headers=auth)
        self.assertEqual(st, 404)

        # Range request returns 206 with exact bytes.
        st, hdrs, raw, _c = self._req("GET", f"/media/music?id={alpha_id}", headers={**auth, "Range": "bytes=0-9"})
        self.assertEqual(st, 206)
        self.assertEqual(raw, b"0123456789")
        self.assertEqual(hdrs.get("Content-Range"), "bytes 0-9/1000")

        # Cover serves PNG bytes.
        st, hdrs, raw, _c = self._req("GET", f"/api/music/cover?id={alpha_id}", headers=auth)
        self.assertEqual(st, 200)
        self.assertTrue(raw.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
