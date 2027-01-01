"""User accounts, persistent Netflix-style sessions, Quick-Connect QR and per-user isolation tests."""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from litejelly import auth
from litejelly.config import load_config
from litejelly.qr import qr_svg
from litejelly.store import ProgressStore, ProfileError
from litejelly.web import Application, create_server


ADMIN_USER = "testadmin"
ADMIN_PASS = "test-password-123"
WRITE_HEADERS = {"Content-Type": "application/json", "X-LiteJelly-Admin": "1"}


class QrTests(unittest.TestCase):
    def test_generates_valid_svg_for_pair_urls(self):
        short_svg = qr_svg("http://192.168.1.5:8080/?pair=AB23CD")
        self.assertIn("<svg ", short_svg)
        self.assertIn('role="img"', short_svg)
        self.assertIn("<path ", short_svg)
        longer_svg = qr_svg("http://very-long-local-hostname.local:8080/?pair=WXYZ89&host=192.168.1.22")
        self.assertIn("</svg>", longer_svg)


class UserStoreAndQuickConnectTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.store = ProgressStore(root / "progress.db")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_user_crud_and_session_invalidation(self):
        pw_hash = auth.hash_password("viewer-pass-123", iterations=1000)
        alice = self.store.create_user(
            "alice", pw_hash, display_name="Alice",
            role="member", allow_all_dirs=False,
            allowed_roots=["/media/anime"], allowed_categories=["anime"],
        )
        self.assertEqual(alice["username"], "alice")
        self.assertEqual(alice["allowed_categories"], ["anime"])
        self.assertGreater(alice["profile_id"], 1)

        with self.assertRaises(ProfileError):
            self.store.create_user("ALICE", pw_hash)

        tok_hash = auth.token_hash("raw-token-1")
        self.store.create_session(
            tok_hash,
            user_id=alice["id"], profile_id=alice["profile_id"],
            username=alice["username"], display_name=alice["display_name"],
            role=alice["role"], lifetime=3600, device_label="TV",
        )
        valid = self.store.validate_session(tok_hash, lifetime=3600)
        self.assertIsNotNone(valid)
        self.assertEqual(valid["username"], "alice")

        self.store.update_user(alice["id"], disabled=True)
        self.assertIsNone(self.store.validate_session(tok_hash, lifetime=3600))

        self.store.delete_user(alice["id"])
        self.assertEqual(self.store.list_users(), [])

    def test_quick_connect_lifecycle(self):
        qc = auth.QuickConnectStore(ttl=60)
        code, secret, _exp = qc.create()
        self.assertEqual(len(code), 6)
        self.assertEqual(qc.claim(code, "wrong-secret"), ("invalid", None))
        self.assertEqual(qc.claim(code, secret), ("pending", None))
        self.assertTrue(qc.approve(code, {"user_id": 7, "username": "bob"}))
        status, payload = qc.claim(code, secret)
        self.assertEqual(status, "approved")
        self.assertEqual(payload["username"], "bob")
        # Consumed after claim so replay fails.
        self.assertEqual(qc.claim(code, secret), ("invalid", None))


class UserAuthHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.films_dir = self.root / "films"
        self.anime_dir = self.root / "anime"
        self.films_dir.mkdir()
        self.anime_dir.mkdir()
        (self.films_dir / "Solaris.1972.mkv").write_bytes(b"film" * 256)
        (self.anime_dir / "[SubGroup] Odd Taxi - 01.mkv").write_bytes(b"anime" * 256)

        (self.root / "config.json").write_text(json.dumps({
            "port": 0,
            "host": "127.0.0.1",
            "media_dirs": [
                {"path": str(self.films_dir), "content_type": "movies"},
                {"path": str(self.anime_dir), "content_type": "anime"},
            ],
        }), encoding="utf-8")

        self._start_server()
        self.app.credentials = auth.Credentials(
            username=ADMIN_USER,
            password_hash=auth.hash_password(ADMIN_PASS, iterations=1000),
        )
        self.app.library.scan(force=True)
        self.film_video = next(v for v in self.app.library.videos if v.category == "movies")
        self.anime_video = next(v for v in self.app.library.videos if v.category == "anime")

    def tearDown(self):
        self._stop_server()
        self._tmp.cleanup()

    def _start_server(self):
        config, _ = load_config(self.root)
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(config)
        self.httpd = create_server(self.app)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()

    def _req(self, method: str, path: str, body=None, cookie: str = "", extra=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = dict(extra or {})
        if cookie:
            headers["Cookie"] = cookie
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers.setdefault("Origin", f"http://127.0.0.1:{self.port}")
            raw_body = json.dumps(body)
        else:
            raw_body = None
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        set_cookie = resp.getheader("Set-Cookie") or ""
        conn.close()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            parsed = raw
        return resp.status, parsed, set_cookie

    def _req_jar(self, jar: dict[str, str], method: str, path: str, body=None, extra=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = dict(extra or {})
        if jar:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers.setdefault("Origin", f"http://127.0.0.1:{self.port}")
            raw_body = json.dumps(body)
        else:
            raw_body = None
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        for sc in resp.headers.get_all("Set-Cookie") or []:
            nv = sc.split(";", 1)[0]
            if "=" in nv:
                k, v = nv.split("=", 1)
                if "Max-Age=0" in sc or v == "":
                    jar.pop(k, None)
                else:
                    jar[k] = v
        conn.close()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            parsed = raw
        return resp.status, parsed

    def _admin_login(self):
        status, _, cookie = self._req(
            "POST", "/api/admin/login",
            {"username": ADMIN_USER, "password": ADMIN_PASS},
            extra=WRITE_HEADERS,
        )
        self.assertEqual(status, 200)
        return cookie.split(";")[0]

    def test_default_user_mode_isolation_persistence_and_quick_connect(self):
        # 1. User Mode is ON by default once an account exists, and reports has_users=False.
        status, sess, _ = self._req("GET", "/api/auth/session")
        self.assertEqual(status, 200)
        self.assertFalse(sess["authenticated"])
        self.assertTrue(sess["auth_required"])
        self.assertFalse(sess["has_users"])
        self.assertTrue(sess["has_admin"])

        # Master admin account cannot sign in on the viewer login endpoint.
        st, _, _ = self._req(
            "POST", "/api/auth/login",
            {"username": ADMIN_USER, "password": ADMIN_PASS},
        )
        self.assertEqual(st, 401)
        self.app.viewer_throttle.record_success("127.0.0.1")

        # Master admin cannot approve a viewer TV Quick-Connect without a viewer account.
        st, qc_pre, _ = self._req("POST", "/api/auth/quick-connect", {})
        self.assertEqual(st, 200)
        admin_cookie = self._admin_login()
        st, _, _ = self._req(
            "POST", "/api/auth/quick-connect/approve",
            {"code": qc_pre["code"]}, cookie=admin_cookie,
        )
        self.assertEqual(st, 401)

        for route in (
            "/api/library",
            "/api/profiles",
            f"/api/playback?id={self.film_video.id}",
            f"/media/stream?id={self.film_video.id}",
        ):
            st, _, _ = self._req("GET", route)
            self.assertEqual(st, 401, f"Expected 401 for unauthenticated {route}")

        # 2. Admin creates restricted user Alice (anime dir only) and Bob (all dirs).
        admin_cookie = self._admin_login()
        st, created_a, _ = self._req(
            "POST", "/api/admin/users",
            {
                "username": "alice",
                "display_name": "Alice",
                "password": "alice-password-1",
                "role": "member",
                "allow_all_dirs": False,
                "allowed_roots": [str(self.anime_dir)],
                "allowed_categories": ["anime"],
            },
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 200, created_a)
        st, _, _ = self._req(
            "POST", "/api/admin/users",
            {
                "username": "bob",
                "display_name": "Bob",
                "password": "bob-password-1",
                "role": "member",
                "allow_all_dirs": True,
                "allowed_categories": ["movies", "shows", "anime", "unrecognized"],
            },
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 200)

        # 3. Non-admin viewer cannot access admin user routes.
        st, login_a, set_a = self._req(
            "POST", "/api/auth/login",
            {"username": "alice", "password": "alice-password-1"},
        )
        self.assertEqual(st, 200, login_a)
        alice_cookie = set_a.split(";")[0]
        st, _, _ = self._req("GET", "/api/admin/users", cookie=alice_cookie)
        self.assertEqual(st, 401)

        # 4. Alice sees only Anime, never Films, across library, stream, details and progress.
        st, lib_a, _ = self._req("GET", "/api/library", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertEqual([v["id"] for v in lib_a["videos"]], [self.anime_video.id])

        for restricted in (
            f"/api/details?id={self.film_video.id}",
            f"/api/playback?id={self.film_video.id}",
            f"/media/stream?id={self.film_video.id}",
        ):
            st, _, _ = self._req("GET", restricted, cookie=alice_cookie)
            self.assertEqual(st, 404, f"Alice accessed restricted {restricted}")

        st, _, _ = self._req(
            "POST", "/api/progress",
            {"id": self.film_video.id, "position": 100, "duration": 1000},
            cookie=alice_cookie,
        )
        self.assertEqual(st, 400)

        # Spoofed ?profile=1 writes only into Alice's own profile, never profile 1!
        st, _, _ = self._req(
            "POST", "/api/progress",
            {"id": self.anime_video.id, "position": 120, "duration": 1400, "profile": 1},
            cookie=alice_cookie,
        )
        self.assertEqual(st, 200)
        self.assertIsNone(self.app.progress.get(self.anime_video.id, 1))
        self.assertIsNotNone(self.app.progress.get(self.anime_video.id, created_a["user"]["profile_id"]))

        # Save user theme preference and confirm it survives restart.
        st, pref_res, _ = self._req(
            "POST", "/api/auth/preferences",
            {"theme": {"surface": "oled", "seed": "amber", "custom": ""}},
            cookie=alice_cookie,
        )
        self.assertEqual(st, 200)
        self.assertEqual(pref_res["preferences"]["theme"]["seed"], "amber")

        # 5. Persistent session survives a full server restart.
        creds = self.app.credentials
        self._stop_server()
        self._start_server()
        self.app.credentials = creds
        self.app.library.scan(force=True)

        st, sess_after, _ = self._req("GET", "/api/auth/session", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(sess_after["authenticated"])
        self.assertEqual(sess_after["user"]["username"], "alice")
        self.assertEqual(sess_after["preferences"]["theme"]["surface"], "oled")

        # 6. TV Quick-Connect flow with QR SVG.
        st, qc, _ = self._req("POST", "/api/auth/quick-connect", {})
        self.assertEqual(st, 200)
        self.assertIn("<svg ", qc["qr_svg"])
        st, pend, _ = self._req(
            "GET", f"/api/auth/quick-connect?code={qc['code']}&secret={qc['secret']}",
        )
        self.assertEqual(st, 200)
        self.assertEqual(pend["status"], "pending")

        _, login_b, set_b = self._req(
            "POST", "/api/auth/login",
            {"username": "bob", "password": "bob-password-1"},
        )
        self.assertEqual(login_b["preferences"], {})
        bob_cookie = set_b.split(";")[0]
        # Bob saves his own theme; Alice cannot read/overwrite it via ?profile=
        st, _, _ = self._req(
            "POST", "/api/auth/preferences",
            {"theme": {"surface": "daylight", "seed": "rose", "custom": ""}},
            cookie=bob_cookie,
        )
        self.assertEqual(st, 200)
        st, spoof_pref, _ = self._req(
            "GET", f"/api/auth/preferences?profile={created_a['user']['profile_id']}",
            cookie=bob_cookie,
        )
        self.assertEqual(st, 200)
        self.assertEqual(spoof_pref["preferences"]["theme"]["surface"], "daylight")
        st, _, _ = self._req(
            "POST", "/api/auth/quick-connect/approve",
            {"code": qc["code"]}, cookie=bob_cookie,
        )
        self.assertEqual(st, 200)

        st, claimed, set_tv = self._req(
            "GET", f"/api/auth/quick-connect?code={qc['code']}&secret={qc['secret']}",
        )
        self.assertEqual(st, 200)
        self.assertEqual(claimed["status"], "approved")
        self.assertEqual(claimed["user"]["username"], "bob")
        self.assertEqual(claimed["preferences"]["theme"]["surface"], "daylight")
        self.assertEqual(claimed["preferences"]["theme"]["seed"], "rose")
        tv_cookie = set_tv.split(";")[0]
        st, lib_tv, _ = self._req("GET", "/api/library", cookie=tv_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(len(lib_tv["videos"]), 2)

        # Replay of claimed Quick-Connect code fails.
        st, _, _ = self._req(
            "GET", f"/api/auth/quick-connect?code={qc['code']}&secret={qc['secret']}",
        )
        self.assertEqual(st, 404)

        # 7. Sign out revokes the session cookie.
        st, _, _ = self._req("POST", "/api/auth/logout", {}, cookie=alice_cookie)
        self.assertEqual(st, 200)
        st, _, _ = self._req("GET", "/api/library", cookie=alice_cookie)
        self.assertEqual(st, 401)

        # 8. Turning require_viewer_login off opens the library to LAN access.
        admin_cookie = self._admin_login()
        self.assertTrue(self.app.viewer_auth_required())
        st, _, _ = self._req(
            "POST", "/api/admin/settings",
            {"require_viewer_login": False},
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 200)
        self.assertFalse(self.app.viewer_auth_required())
        st, _, _ = self._req("GET", "/api/library")
        self.assertEqual(st, 200)

    def test_multi_account_vault_switch_and_selective_logout(self):
        admin_cookie = self._admin_login()
        self._req(
            "POST", "/api/admin/users",
            {
                "username": "alice", "display_name": "Alice",
                "password": "alice-password-1", "role": "member",
                "allow_all_dirs": False, "allowed_roots": [str(self.anime_dir)],
                "allowed_categories": ["anime"],
            },
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self._req(
            "POST", "/api/admin/users",
            {
                "username": "bob", "display_name": "Bob",
                "password": "bob-password-1", "role": "member",
                "allow_all_dirs": True, "allowed_categories": ["movies", "shows", "anime", "unrecognized"],
            },
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )

        jar: dict[str, str] = {}
        st, res_a = self._req_jar(jar, "POST", "/api/auth/login",
                                   {"username": "alice", "password": "alice-password-1"})
        self.assertEqual(st, 200)
        self.assertEqual(len(res_a["accounts"]), 1)
        alice_sid = res_a["accounts"][0]["sid"]

        st, res_b = self._req_jar(jar, "POST", "/api/auth/login",
                                   {"username": "bob", "password": "bob-password-1"})
        self.assertEqual(st, 200)
        self.assertEqual({a["username"] for a in res_b["accounts"]}, {"alice", "bob"})
        bob_sid = next(a["sid"] for a in res_b["accounts"] if a["username"] == "bob")

        # Bob sees both videos; switching to Alice returns only Anime without re-entering password.
        st, lib_b = self._req_jar(jar, "GET", "/api/library")
        self.assertEqual(st, 200)
        self.assertEqual(len(lib_b["videos"]), 2)

        st, sw = self._req_jar(jar, "POST", "/api/auth/switch", {"sid": alice_sid})
        self.assertEqual(st, 200)
        self.assertEqual(sw["user"]["username"], "alice")
        st, lib_a = self._req_jar(jar, "GET", "/api/library")
        self.assertEqual(st, 200)
        self.assertEqual([v["id"] for v in lib_a["videos"]], [self.anime_video.id])

        # Logging out only Bob leaves Alice active on the same browser.
        st, out_b = self._req_jar(jar, "POST", "/api/auth/logout", {"sid": bob_sid})
        self.assertEqual(st, 200)
        self.assertFalse(out_b["signed_out_active"])
        self.assertEqual([a["username"] for a in out_b["accounts"]], ["alice"])
        st, sess = self._req_jar(jar, "GET", "/api/auth/session")
        self.assertTrue(sess["authenticated"])
        self.assertEqual(sess["user"]["username"], "alice")

        # Sign out all clears both active and vault cookies.
        st, out_all = self._req_jar(jar, "POST", "/api/auth/logout", {"all": True})
        self.assertEqual(st, 200)
        self.assertEqual(out_all["accounts"], [])
        st, _ = self._req_jar(jar, "GET", "/api/library")
        self.assertEqual(st, 401)

    def test_viewer_login_throttle(self):
        for _ in range(auth.MAX_FAILURES):
            st, _, _ = self._req(
                "POST", "/api/auth/login",
                {"username": ADMIN_USER, "password": "wrong-password"},
            )
            self.assertEqual(st, 401)
        st, body, _ = self._req(
            "POST", "/api/auth/login",
            {"username": ADMIN_USER, "password": ADMIN_PASS},
        )
        self.assertEqual(st, 429)
        self.assertFalse(body["ok"])

    def test_delete_profile_blocks_user_owned_profile(self):
        from litejelly.store import ProfileError
        user = self.app.progress.create_user(
            "carol",
            auth.hash_password("CarolPass123!", iterations=1000),
            display_name="Carol",
        )
        with self.assertRaises(ProfileError):
            self.app.progress.delete_profile(user["profile_id"])
        self.assertIsNotNone(self.app.progress.get_user(user["id"]))

        cookie = self._admin_login()
        st, body, _ = self._req(
            "POST", "/api/admin/profiles/delete",
            {"id": user["profile_id"]},
            cookie=cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 409)
        self.assertIn("Delete the user instead", body.get("error", ""))

    def test_user_page_and_self_service_profile_password(self):
        self.app.static_dir = Path(__file__).resolve().parent.parent / "static"
        st, page, _ = self._req("GET", "/user")
        self.assertEqual(st, 200)
        self.assertIn(b"User settings", page)

        # Signed-out self-service writes are rejected.
        st, _, _ = self._req("POST", "/api/auth/profile", {"display_name": "Nobody"})
        self.assertEqual(st, 401)
        st, _, _ = self._req("POST", "/api/auth/password", {
            "current_password": "alice-password-1",
            "new_password": "new-password-1",
        })
        self.assertEqual(st, 401)

        admin_cookie = self._admin_login()
        self._req(
            "POST", "/api/admin/users",
            {
                "username": "alice", "display_name": "Alice",
                "password": "alice-password-1", "role": "member",
                "allow_all_dirs": True, "allowed_categories": ["movies", "shows", "anime", "unrecognized"],
            },
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )

        jar: dict[str, str] = {}
        st, _ = self._req_jar(jar, "POST", "/api/auth/login",
                               {"username": "alice", "password": "alice-password-1"})
        self.assertEqual(st, 200)

        # Update display name cleanly.
        st, prof = self._req_jar(jar, "POST", "/api/auth/profile", {"display_name": "Alice W."})
        self.assertEqual(st, 200)
        self.assertEqual(prof["user"]["display_name"], "Alice W.")
        st, sess = self._req_jar(jar, "GET", "/api/auth/session")
        self.assertEqual(sess["user"]["display_name"], "Alice W.")

        # Wrong current password or weak new password rejected.
        st, _ = self._req_jar(jar, "POST", "/api/auth/password", {
            "current_password": "wrong-password",
            "new_password": "new-password-1",
        })
        self.assertEqual(st, 401)
        st, _ = self._req_jar(jar, "POST", "/api/auth/password", {
            "current_password": "alice-password-1",
            "new_password": "short",
        })
        self.assertEqual(st, 400)

        # Valid password change succeeds and keeps current session signed in via fresh cookie.
        st, pw_res = self._req_jar(jar, "POST", "/api/auth/password", {
            "current_password": "alice-password-1",
            "new_password": "alice-new-password-2",
        })
        self.assertEqual(st, 200)
        self.assertTrue(pw_res["ok"])
        st, sess_after = self._req_jar(jar, "GET", "/api/auth/session")
        self.assertTrue(sess_after["authenticated"])

        # Old password no longer logs in; new password logs in.
        st, _, _ = self._req("POST", "/api/auth/login",
                             {"username": "alice", "password": "alice-password-1"})
        self.assertEqual(st, 401)
        st, ok_body, _ = self._req("POST", "/api/auth/login",
                                   {"username": "alice", "password": "alice-new-password-2"})
        self.assertEqual(st, 200)
        self.assertEqual(ok_body["user"]["display_name"], "Alice W.")

    def test_viewer_opensubtitles_permission_and_no_admin_session_file(self):
        from litejelly.opensubtitles import Candidate
        from unittest import mock

        admin_cookie = self._admin_login()
        self.assertFalse((self.app.config.app_dir / "admin_sessions.json").exists())

        # Enable User Mode and create viewer with OpenSubtitles download disabled.
        st, _, _ = self._req("POST", "/api/admin/settings", {"require_viewer_login": True},
                             cookie=admin_cookie, extra=WRITE_HEADERS)
        self.assertEqual(st, 200)
        st, created, _ = self._req(
            "POST", "/api/admin/users",
            {
                "username": "subuser",
                "password": "sub-password-1",
                "can_download_subtitles": False,
            },
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 200)
        user_id = created["user"]["id"]
        self.assertFalse(created["user"]["can_download_subtitles"])

        _, _, set_cookie = self._req(
            "POST", "/api/auth/login",
            {"username": "subuser", "password": "sub-password-1"},
        )
        viewer_cookie = set_cookie.split(";")[0]

        # Unauthenticated search is rejected.
        st, _, _ = self._req("GET", f"/api/subtitles/search?id={self.anime_video.id}&q=test")
        self.assertEqual(st, 401)

        # Signed-in viewer (NO admin cookie) can search, even with downloads disabled.
        fake_results = [Candidate(42, "en", "Test.Release", 100, False, True, "up")]
        with mock.patch.object(self.app.opensubtitles, "search", return_value=fake_results):
            st, body, _ = self._req(
                "GET", f"/api/subtitles/search?id={self.anime_video.id}&q=test",
                cookie=viewer_cookie,
            )
            self.assertEqual(st, 200)
            self.assertEqual(body["results"][0]["file_id"], 42)

        # Download is blocked while can_download_subtitles is False.
        st, _, _ = self._req(
            "POST", "/api/subtitles/fetch",
            {"id": self.anime_video.id, "file_id": 42, "language": "en"},
            cookie=viewer_cookie,
        )
        self.assertEqual(st, 403)

        # Admin enables OpenSubtitles downloads -> viewer fetch succeeds without admin login.
        st, _, _ = self._req(
            "POST", "/api/admin/users/update",
            {"id": user_id, "can_download_subtitles": True},
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 200)
        with mock.patch.object(
            self.app.opensubtitles, "download",
            return_value=(b"1\n00:00:01,000 --> 00:00:02,000\nHello\n", "test.srt"),
        ):
            st, body, _ = self._req(
                "POST", "/api/subtitles/fetch",
                {"id": self.anime_video.id, "file_id": 42, "language": "en"},
                cookie=viewer_cookie,
            )
            self.assertEqual(st, 200)
            self.assertTrue(body["ok"])

    def test_user_stats_endpoint_aggregates_and_isolates_profiles(self):
        admin_cookie = self._admin_login()
        st, _, _ = self._req("POST", "/api/admin/settings", {"require_viewer_login": True},
                             cookie=admin_cookie, extra=WRITE_HEADERS)
        self.assertEqual(st, 200)
        st, u1_res, _ = self._req(
            "POST", "/api/admin/users",
            {"username": "alice_s", "display_name": "Alice S", "password": "AlicePass123!"},
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 200)
        st, u2_res, _ = self._req(
            "POST", "/api/admin/users",
            {"username": "bob_s", "display_name": "Bob S", "password": "BobPass123!"},
            cookie=admin_cookie, extra=WRITE_HEADERS,
        )
        self.assertEqual(st, 200)
        _, _, sc1 = self._req("POST", "/api/auth/login",
                              {"username": "alice_s", "password": "AlicePass123!"})
        _, _, sc2 = self._req("POST", "/api/auth/login",
                              {"username": "bob_s", "password": "BobPass123!"})
        c1, c2 = sc1.split(";")[0], sc2.split(";")[0]
        self.app.progress.save(self.anime_video.id, 1800.0, 1800.0, True, profile=u1_res["user"]["profile_id"])
        self.app.progress.save("extra_vid", 900.0, 3600.0, False, profile=u1_res["user"]["profile_id"])
        st, body, _ = self._req("GET", "/api/user/stats", cookie=c1)
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["summary"]["completed_videos"], 1)
        self.assertEqual(body["summary"]["in_progress_videos"], 1)
        self.assertAlmostEqual(body["summary"]["hours_watched"], 0.8, places=1)
        self.assertEqual(body["summary"]["streak_days"], 1)
        self.assertEqual(len(body["recent"]), 2)
        # Bob must not see Alice's watch history.
        st2, body2, _ = self._req("GET", "/api/user/stats", cookie=c2)
        self.assertEqual(st2, 200)
        self.assertEqual(body2["summary"]["completed_videos"], 0)
        self.assertEqual(body2["recent"], [])

