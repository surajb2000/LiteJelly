"""Searching OpenSubtitles and keeping what it sends.

Every test here runs against a stub: no test in this suite touches the
network, and the real API needs an account nobody should have to own to run
the tests. What that buys is coverage of the parts that are ours - the
credential file, the hash, parsing, error wording, and the rule that anything
downloaded is checked exactly as strictly as anything uploaded.

What it does NOT prove is that the live API still looks like this. That leg is
unverified until it runs against a real key.

Run with:  python -m unittest discover -s tests
"""

import json
import sys
import unittest
import urllib.error
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from litejelly import opensubtitles as os_api
from litejelly import subtitles

SRT = "1\n00:00:01,000 --> 00:00:03,000\nHello there.\n"

SEARCH_BODY = {
    "data": [
        {
            "attributes": {
                "language": "en",
                "release": "Guardians.of.the.Galaxy.2014.1080p.BluRay",
                "download_count": 48213,
                "hearing_impaired": False,
                "from_trusted": True,
                "uploader": {"name": "someone"},
                "files": [{"file_id": 4242, "file_name": "guardians.en.srt"}],
            }
        },
        {
            "attributes": {
                "language": "en",
                "release": "Guardians.of.the.Galaxy.2014.EXTENDED",
                "download_count": 12,
                "hearing_impaired": True,
                "from_trusted": False,
                "uploader": None,
                "files": [{"file_id": 99, "file_name": "other.srt"}],
            }
        },
        {"attributes": {"language": "en", "files": []}},        # no file at all
        {"attributes": {"language": "en", "files": [{}]}},
        {"attributes": {"language": "en", "files": [{"file_id": "nope"}]}},
        "not even a dict",
    ]
}


class FakeResponse(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


def stub(responses):
    """Answer each urlopen in turn from a list of payloads."""
    calls = []

    def fake_urlopen(request, timeout=None, allowed_hosts=()):
        calls.append(request)
        payload = responses.pop(0)
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, bytes):
            return FakeResponse(payload)
        return FakeResponse(json.dumps(payload).encode("utf-8"))

    return fake_urlopen, calls


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_nothing_saved_reads_as_not_configured(self):
        self.assertFalse(os_api.load_account(self.root).configured)

    def test_it_survives_a_round_trip(self):
        os_api.save_account(self.root, os_api.Account("key", "user", "secret"))
        again = os_api.load_account(self.root)
        self.assertTrue(again.configured)
        self.assertEqual(again.username, "user")

    def test_the_password_is_never_in_the_public_view(self):
        account = os_api.Account("key", "user", "hunter2")
        public = json.dumps(account.to_public_dict())
        self.assertNotIn("hunter2", public)
        self.assertNotIn("key", json.loads(public).values())
        self.assertTrue(json.loads(public)["has_password"])

    def test_it_does_not_live_in_settings(self):
        # settings.json is exported and imported from the admin page, and a
        # third-party password must not travel with it.
        os_api.save_account(self.root, os_api.Account("key", "user", "secret"))
        self.assertTrue((self.root / "opensubtitles.json").is_file())
        self.assertFalse((self.root / "settings.json").exists())

    def test_search_surfaces_hash_match_fps_and_sorts_exact_matches_first(self):
        payload = {
            "data": [
                {
                    "attributes": {
                        "language": "en",
                        "release": "Wrong.Release.25fps",
                        "download_count": 9000,
                        "moviehash_match": False,
                        "fps": 25.0,
                        "files": [{"file_id": 10}],
                    }
                },
                {
                    "attributes": {
                        "language": "en",
                        "release": "Exact.Match.23976",
                        "download_count": 50,
                        "moviehash_match": True,
                        "fps": 23.976,
                        "files": [{"file_id": 20}],
                    }
                },
            ]
        }
        client = os_api.OpenSubtitles(Path(self.dir.name))
        client.account = os_api.Account("key", "user", "pass")
        fake, _calls = stub([payload])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            found = client.search("Show", "en", "abcd1234", season=1, episode=1)
        self.assertEqual([c.file_id for c in found], [20, 10])
        self.assertTrue(found[0].hash_match)
        self.assertEqual(found[0].fps, 23.976)
        self.assertFalse(found[1].hash_match)
        self.assertEqual(found[1].fps, 25.0)
        self.assertEqual(found[0].to_dict()["hash_match"], True)
        self.assertEqual(found[0].to_dict()["fps"], 23.976)

    def test_a_corrupt_file_does_not_take_the_server_down(self):
        (self.root / "opensubtitles.json").write_text("{not json", encoding="utf-8")
        self.assertFalse(os_api.load_account(self.root).configured)

    def test_failed_credential_save_does_not_change_the_live_account(self):
        client = os_api.OpenSubtitles(self.root)
        previous = client.account
        client._token = "existing token"
        with mock.patch("litejelly.opensubtitles.save_account", side_effect=OSError("disk problem")):
            with self.assertRaises(OSError):
                client.set_account(os_api.Account("new", "user", "password"))
        self.assertIs(client.account, previous)
        self.assertEqual(client._token, "existing token")


