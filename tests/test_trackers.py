"""Tests for watch-progress trackers (AniList, MyAnimeList, Trakt.tv) and queue sync."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from litejelly.config import Config
from litejelly.settings import validate as validate_settings
from litejelly.store import ProgressStore
from litejelly.trackers import AniListClient, MalClient, TrackerError, TraktClient
from litejelly.tracker_sync import TrackerSyncWorker, applicable_providers, classify_media_kind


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
        self.worker = TrackerSyncWorker(self.store, lambda: self.cfg)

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
        mapping = self.store.get_tracker_mapping("ser-frieren", "anilist")
        self.assertEqual(mapping["external_id"], "154587")
        # Duplicate auto-scrobble for same episode is skipped now.
        self.assertEqual(self.worker.record_progress(self.profile_id, anime, 95, 100), [])

    def test_retryable_network_error_requeues_and_auth_error_disables_account(self):
        self.store.upsert_tracker_account(self.profile_id, "trakt", access_token="t-bad")
        film = SimpleNamespace(
            id="m1", category="movies", series_id=None, series_title="",
            title="Movie One", season=None, episode=None, year=2024, mal_id=None, meta={},
        )
        self.store.set_tracker_mapping("m1", "trakt", "901", media_type="movie", title="Movie One", year=2024)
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


if __name__ == "__main__":
    unittest.main()
