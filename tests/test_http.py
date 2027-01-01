"""HTTP-level tests against a live server.

These exist because two bugs slipped past unit tests: a POST whose body the
handler never read corrupted the *next* request on the same keep-alive
connection, which only shows up when a real socket is reused.

Run with:  python -m unittest discover -s tests
"""

import http.client
import errno
import json
import logging
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from litejelly import auth, streaming
from litejelly import settings as settings_module
from litejelly.config import load_config
from litejelly.ffmpeg import CapacityLimiter, MediaInfo, popen_quiet
from litejelly.web import Application, create_server

for name in ("litejelly", "litejelly.web", "litejelly.library", "litejelly.admin",
             "litejelly.auth", "litejelly.thumbnails"):
    logging.getLogger(name).setLevel(logging.CRITICAL)

ADMIN_USER = "testadmin"
ADMIN_PASSWORD = "test-password-123"
WRITE_HEADERS = {"Content-Type": "application/json", "X-LiteJelly-Admin": "1"}


class LiveServerTests(unittest.TestCase):
    """Each test drives a real socket so connection reuse is exercised."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        media = root / "media"
        media.mkdir()
        (media / "Some.Show.S01E01.mkv").write_bytes(b"x" * 1024)

        (root / "config.json").write_text(json.dumps({
            "port": 0,
            "host": "127.0.0.1",
            "media_dirs": [str(media)],
        }), encoding="utf-8")

        config, _ = load_config(root)
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        cls.app = Application(config)
        cls.app.library.scan(force=True)

        # A real account, hashed cheaply so the suite stays quick.
        cls.app.credentials = auth.Credentials(
            username=ADMIN_USER,
            password_hash=auth.hash_password(ADMIN_PASSWORD, iterations=1000),
        )

        cls.httpd = create_server(cls.app)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        # Viewer login is mandatory once setup completes; sign in a real viewer for tests.
        viewer_user = cls.app.progress.create_user(
            "viewer", auth.hash_password("viewer-pass-1", iterations=1000),
            display_name="Viewer", role="member",
        )
        cls.viewer_profile_id = int(viewer_user["profile_id"])
        _vc = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        _vc.request(
            "POST", "/api/auth/login",
            body=json.dumps({"username": "viewer", "password": "viewer-pass-1"}),
            headers=WRITE_HEADERS,
        )
        _vr = _vc.getresponse()
        _vr.read()
        cls.viewer_cookie = (_vr.getheader("Set-Cookie") or "").split(";", 1)[0]
        _vc.close()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.shutdown()
        cls._tmp.cleanup()

    def setUp(self):
        self.app.throttle.record_success("127.0.0.1")
        self.app._last_rescan = None

    def connect(self):
        viewer_cookie = self.viewer_cookie

        class _ViewerConn(http.client.HTTPConnection):
            def request(self, method, url, body=None, headers=None, *, encode_chunked=False):
                hdrs = dict(headers or {})
                has_cookie = any(k.lower() == "cookie" for k in hdrs)
                if viewer_cookie and not has_cookie and not url.startswith("/api/admin/"):
                    hdrs["Cookie"] = viewer_cookie
                return super().request(method, url, body=body, headers=hdrs, encode_chunked=encode_chunked)

        return _ViewerConn("127.0.0.1", self.port, timeout=10)

    def sign_in(self, conn, password=ADMIN_PASSWORD, username=ADMIN_USER):
        """Returns the session cookie header value, or None when refused."""
        conn.request("POST", "/api/admin/login",
                     body=json.dumps({"username": username, "password": password}),
                     headers=WRITE_HEADERS)
        response = conn.getresponse()
        raw = response.getheader("Set-Cookie")
        response.read()
        if response.status != 200 or not raw:
            return None
        return raw.split(";")[0]

    def authed(self):
        conn = self.connect()
        cookie = self.sign_in(conn)
        self.assertIsNotNone(cookie, "sign-in failed")
        return conn, cookie

    def video_id(self, conn):
        conn.request("GET", "/api/library")
        return json.loads(conn.getresponse().read())["videos"][0]["id"]

    def test_rebound_host_names_are_refused(self):
        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request("GET", "/api/library", headers={"Host": "attacker.example.com"})
        refused = conn.getresponse()
        refused.read()
        self.assertEqual(refused.status, 421)

        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request("GET", "/api/library", headers={"Host": "litejelly.local:8000"})
        allowed = conn.getresponse()
        allowed.read()
        self.assertEqual(allowed.status, 200)

    def test_restricted_viewer_cannot_identify_outside_their_access(self):
        show = self.app.library.videos[0]
        films_only = {"allowed_categories": ["movies"], "allow_all_dirs": True}
        attempts = [
            {"scope": "file", "video_id": show.id},
            {"scope": "folder", "dir_index": 0, "folder": "guessed-folder"},
        ]
        with mock.patch("litejelly.web.RequestHandler.require_viewer",
                        return_value=(True, films_only)), \
                mock.patch("litejelly.web.apply_library_identify") as writer:
            for attempt in attempts:
                conn = self.connect()
                self.addCleanup(conn.close)
                conn.request("POST", "/api/library/identify", headers=WRITE_HEADERS,
                             body=json.dumps(dict(attempt, kind="anime", title="X")))
                response = conn.getresponse()
                response.read()
                self.assertEqual(response.status, 404, attempt)
        writer.assert_not_called()

    def test_request_log_hides_tokens_and_oauth_codes(self):
        from litejelly.web import _redact_query_secrets
        line = _redact_query_secrets('"GET /media/ext/art?tok=abc&w=3 HTTP/1.1" 200 -')
        self.assertNotIn("abc", line)
        self.assertIn("w=3", line)
        self.assertNotIn("xyz", _redact_query_secrets("GET /cb?code=xyz HTTP/1.1"))

    def test_bulk_progress_marks_allowed_videos_and_skips_the_rest(self):
        video = self.app.library.videos[0]
        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request("POST", "/api/progress/bulk", headers=WRITE_HEADERS, body=json.dumps({
            "items": [{"id": video.id, "duration": 1200}, {"id": "missing"}],
            "finished": True,
        }))
        response = conn.getresponse()
        body = json.loads(response.read())
        self.assertEqual(response.status, 200)
        self.assertEqual(body["updated"], [video.id])
        self.assertTrue(self.app.progress.get(video.id, profile=self.viewer_profile_id)["finished"])

        conn.request("POST", "/api/progress/bulk", headers=WRITE_HEADERS,
                     body=json.dumps({"items": [{"id": video.id}], "finished": False}))
        json.loads(conn.getresponse().read())
        self.assertFalse(self.app.progress.get(video.id, profile=self.viewer_profile_id)["finished"])

    def test_library_is_served(self):
        conn = self.connect()
        conn.request("GET", "/api/library")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read())
        self.assertEqual(len(payload["videos"]), 1)
        conn.close()

    def test_two_direct_viewers_have_independent_ranges(self):
        first = self.connect()
        second = self.connect()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        video_id = self.video_id(first)
        payload = bytes(range(256)) * 4
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            path = Path(directory) / "ranges.mp4"
            path.write_bytes(payload)
            with mock.patch.object(self.app, "resolve_video",
                                   return_value=(self.app.library.videos[0], path)):
                first.request("GET", f"/media/stream?id={video_id}", headers={"Range": "bytes=0-127"})
                second.request("GET", f"/media/stream?id={video_id}", headers={"Range": "bytes=513-768"})
                first_response = first.getresponse()
                second_response = second.getresponse()
                self.assertEqual(first_response.status, 206)
                self.assertEqual(second_response.status, 206)
                self.assertEqual(first_response.getheader("Content-Range"), "bytes 0-127/1024")
                self.assertEqual(second_response.getheader("Content-Range"), "bytes 513-768/1024")
                self.assertEqual(first_response.read(), payload[:128])
                first.close()
                self.assertEqual(second_response.read(), payload[513:769])
                second.close()

    def test_playback_contract_preserves_per_request_options(self):
        connection = self.connect()
        self.addCleanup(connection.close)
        video_id = self.video_id(connection)
        info = MediaInfo(probed=True, duration=3600, container="mp4", video_codec="h264",
                         audio_codec="aac", width=1920, height=1080)
        track = mock.Mock(id="emb:0", burn_in_only=True, label="English")
        track.to_dict.return_value = {"id": "emb:0", "label": "English", "burn_in_only": True}
        resume = {"video_id": video_id, "position": 120, "duration": 3600}
        with mock.patch.object(self.app.tools, "ffmpeg", "fixture-ffmpeg"), \
             mock.patch.object(self.app.tools, "probe", return_value=info), \
             mock.patch.object(self.app.progress, "get", return_value=resume), \
             mock.patch("litejelly.playback.discover_subtitles", return_value=[track]):
            for query, mode in (("", "direct"), ("&quality=720p&level=night&adelay=75", "transcode"),
                                ("&sub=emb:0", "transcode"), ("", "direct")):
                with self.subTest(query=query):
                    connection.request("GET", f"/api/playback?id={video_id}{query}")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    payload = json.loads(response.read())
                    self.assertEqual(payload["id"], video_id)
                    self.assertEqual(payload["duration"], 3600)
                    self.assertEqual(payload["mode"], mode)
                    self.assertEqual(payload["resume"], resume)
                    self.assertEqual(payload["native_seek"], mode == "direct")
                    self.assertEqual(payload["subtitles"], [track.to_dict.return_value])
                    self.assertTrue({"mime", "qualities", "audio_tracks", "next_id", "prev_id"} <= payload.keys())
                    parameters = urllib.parse.parse_qs(urllib.parse.urlsplit(payload["url"]).query)
                    self.assertEqual(parameters["id"], [video_id])
                    if "quality" in query:
                        self.assertEqual(parameters["quality"], ["720p"])
                        self.assertEqual(parameters["level"], ["night"])
                        self.assertEqual(parameters["adelay"], ["75"])
                        self.assertEqual(payload["audio_delay_ms"], 75)
                        self.assertEqual(payload["output_height"], 720)
                    elif "sub=" in query:
                        self.assertEqual(parameters["sub"], ["emb:0"])
                        self.assertEqual(payload["badge"], "Burning in English")
                    else:
                        self.assertNotIn("quality", parameters)
                        self.assertNotIn("level", parameters)
                        self.assertNotIn("sub", parameters)

    def test_pipe_viewers_seek_and_disconnect_independently(self):
        """Real sockets and children verify isolation; fixture bytes are not encoded media."""
        children = []
        connections = []
        responses = []
        commands = []
        terminated = {}
        original_terminate = streaming.terminate_process
        lookup = self.connect()
        try:
            video_id = self.video_id(lookup)
        finally:
            lookup.close()

        def spawn(command):
            offset = float(command[command.index("-ss") + 1])
            marker = int(offset) % 251
            script = ("import sys\n"
                      f"chunk = bytes([{marker}]) * 262144\n"
                      "while True:\n"
                      "    sys.stdout.buffer.write(chunk)\n"
                      "    sys.stdout.buffer.flush()\n")
            process = popen_quiet([sys.executable, "-u", "-c", script])
            terminated[process] = threading.Event()
            commands.append(command)
            children.append(process)
            return process

        def terminate(process):
            try:
                original_terminate(process)
            finally:
                if process in terminated:
                    terminated[process].set()

        def open_viewer(offset, quality="auto"):
            connection = self.connect()
            connections.append(connection)
            connection.request("GET", f"/media/transcode?id={video_id}&ss={offset}&quality={quality}")
            response = connection.getresponse()
            responses.append(response)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(512), bytes([offset % 251]) * 512)
            return connection, response

        info = MediaInfo(probed=True, duration=3600, container="mkv", video_codec="h264",
                         audio_codec="aac", width=1920, height=1080)
        with mock.patch.object(self.app.tools, "ffmpeg", "fixture-ffmpeg"), \
             mock.patch.object(self.app.tools, "probe", return_value=info), \
             mock.patch("litejelly.streaming.popen_quiet", side_effect=spawn), \
             mock.patch("litejelly.streaming.terminate_process", side_effect=terminate):
            try:
                first, first_response = open_viewer(600)
                second, second_response = open_viewer(2700, "720p")
                self.assertEqual(len(children), 2)
                self.assertIsNot(children[0], children[1])
                self.assertTrue(all(child.poll() is None for child in children))
                first_response.close()
                first.close()
                self.assertTrue(terminated[children[0]].wait(5))
                self.assertIsNone(children[1].poll())
                self.assertEqual(second_response.read(512), bytes([2700 % 251]) * 512)
                replacement, replacement_response = open_viewer(1200)
                self.assertEqual(len(children), 3)
                self.assertEqual([float(command[command.index("-ss") + 1])
                                  for command in commands], [600, 2700, 1200])
                second_response.close()
                second.close()
                self.assertTrue(terminated[children[1]].wait(5))
                self.assertIsNone(children[2].poll())
                self.assertEqual(replacement_response.read(512), bytes([1200 % 251]) * 512)
            finally:
                for response in responses:
                    response.close()
                for connection in connections:
                    connection.close()
                for child in children:
                    if not terminated[child].wait(5):
                        original_terminate(child)
                self.assertTrue(all(child.poll() is not None for child in children))

    def test_a_player_that_pauses_its_download_is_not_cut_off(self):
        """The player stops reading once it has buffered ahead; the pipe must wait."""
        lookup = self.connect()
        try:
            video_id = self.video_id(lookup)
        finally:
            lookup.close()
        script = ("import sys\nchunk = b'a' * 262144\nwhile True:\n"
                  "    sys.stdout.buffer.write(chunk)\n    sys.stdout.buffer.flush()\n")
        children = []

        def spawn(_command):
            process = popen_quiet([sys.executable, "-u", "-c", script])
            children.append(process)
            return process

        info = MediaInfo(probed=True, duration=3600, container="mkv", video_codec="h264",
                         audio_codec="aac", width=1920, height=1080)
        wanted = 96 * 1024 * 1024
        received = 0
        with mock.patch.object(self.app.tools, "ffmpeg", "fixture-ffmpeg"), \
             mock.patch.object(self.app.tools, "probe", return_value=info), \
             mock.patch("litejelly.streaming.popen_quiet", side_effect=spawn), \
             mock.patch("litejelly.web.RequestHandler.timeout", 1), \
             mock.patch("litejelly.streaming.STREAM_WRITE_TIMEOUT", 10):
            conn = self.connect()
            try:
                conn.request("GET", f"/media/transcode?id={video_id}&ss=60")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                response.read(512)
                # Longer than the request timeout, so a send that still obeyed it would fail.
                threading.Event().wait(2.5)
                while received < wanted:
                    data = response.read(1 << 20)
                    if not data:
                        break
                    received += len(data)
            finally:
                conn.close()
                for child in children:
                    streaming.terminate_process(child)
        self.assertGreaterEqual(received, wanted, "the server ended the stream while the reader paused")

    def test_a_failed_progress_write_is_reported_and_the_server_carries_on(self):
        conn = self.connect()
        self.addCleanup(conn.close)
        video_id = self.video_id(conn)
        full = sqlite3.OperationalError("database or disk is full")
        with mock.patch.object(self.app.progress, "save", side_effect=full):
            conn.request("POST", "/api/progress", headers={"Content-Type": "application/json"},
                         body=json.dumps({"id": video_id, "position": 30, "duration": 100}))
            response = conn.getresponse()
            self.assertEqual(response.status, 500)
            self.assertEqual(json.loads(response.read())["error"], "Internal server error")
        conn.request("GET", "/api/library")
        response = conn.getresponse()
        self.assertEqual(response.status, 200, "the same connection must keep working")
        response.read()

    def test_a_password_change_that_cannot_be_saved_changes_nothing(self):
        conn, cookie = self.authed()
        self.addCleanup(conn.close)
        before = self.app.credentials
        with mock.patch("litejelly.auth.os.replace",
                        side_effect=OSError(errno.ENOSPC, "No space left on device")):
            conn.request("POST", "/api/admin/password", headers=dict(WRITE_HEADERS, Cookie=cookie),
                         body=json.dumps({"current_password": ADMIN_PASSWORD,
                                          "new_password": "a-different-password"}))
            response = conn.getresponse()
            self.assertEqual(response.status, 500)
            response.read()
        self.assertIs(self.app.credentials, before)
        self.assertEqual(list(self.app.config.app_dir.glob("credentials.json*")), [])
        conn.request("GET", "/api/admin/settings", headers={"Cookie": cookie})
        response = conn.getresponse()
        self.assertEqual(response.status, 200, "existing sessions must survive")
        response.read()
        other = self.connect()
        self.addCleanup(other.close)
        self.assertIsNotNone(self.sign_in(other), "the old password must still work")

    def test_applying_settings_does_not_interrupt_a_running_stream(self):
        lookup = self.connect()
        try:
            video_id = self.video_id(lookup)
        finally:
            lookup.close()
        children = []
        script = ("import sys\nchunk = b'a' * 262144\nwhile True:\n"
                  "    sys.stdout.buffer.write(chunk)\n    sys.stdout.buffer.flush()\n")

        def spawn(_command):
            process = popen_quiet([sys.executable, "-u", "-c", script])
            children.append(process)
            return process

        info = MediaInfo(probed=True, duration=3600, container="mkv", video_codec="h264",
                         audio_codec="aac", width=1920, height=1080)
        old_tools = self.app.tools
        limiter = old_tools.transcode_sem
        conn = self.connect()
        response = None
        try:
            with mock.patch.object(old_tools, "ffmpeg", "fixture-ffmpeg"), \
                 mock.patch.object(old_tools, "probe", return_value=info), \
                 mock.patch("litejelly.streaming.popen_quiet", side_effect=spawn):
                conn.request("GET", f"/media/transcode?id={video_id}&ss=60")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                response.read(512)
                self.app.apply_config(self.app.config)
            self.assertIsNot(self.app.tools, old_tools)
            self.assertIs(self.app.tools.transcode_sem, limiter)
            self.assertIsNone(children[0].poll(), "the stream's process must keep running")
            self.assertEqual(len(response.read(262144)), 262144)
            self.assertTrue(limiter.acquire(blocking=False))
            try:
                self.assertFalse(limiter.acquire(blocking=False),
                                 "the running stream must still hold its slot")
            finally:
                limiter.release()
        finally:
            if response is not None:
                response.close()
            conn.close()
            for child in children:
                try:
                    child.wait(timeout=5)
                except Exception:
                    child.kill()
                    child.wait(timeout=5)
        self.assertTrue(all(child.poll() is not None for child in children))

    def test_busy_pipe_limit_does_not_block_direct_playback(self):
        connection = self.connect()
        self.addCleanup(connection.close)
        video_id = self.video_id(connection)
        with mock.patch.object(self.app.tools, "ffmpeg", "fixture-ffmpeg"), \
             mock.patch.object(self.app.tools, "probe", return_value=MediaInfo()), \
             mock.patch.object(self.app.tools.transcode_sem, "acquire", return_value=False), \
             mock.patch("litejelly.streaming.popen_quiet") as spawn:
            connection.request("GET", f"/media/transcode?id={video_id}")
            response = connection.getresponse()
            self.assertEqual(response.status, 503)
            self.assertEqual(response.getheader("Retry-After"), "5")
            response.read()
            connection.request("GET", f"/media/stream?id={video_id}", headers={"Range": "bytes=0-31"})
            response = connection.getresponse()
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), b"x" * 32)
            spawn.assert_not_called()

    def test_head_pipe_request_does_not_spawn_or_acquire_capacity(self):
        connection = self.connect()
        self.addCleanup(connection.close)
        video_id = self.video_id(connection)
        with mock.patch.object(self.app.tools, "ffmpeg", "fixture-ffmpeg"), \
             mock.patch.object(self.app.tools, "probe", return_value=MediaInfo()), \
             mock.patch.object(self.app.tools.transcode_sem, "acquire") as acquire, \
             mock.patch("litejelly.streaming.popen_quiet") as spawn:
            connection.request("HEAD", f"/media/transcode?id={video_id}")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), b"")
            acquire.assert_not_called()
            spawn.assert_not_called()

    def test_failed_pipe_start_releases_its_capacity(self):
        connection = self.connect()
        self.addCleanup(connection.close)
        video_id = self.video_id(connection)
        limiter = CapacityLimiter(1)
        with mock.patch.object(self.app.tools, "ffmpeg", "fixture-ffmpeg"), \
             mock.patch.object(self.app.tools, "probe", return_value=MediaInfo()), \
             mock.patch.object(self.app.tools, "transcode_sem", limiter), \
             mock.patch("litejelly.streaming.popen_quiet", side_effect=OSError("fixture failure")):
            connection.request("GET", f"/media/transcode?id={video_id}")
            response = connection.getresponse()
            self.assertEqual(response.status, 500)
            response.read()
            self.assertTrue(limiter.acquire(timeout=2))
            limiter.release()

    def test_post_body_does_not_corrupt_the_next_request(self):
        # /api/rescan ignores its body. Left unread, the next request on the
        # connection parsed it as a request line and returned 501.
        conn = self.connect()
        conn.request("POST", "/api/rescan", body=json.dumps({"unused": True}),
                     headers={"Content-Type": "application/json"})
        self.assertEqual(conn.getresponse().read() and 200, 200)

        conn.request("GET", "/api/library")
        second = conn.getresponse()
        self.assertEqual(second.status, 200, "connection was left out of sync")
        second.read()
        conn.close()

    def test_rejected_post_does_not_corrupt_the_next_request(self):
        conn = self.connect()
        conn.request("POST", "/api/admin/settings",
                     body=json.dumps({"server_name": "Nope"}),
                     headers={"Content-Type": "application/json"})
        first = conn.getresponse()
        self.assertEqual(first.status, 401)  # not signed in
        first.read()

        conn.request("GET", "/api/config")
        second = conn.getresponse()
        self.assertEqual(second.status, 200, "connection was left out of sync")
        second.read()
        conn.close()

    def test_invalid_json_body_does_not_corrupt_the_next_request(self):
        conn = self.connect()
        conn.request("POST", "/api/progress", body="{not json",
                     headers={"Content-Type": "application/json"})
        first = conn.getresponse()
        self.assertEqual(first.status, 400)
        first.read()

        conn.request("GET", "/api/config")
        second = conn.getresponse()
        self.assertEqual(second.status, 200, "connection was left out of sync")
        second.read()
        conn.close()

    def test_public_config_exposes_no_paths(self):
        conn = self.connect()
        conn.request("GET", "/api/config")
        payload = json.loads(conn.getresponse().read())
        self.assertNotIn("media_dirs", payload)
        self.assertNotIn("ffmpeg_path", payload)
        self.assertNotIn("admin_token", payload)
        conn.close()

    def test_admin_is_unreachable_without_a_session(self):
        # Loopback is no longer enough; the account is the boundary now.
        conn = self.connect()
        conn.request("GET", "/api/admin/settings")
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.close()

    def test_admin_is_reachable_once_signed_in(self):
        conn, cookie = self.authed()
        conn.request("GET", "/api/admin/settings", headers={"Cookie": cookie})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("media_dirs", json.loads(response.read())["settings"])
        conn.close()

    def test_wrong_password_is_refused(self):
        conn = self.connect()
        self.assertIsNone(self.sign_in(conn, password="not-the-password"))
        conn.close()

    def test_wrong_username_is_refused(self):
        conn = self.connect()
        self.assertIsNone(self.sign_in(conn, username="someone-else"))
        conn.close()

    def test_session_cookie_is_http_only(self):
        conn = self.connect()
        conn.request("POST", "/api/admin/login",
                     body=json.dumps({"username": ADMIN_USER,
                                      "password": ADMIN_PASSWORD}),
                     headers=WRITE_HEADERS)
        response = conn.getresponse()
        raw = response.getheader("Set-Cookie")
        response.read()
        self.assertIn("HttpOnly", raw)
        self.assertIn("SameSite=Strict", raw)
        conn.close()

    def test_forged_cookie_is_refused(self):
        conn = self.connect()
        conn.request("GET", "/api/admin/settings",
                     headers={"Cookie": "litejelly_admin=made-up-token"})
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.close()

    def test_signing_out_invalidates_the_session(self):
        conn, cookie = self.authed()
        conn.request("POST", "/api/admin/logout", body="{}",
                     headers=dict(WRITE_HEADERS, Cookie=cookie))
        conn.getresponse().read()

        conn.request("GET", "/api/admin/settings", headers={"Cookie": cookie})
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.close()

    def test_session_endpoint_reports_login_state(self):
        conn = self.connect()
        conn.request("GET", "/api/admin/session")
        payload = json.loads(conn.getresponse().read())
        self.assertEqual(payload["state"], "login")
        self.assertNotIn("password_hash", json.dumps(payload))
        conn.close()

    def test_setup_is_refused_once_an_account_exists(self):
        conn = self.connect()
        conn.request("POST", "/api/admin/setup",
                     body=json.dumps({"username": "intruder",
                                      "password": "password123"}),
                     headers=WRITE_HEADERS)
        response = conn.getresponse()
        self.assertEqual(response.status, 409)
        response.read()
        conn.close()
        self.assertEqual(self.app.credentials.username, ADMIN_USER)

    def test_admin_write_needs_a_same_origin_marker(self):
        conn, cookie = self.authed()
        conn.request("POST", "/api/admin/settings",
                     body=json.dumps({"server_name": "Den"}),
                     headers={"Content-Type": "application/json",
                              "Cookie": cookie,
                              "Origin": "http://evil.example"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_repeated_failures_lock_the_address_out(self):
        conn = self.connect()
        for _ in range(auth.MAX_FAILURES):
            self.sign_in(conn, password="wrong")
        conn.request("POST", "/api/admin/login",
                     body=json.dumps({"username": ADMIN_USER,
                                      "password": ADMIN_PASSWORD}),
                     headers=WRITE_HEADERS)
        response = conn.getresponse()
        # Even the right password is refused while locked out.
        self.assertEqual(response.status, 429)
        response.read()
        conn.close()

    def test_unknown_route_is_a_json_404(self):
        conn = self.connect()
        conn.request("GET", "/api/nope")
        response = conn.getresponse()
        self.assertEqual(response.status, 404)
        self.assertIn("error", json.loads(response.read()))
        conn.close()

    def test_logs_endpoint_reports_the_current_verbosity(self):
        conn, cookie = self.authed()
        conn.request("GET", "/api/admin/logs?lines=10", headers={"Cookie": cookie})
        payload = json.loads(conn.getresponse().read())
        self.assertIn("entries", payload)
        self.assertEqual(payload["verbosity_options"], ["info", "debug", "trace"])
        conn.close()

    def test_logs_endpoint_is_admin_guarded(self):
        # Log lines carry absolute paths, so they are not public.
        conn = self.connect()
        conn.request("GET", "/api/admin/logs")
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.close()

    def test_log_line_limit_is_capped(self):
        conn, cookie = self.authed()
        conn.request("GET", "/api/admin/logs?lines=999999", headers={"Cookie": cookie})
        payload = json.loads(conn.getresponse().read())
        self.assertLessEqual(len(payload["entries"]), 2000)
        conn.close()

    def test_bad_line_count_falls_back(self):
        conn, cookie = self.authed()
        conn.request("GET", "/api/admin/logs?lines=plenty", headers={"Cookie": cookie})
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()

    def test_directory_browser_is_admin_guarded(self):
        # Otherwise it is a filesystem listing for anyone on the network.
        conn = self.connect()
        conn.request("GET", "/api/admin/browse")
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.close()

    def test_log_requests_are_not_themselves_logged(self):
        # Auto-refresh polls this endpoint; logging it would bury the content.
        conn, cookie = self.authed()
        conn.request("GET", "/api/admin/logs?lines=5", headers={"Cookie": cookie})
        first = json.loads(conn.getresponse().read())["entries"]
        conn.request("GET", "/api/admin/logs?lines=5", headers={"Cookie": cookie})
        second = json.loads(conn.getresponse().read())["entries"]
        conn.close()
        self.assertEqual(len(first), len(second))

    def test_range_request_returns_partial_content(self):
        conn = self.connect()
        conn.request("GET", "/api/library")
        video_id = json.loads(conn.getresponse().read())["videos"][0]["id"]

        conn.request("GET", "/media/stream?id=" + video_id,
                     headers={"Range": "bytes=0-99"})
        response = conn.getresponse()
        self.assertEqual(response.status, 206)
        self.assertEqual(len(response.read()), 100)
        conn.close()

    def test_seekpoint_forwards_the_direction(self):
        conn = self.connect()
        conn.request("GET", "/api/library")
        video_id = json.loads(conn.getresponse().read())["videos"][0]["id"]

        tools = self.app.tools
        seen = []
        original = (tools.probe, tools.seek_landing, tools.ffmpeg)
        tools.probe = lambda path: MediaInfo(
            duration=600.0, container="matroska", video_codec="h264",
            audio_codec="aac", probed=True)
        tools.seek_landing = lambda path, target, forward=False: (
            seen.append(forward) or (50.0 if forward else 40.0))
        tools.ffmpeg = tools.ffmpeg or "ffmpeg"
        try:
            conn.request("GET", f"/api/seekpoint?id={video_id}&t=47.5&dir=forward")
            ahead = json.loads(conn.getresponse().read())
            conn.request("GET", f"/api/seekpoint?id={video_id}&t=47.5")
            behind = json.loads(conn.getresponse().read())
        finally:
            tools.probe, tools.seek_landing, tools.ffmpeg = original
            conn.close()

        self.assertEqual(seen, [True, False])
        self.assertEqual((ahead["start"], ahead["direction"]), (50.0, "forward"))
        self.assertEqual((behind["start"], behind["direction"]), (40.0, "backward"))

    def test_settings_export_is_admin_guarded(self):
        # settings.json names every media directory on the machine.
        conn = self.connect()
        conn.request("GET", "/api/admin/settings/export")
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.close()

    def test_settings_export_downloads_a_named_file(self):
        conn, cookie = self.authed()
        conn.request("GET", "/api/admin/settings/export", headers={"Cookie": cookie})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        disposition = response.getheader("Content-Disposition") or ""
        payload = json.loads(response.read())
        conn.close()
        self.assertIn("attachment", disposition)
        self.assertIn(".json", disposition)
        self.assertIsInstance(payload, dict)
        self.assertNotIn("password_hash", json.dumps(payload))

    def test_settings_import_applies_a_backup(self):
        conn, cookie = self.authed()
        conn.request("POST", "/api/admin/settings/import",
                     body=json.dumps({"settings": {"server_name": "Restored"}}),
                     headers=dict(WRITE_HEADERS, Cookie=cookie))
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read())
        conn.close()
        self.assertTrue(payload["ok"])
        self.assertEqual(self.app.config.server_name, "Restored")

    def test_settings_import_refuses_rubbish(self):
        conn, cookie = self.authed()
        before = self.app.config.server_name
        conn.request("POST", "/api/admin/settings/import",
                     body=json.dumps({"settings": {"port": "not a port"}}),
                     headers=dict(WRITE_HEADERS, Cookie=cookie))
        response = conn.getresponse()
        self.assertEqual(response.status, 400)
        self.assertIn("errors", json.loads(response.read()))
        conn.close()
        self.assertEqual(self.app.config.server_name, before)

    def test_a_settings_change_that_cannot_apply_is_not_kept(self):
        conn, cookie = self.authed()
        self.addCleanup(conn.close)
        app_dir = self.app.config.app_dir
        before = settings_module.load_overrides(app_dir)
        for path, body in (("/api/admin/settings", {"server_name": "Never applied"}),
                           ("/api/admin/settings/import", {"settings": {"server_name": "Nor this"}})):
            with self.subTest(path=path), \
                 mock.patch.object(self.app, "apply_config", side_effect=RuntimeError("broken")):
                conn.request("POST", path, body=json.dumps(body),
                             headers=dict(WRITE_HEADERS, Cookie=cookie))
                response = conn.getresponse()
                self.assertEqual(response.status, 500)
                self.assertIn("previous ones are still in use",
                              " ".join(json.loads(response.read())["errors"]))
                self.assertEqual(settings_module.load_overrides(app_dir), before)

    def test_settings_import_is_admin_guarded(self):
        conn = self.connect()
        conn.request("POST", "/api/admin/settings/import",
                     body=json.dumps({"settings": {"server_name": "Hijacked"}}),
                     headers=WRITE_HEADERS)
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.close()

    def test_metadata_endpoints_are_admin_guarded(self):
        conn = self.connect()
        for path in ("/api/admin/metadata/clear", "/api/admin/metadata/forget",
                     "/api/admin/metadata/test"):
            conn.request("POST", path, body="{}", headers=WRITE_HEADERS)
            response = conn.getresponse()
            self.assertEqual(response.status, 401, path)
            response.read()
        conn.close()

    def test_key_check_reports_the_providers_answer(self):
        conn, cookie = self.authed()
        self.addCleanup(conn.close)
        headers = dict(WRITE_HEADERS, Cookie=cookie)
        answer = {"ok": False, "state": "rejected", "detail": "TMDb: Invalid API key"}
        with mock.patch("litejelly.admin_routes.check_key", return_value=answer) as check:
            conn.request("POST", "/api/admin/metadata/test", headers=headers,
                         body=json.dumps({"provider": "tmdb", "key": " typed-key "}))
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), answer)
            check.assert_called_once_with("tmdb", "typed-key")
            for body in ({"provider": "elsewhere", "key": "k"}, {"provider": "omdb", "key": ""},
                         {"provider": "omdb", "key": "has space"}):
                conn.request("POST", "/api/admin/metadata/test", headers=headers,
                             body=json.dumps(body))
                response = conn.getresponse()
                self.assertEqual(response.status, 400, body)
                response.read()
            self.assertEqual(check.call_count, 1)

    def test_metadata_clear_reports_when_lookups_are_off(self):
        # Online metadata is opt-in, so there is nothing cached to clear.
        conn, cookie = self.authed()
        conn.request("POST", "/api/admin/metadata/clear", body="{}",
                     headers=dict(WRITE_HEADERS, Cookie=cookie))
        response = conn.getresponse()
        self.assertEqual(response.status, 503)
        response.read()
        conn.close()

    def test_admin_settings_lists_shows_for_the_cache_reset(self):
        conn, cookie = self.authed()
        conn.request("GET", "/api/admin/settings", headers={"Cookie": cookie})
        payload = json.loads(conn.getresponse().read())
        conn.close()
        meta = payload["metadata"]
        self.assertIn("records", meta)
        titles = [show["title"] for show in meta["shows"]]
        self.assertIn("Some Show", titles)

    def test_admin_identify_endpoints_require_auth_and_write_nfo(self):
        conn = self.connect()
        conn.request("GET", "/api/admin/library/items")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 401)
        resp.read()
        conn.request("POST", "/api/admin/library/identify", body="{}", headers=WRITE_HEADERS)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 401)
        resp.read()
        conn.close()

        conn, cookie = self.authed()
        self.addCleanup(conn.close)
        headers = dict(WRITE_HEADERS, Cookie=cookie)

        # Reject path traversal on folder identify.
        conn.request("POST", "/api/admin/library/identify", headers=headers,
                     body=json.dumps({"scope": "folder", "dir_index": 0,
                                      "folder": "../outside", "kind": "anime", "title": "Nope"}))
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)
        resp.read()

        conn.request("GET", "/api/admin/library/items", headers={"Cookie": cookie})
        listing = json.loads(conn.getresponse().read())
        self.assertTrue(listing["ok"])
        target_item = next(item for item in listing["items"] if item["title"] == "Some Show")
        target_id = target_item["id"]
        target_path = self.app.library.absolute_path(self.app.library.get(target_id))

        def _restore_fixture():
            nfo = target_path.with_suffix(".nfo")
            if nfo.exists():
                nfo.unlink()
            self.app.library.scan(force=True)

        self.addCleanup(_restore_fixture)

        conn.request("POST", "/api/admin/library/identify", headers=headers,
                     body=json.dumps({"scope": "file", "video_id": target_id,
                                      "kind": "anime", "title": "Renamed Anime",
                                      "season": 2, "episode": 5, "episode_title": "Fifth"}))
        res = conn.getresponse()
        self.assertEqual(res.status, 200)
        body = json.loads(res.read())
        self.assertEqual(body["category"], "anime")
        self.assertTrue(body["nfo"].endswith(".nfo"))

        updated = self.app.library.get(target_id)
        self.assertEqual(updated.category, "anime")
        self.assertEqual(updated.title, "Renamed Anime")
        self.assertEqual(updated.season, 2)
        self.assertEqual(updated.episode, 5)
        self.assertEqual(updated.episode_title, "Fifth")

    def test_infinity_cannot_poison_the_library(self):
        """Measured: json.loads accepts a bare Infinity, max(0.0, inf) keeps it,
        SQLite stores it, and json.dumps writes it back out as Infinity, which
        no browser will parse. One unauthenticated POST broke every client's
        library until the row was deleted by hand."""
        conn = self.connect()
        video_id = self.video_id(conn)

        for bad in ('{"id": "%s", "position": 0, "duration": Infinity}' % video_id,
                    '{"id": "%s", "position": NaN, "duration": 1}' % video_id,
                    '{"id": "%s", "position": -Infinity, "duration": 1}' % video_id):
            conn.request("POST", "/api/progress", body=bad, headers=WRITE_HEADERS)
            response = conn.getresponse()
            self.assertEqual(response.status, 400, bad)
            response.read()

        conn.request("GET", "/api/library")
        payload = conn.getresponse().read().decode()
        conn.close()
        for token in ("Infinity", "NaN"):
            self.assertNotIn(token, payload, "the library must stay parseable")
        json.loads(payload, parse_constant=_no_constants)

    def test_a_huge_position_is_clamped_rather_than_stored(self):
        conn = self.connect()
        video_id = self.video_id(conn)
        conn.request("POST", "/api/progress",
                     body=json.dumps({"id": video_id, "position": 1e30,
                                      "duration": 1e30}),
                     headers=WRITE_HEADERS)
        saved = json.loads(conn.getresponse().read())
        conn.close()
        self.assertLess(saved["position"], 1e30)
        self.assertLess(saved["duration"], 1e30)

    def test_another_site_cannot_write_progress(self):
        # No account guards this route, so a page you visit could otherwise
        # post to the server on your network.
        conn = self.connect()
        video_id = self.video_id(conn)
        conn.request("POST", "/api/progress",
                     body=json.dumps({"id": video_id, "position": 10, "duration": 100}),
                     headers={"Content-Type": "application/json",
                              "Origin": "http://evil.example"})
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        conn.close()

    def test_another_site_cannot_trigger_a_rescan(self):
        conn = self.connect()
        conn.request("POST", "/api/rescan", body="{}",
                     headers={"Content-Type": "application/json",
                              "Origin": "http://evil.example"})
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        conn.close()

    def test_the_player_can_still_save_progress(self):
        # sendBeacon cannot set headers, so a same-origin post has to pass on
        # the Origin alone.
        conn = self.connect()
        video_id = self.video_id(conn)
        host = f"127.0.0.1:{self.port}"
        conn.request("POST", "/api/progress",
                     body=json.dumps({"id": video_id, "position": 30, "duration": 100}),
                     headers={"Content-Type": "text/plain", "Origin": f"http://{host}"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        conn.close()

    def test_rescan_is_not_free_to_ask_for(self):
        """A forced rescan walks every media folder, so one page could
        otherwise keep the disk busy indefinitely."""
        self.app._last_rescan = None
        conn = self.connect()
        conn.request("POST", "/api/rescan", body="{}", headers=WRITE_HEADERS)
        first = conn.getresponse()
        self.assertEqual(first.status, 200)
        first.read()

        conn.request("POST", "/api/rescan", body="{}", headers=WRITE_HEADERS)
        second = conn.getresponse()
        self.assertEqual(second.status, 429)
        self.assertTrue(second.getheader("Retry-After"))
        second.read()
        conn.close()
        self.app._last_rescan = None

    def test_rescan_works_immediately_when_system_uptime_is_below_cooldown(self):
        """Freshly booted runners/servers with monotonic uptime < 30s must not start rate-limited."""
        self.app._last_rescan = None
        with mock.patch("litejelly.web.time.monotonic", return_value=5.0):
            self.assertEqual(self.app.rescan_cooldown_remaining(), 0.0)
            conn = self.connect()
            conn.request("POST", "/api/rescan", body="{}", headers=WRITE_HEADERS)
            first = conn.getresponse()
            self.assertEqual(first.status, 200)
            first.read()
            conn.close()
        self.app._last_rescan = None

    def test_an_admin_can_still_rescan_at_will(self):
        conn, cookie = self.authed()
        self.app._last_rescan = None
        for _ in range(2):
            conn.request("POST", "/api/rescan", body="{}",
                         headers=dict(WRITE_HEADERS, Cookie=cookie))
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
        conn.close()
        self.app._last_rescan = None

    def test_a_finished_stream_is_not_tracked(self):
        encoder = _FakeProcess()
        self.app.track_stream(encoder)
        self.app.forget_stream(encoder)
        self.assertNotIn(encoder, self.app._streams)

    def test_viewer_search_and_identify_only_allowed_for_unrecognized_items(self):
        import shutil
        media_root = Path(self.app.config.media_dirs[0].path)
        mystery_dir = media_root / "random_drop"
        mystery_dir.mkdir(exist_ok=True)
        mystery_file = mystery_dir / "xyz.mp4"
        mystery_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        orig_allow = self.app.config.allow_viewer_identify

        def _restore():
            self.app.config.allow_viewer_identify = orig_allow
            shutil.rmtree(mystery_dir, ignore_errors=True)
            self.app.library.scan(force=True)

        self.addCleanup(_restore)
        self.app.library.scan(force=True)

        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request("GET", "/api/library")
        videos = json.loads(conn.getresponse().read())["videos"]
        recognized = next(v for v in videos if v["filename"] != "xyz.mp4")
        unrecognized = next(v for v in videos if v["filename"] == "xyz.mp4")
        self.assertEqual(unrecognized["category"], "unrecognized")

        # Search caches preview artwork into /api/image even with online_metadata OFF.
        preview_file = Path(self.app.config.cache_dir) / "preview.jpg"
        preview_file.parent.mkdir(parents=True, exist_ok=True)
        preview_file.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 16)
        fake_match = {
            "source": "AniList",
            "title": "Dandadan",
            "year": 2024,
            "overview": "Occult anime",
            "poster_url": "https://s4.anilist.co/dan.jpg",
            "backdrop_url": "",
        }
        with mock.patch.object(
            self.app.search_providers,
            "search_candidates",
            return_value={"results": [fake_match], "needs_key": False, "message": ""},
        ), mock.patch.object(
            self.app.search_providers,
            "artwork",
            return_value=preview_file,
        ), mock.patch.object(
            self.app.search_providers,
            "cached_image",
            return_value=preview_file,
        ):
            conn.request(
                "GET",
                f"/api/library/search?q=Dandadan&kind=anime&video_id={unrecognized['id']}",
            )
            search_res = conn.getresponse()
            self.assertEqual(search_res.status, 200)
            search_body = json.loads(search_res.read())
            self.assertEqual(len(search_body["results"]), 1)
            preview_url = search_body["results"][0]["preview_url"]
            self.assertTrue(preview_url.startswith("/api/image?h="))

            conn.request("GET", preview_url)
            img_res = conn.getresponse()
            self.assertEqual(img_res.status, 200)
            self.assertTrue(img_res.read().startswith(b"\xff\xd8"))

        # Viewer identify on already-recognized items queues a suggestion for admin approval
        # instead of overwriting .nfo directly.
        conn.request("GET", f"/api/library/search?q=Show&kind=shows&video_id={recognized['id']}")
        search_res = conn.getresponse()
        self.assertEqual(search_res.status, 200)
        search_res.read()

        conn.request(
            "POST",
            "/api/library/identify",
            headers=WRITE_HEADERS,
            body=json.dumps({
                "scope": "file",
                "video_id": recognized["id"],
                "kind": "movies",
                "title": "Suggested Fix",
            }),
        )
        queued_res = conn.getresponse()
        self.assertEqual(queued_res.status, 202)
        queued_body = json.loads(queued_res.read())
        self.assertTrue(queued_body["queued"])
        sid = queued_body["suggestion"]["id"]
        self.assertEqual(self.app.library.get(recognized["id"]).category, "shows")
        self.assertEqual(self.app.progress.count_pending_identify_suggestions(), 1)

        # Non-admin cannot read or resolve the admin approval queue.
        conn.request("GET", "/api/admin/suggestions")
        denied_q = conn.getresponse()
        self.assertEqual(denied_q.status, 401)
        denied_q.read()

        # Admin can reject a suggestion without touching .nfo.
        admin_token = self.app.sessions.create("admin")
        admin_headers = {
            **WRITE_HEADERS,
            "Cookie": f"litejelly_admin={admin_token}",
            "X-LiteJelly-Admin": "1",
        }
        conn.request("GET", "/api/admin/suggestions?status=pending", headers={"Cookie": f"litejelly_admin={admin_token}"})
        list_res = conn.getresponse()
        self.assertEqual(list_res.status, 200)
        self.assertEqual(json.loads(list_res.read())["pending_count"], 1)

        conn.request(
            "POST",
            "/api/admin/suggestions/resolve",
            headers=admin_headers,
            body=json.dumps({"id": sid, "action": "reject"}),
        )
        rej_res = conn.getresponse()
        self.assertEqual(rej_res.status, 200)
        self.assertEqual(json.loads(rej_res.read())["pending_count"], 0)
        self.assertEqual(self.app.library.get(recognized["id"]).category, "shows")

        # Approving a queued suggestion writes the .nfo and rescans.
        conn.request(
            "POST",
            "/api/library/identify",
            headers=WRITE_HEADERS,
            body=json.dumps({
                "scope": "file",
                "video_id": recognized["id"],
                "kind": "anime",
                "title": "Approved Anime",
            }),
        )
        queued2_res = conn.getresponse()
        self.assertEqual(queued2_res.status, 202)
        sid2 = json.loads(queued2_res.read())["suggestion"]["id"]

        conn.request(
            "POST",
            "/api/admin/suggestions/resolve",
            headers=admin_headers,
            body=json.dumps({"id": sid2, "action": "approve"}),
        )
        app_res = conn.getresponse()
        self.assertEqual(app_res.status, 200)
        app_body = json.loads(app_res.read())
        self.assertEqual(app_body["pending_count"], 0)
        self.assertEqual(app_body["suggestion"]["status"], "approved")
        self.assertEqual(self.app.library.get(recognized["id"]).category, "anime")
        self.assertEqual(self.app.library.get(recognized["id"]).title, "Approved Anime")

        # Disabled viewer identify blocks non-admin on unrecognized items too.
        self.app.config.allow_viewer_identify = False
        conn.request(
            "POST",
            "/api/library/identify",
            headers=WRITE_HEADERS,
            body=json.dumps({
                "scope": "folder",
                "video_id": unrecognized["id"],
                "kind": "anime",
                "title": "Dandadan",
            }),
        )
        disabled_res = conn.getresponse()
        self.assertEqual(disabled_res.status, 403)
        disabled_res.read()

        # Enabled viewer identify saves folder tvshow.nfo and local poster artwork.
        self.app.config.allow_viewer_identify = True
        poster_out = mystery_dir / "poster.jpg"

        def _fake_download(url, dest_dir, stem):
            poster_out.write_bytes(b"\xff\xd8\xff\xe0img")
            return poster_out

        with mock.patch("litejelly.admin_routes.download_local_artwork", side_effect=_fake_download):
            conn.request(
                "POST",
                "/api/library/identify",
                headers=WRITE_HEADERS,
                body=json.dumps({
                    "scope": "folder",
                    "video_id": unrecognized["id"],
                    "kind": "anime",
                    "title": "Dandadan",
                    "year": 2024,
                    "poster_url": "https://s4.anilist.co/dan.jpg",
                }),
            )
            ok_res = conn.getresponse()
            self.assertEqual(ok_res.status, 200)
            ok_body = json.loads(ok_res.read())
            self.assertEqual(ok_body["nfo"], "tvshow.nfo")
            self.assertEqual(ok_body["category"], "anime")

        self.assertTrue((mystery_dir / "tvshow.nfo").is_file())
        self.assertTrue(poster_out.is_file())
        updated = self.app.library.get(unrecognized["id"])
        self.assertEqual(updated.category, "anime")
        self.assertEqual(updated.title, "Dandadan")

    def test_details_endpoint_returns_film_summary_and_cast(self):
        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request("GET", "/api/library")
        video = json.loads(conn.getresponse().read())["videos"][0]

        from litejelly.provider_parsers import SeriesInfo
        from litejelly.providers import MetadataProviders
        providers = MetadataProviders(self.app.config.cache_dir)
        portrait = Path(self.app.config.cache_dir) / "cast_actor.jpg"
        portrait.parent.mkdir(parents=True, exist_ok=True)
        portrait.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 16)
        fake_info = SeriesInfo(
            source="TMDb",
            title="Fixture Film",
            summary="A detailed film synopsis.",
            genres=["Drama", "Sci-Fi"],
            year=2024,
            runtime=118,
            cast=[{"name": "Actor One", "character": "Hero", "image": "https://image.tmdb.org/t/p/w342/a1.jpg"}],
        )
        orig_metadata = self.app.metadata
        self.app.metadata = providers

        def _restore():
            self.app.metadata = orig_metadata

        self.addCleanup(_restore)
        with mock.patch.object(providers, "cached_movie", return_value=fake_info), \
             mock.patch.object(providers, "cached_image", return_value=portrait):
            orig_cat = self.app.library.get(video["id"]).category
            self.app.library.get(video["id"]).category = "movies"
            try:
                conn.request("GET", f"/api/details?id={video['id']}&profile=1")
                res = conn.getresponse()
                self.assertEqual(res.status, 200)
                body = json.loads(res.read())
            finally:
                self.app.library.get(video["id"]).category = orig_cat
        self.assertEqual(body["plot"], "A detailed film synopsis.")
        self.assertEqual(body["runtime"], 118)
        self.assertEqual(body["genres"], ["Drama", "Sci-Fi"])
        self.assertEqual(len(body["cast"]), 1)
        self.assertEqual(body["cast"][0]["name"], "Actor One")
        self.assertEqual(body["cast"][0]["character"], "Hero")
        self.assertTrue(body["cast"][0]["image"])
        self.assertIn("metadata", body)


class ShutdownTests(unittest.TestCase):
    """Stopping the server does not reap ffmpeg on Windows, so an encoder could
    keep running against the media files after it exited."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "media").mkdir()
        (root / "config.json").write_text(json.dumps({
            "port": 0, "host": "127.0.0.1", "media_dirs": [str(root / "media")],
        }), encoding="utf-8")
        config, _ = load_config(root)
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(config)

    def tearDown(self):
        # Windows cannot delete the database while it is still open.
        self.app.shutdown()
        self._tmp.cleanup()

    def test_shutdown_reaps_a_running_encoder(self):
        encoder = _FakeProcess()
        self.app.track_stream(encoder)
        self.app.shutdown()
        self.assertTrue(encoder.terminated)

    def test_shutdown_without_streams_is_fine(self):
        self.app.shutdown()

    def test_host_header_allowed_validates_bracketed_ipv6(self):
        from litejelly.web import host_header_allowed

        for allowed in ("[::1]", "[::1]:8000", "[fe80::1]", "[2001:db8::1]:443"):
            self.assertTrue(host_header_allowed(allowed, self.app.config), allowed)
        for rejected in (
            "[evil.com]",
            "[evil.com]:8000",
            "[::1].evil.com",
            "[::1]:abc",
            "[::1",
        ):
            self.assertFalse(host_header_allowed(rejected, self.app.config), rejected)


class _FakeProcess:
    """Stands in for a running ffmpeg without spawning one."""

    stdout = None

    def __init__(self):
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


def _no_constants(name):
    raise AssertionError(f"library payload contained {name}")


if __name__ == "__main__":
    unittest.main()