class HashTests(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_a_file_too_small_to_hash_says_so(self):
        small = self.root / "tiny.mkv"
        small.write_bytes(b"x" * 1024)
        self.assertEqual(os_api.movie_hash(small), "")

    def test_a_missing_file_says_so(self):
        self.assertEqual(os_api.movie_hash(self.root / "nope.mkv"), "")

    def test_the_hash_is_sixteen_hex_digits(self):
        big = self.root / "big.mkv"
        big.write_bytes(bytes(range(256)) * 1024)
        digest = os_api.movie_hash(big)
        self.assertEqual(len(digest), 16)
        int(digest, 16)

    def test_the_same_bytes_hash_the_same_way(self):
        one, two = self.root / "a.mkv", self.root / "b.mkv"
        payload = bytes(range(256)) * 1024
        one.write_bytes(payload)
        two.write_bytes(payload)
        self.assertEqual(os_api.movie_hash(one), os_api.movie_hash(two))

    def test_different_bytes_hash_differently(self):
        one, two = self.root / "a.mkv", self.root / "b.mkv"
        one.write_bytes(bytes(range(256)) * 1024)
        two.write_bytes(bytes(range(255, -1, -1)) * 1024)
        self.assertNotEqual(os_api.movie_hash(one), os_api.movie_hash(two))


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)
        os_api.save_account(self.root, os_api.Account("key", "user", "secret"))
        self.client = os_api.OpenSubtitles(self.root)
        self.client._pace = lambda: None

    def tearDown(self):
        self.dir.cleanup()

    def test_results_are_parsed_and_rubbish_is_dropped(self):
        fake, calls = stub([SEARCH_BODY])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            found = self.client.search("Guardians", "en", "abc123")
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0].file_id, 4242)
        self.assertEqual(found[0].downloads, 48213)
        self.assertTrue(found[0].from_trusted)
        self.assertEqual(found[1].uploader, "")

    def test_the_file_hash_is_sent_when_there_is_one(self):
        fake, calls = stub([SEARCH_BODY])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            self.client.search("Guardians", "en", "abc123")
        self.assertIn("moviehash=abc123", calls[0].full_url)

    def test_an_episode_is_searched_as_an_episode(self):
        fake, calls = stub([SEARCH_BODY])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            self.client.search("Show", "en", "", season=2, episode=3)
        self.assertIn("season_number=2", calls[0].full_url)
        self.assertIn("episode_number=3", calls[0].full_url)

    def test_the_api_key_identifies_us(self):
        fake, calls = stub([SEARCH_BODY])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            self.client.search("Guardians", "en")
        headers = {k.lower(): v for k, v in calls[0].header_items()}
        self.assertEqual(headers.get("Api-key".lower()), "key")
        # They reject the urllib default agent.
        self.assertIn("LiteJelly", headers.get("User-agent".lower(), ""))

    def test_searching_without_a_key_is_refused_before_any_request(self):
        client = os_api.OpenSubtitles(Path(self.dir.name) / "elsewhere")
        with self.assertRaises(os_api.OpenSubtitlesError):
            client.search("Guardians", "en")

    def test_a_quota_error_is_explained(self):
        error = urllib.error.HTTPError("u", 406, "Not Acceptable", {}, None)
        fake, _ = stub([error])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            with self.assertRaises(os_api.OpenSubtitlesError) as caught:
                self.client.search("Guardians", "en")
        self.assertIn("quota", str(caught.exception))

    def test_a_bad_key_is_explained(self):
        error = urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        fake, _ = stub([error])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            with self.assertRaises(os_api.OpenSubtitlesError) as caught:
                self.client.search("Guardians", "en")
        self.assertIn("API key", str(caught.exception))

    def test_their_own_message_is_passed_on(self):
        """Measured against the live API: a wrong key answers 403 with
        {"message": "You cannot consume this service"}, which tells you far
        more than the status code does."""
        body = BytesIO(b'{"message": "You cannot consume this service"}')
        error = urllib.error.HTTPError("u", 403, "Forbidden", {}, body)
        fake, _ = stub([error])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            with self.assertRaises(os_api.OpenSubtitlesError) as caught:
                self.client.search("Guardians", "en")
        self.assertIn("You cannot consume this service", str(caught.exception))

    def test_an_error_with_no_body_still_reads_sensibly(self):
        error = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        fake, _ = stub([error])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            with self.assertRaises(os_api.OpenSubtitlesError) as caught:
                self.client.search("Guardians", "en")
        self.assertNotIn("()", str(caught.exception))


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)
        os_api.save_account(self.root, os_api.Account("key", "user", "secret"))
        self.client = os_api.OpenSubtitles(self.root)
        self.client._pace = lambda: None

    def tearDown(self):
        self.dir.cleanup()

    def test_it_signs_in_then_downloads(self):
        fake, calls = stub([
            {"token": "abc"},
            {"link": "https://dl.opensubtitles.com/x.srt", "file_name": "x.en.srt",
             "remaining": 4},
            SRT.encode("utf-8"),
        ])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            data, name = self.client.download(4242)
        self.assertEqual(data, SRT.encode("utf-8"))
        self.assertEqual(name, "x.en.srt")
        self.assertTrue(calls[0].full_url.endswith("/login"))

    def test_the_token_is_reused_rather_than_fetched_each_time(self):
        def respond(request, timeout=None, allowed_hosts=()):
            """Allow extra logins so the assertion, not an exhausted stub, detects them."""
            if request.full_url.endswith("/login"):
                return FakeResponse(b'{"token":"abc"}')
            if request.full_url.endswith("/download"):
                return FakeResponse(b'{"link":"https://dl.opensubtitles.com/a.srt"}')
            return FakeResponse(SRT.encode("utf-8"))

        with mock.patch("litejelly.opensubtitles.open_remote", side_effect=respond) as outbound:
            self.client.download(1)
            self.client.download(2)
        logins = [call for call in outbound.call_args_list
                  if call.args[0].full_url.endswith("/login")]
        self.assertEqual(len(logins), 1)

    def test_the_download_carries_the_token(self):
        fake, calls = stub([
            {"token": "abc"},
            {"link": "https://dl.opensubtitles.com/x.srt"}, SRT.encode("utf-8"),
        ])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            self.client.download(4242)
        headers = {k.lower(): v for k, v in calls[1].header_items()}
        self.assertEqual(headers.get("authorization"), "Bearer abc")

    def test_a_link_that_is_not_https_is_refused(self):
        # The link comes from the API rather than from us, but following
        # anything it happens to return would be someone else's request.
        for link in ("http://dl.opensubtitles.com/x.srt",
                     "file:///etc/passwd",
                     "ftp://example.com/x.srt", "https://127.0.0.1/private",
                     "https://opensubtitles.com.example.org/subtitle"):
            fake, calls = stub([{"token": "abc"}, {"link": link}, SRT.encode("utf-8")])
            client = os_api.OpenSubtitles(self.root)
            client._pace = lambda: None
            with mock.patch("litejelly.opensubtitles.open_remote", fake):
                with self.assertRaises(os_api.OpenSubtitlesError):
                    client.download(1)
            self.assertEqual(len(calls), 2)

    def test_no_link_reports_what_the_api_said(self):
        fake, _ = stub([{"token": "abc"},
                        {"message": "You have used your downloads for today"}])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            with self.assertRaises(os_api.OpenSubtitlesError) as caught:
                self.client.download(1)
        self.assertIn("downloads for today", str(caught.exception))

    def test_signing_in_without_an_account_is_refused(self):
        os_api.save_account(self.root, os_api.Account("key", "", ""))
        client = os_api.OpenSubtitles(self.root)
        with self.assertRaises(os_api.OpenSubtitlesError):
            client.download(1)


