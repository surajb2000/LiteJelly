"""Tests for watch-progress trackers (AniList, MyAnimeList, Trakt.tv) and queue sync."""

from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from litejelly.auth import VIEWER_COOKIE_NAME, hash_password
from litejelly.config import Config, MediaDir
from litejelly.settings import validate as validate_settings
from litejelly.store import ProgressStore
from litejelly.trackers import AniListClient, MalClient, TrackerError, TraktClient
from litejelly.tracker_sync import TrackerSyncWorker, applicable_providers, classify_media_kind
from litejelly.web import Application, create_server


class _FakeHttpResp:
    def __init__(self, payload: dict | list, status: int = 200):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")
        self._buf = io.BytesIO(self._raw)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(code: int, payload: dict | str = "") -> urllib.error.HTTPError:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    fp = io.BytesIO(text.encode("utf-8"))
    return urllib.error.HTTPError("https://api.example/x", code, "ERR", {}, fp)


class TrackerStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ProgressStore(Path(self.tmp.name) / "litejelly.db")
        self.p1 = self.store.default_profile()
        self.p2 = self.store.create_profile("Alice")["id"]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_account_secrets_are_excluded_from_public_views(self):
        saved = self.store.upsert_tracker_account(
            self.p1,
            "trakt",
            external_user_id="trakt-1",
            external_username="alice",
            access_token="secret-access",
            refresh_token="secret-refresh",
            expires_at=time.time() + 3600,
        )
        self.assertTrue(saved["has_token"])
        self.assertTrue(saved["has_refresh_token"])
        self.assertNotIn("access_token", saved)
        self.assertNotIn("refresh_token", saved)

        listed = self.store.list_tracker_accounts(self.p1, include_secrets=False)
        self.assertEqual(len(listed), 1)
        self.assertNotIn("access_token", listed[0])

        internal = self.store.get_tracker_account(self.p1, "trakt", include_secrets=True)
        self.assertEqual(internal["access_token"], "secret-access")
        self.assertEqual(internal["refresh_token"], "secret-refresh")

    def test_upsert_keeps_existing_refresh_token_when_blank(self):
        self.store.upsert_tracker_account(
            self.p1, "mal", access_token="tok1", refresh_token="ref1"
        )
        self.store.upsert_tracker_account(
            self.p1, "mal", access_token="tok2", refresh_token=""
        )
        acc = self.store.get_tracker_account(self.p1, "mal", include_secrets=True)
        self.assertEqual(acc["access_token"], "tok2")
        self.assertEqual(acc["refresh_token"], "ref1")

    def test_queue_collapses_duplicate_jobs_and_cleans_on_profile_delete(self):
        j1 = self.store.enqueue_tracker_job(self.p2, "anilist", "vid-1", "scrobble", {"episode": 1})
        j2 = self.store.enqueue_tracker_job(self.p2, "anilist", "vid-1", "watched", {"episode": 1})
        self.assertEqual(j1, j2)
        self.assertEqual(self.store.count_tracker_queue(self.p2), 1)

        requeued = self.store.fail_tracker_job(j1, "timeout", backoff_sec=2.0, max_attempts=3)
        self.assertTrue(requeued)
        requeued = self.store.fail_tracker_job(j1, "timeout", backoff_sec=2.0, max_attempts=3)
        self.assertTrue(requeued)
        dropped = self.store.fail_tracker_job(j1, "timeout", backoff_sec=2.0, max_attempts=3)
        self.assertFalse(dropped)
        self.assertEqual(self.store.count_tracker_queue(self.p2), 0)

        self.store.upsert_tracker_account(self.p2, "anilist", access_token="t")
        self.store.enqueue_tracker_job(self.p2, "anilist", "vid-2", "watched", {"episode": 2})
        self.store.mark_tracker_synced(self.p2, "anilist", "vid-2", progress=2)
        self.store.delete_profile(self.p2)
        self.assertEqual(self.store.list_tracker_accounts(self.p2), [])
        self.assertEqual(self.store.count_tracker_queue(self.p2), 0)
        self.assertIsNone(self.store.get_tracker_synced(self.p2, "anilist", "vid-2"))


class TrackerClientsTests(unittest.TestCase):
    def test_anilist_verify_search_and_upward_only_sync(self):
        def fake_open(req, timeout=15, allowed_hosts=()):
            body = json.loads(req.data.decode("utf-8"))
            query = body["query"]
            if "Viewer" in query:
                return _FakeHttpResp({"data": {"Viewer": {"id": 42, "name": "otaku"}}})
            if "Page(" in query:
                return _FakeHttpResp({"data": {"Page": {"media": [{
                    "id": 154587, "idMal": 52991,
                    "title": {"english": "Frieren", "romaji": "Sousou no Frieren"},
                    "episodes": 28, "startDate": {"year": 2023},
                    "coverImage": {"medium": "https://s4.anilist.co/frieren.jpg"},
                }]}}})
            if "mediaListEntry" in query:
                return _FakeHttpResp({"data": {"Media": {
                    "episodes": 28,
                    "mediaListEntry": {"status": "CURRENT", "progress": 5},
                }}})
            if "SaveMediaListEntry" in query:
                v = body["variables"]
                return _FakeHttpResp({"data": {"SaveMediaListEntry": {
                    "id": 9, "status": v["status"], "progress": v["progress"],
                }}})
            raise AssertionError(f"Unexpected query: {query}")

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_open):
            user = AniListClient.verify_token("ani-tok")
            self.assertEqual(user["external_username"], "otaku")
            hits = AniListClient.search("Frieren")
            self.assertEqual(hits[0]["external_id"], "154587")
            # Episode 4 <= current 5 without force -> skipped upward-only
            skipped = AniListClient.sync_progress("ani-tok", 154587, episode=4, force=False)
            self.assertFalse(skipped["synced"])
            # Episode 28 -> COMPLETED
            done = AniListClient.sync_progress("ani-tok", 154587, episode=28, force=False)
            self.assertTrue(done["synced"])
            self.assertEqual(done["status"], "COMPLETED")
            self.assertEqual(done["progress"], 28)

    def test_mal_pkce_refresh_and_patch(self):
        verifier = MalClient.create_pkce_verifier()
        self.assertGreaterEqual(len(verifier), 43)
        url = MalClient.build_auth_url("cid", "http://localhost/cb", verifier, "st1")
        self.assertIn("code_challenge_method=plain", url)

        calls = []

        def fake_open(req, timeout=15, allowed_hosts=()):
            calls.append((req.get_method(), req.full_url))
            if "/oauth2/token" in req.full_url:
                return _FakeHttpResp({"access_token": "m2", "refresh_token": "r2", "expires_in": 3600})
            if "/v2/anime/52991/my_list_status" in req.full_url:
                return _FakeHttpResp({"status": "watching", "num_episodes_watched": 6})
            if "/v2/anime/52991" in req.full_url:
                return _FakeHttpResp({"num_episodes": 28, "my_list_status": {"status": "watching", "num_episodes_watched": 3}})
            raise AssertionError(req.full_url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_open):
            tok = MalClient.refresh_token("cid", "r1")
            self.assertEqual(tok["access_token"], "m2")
            res = MalClient.sync_progress("m2", 52991, episode=6)
            self.assertTrue(res["synced"])
            self.assertEqual(res["progress"], 6)
        self.assertTrue(any(m == "PATCH" for m, _ in calls))

    def test_trakt_device_code_poll_and_history_sync(self):
        def fake_open(req, timeout=15, allowed_hosts=()):
            if req.full_url.endswith("/oauth/device/code"):
                return _FakeHttpResp({
                    "device_code": "dev123", "user_code": "ABCD-1234",
                    "verification_url": "https://trakt.tv/activate",
                    "expires_in": 600, "interval": 5,
                })
            if req.full_url.endswith("/oauth/device/token"):
                code_body = json.loads(req.data.decode("utf-8"))
                if code_body["code"] == "wait":
                    raise _http_error(400)
                if code_body["code"] == "expired":
                    raise _http_error(410)
                return _FakeHttpResp({"access_token": "t-acc", "refresh_token": "t-ref", "expires_in": 7776000})
            if req.full_url.endswith("/sync/history"):
                body = json.loads(req.data.decode("utf-8"))
                self.assertIn("shows", body)
                self.assertEqual(body["shows"][0]["seasons"][0]["episodes"][0]["number"], 3)
                return _FakeHttpResp({"added": {"episodes": 1}})
            raise AssertionError(req.full_url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_open):
            start = TraktClient.start_device_code("tcid")
            self.assertEqual(start["user_code"], "ABCD-1234")
            self.assertEqual(TraktClient.poll_device_token("tcid", "tsec", "wait")["status"], "pending")
            self.assertEqual(TraktClient.poll_device_token("tcid", "tsec", "expired")["status"], "expired")
            auth = TraktClient.poll_device_token("tcid", "tsec", "dev123")
            self.assertEqual(auth["status"], "authorized")
            res = TraktClient.sync_watched("tcid", "t-acc", media_kind="show", external_id="99", season=2, episode=3)
            self.assertEqual(res["progress"], 3)


class TrackerSyncWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ProgressStore(Path(self.tmp.name) / "litejelly.db")
        self.profile_id = self.store.default_profile()
        self.cfg = Config(
            anilist_client_id="ac", anilist_client_secret="as",
            mal_client_id="mc", trakt_client_id="tc", trakt_client_secret="ts",
            tracker_scrobble_percent=85,
        )
        self.worker = TrackerSyncWorker(self.store, lambda: self.cfg, auto_start=False)

    def tearDown(self):
        self.worker.stop()
        self.store.close()
        self.tmp.cleanup()

    def test_routing_and_threshold_filtering(self):
        anime = SimpleNamespace(
            id="ep4", category="anime", series_id="ser1", series_title="Frieren",
            title="Frieren E04", season=1, episode=4, year=2023, mal_id=52991, meta={},
        )
        film = SimpleNamespace(
            id="mov1", category="movies", series_id=None, series_title="",
            title="Perfect Days", season=None, episode=None, year=2023, mal_id=None,
            meta={"imdb_id": "tt27503384"},
        )
        self.assertEqual(classify_media_kind(anime), "anime")
        self.assertEqual(applicable_providers("anime"), ("anilist", "mal"))
        self.assertEqual(applicable_providers("movie"), ("trakt",))

        self.store.upsert_tracker_account(self.profile_id, "anilist", access_token="at")
        self.store.upsert_tracker_account(self.profile_id, "trakt", access_token="tt")

        # Below 85% threshold does not enqueue.
        self.assertEqual(self.worker.record_progress(self.profile_id, anime, 50, 100), [])
        # Crossed 85% enqueues AniList (not Trakt for anime).
        self.assertEqual(self.worker.record_progress(self.profile_id, anime, 86, 100), ["anilist"])
        # Films route to Trakt cleanly.
        self.assertEqual(self.worker.record_progress(self.profile_id, film, 0, 100, finished=True), ["trakt"])

    def test_process_resolves_anilist_via_mal_and_refreshes_expired_token(self):
        self.store.upsert_tracker_account(
            self.profile_id, "mal", access_token="old", refresh_token="ref-old",
            expires_at=time.time() - 10,
        )
        self.store.upsert_tracker_account(self.profile_id, "anilist", access_token="at-live")
        anime = SimpleNamespace(
            id="ep2", category="anime", series_id="ser-frieren", series_title="Frieren",
            title="Ep 2", season=1, episode=2, year=2023, mal_id=52991, meta={},
        )
        self.worker.record_progress(self.profile_id, anime, 95, 100, finished=True)

        def fake_open(req, timeout=15, allowed_hosts=()):
            if "oauth2/token" in req.full_url:
                return _FakeHttpResp({"access_token": "mal-fresh", "refresh_token": "ref-new", "expires_in": 3600})
            if "myanimelist.net/v2/anime/52991/my_list_status" in req.full_url:
                return _FakeHttpResp({"status": "watching", "num_episodes_watched": 2})
            if "myanimelist.net/v2/anime/52991" in req.full_url:
                return _FakeHttpResp({"num_episodes": 28, "my_list_status": {"status": "watching", "num_episodes_watched": 1}})
            if "graphql.anilist.co" in req.full_url:
                q = json.loads(req.data.decode("utf-8"))["query"]
                if "idMal" in q:
                    return _FakeHttpResp({"data": {"Media": {"id": 154587, "episodes": 28, "title": {"english": "Frieren"}, "startDate": {"year": 2023}}}})
                if "mediaListEntry" in q:
                    return _FakeHttpResp({"data": {"Media": {"episodes": 28, "mediaListEntry": {"status": "CURRENT", "progress": 1}}}})
                if "SaveMediaListEntry" in q:
                    return _FakeHttpResp({"data": {"SaveMediaListEntry": {"id": 7, "status": "CURRENT", "progress": 2}}})
            raise AssertionError(req.full_url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_open):
            handled = self.worker.process_due_once()
        self.assertEqual(handled, 2)
        self.assertEqual(self.store.count_tracker_queue(self.profile_id), 0)
        # Verify refreshed MAL token was persisted & AniList mapping cached.
        mal_acc = self.store.get_tracker_account(self.profile_id, "mal", include_secrets=True)
        self.assertEqual(mal_acc["access_token"], "mal-fresh")
        self.assertEqual(mal_acc["refresh_token"], "ref-new")
        mapping = self.store.get_tracker_link(self.profile_id, "ser-frieren", "anilist")
        self.assertEqual(mapping["external_id"], "154587")
        # Duplicate auto-scrobble for same episode is skipped now.
        self.assertEqual(self.worker.record_progress(self.profile_id, anime, 95, 100), [])

    def test_retryable_network_error_requeues_and_auth_error_disables_account(self):
        self.store.upsert_tracker_account(self.profile_id, "trakt", access_token="t-bad")
        film = SimpleNamespace(
            id="m1", category="movies", series_id=None, series_title="",
            title="Movie One", season=None, episode=None, year=2024, mal_id=None, meta={},
        )
        self.store.set_tracker_link(self.profile_id, "m1", "trakt", "901", media_type="movie", title="Movie One", year=2024)
        self.worker.record_progress(self.profile_id, film, 90, 100)

        with mock.patch("litejelly.trackers.open_remote", side_effect=_http_error(503)):
            self.worker.process_due_once()
        self.assertEqual(self.store.count_tracker_queue(self.profile_id), 1)
        acc = self.store.get_tracker_account(self.profile_id, "trakt")
        self.assertTrue(acc["enabled"])

        # Force due immediately and fail with 401 -> disables account cleanly instead of looping.
        with self.store._lock, self.store._conn:
            self.store._conn.execute("UPDATE tracker_queue SET next_retry_at = 0")
        with mock.patch("litejelly.trackers.open_remote", side_effect=_http_error(401)):
            self.worker.process_due_once()
        self.assertEqual(self.store.count_tracker_queue(self.profile_id), 0)
        acc_after = self.store.get_tracker_account(self.profile_id, "trakt")
        self.assertFalse(acc_after["enabled"])
        self.assertFalse(acc_after["has_token"])

    def test_config_and_settings_isolate_secrets_from_public_dict(self):
        clean, errors = validate_settings({
            "trakt_client_id": "tid",
            "trakt_client_secret": "tsec",
            "tracker_scrobble_percent": 90,
        })
        self.assertEqual(errors, [])
        self.assertEqual(clean["tracker_scrobble_percent"], 90)
        pub = self.cfg.to_public_dict()
        for key in ("anilist_client_secret", "trakt_client_secret", "trakt_client_id", "mal_client_id"):
            self.assertNotIn(key, pub)


class TrackerHttpRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        anime_dir = root / "anime"
        movie_dir = root / "movies"
        (anime_dir / "Frieren").mkdir(parents=True)
        (anime_dir / "Frieren" / "Frieren.S01E01.mkv").write_bytes(b"0" * 1024)
        movie_dir.mkdir(parents=True)
        (movie_dir / "Perfect.Days.2023.mkv").write_bytes(b"0" * 1024)

        cfg = Config(
            app_dir=root,
            port=0,
            host="127.0.0.1",
            media_dirs=[
                MediaDir(path=str(anime_dir), content_type="anime"),
                MediaDir(path=str(movie_dir), content_type="movies"),
            ],
            anilist_client_id="ac-id",
            anilist_client_secret="secret-ani-999",
            mal_client_id="mc-id",
            trakt_client_id="tc-id",
            trakt_client_secret="secret-trakt-999",
            require_viewer_login=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.trackers._auto_start = False
        self.app.library.scan(force=True)
        self.alice = self.app.progress.create_user(
            "alice", hash_password("PassAlice1!"), display_name="Alice",
        )
        self.bob = self.app.progress.create_user(
            "bob", hash_password("PassBob1!"), display_name="Bob",
            allow_all_dirs=False, allowed_roots=[str(movie_dir)],
            allowed_categories=["movies"],
        )
        self.httpd = create_server(self.app)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body=None, cookie: str = "") -> tuple[int, dict, str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read() or b"{}")
            set_cookie = ""
            for h_name, h_val in resp.getheaders():
                if h_name.lower() == "set-cookie" and VIEWER_COOKIE_NAME in h_val:
                    set_cookie = h_val.split(";", 1)[0]
            return resp.status, data, set_cookie
        finally:
            conn.close()

    def test_tracker_routes_auth_isolation_device_flow_and_manual_sync(self):
        status, _, _ = self._req("GET", "/api/trackers")
        self.assertEqual(status, 401)

        st, _, alice_cookie = self._req("POST", "/api/auth/login", {"username": "alice", "password": "PassAlice1!"})
        self.assertEqual(st, 200)
        st, _, bob_cookie = self._req("POST", "/api/auth/login", {"username": "bob", "password": "PassBob1!"})
        self.assertEqual(st, 200)

        # Capabilities never expose client secrets.
        st, caps, _ = self._req("GET", "/api/trackers", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(caps["capabilities"]["anilist"]["oauth"])
        self.assertTrue(caps["capabilities"]["mal"]["oauth"])
        self.assertTrue(caps["capabilities"]["trakt"]["device"])
        self.assertNotIn("secret-ani-999", json.dumps(caps))
        self.assertNotIn("secret-trakt-999", json.dumps(caps))

        anime_vid = next(v for v in self.app.library.videos if v.category == "anime")
        movie_vid = next(v for v in self.app.library.videos if v.category == "movies")

        def fake_open(req, timeout=15, allowed_hosts=()):
            if "graphql.anilist.co" in req.full_url:
                q = json.loads(req.data.decode("utf-8"))["query"]
                if "Viewer" in q:
                    return _FakeHttpResp({"data": {"Viewer": {"id": 99, "name": "alice-ani"}}})
                if "mediaListEntry" in q:
                    return _FakeHttpResp({"data": {"Media": {"episodes": 28, "mediaListEntry": None}}})
                if "SaveMediaListEntry" in q:
                    return _FakeHttpResp({"data": {"SaveMediaListEntry": {"id": 1, "status": "CURRENT", "progress": 1}}})
            if req.full_url.endswith("/oauth/device/code"):
                return _FakeHttpResp({
                    "device_code": "dc-1", "user_code": "WXYZ-1234",
                    "verification_url": "https://trakt.tv/activate", "expires_in": 600, "interval": 5,
                })
            if req.full_url.endswith("/oauth/device/token"):
                return _FakeHttpResp({"access_token": "trakt-tok", "refresh_token": "trakt-ref", "expires_in": 3600})
            if req.full_url.endswith("/users/settings"):
                return _FakeHttpResp({"user": {"username": "alice-trakt", "ids": {"slug": "alice-trakt"}}})
            if req.full_url.endswith("/search/movie?query=Perfect+Days&limit=8&extended=full"):
                return _FakeHttpResp([{"type": "movie", "movie": {"title": "Perfect Days", "year": 2023, "ids": {"trakt": 555, "imdb": "tt27503384"}}}])
            raise AssertionError(req.full_url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_open):
            # Connect AniList via manual token
            st, res, _ = self._req("POST", "/api/trackers/connect", {"provider": "anilist", "action": "token", "token": "pat-1"}, cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(res["account"]["external_username"], "alice-ani")

            # Start MAL PKCE OAuth URL
            st, mal_auth, _ = self._req("POST", "/api/trackers/connect", {"provider": "mal", "action": "oauth"}, cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertIn("code_challenge_method=plain", mal_auth["auth_url"])

            # Start + poll Trakt device code
            st, dev, _ = self._req("POST", "/api/trackers/connect", {"provider": "trakt", "action": "start_device"}, cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(dev["user_code"], "WXYZ-1234")
            self.assertIn("<svg", dev["qr_svg"])

            st, polled, _ = self._req("POST", "/api/trackers/poll", {"provider": "trakt", "device_code": "dc-1"}, cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(polled["status"], "authorized")
            self.assertEqual(polled["account"]["external_username"], "alice-trakt")

            # Bind + inspect sheet via the live tracker sheet routes
            st, sheet, _ = self._req("POST", "/api/trackers/bind", {"id": anime_vid.series_id, "provider": "anilist", "external_id": "154587", "title": "Frieren"}, cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(sheet["rows"][0]["link"]["external_id"], "154587")

            # Cross-user scope enforcement: Bob cannot see/bind Alice's anime
            st, _, _ = self._req("GET", f"/api/trackers/sheet?id={anime_vid.series_id}", cookie=bob_cookie)
            self.assertEqual(st, 404)
            st, _, _ = self._req("POST", "/api/trackers/bind", {"id": anime_vid.series_id, "provider": "anilist", "external_id": "1"}, cookie=bob_cookie)
            self.assertEqual(st, 404)

            # Bob cannot disconnect Alice's accounts (his account list is separate/empty)
            st, bob_acc, _ = self._req("GET", "/api/trackers", cookie=bob_cookie)
            self.assertEqual(bob_acc["accounts"], [])

            # Automatic scrobble queue drains cleanly inside the mock
            alice_pid = int(self.alice["profile_id"])
            queued = self.app.trackers.record_progress(alice_pid, anime_vid, 1, 1, finished=True)
            self.assertEqual(queued, ["anilist"])
            self.app.trackers.process_due_once()
            self.app.trackers.stop()

            # Trakt search works
            st, hits, _ = self._req("GET", "/api/trackers/search?provider=trakt&kind=movie&q=Perfect+Days", cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(hits["results"][0]["external_id"], "555")

            # Disconnect
            st, disc, _ = self._req("POST", "/api/trackers/disconnect", {"provider": "trakt"}, cookie=alice_cookie)
            self.assertTrue(disc["removed"])
            _ = movie_vid  # movie remains verified in library

    def test_per_user_mal_and_trakt_api_credentials_isolation(self):
        # Clear server-wide Admin keys so users must rely on their own API keys.
        self.app.config.mal_client_id = ""
        self.app.config.trakt_client_id = ""
        self.app.config.trakt_client_secret = ""

        _, _, alice_cookie = self._req("POST", "/api/auth/login", {"username": "alice", "password": "PassAlice1!"})
        _, _, bob_cookie = self._req("POST", "/api/auth/login", {"username": "bob", "password": "PassBob1!"})

        st, caps, _ = self._req("GET", "/api/trackers", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertFalse(caps["capabilities"]["mal"]["oauth"])
        self.assertFalse(caps["capabilities"]["trakt"]["device"])

        # Alice saves her own MAL & Trakt API keys.
        st, saved_mal, _ = self._req("POST", "/api/trackers/connect", {
            "provider": "mal", "action": "save_app", "client_id": "alice-mal-cid",
        }, cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(saved_mal["capabilities"]["mal"]["oauth"])
        self.assertTrue(saved_mal["capabilities"]["mal"]["has_custom_app"])

        st, saved_trakt, _ = self._req("POST", "/api/trackers/connect", {
            "provider": "trakt", "action": "save_app",
            "client_id": "alice-trakt-cid", "client_secret": "alice-trakt-secret",
        }, cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(saved_trakt["capabilities"]["trakt"]["device"])
        self.assertNotIn("alice-trakt-secret", json.dumps(saved_trakt))

        # Secrets never leak via /api/auth/preferences or /api/auth/session.
        _, prefs_res, _ = self._req("GET", "/api/auth/preferences", cookie=alice_cookie)
        _, sess_res, _ = self._req("GET", "/api/auth/session", cookie=alice_cookie)
        self.assertNotIn("alice-trakt-secret", json.dumps(prefs_res) + json.dumps(sess_res))

        # Bob remains completely isolated and sets his own distinct Trakt API key.
        st, bob_caps, _ = self._req("GET", "/api/trackers", cookie=bob_cookie)
        self.assertFalse(bob_caps["capabilities"]["mal"]["oauth"])
        self.assertFalse(bob_caps["capabilities"]["trakt"]["device"])
        self._req("POST", "/api/trackers/connect", {
            "provider": "trakt", "action": "save_app",
            "client_id": "bob-trakt-cid", "client_secret": "bob-trakt-secret",
        }, cookie=bob_cookie)

        seen_bodies: list[dict] = []

        def fake_open(req, timeout=15, allowed_hosts=()):
            raw_body = req.data.decode("utf-8") if req.data else ""
            if req.full_url.endswith("/oauth/device/code"):
                seen_bodies.append({"url": req.full_url, "body": json.loads(raw_body)})
                return _FakeHttpResp({
                    "device_code": f"dc-{len(seen_bodies)}", "user_code": "CODE-99",
                    "verification_url": "https://trakt.tv/activate", "expires_in": 600, "interval": 5,
                })
            if req.full_url.endswith("/oauth/device/token"):
                seen_bodies.append({"url": req.full_url, "body": json.loads(raw_body)})
                return _FakeHttpResp({"access_token": "tok-user", "refresh_token": "ref-user", "expires_in": 3600})
            if req.full_url.endswith("/users/settings"):
                seen_bodies.append({"url": req.full_url, "trakt_key": req.headers.get("Trakt-api-key")})
                return _FakeHttpResp({"user": {"username": "distinct-user", "ids": {"slug": "distinct-user"}}})
            raise AssertionError(req.full_url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_open):
            st, mal_oauth, _ = self._req("POST", "/api/trackers/connect", {"provider": "mal", "action": "oauth"}, cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertIn("client_id=alice-mal-cid", mal_oauth["auth_url"])

            st, a_dev, _ = self._req("POST", "/api/trackers/connect", {"provider": "trakt", "action": "start_device"}, cookie=alice_cookie)
            self.assertEqual(st, 200)
            st, b_dev, _ = self._req("POST", "/api/trackers/connect", {"provider": "trakt", "action": "start_device"}, cookie=bob_cookie)
            self.assertEqual(st, 200)
            st, b_poll, _ = self._req("POST", "/api/trackers/poll", {"provider": "trakt", "device_code": b_dev["device_code"]}, cookie=bob_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(b_poll["status"], "authorized")

        self.assertEqual(seen_bodies[0]["body"]["client_id"], "alice-trakt-cid")
        self.assertEqual(seen_bodies[1]["body"]["client_id"], "bob-trakt-cid")
        self.assertEqual(seen_bodies[2]["body"]["client_secret"], "bob-trakt-secret")

        # Saving only an AniList client_id enables Implicit PIN flow without a secret or LAN callback.
        st, saved_ani, _ = self._req("POST", "/api/trackers/connect", {
            "provider": "anilist", "action": "save_app", "client_id": "99887",
        }, cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(saved_ani["capabilities"]["anilist"]["pin"])
        self.assertIn("response_type=token", saved_ani["capabilities"]["anilist"]["pin_url"])
        self.assertIn("client_id=99887", saved_ani["capabilities"]["anilist"]["pin_url"])
        self.assertFalse(saved_ani["capabilities"]["anilist"]["oauth"])

        # Clearing Alice's custom key removes the override cleanly.
        st, cleared, _ = self._req("POST", "/api/trackers/connect", {
            "provider": "mal", "action": "save_app", "clear": True,
        }, cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertFalse(cleared["capabilities"]["mal"]["oauth"])


if __name__ == "__main__":
    unittest.main()


class TrackerEntryClientTests(unittest.TestCase):
    def test_mal_and_trakt_entries_map_to_common_fields(self):
        sent = []

        def fake_open(req, timeout=15, allowed_hosts=()):
            sent.append((req.get_method(), req.full_url, req.data))
            url = req.full_url
            if "api.myanimelist.net" in url and req.get_method() == "GET":
                return _FakeHttpResp({"id": 52991, "title": "Frieren", "num_episodes": 28,
                                      "media_type": "tv", "status": "finished_airing",
                                      "main_picture": {"large": "https://cdn/mal.jpg"},
                                      "my_list_status": {"status": "watching", "score": 9,
                                                         "num_episodes_watched": 5, "is_rewatching": False,
                                                         "start_date": "2024-01-02"}})
            if "api.myanimelist.net" in url:
                return _FakeHttpResp({})
            if url.endswith("/shows/frieren?extended=full"):
                return _FakeHttpResp({"title": "Frieren", "status": "ended", "aired_episodes": 28,
                                      "ids": {"trakt": 77, "slug": "frieren"}})
            if url.endswith("/progress/watched"):
                return _FakeHttpResp({"aired": 28, "completed": 2, "seasons": [
                    {"number": 1, "episodes": [{"number": 1, "completed": True},
                                               {"number": 2, "completed": True},
                                               {"number": 3, "completed": False}]}]})
            if url.endswith("/sync/ratings/shows"):
                return _FakeHttpResp([{"rating": 8, "show": {"ids": {"trakt": 77}}}])
            raise AssertionError(url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_open):
            mal = MalClient.get_entry_full("tok", 52991)
            MalClient.save_entry("tok", 52991, status="planning", score=7.6, completed="2024-02-30x")
            trakt = TraktClient.get_entry_full("cid", "tok", media_kind="show", external_id="frieren")

        self.assertEqual((mal["status"], mal["progress"], mal["total"], mal["score"], mal["started"]),
                         ("watching", 5, 28, 9.0, "2024-01-02"))
        method, _url, form = sent[1]
        self.assertEqual(method, "PATCH")
        # MAL's own words, a whole-number score, and a malformed date cleared rather than sent.
        self.assertEqual(form.decode(), "status=plan_to_watch&is_rewatching=false&score=8&finish_date=")
        self.assertEqual((trakt["progress"], trakt["total"], trakt["score"], trakt["watched_episodes"]),
                         (2, 28, 8.0, [[1, 1], [1, 2]]))


class TrackerSheetTests(unittest.TestCase):
    """Per-viewer links, live entries and forward-only two-way sync (Aniyomi-style)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        show = root / "anime" / "Frieren"
        show.mkdir(parents=True)
        for ep in range(1, 5):
            (show / f"Frieren.S01E0{ep}.mkv").write_bytes(b"0" * 1024)
        cfg = Config(app_dir=root, port=0, host="127.0.0.1",
                     media_dirs=[MediaDir(path=str(root / "anime"), content_type="anime")],
                     anilist_client_id="ac-id", require_viewer_login=True)
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.trackers._auto_start = False
        self.app.library.scan(force=True)
        self.alice = self.app.progress.create_user("alice", hash_password("PassAlice1!"))
        self.carol = self.app.progress.create_user("carol", hash_password("PassCarol1!"))
        self.app.progress.upsert_tracker_account(int(self.alice["profile_id"]), "anilist",
                                                 external_username="alice-ani", access_token="tok-a")
        self.episodes = sorted(self.app.library.videos, key=lambda v: v.episode)
        self.series_id = self.episodes[0].series_id
        self.httpd = create_server(self.app)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.remote = {"progress": 3, "status": "CURRENT", "saves": []}

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self.tmp.cleanup()

    _req = TrackerHttpRoutesTests._req

    def _fake_anilist(self, req, timeout=15, allowed_hosts=()):
        body = json.loads(req.data.decode("utf-8"))
        if "SaveMediaListEntry" in body["query"]:
            variables = body["variables"]
            self.remote["saves"].append(variables)
            if "progress" in variables:
                self.remote["progress"] = variables["progress"]
            if "status" in variables:
                self.remote["status"] = variables["status"]
            return _FakeHttpResp({"data": {"SaveMediaListEntry": {"id": 5, "status": self.remote["status"],
                                                                  "progress": self.remote["progress"]}}})
        if "mediaListEntry" in body["query"]:
            return _FakeHttpResp({"data": {
                "Media": {"id": 154587, "title": {"english": "Frieren"}, "format": "TV", "status": "FINISHED",
                          "episodes": 28, "coverImage": {"large": "https://img/frieren.jpg"},
                          "siteUrl": "https://anilist.co/anime/154587",
                          "mediaListEntry": {"id": 5, "status": self.remote["status"],
                                             "progress": self.remote["progress"], "score": 9,
                                             "startedAt": {"year": 2024, "month": 1, "day": 2},
                                             "completedAt": {}}},
                "Viewer": {"mediaListOptions": {"scoreFormat": "POINT_10"}},
            }})
        raise AssertionError(req.full_url)

    def _finished(self, profile):
        done = self.app.progress.all(profile)
        return [v.episode for v in self.episodes if (done.get(v.id) or {}).get("finished")]

    def test_bind_pulls_remote_ahead_pushes_local_ahead_and_stays_per_viewer(self):
        st, _, alice = self._req("POST", "/api/auth/login", {"username": "alice", "password": "PassAlice1!"})
        st, _, carol = self._req("POST", "/api/auth/login", {"username": "carol", "password": "PassCarol1!"})
        alice_pid = int(self.alice["profile_id"])
        self.app.progress.save(self.episodes[0].id, 0, 0, True, profile=alice_pid)

        with mock.patch("litejelly.trackers.open_remote", side_effect=self._fake_anilist):
            # Only connected trackers are offered; nothing linked yet.
            st, sheet, _ = self._req("GET", f"/api/trackers/sheet?id={self.series_id}", cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual([r["provider"] for r in sheet["rows"]], ["anilist"])
            self.assertIsNone(sheet["rows"][0]["link"])
            self.assertEqual([c["provider"] for c in sheet["connectable"]], ["mal"])

            # Linking pulls AniList's progress (3) forward into LiteJelly.
            st, sheet, _ = self._req("POST", "/api/trackers/bind", {
                "id": self.series_id, "provider": "anilist", "external_id": "154587", "title": "Frieren",
            }, cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual(self._finished(alice_pid), [1, 2, 3])
            self.assertEqual(sheet["applied"]["marked"], 2)
            entry = sheet["rows"][0]["entry"]
            self.assertEqual((entry["status"], entry["progress"], entry["total"], entry["score"]),
                             ("watching", 3, 28, 9.0))
            self.assertEqual(entry["started"], "2024-01-02")
            # Covers come through the same-origin image proxy (the page CSP blocks other hosts).
            self.assertTrue(entry["poster_url"].startswith("/media/ext/art?tok="))
            self.assertEqual(self.remote["saves"], [])

            # Watching further here moves AniList forward on the next sync.
            self.app.progress.save(self.episodes[3].id, 0, 0, True, profile=alice_pid)
            st, sheet, _ = self._req("GET", f"/api/trackers/sheet?id={self.series_id}", cookie=alice)
            self.assertEqual(self.remote["progress"], 4)
            self.assertEqual(sheet["applied"]["pushed"], ["AniList"])

            # A hand edit lowers progress everywhere, so it does not bounce back.
            st, sheet, _ = self._req("POST", "/api/trackers/entry", {
                "id": self.series_id, "provider": "anilist", "progress": 2,
            }, cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual(self._finished(alice_pid), [1, 2])
            self.assertEqual(self.remote["progress"], 2)

            # Status and score edits go to AniList in its own vocabulary.
            st, _, _ = self._req("POST", "/api/trackers/entry", {
                "id": self.series_id, "provider": "anilist", "status": "on_hold", "score": 8,
            }, cookie=alice)
            self.assertEqual(self.remote["saves"][-1]["status"], "PAUSED")
            self.assertEqual(self.remote["saves"][-1]["score"], 8.0)

            # Another viewer neither sees Alice's link nor can write to her tracker.
            st, other, _ = self._req("GET", f"/api/trackers/sheet?id={self.series_id}", cookie=carol)
            self.assertEqual(other["rows"], [])
            st, _, _ = self._req("POST", "/api/trackers/bind", {
                "id": self.series_id, "provider": "anilist", "external_id": "1",
            }, cookie=carol)
            self.assertEqual(st, 400)

            # Background sync on opening the show is rate-limited.
            st, auto, _ = self._req("GET", f"/api/trackers/sheet?id={self.series_id}&auto=1", cookie=alice)
            self.assertIsNone(auto["applied"])

            st, sheet, _ = self._req("POST", "/api/trackers/unbind",
                                     {"id": self.series_id, "provider": "anilist"}, cookie=alice)
            self.assertIsNone(sheet["rows"][0]["link"])
            self.assertIsNone(self.app.progress.get_tracker_link(alice_pid, self.series_id, "anilist"))

    def test_multi_season_anime_links_and_syncs_each_season_separately(self):
        from litejelly.tracker_sync import season_link_key

        show_root = Path(self.app.config.media_dirs[0].path) / "Frieren"
        s2_files = []
        for ep in range(1, 3):
            p = show_root / f"Frieren.S02E0{ep}.mkv"
            p.write_bytes(b"0" * 1024)
            s2_files.append(p)
        sp_file = show_root / "Frieren.S00E01.mkv"
        sp_file.write_bytes(b"0" * 1024)
        self.app.library.scan(force=True)

        s1_eps = sorted([v for v in self.app.library.videos if v.season == 1], key=lambda v: v.episode)
        s2_eps = sorted([v for v in self.app.library.videos if v.season == 2], key=lambda v: v.episode)
        s0_eps = [v for v in self.app.library.videos if v.season == 0]
        self.assertEqual((len(s1_eps), len(s2_eps), len(s0_eps)), (4, 2, 1))
        series_id = s1_eps[0].series_id
        self.assertEqual(season_link_key(series_id, "anilist", 1, media_kind="anime"), series_id)
        self.assertEqual(season_link_key(series_id, "anilist", 2, media_kind="anime"), f"{series_id}:s2")
        self.assertEqual(season_link_key(series_id, "anilist", 0, media_kind="anime"), f"{series_id}:s0")
        self.assertEqual(season_link_key(series_id, "trakt", 2, media_kind="show"), series_id)
        self.assertEqual(season_link_key("ext:a:b", "anilist", 2, media_kind="anime", is_ext=True), "ext:a:b")

        alice_pid = int(self.alice["profile_id"])
        # Mark all of Season 1 watched so default season becomes Season 2.
        for v in s1_eps:
            self.app.progress.save(v.id, 0, 0, True, profile=alice_pid)

        _, _, alice = self._req("POST", "/api/auth/login", {"username": "alice", "password": "PassAlice1!"})
        remote_by_id = {
            154587: {"progress": 4, "status": "COMPLETED", "total": 4},
            170068: {"progress": 1, "status": "CURRENT", "total": 12},
        }
        saves = []

        def fake_multi(req, timeout=15, allowed_hosts=()):
            body = json.loads(req.data.decode("utf-8"))
            v = body.get("variables") or {}
            if "SaveMediaListEntry" in body["query"]:
                saves.append(v)
                entry = remote_by_id[v["mediaId"]]
                if "progress" in v:
                    entry["progress"] = v["progress"]
                if "status" in v:
                    entry["status"] = v["status"]
                return _FakeHttpResp({"data": {"SaveMediaListEntry": {"id": v["mediaId"], "status": entry["status"], "progress": entry["progress"]}}})
            if "mediaListEntry" in body["query"]:
                entry = remote_by_id[v["id"]]
                return _FakeHttpResp({"data": {
                    "Media": {"id": v["id"], "title": {"english": f"Entry {v['id']}"}, "format": "TV", "status": "FINISHED",
                              "episodes": entry["total"], "coverImage": {"large": "https://img/c.jpg"},
                              "siteUrl": f"https://anilist.co/anime/{v['id']}",
                              "mediaListEntry": {"id": v["id"], "status": entry["status"], "progress": entry["progress"],
                                                 "score": 8, "startedAt": {}, "completedAt": {}}},
                    "Viewer": {"mediaListOptions": {"scoreFormat": "POINT_10"}},
                }})
            raise AssertionError(req.full_url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_multi):
            # Default season picks Season 2 (first season with unwatched episodes).
            st, sheet, _ = self._req("GET", f"/api/trackers/sheet?id={series_id}", cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual(sheet["seasons"], [1, 2, 0])
            self.assertEqual(sheet["season"], 2)
            self.assertEqual(sheet["search_query"], "Frieren Season 2")
            self.assertEqual(sheet["rows"][0]["scope"], "season")

            # Link Season 1 to 154587 and Season 2 to 170068.
            self._req("POST", "/api/trackers/bind", {
                "id": series_id, "provider": "anilist", "season": 1, "external_id": "154587", "title": "Frieren",
            }, cookie=alice)
            st, s2_sheet, _ = self._req("POST", "/api/trackers/bind", {
                "id": series_id, "provider": "anilist", "season": 2, "external_id": "170068", "title": "Frieren Season 2",
            }, cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual(s2_sheet["season"], 2)
            self.assertEqual(s2_sheet["episodes"], 2)
            # Only S02E01 was marked watched by linking Season 2 at progress 1.
            done = self.app.progress.all(alice_pid)
            self.assertTrue(done[s2_eps[0].id]["finished"])
            self.assertFalse((done.get(s2_eps[1].id) or {}).get("finished"))
            self.assertFalse((done.get(s0_eps[0].id) or {}).get("finished"))
            self.assertEqual(self.app.progress.get_tracker_link(alice_pid, series_id, "anilist")["external_id"], "154587")
            self.assertEqual(self.app.progress.get_tracker_link(alice_pid, f"{series_id}:s2", "anilist")["external_id"], "170068")

            # Hand-editing Season 2 to 0 unmarks only Season 2; Season 1 stays watched.
            st, _s2_edit, _ = self._req("POST", "/api/trackers/entry", {
                "id": series_id, "provider": "anilist", "season": 2, "progress": 0,
            }, cookie=alice)
            self.assertEqual(st, 200)
            done = self.app.progress.all(alice_pid)
            self.assertTrue(all(done[v.id]["finished"] for v in s1_eps))
            self.assertFalse(done[s2_eps[0].id]["finished"])
            self.assertEqual(remote_by_id[154587]["progress"], 4)
            self.assertEqual(remote_by_id[170068]["progress"], 0)

            # Worker skips auto-matching Season 0 specials.
            self.app.trackers.record_progress(alice_pid, s0_eps[0], 100, 100, finished=True)
            self.app.trackers.process_due_once()
            self.assertIsNone(self.app.progress.get_tracker_link(alice_pid, f"{series_id}:s0", "anilist"))

    def test_partial_local_episode_range_matches_by_episode_number(self):
        # Reproduce having only episodes 7..16 locally while tracker reports 13/16.
        partial_dir = Path(self.app.config.media_dirs[0].path) / "Partial"
        partial_dir.mkdir(parents=True)
        for ep in range(7, 17):
            (partial_dir / f"Partial.S02E{ep:02d}.mkv").write_bytes(b"0" * 1024)
        self.app.library.scan(force=True)

        eps = sorted([v for v in self.app.library.videos if v.title == "Partial"], key=lambda v: v.episode)
        self.assertEqual([v.episode for v in eps], list(range(7, 17)))
        series_id = eps[0].series_id
        alice_pid = int(self.alice["profile_id"])
        _, _, alice = self._req("POST", "/api/auth/login", {"username": "alice", "password": "PassAlice1!"})

        remote = {"progress": 13, "status": "CURRENT"}

        def fake_partial(req, timeout=15, allowed_hosts=()):
            body = json.loads(req.data.decode("utf-8"))
            v = body.get("variables") or {}
            if "SaveMediaListEntry" in body["query"]:
                if "progress" in v:
                    remote["progress"] = v["progress"]
                if "status" in v:
                    remote["status"] = v["status"]
                return _FakeHttpResp({"data": {"SaveMediaListEntry": {"id": 9, "status": remote["status"], "progress": remote["progress"]}}})
            if "mediaListEntry" in body["query"]:
                return _FakeHttpResp({"data": {
                    "Media": {"id": 2001, "title": {"english": "Partial S2"}, "format": "TV", "status": "FINISHED",
                              "episodes": 16, "coverImage": {"large": "https://img/p.jpg"},
                              "siteUrl": "https://anilist.co/anime/2001",
                              "mediaListEntry": {"id": 9, "status": remote["status"], "progress": remote["progress"],
                                                 "score": 8, "startedAt": {}, "completedAt": {}}},
                    "Viewer": {"mediaListOptions": {"scoreFormat": "POINT_10"}},
                }})
            raise AssertionError(req.full_url)

        with mock.patch("litejelly.trackers.open_remote", side_effect=fake_partial):
            st, sheet, _ = self._req("POST", "/api/trackers/bind", {
                "id": series_id, "provider": "anilist", "season": 2, "external_id": "2001", "title": "Partial S2",
            }, cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual(sheet["search_query"], "Partial Season 2")
            self.assertEqual(sheet["max_episode"], 16)
            self.assertEqual(sheet["local_progress"], 13)
            done = self.app.progress.all(alice_pid)
            watched_eps = [v.episode for v in eps if (done.get(v.id) or {}).get("finished")]
            self.assertEqual(watched_eps, [7, 8, 9, 10, 11, 12, 13])

            # Finishing episode 14 locally pushes 14 (not list index 8) and leaves 15-16 unwatched.
            ep14 = next(v for v in eps if v.episode == 14)
            self.app.progress.save(ep14.id, 0, 0, True, profile=alice_pid)
            st, sheet, _ = self._req("GET", f"/api/trackers/sheet?id={series_id}&season=2", cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual(remote["progress"], 14)
            done = self.app.progress.all(alice_pid)
            self.assertEqual([v.episode for v in eps if (done.get(v.id) or {}).get("finished")],
                             [7, 8, 9, 10, 11, 12, 13, 14])

            # Hand-editing progress to 12 does not clamp to len(eps)=10; it unmarks 13-14.
            st, _sheet, _ = self._req("POST", "/api/trackers/entry", {
                "id": series_id, "provider": "anilist", "season": 2, "progress": 12,
            }, cookie=alice)
            self.assertEqual(st, 200)
            self.assertEqual(remote["progress"], 12)
            done = self.app.progress.all(alice_pid)
            self.assertEqual([v.episode for v in eps if (done.get(v.id) or {}).get("finished")],
                             [7, 8, 9, 10, 11, 12])

    def test_oauth_popup_result_uses_external_script_under_csp(self):
        from litejelly import tracker_routes

        sent = {}

        class _Sink:
            def send_bytes(self, payload, content_type, **_kwargs):
                sent["body"] = payload.decode("utf-8")
                sent["ctype"] = content_type

        tracker_routes._send_popup_result(_Sink(), True, "Connected", "Signed in as <alice>", "anilist")
        self.assertIn("src='/static/tracker-popup.js'", sent["body"])
        self.assertIn("data-payload=", sent["body"])
        self.assertNotIn("postMessage(", sent["body"])
        self.assertNotIn("<alice>", sent["body"])
        self.assertIn("&lt;alice&gt;", sent["body"])
        popup_js = (Path(__file__).resolve().parent.parent / "static" / "tracker-popup.js")
        self.assertTrue(popup_js.is_file())

    def test_sheet_preserves_trakt_season_zero_removes_on_lower_and_skips_reconcile_on_error(self):
        from types import SimpleNamespace
        from litejelly import tracker_sheet

        alice_pid = int(self.alice["profile_id"])
        self.app.progress.upsert_tracker_account(
            alice_pid, "trakt", external_username="alice-trakt", access_token="trakt-tok",
        )
        special = SimpleNamespace(
            id="sp1", series_id="sh1", series_title="Show", title="OVA",
            category="show", season=0, episode=1,
        )
        ep1 = SimpleNamespace(
            id="ep1", series_id="sh1", series_title="Show", title="Ep 1",
            category="show", season=1, episode=1,
        )
        item = tracker_sheet.SheetItem(self.app, alice_pid, "sh1", [special, ep1])
        self.app.progress.set_tracker_link(alice_pid, "sh1", "trakt", "77", media_type="show")
        self.app.progress.save("sp1", 0, 0, True, profile=alice_pid)
        links = item.links_for(["trakt"])

        added = []
        removed = []

        def fake_add(_cid, _tok, *, media_kind, external_id, episodes=None):
            added.append((media_kind, external_id, episodes))

        def fake_remove(_cid, _tok, *, media_kind, external_id, episodes=None):
            removed.append((media_kind, external_id, episodes))

        # Season 0 special must push (0, 1), never (1, 1).
        with mock.patch("litejelly.tracker_sheet.TraktClient.add_watched", side_effect=fake_add):
            fetched = {"trakt": {"entry": {"progress": 0, "watched_episodes": []}}}
            tracker_sheet.reconcile(self.app, item, links, fetched)
        self.assertEqual(added, [("show", "77", [(0, 1)])])
        reconciled_at = self.app.progress.get_tracker_link(alice_pid, "sh1", "trakt")["reconciled_at"]
        self.assertGreater(reconciled_at, 0)

        # Errors must NOT refresh reconciled_at.
        with mock.patch.object(self.app.progress, "mark_tracker_links_reconciled") as mark_spy:
            tracker_sheet.reconcile(self.app, item, links, {"trakt": {"error": "boom"}})
            mark_spy.assert_not_called()

        # Lowering progress on season 1 removes S01E01 from Trakt; season 0 removes S00E01.
        self.app.progress.save("ep1", 0, 0, True, profile=alice_pid)
        with mock.patch("litejelly.tracker_sheet.TraktClient.remove_watched", side_effect=fake_remove):
            res = tracker_sheet.set_progress_everywhere(self.app, item, links, 0)
        self.assertEqual(res["unmarked"], 1)
        special_item = tracker_sheet.SheetItem(self.app, alice_pid, "sh1", [special, ep1], season=0)
        with mock.patch("litejelly.tracker_sheet.TraktClient.remove_watched", side_effect=fake_remove):
            res_sp = tracker_sheet.set_progress_everywhere(self.app, special_item, links, 0)
        self.assertEqual(res_sp["unmarked"], 1)
        self.assertEqual(removed, [("show", "77", [(1, 1)]), ("show", "77", [(0, 1)])])

    def test_fetch_entries_times_out_stalled_provider(self):
        import threading
        from litejelly import tracker_sheet

        gate = threading.Event()
        alice_pid = int(self.alice["profile_id"])
        links = {"anilist": {"external_id": "1"}}

        def stall(*_a, **_kw):
            gate.wait(5.0)
            return {}

        try:
            with mock.patch("litejelly.tracker_sheet.fetch_entry", side_effect=stall):
                out = tracker_sheet.fetch_entries(self.app, alice_pid, links, "anime", timeout=0.05)
        finally:
            gate.set()
        self.assertEqual(out["anilist"], {"error": "AniList timed out"})

    def test_resolve_item_videos_respects_extensions_disabled(self):
        from litejelly import tracker_routes

        self.app.config.extensions_enabled = False
        try:
            key, vids = tracker_routes._resolve_item_videos(self.app, self.alice, "ext:demo:abc123")
            self.assertEqual((key, vids), ("", []))
        finally:
            self.app.config.extensions_enabled = True

    def test_resolve_item_videos_maps_extension_media_type_for_trakt(self):
        from litejelly import tracker_routes
        from litejelly.tracker_sync import applicable_providers, classify_media_kind

        alice_pid = int(self.alice["profile_id"])
        self.app.progress.upsert_installed_extension(
            ext_id="media_ext", name="Media Ext", source_dir="__test__:media_ext",
            allowed_profile_ids=[alice_pid],
        )
        for idx, (mtype, expected_kind, expected_providers) in enumerate([
            ("movie", "movie", ("trakt",)),
            ("shows", "show", ("trakt",)),
            ("anime", "anime", ("anilist", "mal")),
        ]):
            key = f"ext:media_ext:item{idx}"
            self.app.progress.upsert_ext_episode_index(
                video_id=f"ext:media_ext:ep{idx}",
                ext_id="media_ext",
                item_id=f"item{idx}",
                item_key=key,
                episode_id=f"ep{idx}",
                title=f"Title {idx}",
                series_title=f"Series {idx}",
                media_type=mtype,
            )
            resolved_key, vids = tracker_routes._resolve_item_videos(self.app, self.alice, key)
            self.assertEqual(resolved_key, key)
            kind = classify_media_kind(vids[0])
            self.assertEqual(kind, expected_kind)
            self.assertEqual(applicable_providers(kind), expected_providers)
