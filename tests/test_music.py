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
from litejelly.music import MusicLibrary, build_music_payload, format_quality_badge, parse_lrc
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

    def test_hires_badges_dsd_transcode_flag_and_mutagen_embedded_cover(self):
        self.assertEqual(
            format_quality_badge(".flac", codec="flac", sample_rate=96000, bit_depth=24),
            (True, True, "24-bit/96 kHz FLAC"),
        )
        self.assertEqual(
            format_quality_badge(".flac", codec="flac", sample_rate=44100, bit_depth=16),
            (True, False, "16-bit/44.1 kHz FLAC"),
        )
        self.assertEqual(
            format_quality_badge(".mp3", codec="mp3", bitrate=320000),
            (False, False, "320 kbps MP3"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mdir = root / "music"
            mdir.mkdir()
            (mdir / "master.flac").write_bytes(b"fLaC" + b"\x00" * 64)
            (mdir / "tape.dsf").write_bytes(b"DSD " + b"\x00" * 64)

            class _FakePic:
                data = b"\x89PNG\r\n\x1a\n" + b"pic"
                mime = "image/png"

            class _FakeAudio:
                pictures = [_FakePic()]
                tags = None
                info = mock.Mock(length=180.0, sample_rate=96000, bits_per_sample=24, bitrate=2800000, codec="flac")

            class _FakeEasy:
                def get(self, key):
                    return {"title": ["Masterpiece"], "artist": ["HiRes Artist"], "album": ["Studio"], "tracknumber": ["1/5"]}.get(key)

            fake_mutagen = mock.Mock()
            fake_mutagen.File.side_effect = lambda _p, easy=False: _FakeEasy() if easy else _FakeAudio()

            dirs = [MediaDir(path=str(mdir), content_type="music")]
            music = MusicLibrary(dirs, cache_dir=root / "cache")
            with mock.patch("litejelly.music.MUTAGEN_AVAILABLE", True), \
                 mock.patch("litejelly.music.mutagen", fake_mutagen):
                tracks = music.scan()
            by_ext = {t.extension: t for t in tracks}
            self.assertTrue(by_ext["flac"].hi_res)
            self.assertEqual(by_ext["flac"].quality_badge, "24-bit/96 kHz FLAC")
            self.assertTrue(by_ext["flac"].has_cover)
            self.assertFalse(by_ext["flac"].needs_transcode)
            self.assertTrue(by_ext["dsf"].needs_transcode)

    def test_ffprobe_extracts_embedded_cover_via_ffmpeg_when_mutagen_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mdir = root / "music"
            mdir.mkdir()
            (mdir / "song.flac").write_bytes(b"fLaC" + b"\x00" * 64)

            probe_json = json.dumps({
                "format": {"duration": "240.0", "tags": {"TITLE": "Art Track", "ARTIST": "Tester"}},
                "streams": [
                    {"codec_type": "audio", "codec_name": "flac", "sample_rate": "96000", "bits_per_raw_sample": "24"},
                    {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
                ],
            })

            def _fake_run(cmd, **_kwargs):
                if cmd[0] == "/usr/bin/ffprobe":
                    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=probe_json, stderr="")
                # Simulate ffmpeg writing extracted cover art to the output path.
                Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0cover")
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

            dirs = [MediaDir(path=str(mdir), content_type="music")]
            music = MusicLibrary(dirs, cache_dir=root / "cache", ffprobe_bin="/usr/bin/ffprobe", ffmpeg_bin="/usr/bin/ffmpeg")
            with mock.patch("litejelly.music.MUTAGEN_AVAILABLE", False), \
                 mock.patch("litejelly.music.subprocess.run", side_effect=_fake_run) as run_mock:
                tracks = music.scan()
                self.assertEqual(len(tracks), 1)
                self.assertTrue(tracks[0].has_cover)
                self.assertTrue(tracks[0].hi_res)
                self.assertEqual(tracks[0].quality_badge, "24-bit/96 kHz FLAC")
                self.assertEqual(run_mock.call_count, 2)
                self.assertIn("-map", run_mock.call_args_list[1].args[0])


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

        # Invalid transcode format returns 400; missing ffmpeg returns 503.
        st, _h, _raw, _c = self._req("GET", f"/media/music?id={alpha_id}&transcode=ogg", headers=auth)
        self.assertEqual(st, 400)
        with mock.patch.object(self.app.tools, "ffmpeg", None):
            st, _h, _raw, _c = self._req("GET", f"/media/music?id={alpha_id}&transcode=flac", headers=auth)
            self.assertEqual(st, 503)

        # Cover serves PNG bytes.
        st, hdrs, raw, _c = self._req("GET", f"/api/music/cover?id={alpha_id}", headers=auth)
        self.assertEqual(st, 200)
        self.assertTrue(raw.startswith(b"\x89PNG"))

    def test_playlists_isolation_state_sync_and_lrc_lyrics(self):
        # Add Bob with full access to verify playlist isolation.
        self.app.progress.create_user("bob", hash_password("PassBob1!"))
        lrc_path = Path(self.app.music.tracks[0].path).with_suffix(".lrc")
        lrc_path.write_text("[ar:Artist A]\n[00:05.50]First line\n[00:12.00][00:24.00]Chorus\n", encoding="utf-8")

        _, _, _, alice_cookie = self._req(
            "POST", "/api/auth/login",
            body=json.dumps({"username": "alice", "password": "PassAlice1!"}),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        _, _, _, bob_cookie = self._req(
            "POST", "/api/auth/login",
            body=json.dumps({"username": "bob", "password": "PassBob1!"}),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        write_alice = {
            "Cookie": alice_cookie,
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        write_bob = {
            "Cookie": bob_cookie,
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.port}",
        }

        alpha_id = next(t.id for t in self.app.music.tracks if t.title == "Alpha")
        beta_id = next(t.id for t in self.app.music.tracks if t.title == "Beta")

        # Synced LRC lyrics route
        st, _h, raw, _c = self._req("GET", f"/api/music/lyrics?id={alpha_id}", headers={"Cookie": alice_cookie})
        self.assertEqual(st, 200)
        lyr = json.loads(raw)
        self.assertTrue(lyr["found"])
        self.assertTrue(lyr["synced"])
        self.assertEqual([line["time"] for line in lyr["lines"]], [5.5, 12.0, 24.0])
        self.assertEqual(lyr["lines"][2]["text"], "Chorus")

        # Plain text LRC fallback
        self.assertEqual(parse_lrc("Line one\nLine two"), {
            "synced": False,
            "lines": [{"time": None, "text": "Line one"}, {"time": None, "text": "Line two"}],
        })

        # Create playlist for Alice, add Alpha, reject disallowed Beta.
        st, _h, raw, _c = self._req(
            "POST", "/api/music/playlists",
            body=json.dumps({"action": "create", "name": "Favorites"}),
            headers=write_alice,
        )
        self.assertEqual(st, 200)
        pl_id = json.loads(raw)["playlist"]["id"]

        st, _h, raw, _c = self._req(
            "POST", "/api/music/playlists/items",
            body=json.dumps({"action": "add", "playlist_id": pl_id, "track_id": alpha_id}),
            headers=write_alice,
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["playlist"]["track_ids"], [alpha_id])

        st, _h, _raw, _c = self._req(
            "POST", "/api/music/playlists/items",
            body=json.dumps({"action": "add", "playlist_id": pl_id, "track_id": beta_id}),
            headers=write_alice,
        )
        self.assertEqual(st, 404)

        # Bob cannot see, rename, or delete Alice's playlist.
        st, _h, raw, _c = self._req("GET", "/api/music/playlists", headers={"Cookie": bob_cookie})
        self.assertEqual(json.loads(raw)["playlists"], [])
        st, _h, _raw, _c = self._req(
            "POST", "/api/music/playlists",
            body=json.dumps({"action": "delete", "id": pl_id}),
            headers=write_bob,
        )
        self.assertEqual(st, 404)

        # Rename, remove track, and delete.
        st, _h, raw, _c = self._req(
            "POST", "/api/music/playlists",
            body=json.dumps({"action": "rename", "id": pl_id, "name": "Road Trip"}),
            headers=write_alice,
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["playlist"]["name"], "Road Trip")

        st, _h, raw, _c = self._req(
            "POST", "/api/music/playlists/items",
            body=json.dumps({"action": "remove", "playlist_id": pl_id, "track_id": alpha_id}),
            headers=write_alice,
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["playlist"]["track_ids"], [])

        # Per-viewer playback state persistence & clamping.
        st, _h, raw, _c = self._req(
            "POST", "/api/music/state",
            body=json.dumps({
                "last_track_id": alpha_id, "position": 42.5, "volume": 2.5,
                "shuffle": True, "repeat_mode": "one",
            }),
            headers=write_alice,
        )
        self.assertEqual(st, 200)
        saved = json.loads(raw)["state"]
        self.assertEqual(saved["volume"], 1.0)
        self.assertTrue(saved["shuffle"])
        self.assertEqual(saved["repeat_mode"], "one")

        st, _h, raw, _c = self._req("GET", "/api/music/state", headers={"Cookie": bob_cookie})
        self.assertEqual(json.loads(raw)["state"]["last_track_id"], "")

        st, _h, raw, _c = self._req(
            "POST", "/api/music/playlists",
            body=json.dumps({"action": "delete", "id": pl_id}),
            headers=write_alice,
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["removed"])

    def test_embedded_lyrics_extraction_and_sidecar_priority(self):
        from types import SimpleNamespace
        from unittest import mock
        import litejelly.music as music_mod

        fake_vorbis = SimpleNamespace(tags={"LYRICS": ["[00:01.00]Embedded line one\n[00:05.00]Line two"]})
        fake_mutagen = SimpleNamespace(File=lambda _p: fake_vorbis)
        with mock.patch.object(music_mod, "MUTAGEN_AVAILABLE", True), mock.patch.object(music_mod, "mutagen", fake_mutagen):
            out = music_mod.extract_embedded_lyrics("/tmp/song.flac")
            self.assertIn("Embedded line one", out)
            parsed = music_mod.parse_lrc(out)
            self.assertTrue(parsed["synced"])
            self.assertEqual(parsed["lines"][0]["time"], 1.0)

            fake_sylt = SimpleNamespace(tags={"SYLT::eng": SimpleNamespace(text=[("Hello", 2500), ("World", 6000)])})
            fake_mutagen.File = lambda _p: fake_sylt
            sylt_out = music_mod.extract_embedded_lyrics("/tmp/song.mp3")
            self.assertEqual(sylt_out, "[00:02.50]Hello\n[00:06.00]World")

            fake_mp4 = SimpleNamespace(tags={"\xa9lyr": ["Plain verse"]})
            fake_mutagen.File = lambda _p: fake_mp4
            self.assertEqual(music_mod.extract_embedded_lyrics("/tmp/song.m4a"), "Plain verse")

            # Fallback through /api/music/lyrics when no sidecar .lrc exists
            beta = next(t for t in self.app.music.tracks if t.title == "Beta")
            self.app.progress.update_user(self.alice["id"], allow_all_dirs=True)
            st, _h, _raw, alice_cookie = self._req(
                "POST", "/api/auth/login",
                body=json.dumps({"username": "alice", "password": "PassAlice1!"}),
                headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
            )
            self.assertEqual(st, 200)
            st, _h, raw, _c = self._req("GET", f"/api/music/lyrics?id={beta.id}", headers={"Cookie": alice_cookie})
            self.assertEqual(st, 200)
            body = json.loads(raw)
            self.assertTrue(body["found"])
            self.assertEqual(body["source"], "embedded")
            self.assertEqual(body["lines"][0]["text"], "Plain verse")

    def test_online_lyrics_lrclib_cache_search_fallback_and_offline(self):
        from litejelly.music import fetch_online_lyrics

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            calls = []

            def fake_get_hit(url, timeout=5.0):
                calls.append(url)
                return 200, {"syncedLyrics": "[00:01.00]Hello horizon\n[00:05.50]Bright obsidian"}

            res1 = fetch_online_lyrics(
                "Midnight Synth", "Horizon", album="Neon", duration=180,
                cache_dir=cache_dir, fetcher=fake_get_hit,
            )
            self.assertTrue(res1["found"])
            self.assertEqual(res1["source"], "lrclib")
            self.assertTrue(res1["synced"])
            self.assertEqual(res1["lines"][1]["text"], "Bright obsidian")
            self.assertEqual(len(calls), 1)

            # Second call serves straight from disk cache with zero network calls.
            res2 = fetch_online_lyrics(
                "Midnight Synth", "Horizon", album="Neon", duration=180,
                cache_dir=cache_dir, fetcher=fake_get_hit,
            )
            self.assertTrue(res2["found"])
            self.assertEqual(len(calls), 1)

            # /api/get 404 falls back to /api/search and picks synced match.
            search_calls = []

            def fake_search(url, timeout=5.0):
                search_calls.append(url)
                if "/api/get?" in url:
                    return 404, None
                return 200, [
                    {"trackName": "Drift", "artistName": "Echo", "plainLyrics": "Plain only", "duration": 200},
                    {"trackName": "Drift", "artistName": "Echo", "syncedLyrics": "[00:02.00]Synced line", "duration": 201},
                ]

            res3 = fetch_online_lyrics(
                "Echo", "Drift", duration=200, cache_dir=cache_dir, fetcher=fake_search,
            )
            self.assertTrue(res3["found"])
            self.assertTrue(res3["synced"])
            self.assertEqual(res3["lines"][0]["text"], "Synced line")
            self.assertEqual(len(search_calls), 2)

            # Offline failure returns offline=True and does NOT negative-cache.
            off_calls = []

            def fake_offline(url, timeout=5.0):
                off_calls.append(url)
                return 0, None

            res4 = fetch_online_lyrics("Ghost", "Signal", cache_dir=cache_dir, fetcher=fake_offline)
            self.assertFalse(res4["found"])
            self.assertTrue(res4.get("offline"))
            res5 = fetch_online_lyrics("Ghost", "Signal", cache_dir=cache_dir, fetcher=fake_offline)
            self.assertTrue(res5.get("offline"))
            self.assertGreater(len(off_calls), 1)

            # Confirmed 404 miss IS cached to avoid repeated upstream calls.
            miss_calls = []

            def fake_miss(url, timeout=5.0):
                miss_calls.append(url)
                return 404, None

            fetch_online_lyrics("Nobody", "Nothing", cache_dir=cache_dir, fetcher=fake_miss)
            first_count = len(miss_calls)
            fetch_online_lyrics("Nobody", "Nothing", cache_dir=cache_dir, fetcher=fake_miss)
            self.assertEqual(len(miss_calls), first_count)


if __name__ == "__main__":
    unittest.main()