class DownloadedFileTests(unittest.TestCase):
    """What comes back over the wire is not trusted any further than an upload."""

    def setUp(self):
        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.video = self.root / "Guardians of the Galaxy (2014).mkv"
        self.video.write_bytes(b"not really a video")

    def tearDown(self):
        self.dir.cleanup()

    def test_a_downloaded_subtitle_goes_through_the_same_check(self):
        saved = subtitles.save_sidecar(self.video, SRT.encode("utf-8"), "en")
        self.assertEqual(saved.name, "Guardians of the Galaxy (2014).en.srt")

    def test_something_that_is_not_a_subtitle_is_refused(self):
        with self.assertRaises(ValueError):
            subtitles.save_sidecar(self.video, b"<html>404</html>", "en")


class RouteTests(unittest.TestCase):
    """Real HTTP behavioral checks for OpenSubtitles auth, CSRF, and secret redaction."""

    def setUp(self):
        import threading
        from litejelly.auth import Credentials, hash_password, save_credentials
        from litejelly.config import Config, MediaDir
        from litejelly.web import Application, create_server

        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)
        media = self.root / "movies"
        media.mkdir()
        (media / "Sample (2024).mp4").write_bytes(b"\x00" * 64)
        save_credentials(self.root, Credentials(username="admin", password_hash=hash_password("AdminPass1!"), updated_at=0.0))
        os_api.save_account(self.root, os_api.Account("secret-api-key", "osuser", "hunter2"))
        cfg = Config(
            app_dir=self.root,
            port=0,
            host="127.0.0.1",
            media_dirs=[MediaDir(path=str(media), content_type="movies")],
            require_viewer_login=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.opensubtitles.set_account(os_api.Account("secret-api-key", "osuser", "hunter2"))
        self.app.library.scan(force=True)
        self.app.progress.create_user("viewer", hash_password("ViewerPass1!"))
        self.httpd = create_server(self.app)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self.dir.cleanup()

    def _request(self, path, method="GET", body=None, headers=None):
        import urllib.error
        import urllib.request

        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8")), exc.headers

    def test_fetching_gates_viewer_or_admin_with_permission(self):
        code, _, _ = self._request(
            "/api/subtitles/fetch",
            method="POST",
            body={"id": "x", "file_id": 1, "language": "en"},
            headers={"Origin": self.base},
        )
        self.assertEqual(code, 401)
        code_csrf, _, _ = self._request(
            "/api/subtitles/fetch",
            method="POST",
            body={"id": "x", "file_id": 1, "language": "en"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(code_csrf, 403)

    def test_searching_uses_viewer_or_admin_authorization(self):
        vid = self.app.library.videos[0].id
        code, _, _ = self._request(f"/api/subtitles/search?id={vid}&language=en")
        self.assertEqual(code, 401)
        # Signed-in admin can search and gets stubbed results back.
        s_code, _, hdrs = self._request(
            "/api/admin/login",
            method="POST",
            body={"username": "admin", "password": "AdminPass1!"},
            headers={"Origin": self.base},
        )
        self.assertEqual(s_code, 200)
        cookie = (hdrs.get("Set-Cookie") or "").split(";")[0]
        from types import SimpleNamespace
        fake_hit = SimpleNamespace(to_dict=lambda: {"file_id": 4242, "language": "en"})
        with mock.patch.object(self.app.opensubtitles, "search", return_value=[fake_hit]):
            ok_code, payload, _ = self._request(
                f"/api/subtitles/search?id={vid}&language=en",
                headers={"Cookie": cookie},
            )
        self.assertEqual(ok_code, 200)
        self.assertEqual(payload["results"][0]["file_id"], 4242)

    def test_a_downloaded_file_is_saved_through_save_sidecar(self):
        vid = self.app.library.videos[0].id
        _, _, hdrs = self._request(
            "/api/admin/login",
            method="POST",
            body={"username": "admin", "password": "AdminPass1!"},
            headers={"Origin": self.base},
        )
        cookie = (hdrs.get("Set-Cookie") or "").split(";")[0]
        with mock.patch.object(self.app.opensubtitles, "download", return_value=(SRT.encode("utf-8"), "sample.en.srt")):
            code, payload, _ = self._request(
                "/api/subtitles/fetch",
                method="POST",
                body={"id": vid, "file_id": 4242, "language": "en"},
                headers={"Origin": self.base, "Cookie": cookie},
            )
        self.assertEqual(code, 200)
        self.assertTrue(payload.get("ok"))
        saved_files = list((self.root / "movies").glob("*.srt"))
        self.assertEqual(len(saved_files), 1)
        self.assertIn("Hello there.", saved_files[0].read_text(encoding="utf-8"))

    def test_the_password_is_never_sent_back(self):
        _, _, hdrs = self._request(
            "/api/admin/login",
            method="POST",
            body={"username": "admin", "password": "AdminPass1!"},
            headers={"Origin": self.base},
        )
        cookie = (hdrs.get("Set-Cookie") or "").split(";")[0]
        code, payload, _ = self._request("/api/admin/opensubtitles", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        serialized = json.dumps(payload)
        self.assertNotIn("hunter2", serialized)
        self.assertNotIn("secret-api-key", serialized)
        acct = payload.get("opensubtitles") or {}
        self.assertTrue(acct.get("has_password"))


class VerificationTests(unittest.TestCase):
    """Filled-in fields are not a working account; only a sign-in says so."""

    def setUp(self):
        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)
        os_api.save_account(self.root, os_api.Account("key", "user", "hunter2"))
        self.client = os_api.OpenSubtitles(self.root)
        self.client._pace = lambda: None

    def tearDown(self):
        self.dir.cleanup()

    def test_a_saved_account_is_not_verified_yet(self):
        status = self.client.public_status()
        self.assertTrue(status["configured"])
        self.assertFalse(status["verified"])
        self.assertEqual(status["error"], "")

    def test_a_successful_sign_in_verifies_it(self):
        fake, _ = stub([{"token": "abc"}])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            self.client.sign_in()
        self.assertTrue(self.client.public_status()["verified"])

    def test_a_refused_sign_in_reports_why(self):
        body = BytesIO(b'{"message": "You cannot consume this service"}')
        fake, _ = stub([urllib.error.HTTPError("u", 403, "Forbidden", {}, body)])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            with self.assertRaises(os_api.OpenSubtitlesError):
                self.client.sign_in()
        status = self.client.public_status()
        self.assertFalse(status["verified"])
        self.assertIn("You cannot consume this service", status["error"])

    def test_changing_the_account_needs_a_new_sign_in(self):
        fake, _ = stub([{"token": "abc"}])
        with mock.patch("litejelly.opensubtitles.open_remote", fake):
            self.client.sign_in()
        self.client.set_account(os_api.Account("key", "someone-else", "pw"))
        self.assertFalse(self.client.public_status()["verified"])

    def test_the_status_never_carries_secrets(self):
        public = json.dumps(self.client.public_status())
        self.assertNotIn("hunter2", public)
        self.assertNotIn('"key"', public)


if __name__ == "__main__":
    unittest.main()
