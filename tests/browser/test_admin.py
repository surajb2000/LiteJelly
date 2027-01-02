"""Drive the real admin page against fixture APIs.

The key status used to read "Ready" after one typed letter. Only the provider's
answer, relayed by /api/admin/metadata/test, may say that now.
"""

from __future__ import annotations

import json
import mimetypes
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://litejelly.test"
SETTINGS = {
    "server_name": "LiteJelly", "port": 8000, "host": "0.0.0.0", "media_dirs": [],
    "scan_interval": 60, "thumbnail_workers": 2, "allow_hevc_direct": False,
    "trickplay": True, "trickplay_interval": 10, "online_metadata": True,
    "tmdb_api_key": "", "omdb_api_key": "saved-but-wrong", "stream_buffer_mb": 8,
    "ffmpeg_path": "", "ffprobe_path": "", "log_verbosity": "info", "log_to_file": True,
    "log_to_console": False, "log_max_mb": 2, "log_backups": 3,
    "hls_enabled": True, "hls_max_cache_mb": 2048,
    "transcode": {"preset": "veryfast", "hwaccel": "none", "crf": 22, "max_concurrent": 2,
                  "max_video_bitrate": "3000k", "audio_bitrate": "160k",
                  "resolution": "1280x720"},
}
KEY_ANSWERS = {
    "good": {"ok": True, "state": "valid", "detail": ""},
    "offline": {"ok": False, "state": "failed", "detail": "TMDb: Could not reach the service"},
}


class AdminKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """Launch one headless browser without touching the user's Chrome profile."""
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        """Isolate storage and API history, and fail on any page exception."""
        self.context = self.browser.new_context(viewport={"width": 1280, "height": 900})
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.set_default_timeout(5000)
        self.key_checks = []
        self.provider_checks = []
        self.sign_in_ok = True
        self.account = {"configured": True, "username": "viewer", "has_key": True,
                        "has_password": True, "verified": False, "error": ""}
        self.errors = []
        self.profiles = [{"id": 1, "name": "Home"}]
        self.settings_posts = 0
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.context.route("**/*", self.respond)

    def tearDown(self):
        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(artifacts / f"{self._testMethodName}.png"))
        self.assertEqual(self.errors, [])

    def respond(self, route):
        """Serve repository assets and fixture admin APIs; nothing reaches a real server."""
        parsed = urlparse(route.request.url)
        if parsed.netloc != "litejelly.test":
            self.errors.append("Unexpected external request: " + parsed.netloc)
            route.abort()
            return
        if parsed.path in ("/admin", "/user") or parsed.path.startswith("/static/"):
            if parsed.path == "/admin":
                relative = "admin.html"
            elif parsed.path == "/user":
                relative = "user.html"
            else:
                relative = parsed.path[len("/static/"):]
            target = (ROOT / "static" / relative).resolve()
            if ROOT / "static" not in target.parents or not target.is_file():
                route.fulfill(status=404, body="Missing test asset")
                return
            route.fulfill(status=200, body=target.read_bytes(),
                          content_type=mimetypes.guess_type(target.name)[0] or "text/plain")
            return
        if parsed.path == "/api/admin/session":
            data = getattr(self, "session_payload", {"state": "ready", "username": "admin"})
        elif parsed.path == "/api/admin/settings":
            if route.request.method == "POST":
                self.settings_posts += 1
                self.settings_payloads = getattr(self, "settings_payloads", [])
                self.settings_payloads.append(json.loads(route.request.post_data or "{}"))
            data = {"settings": getattr(self, "settings_override", SETTINGS),
                    "content_types": getattr(self, "content_types_override", ["mixed"]),
                    "presets": ["veryfast"],
                    "hwaccels": ["none"], "restart_required_fields": ["port", "host"],
                    "library": {"count": 0}, "metadata": {"enabled": True, "records": 0,
                                                          "shows": []},
                    "ffmpeg": {"available": True},
                    "hls": {"bytes": 0, "sessions": 0, "active": 0}, "version": "test"}
        elif parsed.path == "/api/admin/browse":
            req_path = parse_qs(parsed.query).get("path", [""])[0]
            browse_map = getattr(self, "browse_map", {})
            if req_path in browse_map:
                data = browse_map[req_path]
            else:
                data = {"path": "", "parent": None, "entries": [{"name": "media", "path": "/media"}]}
            held = getattr(self, "held_browses", None)
            if held is not None and not req_path:
                held.append((route, data))
                return
        elif parsed.path == "/api/admin/providers/check":
            body = json.loads(route.request.post_data or "{}")
            provider = body.get("provider")
            self.provider_checks.append(provider)
            if provider == "aniskip":
                data = {"ok": False, "provider": provider, "state": "failed",
                        "detail": "AniSkip server unreachable"}
            else:
                data = {"ok": True, "provider": provider, "state": "valid",
                        "detail": f"{provider} is reachable."}
        elif parsed.path == "/api/admin/metadata/test":
            body = json.loads(route.request.post_data or "{}")
            self.key_checks.append((body.get("provider"), body.get("key")))
            data = KEY_ANSWERS.get(body.get("key"), {
                "ok": False, "state": "rejected", "detail": "TMDb: Invalid API key"})
        elif parsed.path == "/api/admin/opensubtitles":
            data = {"ok": True, "opensubtitles": self.account}
        elif parsed.path == "/api/admin/opensubtitles/test":
            if self.sign_in_ok:
                data = {"ok": True, "username": "viewer"}
            else:
                route.fulfill(status=502, json={"ok": False,
                                                "error": "You cannot consume this service"})
                return
        elif parsed.path == "/api/admin/playback/diag":
            data = {"ok": True, "events": []}
        elif parsed.path == "/api/admin/playback/diag/clear":
            data = {"ok": True}
        elif parsed.path == "/api/user/stats":
            data = {
                "ok": True,
                "summary": {"hours_watched": 12.5, "completed_videos": 4, "books_finished": 1,
                            "pages_read": 240, "playlists": 2, "songs_total": 40, "streak_days": 3},
                "recent": [{"kind": "video", "title": "Sample Film", "subtitle": "Movies",
                            "status": "Finished", "finished": True, "updated_at": 1700000000}],
            }
        elif parsed.path == "/api/admin/library/items":
            data = getattr(self, "identify_listing", {"ok": True, "items": [], "folders": []})
        elif parsed.path == "/api/admin/suggestions":
            data = getattr(self, "suggestions_listing", {"ok": True, "suggestions": [], "pending_count": 0})
        elif parsed.path == "/api/admin/library/identify":
            body = json.loads(route.request.post_data or "{}")
            self.identify_posts = getattr(self, "identify_posts", [])
            self.identify_posts.append(body)
            data = {"ok": True, "nfo": "tvshow.nfo" if body.get("scope") == "folder" else "clip.nfo",
                    "title": body.get("title", ""), "category": body.get("kind", "shows")}
        elif parsed.path == "/favicon.ico":
            route.fulfill(status=404, body="")
            return
        elif parsed.path == "/api/profiles":
            data = {"profiles": self.profiles, "default": self.profiles[0]["id"]}
        elif parsed.path == "/api/auth/session":
            data = {"authenticated": True, "auth_required": True, "has_users": True,
                    "has_admin": True,
                    "user": {"id": 1, "username": "alice", "display_name": "Alice",
                             "role": "member", "profile_id": 1},
                    "preferences": {"theme": {"surface": "obsidian", "seed": "sky"}},
                    "accounts": []}
        elif parsed.path in ("/api/trackers", "/api/trackers/accounts"):
            caps = getattr(self, "tracker_caps", {
                "anilist": {"oauth": False, "manual": True, "has_custom_app": False, "has_server_default": False},
                "mal": {"oauth": False, "has_custom_app": False, "has_server_default": False},
                "trakt": {"device": False, "has_custom_app": False, "has_server_default": False},
            })
            data = {"accounts": [], "capabilities": caps, "scrobble_percent": 80}
        elif parsed.path == "/api/trackers/connect":
            body = json.loads(route.request.post_data or "{}")
            if body.get("action") == "save_app" and body.get("provider") == "mal":
                self.tracker_caps = {
                    "anilist": {"oauth": False, "manual": True, "has_custom_app": False, "has_server_default": False},
                    "mal": {"oauth": True, "has_custom_app": True, "custom_client_id": body.get("client_id", ""), "has_server_default": False},
                    "trakt": {"device": False, "has_custom_app": False, "has_server_default": False},
                }
                data = {"ok": True, "capabilities": self.tracker_caps}
            else:
                data = {"ok": True}
        elif parsed.path == "/api/admin/setup":
            body = json.loads(route.request.post_data or "{}")
            self.setup_posts = getattr(self, "setup_posts", [])
            self.setup_posts.append(body)
            data = {"ok": True, "username": body.get("username", "admin")}
        elif parsed.path == "/api/admin/users":
            if route.request.method == "POST":
                body = json.loads(route.request.post_data or "{}")
                self.user_posts = getattr(self, "user_posts", [])
                self.user_posts.append(body)
                data = {"ok": True, "user": {"id": 1, "username": body.get("username", "")}}
            else:
                data = {"ok": True, "users": [], "sessions": []}
        elif parsed.path == "/api/admin/hls/clear":
            data = {"ok": True, "removed_bytes": 0,
                    "hls": {"bytes": 0, "sessions": 0, "active": 0}}
        elif parsed.path.startswith("/api/admin/profiles"):
            self.change_profiles(route, parsed.path, json.loads(route.request.post_data or "{}"))
            return
        else:
            self.errors.append("Unexpected fixture route: " + parsed.path)
            route.abort()
            return
        route.fulfill(json=data)

    def change_profiles(self, route, path, body):
        """Just enough of the server's profile rules to drive the card."""
        names = [p["name"].lower() for p in self.profiles]
        if path.endswith("/delete"):
            if len(self.profiles) == 1:
                route.fulfill(status=409, json={"error": "The last profile cannot be deleted"})
                return
            self.profiles = [p for p in self.profiles if p["id"] != body["id"]]
            route.fulfill(json={"ok": True, "removed": 3, "profiles": self.profiles})
            return
        if (body.get("name") or "").lower() in names:
            route.fulfill(status=400, json={"error": "A profile with that name already exists"})
            return
        if path.endswith("/rename"):
            profile = next(p for p in self.profiles if p["id"] == body["id"])
            profile["name"] = body["name"]
        else:
            profile = {"id": max(p["id"] for p in self.profiles) + 1, "name": body["name"]}
            self.profiles.append(profile)
        route.fulfill(json={"ok": True, "profile": profile, "profiles": self.profiles})

    def open_admin(self, panel="panel-integrations"):
        self.page.goto(ORIGIN + "/admin")
        expect(self.page.locator("#tabs")).to_be_visible()
        if panel and panel != "panel-general":
            self.page.locator(f'.tab[data-panel="{panel}"]').click()

    def test_typing_a_key_is_not_called_ready(self):
        self.open_admin()
        self.page.locator('[data-provider-row="tmdb"] [data-key-toggle="tmdb"]').last.click()
        field = self.page.locator("#tmdb_api_key")
        pill = self.page.locator("#tmdb-status")
        expect(pill).to_have_text("Needs key")
        field.press_sequentially("x")
        expect(pill).to_have_text("Not checked")
        self.assertNotIn(("tmdb", "x"), self.key_checks, "typing alone must not send the key")

    def test_only_the_providers_answer_decides(self):
        self.open_admin()
        self.page.locator('[data-provider-row="tmdb"] [data-key-toggle="tmdb"]').last.click()
        field = self.page.locator("#tmdb_api_key")
        pill = self.page.locator("#tmdb-status")
        for key, shown in (("wrong", "Rejected"), ("offline", "Couldn\u2019t check"), ("good", "Ready")):
            with self.subTest(key=key):
                field.fill(key)
                self.page.locator("#tmdb-test").click()
                expect(pill).to_have_text(shown)
                if key == "offline":
                    expect(self.page.locator("#tmdb-check")).to_contain_text("Could not reach")
        expect(self.page.locator("#tmdb-drawer")).to_be_hidden()

    def test_a_saved_key_is_checked_when_the_page_opens(self):
        self.open_admin()
        expect(self.page.locator("#omdb-status")).to_have_text("Rejected")
        expect(self.page.locator('[data-provider-note="omdb"]').last).to_contain_text("Invalid API key")
        self.assertIn(("omdb", "saved-but-wrong"), self.key_checks)
        self.assertNotIn("tmdb", [provider for provider, _key in self.key_checks])

    def test_test_button_rechecks_the_same_key(self):
        self.open_admin()
        self.page.locator('[data-provider-row="omdb"] [data-key-toggle="omdb"]').last.click()
        self.page.locator("#omdb-test").click()
        expect(self.page.locator("#omdb-status")).to_have_text("Rejected")
        self.assertEqual(self.key_checks.count(("omdb", "saved-but-wrong")), 2)

    def test_provider_reachability_check_buttons(self):
        self.open_admin()
        self.page.locator('[data-check-provider="tvmaze"]').click()
        expect(self.page.locator('[data-provider-note="tvmaze"]')).to_contain_text("reachable")
        self.page.locator('[data-check-provider="aniskip"]').click()
        expect(self.page.locator('[data-provider-pill="aniskip"]')).to_have_text("Unreachable")
        expect(self.page.locator('[data-provider-note="aniskip"]')).to_contain_text("unreachable")
        self.assertEqual(self.provider_checks, ["tvmaze", "aniskip"])

    def test_opensubtitles_is_ready_only_after_signing_in(self):
        self.open_admin()
        state = self.page.locator("#os-state")
        expect(state).to_have_text("Saved, not checked yet")
        self.page.locator("#os-modal-open").click()
        expect(self.page.locator("#os-modal")).to_be_visible()
        self.page.locator("#os-test").click()
        expect(state).to_have_text("Ready, signed in as viewer")
        self.sign_in_ok = False
        self.page.locator("#os-test").click()
        expect(state).to_have_text("Sign-in failed: You cannot consume this service")

    def test_profiles_are_added_renamed_and_deleted(self):
        self.open_admin("panel-users")
        rows = self.page.locator("#profiles .profile-row")
        expect(rows).to_have_count(1)
        expect(rows.first.locator("button", has_text="Delete")).to_be_disabled()

        new = self.page.locator("#profile-new")
        new.fill("Kids")
        new.press("Enter")
        expect(rows).to_have_count(2)
        expect(new).to_have_value("")
        expect(self.page.locator("#profile-status")).to_have_text("Added Kids")

        new.fill("home")
        self.page.locator("#profile-add").click()
        expect(self.page.locator("#profile-status")).to_have_text(
            "A profile with that name already exists")
        expect(rows).to_have_count(2)

        name = rows.nth(1).locator("input")
        name.fill("Children")
        name.press("Enter")
        expect(self.page.locator("#profile-status")).to_have_text("Renamed to Children")
        self.assertEqual(self.profiles[1]["name"], "Children")

        self.page.once("dialog", lambda dialog: dialog.accept())
        rows.nth(1).locator("button", has_text="Delete").click()
        expect(rows).to_have_count(1)
        expect(self.page.locator("#profile-status")).to_have_text(
            "Deleted Children (3 watch entries)")
        self.assertEqual(self.settings_posts, 0, "Enter in a profile box saved the settings")

    def test_identify_media_submits_folder_nfo_payload(self):
        self.identify_listing = {
            "ok": True,
            "folders": [{"dir_index": 0, "folder": "random_drop", "count": 2,
                         "category": "movies", "title": "Random Drop"}],
            "items": [{"id": "v1", "title": "Xyz", "name": "Xyz", "filename": "xyz.mp4",
                       "folder": "random_drop", "dir_index": 0, "category": "movies",
                       "series_id": "", "season": None, "episode": None,
                       "episode_title": "", "year": None}],
        }
        self.open_admin("panel-library")
        expect(self.page.locator("#id-target option")).to_have_count(1)
        self.page.locator("#id-kind").select_option("anime")
        self.page.locator("#id-title").fill("Dandadan")
        self.page.locator("#id-save").click()
        expect(self.page.locator("#id-status")).to_have_text("Saved tvshow.nfo and rescanned")
        self.assertEqual(len(self.identify_posts), 1)
        self.assertEqual(self.identify_posts[0]["kind"], "anime")
        self.assertEqual(self.identify_posts[0]["title"], "Dandadan")

    def test_metadata_providers_split_into_tv_film_anime_and_sync_keys(self):
        self.open_admin("panel-integrations")
        tv_film_group = self.page.locator('#providers .provider-group[data-provider-category="tv_film"]')
        anime_group = self.page.locator('#providers .provider-group[data-provider-category="anime"]')
        expect(tv_film_group).to_contain_text("TVmaze")
        expect(tv_film_group).to_contain_text("TMDb")
        expect(tv_film_group).to_contain_text("OMDb")
        expect(tv_film_group).to_contain_text("TheIntroDB")
        expect(tv_film_group).not_to_contain_text("AniList")
        expect(anime_group).to_contain_text("AniList")
        expect(anime_group).to_contain_text("AniSkip")
        expect(anime_group).not_to_contain_text("TVmaze")
        # Each provider appears once (no duplicates across TV & Film).
        for key in ("tvmaze", "tmdb", "omdb", "theintrodb", "anilist", "aniskip"):
            expect(self.page.locator(f'[data-provider-row="{key}"]')).to_have_count(1)

        self.page.locator('[data-provider-row="tmdb"] [data-key-toggle="tmdb"]').click()
        self.page.locator("#tmdb_api_key").fill("good")
        self.page.locator("#tmdb-test").click()
        tmdb_pills = self.page.locator('[data-provider-pill="tmdb"]')
        expect(tmdb_pills).to_have_count(1)
        expect(tmdb_pills.nth(0)).to_have_text("Ready")
        expect(self.page.locator("#tmdb-drawer")).to_be_hidden()

        self.page.locator('.tab[data-panel="panel-library"]').click()
        allow_box = self.page.locator("#allow_viewer_identify")
        expect(allow_box).to_be_checked()
        allow_box.uncheck()
        self.page.locator("#save").click()
        expect(self.page.locator("#save-status")).to_contain_text("Saved")
        self.assertFalse(self.settings_payloads[-1]["allow_viewer_identify"])

    def test_media_directory_cards_per_row_browse_and_picker_jump(self):
        self.content_types_override = ["mixed", "movies", "shows", "anime", "music", "books", "comics"]
        self.settings_override = {
            **SETTINGS,
            "media_dirs": [
                {"path": "/media/shows", "content_type": "shows", "label": "TV"},
                {"path": "/media/music", "content_type": "music", "label": "Lossless"},
            ],
        }
        self.browse_map = {
            "/media/shows": {
                "path": "/media/shows",
                "parent": "/media",
                "entries": [{"name": "shows_hd", "path": "/media/shows/shows_hd"}],
            },
            "/media/shows/shows_hd": {"path": "/media/shows/shows_hd", "parent": "/media/shows", "entries": []},
            "/media/music": {"path": "/media/music", "parent": "/media", "entries": []},
            "/media/books": {"path": "/media/books", "parent": "/media", "entries": []},
        }
        self.page.set_viewport_size({"width": 1280, "height": 900})
        self.page.goto(ORIGIN + "/admin")
        self.page.locator('.tab[data-panel="panel-library"]').click()

        rows = self.page.locator("#dirs .dir")
        expect(rows).to_have_count(2)
        expect(rows.nth(0).locator(".dir-title")).to_have_text("TV")
        expect(rows.nth(0).locator(".dir-pill")).to_have_text("Shows")
        expect(rows.nth(1).locator(".dir-title")).to_have_text("Lossless")
        expect(rows.nth(1).locator(".dir-pill")).to_have_text("Music")
        # Only the single edit icon remains per row; folder icon tint matches pill type.
        expect(rows.nth(0).locator(".dir-actions button")).to_have_count(1)
        expect(rows.nth(0).locator(".dir-folder-icon")).to_have_attribute("data-type", "shows")
        expect(rows.nth(1).locator(".dir-folder-icon")).to_have_attribute("data-type", "music")

        # Clicking edit icon opens the unified Edit folder modal; Browse starts at /media/shows.
        rows.nth(0).locator(".dir-edit").click()
        expect(self.page.locator("#dir-modal")).to_be_visible()
        self.page.locator("#dir-modal-browse").click()
        expect(self.page.locator("#picker")).to_be_visible()
        expect(self.page.locator("#picker-path")).to_have_text("/media/shows")
        self.page.locator("#picker-list .picker-item", has_text="shows_hd").click()
        expect(self.page.locator("#picker-path")).to_have_text("/media/shows/shows_hd")
        self.page.locator("#picker-choose").click()
        expect(self.page.locator("#dir-modal-path")).to_have_value("/media/shows/shows_hd")
        self.page.locator("#dir-modal-save").click()
        expect(rows.nth(0).locator(".dir-path-preview")).to_have_text("/media/shows/shows_hd")
        expect(rows.nth(1).locator(".dir-path-preview")).to_have_text("/media/music")
        expect(self.page.locator("#save-bar")).to_have_class("save-bar is-dirty")

        # Single "Add folder" button opens modal -> Browse uses direct path jump & guards stale listing.
        self.held_browses = []
        self.page.locator("#add-dir").click()
        expect(self.page.locator("#dir-modal")).to_be_visible()
        expect(self.page.locator("#dir-modal-delete")).to_be_hidden()
        self.page.locator("#dir-modal-browse").click()
        expect(self.page.locator("#picker")).to_be_visible()
        self.page.locator("#picker-jump-input").fill("/media/books")
        self.page.locator("#picker-jump-go").click()
        expect(self.page.locator("#picker-path")).to_have_text("/media/books")
        route, data = self.held_browses.pop()
        route.fulfill(json=data)
        self.page.wait_for_timeout(100)
        expect(self.page.locator("#picker-path")).to_have_text("/media/books")
        self.page.locator("#picker-cancel").click()

        self.page.locator("#dir-modal-browse").click()
        self.page.locator("#picker-jump-input").fill("/media/books")
        route, data = self.held_browses.pop()
        route.fulfill(json=data)
        self.page.wait_for_timeout(100)
        expect(self.page.locator("#picker-jump-input")).to_have_value("/media/books")
        self.page.locator("#picker-jump-go").click()
        expect(self.page.locator("#picker-path")).to_have_text("/media/books")
        self.page.locator("#picker-choose").click()
        self.page.locator("#dir-modal-save").click()
        expect(rows).to_have_count(3)
        expect(rows.nth(2).locator(".dir-path-preview")).to_have_text("/media/books")

        # Hold-to-delete removes the folder after 1.5s hold (short tap cancels).
        rows.nth(2).locator(".dir-edit").click()
        del_btn = self.page.locator("#dir-modal-delete")
        box = del_btn.bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.mouse.down()
        self.page.wait_for_timeout(300)
        self.page.mouse.up()
        expect(rows).to_have_count(3)
        self.page.mouse.down()
        self.page.wait_for_timeout(1700)
        self.page.mouse.up()
        expect(self.page.locator("#dir-modal")).to_be_hidden()
        expect(rows).to_have_count(2)

        overflow_desktop = self.page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_desktop, 0)
        self.page.set_viewport_size({"width": 375, "height": 812})
        overflow_phone = self.page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_phone, 0)

    def test_first_time_setup_three_step_wizard(self):
        self.session_payload = {
            "state": "setup", "can_set_up_here": True,
            "min_password_length": 8, "server_name": "LiteJelly", "port": 8000,
        }
        self.page.goto(ORIGIN + "/admin")
        expect(self.page.locator("#setup-stepper")).to_be_visible()
        expect(self.page.locator("#setup-form")).to_be_visible()
        expect(self.page.locator('#setup-stepper [data-step="1"]')).to_have_class(
            "setup-step is-active"
        )
        self.page.locator("#setup-server-name").fill("Home Cinema")
        self.page.locator("#setup-password").fill("SetupPass1!")
        self.page.locator("#setup-confirm").fill("SetupPass1!")
        self.page.locator("#setup-submit-btn").click()

        expect(self.page.locator("#setup-step-folders")).to_be_visible()
        expect(self.page.locator('#setup-stepper [data-step="1"]')).to_have_class(
            "setup-step is-done"
        )
        self.assertEqual(self.setup_posts[0]["username"], "admin")
        self.page.locator("#setup-dir-path").fill("/media/anime")
        self.page.locator("#setup-dir-type").select_option("anime")
        self.page.locator("#setup-dir-add").click()
        expect(self.page.locator("#setup-dirs-list .setup-dir-row")).to_have_count(1)
        self.page.locator("#setup-folders-next").click()

        expect(self.page.locator("#setup-step-viewers")).to_be_visible()
        self.assertEqual(self.settings_payloads[-1]["media_dirs"][0]["path"], "/media/anime")
        self.page.locator("#setup-viewer-username").fill("alice")
        self.page.locator("#setup-viewer-name").fill("Alice")
        self.page.locator("#setup-viewer-password").fill("ViewerPass1!")
        self.page.locator("#setup-open-admin").click()
        expect(self.page.locator("#main")).to_be_visible()

    def test_admin_and_user_two_column_obsidian_layout(self):
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(ORIGIN + "/admin")
        expect(self.page.locator("#tabs")).to_be_visible()
        admin_boxes = self.page.evaluate("""() => {
            const s = document.querySelector('.settings-sidebar').getBoundingClientRect();
            const c = document.querySelector('.settings-content').getBoundingClientRect();
            return { sx: s.x, cx: c.x, sy: s.y, cy: c.y };
        }""")
        self.assertLess(admin_boxes["sx"], admin_boxes["cx"])
        self.assertAlmostEqual(admin_boxes["sy"], admin_boxes["cy"], delta=20)
        expect(self.page.locator("#save-bar")).to_be_visible()

        # Switching tabs after scrolling down resets scroll to the top.
        self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        self.assertGreater(self.page.evaluate("window.scrollY"), 0)
        self.page.locator('.tab[data-panel="panel-playback"]').click()
        self.assertEqual(self.page.evaluate("window.scrollY"), 0)

        self.page.goto(ORIGIN + "/user")
        expect(self.page.locator("#main")).to_be_visible()
        user_boxes = self.page.evaluate("""() => {
            const s = document.querySelector('.settings-sidebar').getBoundingClientRect();
            const c = document.querySelector('.settings-content').getBoundingClientRect();
            return { sx: s.x, cx: c.x };
        }""")
        self.assertLess(user_boxes["sx"], user_boxes["cx"])
        expect(self.page.locator(".subnav-link")).to_have_count(5)

        # Viewer can configure per-user MAL Client ID directly on /user without Admin keys.
        mal_row = self.page.locator("#tracker-accounts-list .tracker-row").nth(1)
        mal_row.get_by_role("button", name="API key").click()
        expect(self.page.locator("#tracker-app-form")).to_be_visible()
        self.page.locator("#tracker-app-id").fill("user-custom-mal-cid")
        self.page.locator("#tracker-app-save").click()
        expect(self.page.locator("#tracker-app-form")).to_be_hidden()

    def test_anilist_connect_requires_admin_client_id_then_links_to_token_page(self):
        self.page.goto(ORIGIN + "/user")
        ani_row = self.page.locator("#tracker-accounts-list .tracker-row").nth(0)
        ani_row.get_by_role("button", name="Connect").click()
        expect(self.page.locator("#anilist-no-client-hint")).to_be_visible()
        expect(self.page.locator("#anilist-pin-link")).to_be_hidden()
        expect(self.page.locator("#anilist-token-input")).to_be_hidden()

        pin_url = "https://anilist.co/api/v2/oauth/authorize?client_id=123&response_type=token"
        self.tracker_caps = {
            "anilist": {"oauth": False, "pin": True, "pin_url": pin_url, "manual": True,
                        "has_custom_app": False, "has_server_default": True},
            "mal": {"oauth": False, "has_custom_app": False, "has_server_default": False},
            "trakt": {"device": False, "has_custom_app": False, "has_server_default": False},
        }
        self.page.reload()
        self.page.locator("#tracker-accounts-list .tracker-row").nth(0).get_by_role("button", name="Connect").click()
        expect(self.page.locator("#anilist-no-client-hint")).to_be_hidden()
        expect(self.page.locator("#anilist-pin-link")).to_have_attribute("href", pin_url)
        expect(self.page.locator("#anilist-token-input")).to_be_visible()

    def test_mobile_and_landscape_zero_horizontal_overflow(self):
        for route, ready_sel in (("/admin", "#main"), ("/user", "#main")):
            for width, height in ((320, 844), (390, 844), (844, 390)):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.goto(ORIGIN + route)
                expect(self.page.locator(ready_sel)).to_be_visible()
                overflow = self.page.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                self.assertEqual(
                    overflow, 0,
                    f"{route} at {width}x{height} overflowed {overflow}px horizontally",
                )

    def test_user_activity_and_stats_dashboard_renders(self):
        self.page.goto(ORIGIN + "/user")
        expect(self.page.locator("#activity")).to_be_visible()
        expect(self.page.locator("#stat-hours")).to_have_text("12.5")
        expect(self.page.locator("#stat-completed")).to_have_text("4")
        expect(self.page.locator("#stat-streak")).to_have_text("3-day streak")
        expect(self.page.locator("#stat-books")).to_have_text("1")
        expect(self.page.locator("#stat-pages")).to_have_text("240 pages")
        expect(self.page.locator("#stat-playlists")).to_have_text("2")
        expect(self.page.locator("#stat-songs")).to_have_text("40 songs")
        expect(self.page.locator("#user-activity-list")).to_contain_text("Sample Film")
        expect(self.page.locator("#user-activity-list")).to_contain_text("Finished")

    def test_db_backup_redacted_default_checkboxes_and_full_confirm(self):
        self.page.goto(ORIGIN + "/admin#advanced")
        self.page.locator("#db-backup-open").click()
        expect(self.page.locator("#db-backup-modal")).to_be_visible()
        btn = self.page.locator("#db-export")
        expect(btn).to_be_visible()
        expect(btn).to_have_text("Download redacted backup")
        for cid in ("#db-inc-sessions", "#db-inc-passwords", "#db-inc-trackers", "#db-inc-ext-secrets"):
            expect(self.page.locator(cid)).not_to_be_checked()

        # Select all / Unselect all buttons toggle all checkboxes and label.
        self.page.locator("#db-inc-all").click()
        for cid in ("#db-inc-sessions", "#db-inc-passwords", "#db-inc-trackers", "#db-inc-ext-secrets"):
            expect(self.page.locator(cid)).to_be_checked()
        expect(btn).to_have_text("Download full backup")
        self.page.locator("#db-inc-none").click()
        expect(btn).to_have_text("Download redacted backup")

        # Check partial secrets -> button reflects custom backup.
        self.page.locator("#db-inc-passwords").check()
        self.page.locator("#db-inc-trackers").check()
        expect(btn).to_have_text("Download custom backup")

        # Declining confirmation must not trigger download navigation.
        dialogs = []
        self.page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        btn.click()
        self.assertEqual(len(dialogs), 1)
        self.assertIn("passwords, trackers", dialogs[0])
        self.page.locator("#db-export-full").click()
        self.assertEqual(len(dialogs), 2)
        self.assertIn("Full backups contain", dialogs[1])

    def test_users_modals_sessions_grouped_and_unsaved_warning(self):
        revoked = []
        created = []
        deleted = []
        users_db = [
            {
                "id": 7, "username": "alice", "display_name": "Alice", "role": "member",
                "disabled": False, "allow_all_dirs": True, "allowed_roots": [],
                "allowed_categories": ["movies", "shows"], "can_download_subtitles": True,
            },
        ]
        sessions_db = [
            {"sid": "aaaa1111bbbb", "user_id": 7, "username": "alice", "display_name": "Alice",
             "device_label": "Living Room TV", "last_seen_at": 1700000000},
            {"sid": "cccc2222dddd", "user_id": 7, "username": "alice", "display_name": "Alice",
             "device_label": "Phone Browser", "last_seen_at": 1700000100},
        ]

        def handle_users(route):
            if route.request.method == "POST":
                body = route.request.post_data_json
                created.append(body)
                users_db.append({
                    "id": 8, "username": body["username"], "display_name": body["display_name"],
                    "role": body["role"], "disabled": False, "allow_all_dirs": body["allow_all_dirs"],
                    "allowed_roots": body["allowed_roots"], "allowed_categories": body["allowed_categories"],
                    "can_download_subtitles": body["can_download_subtitles"],
                })
                route.fulfill(json={"ok": True, "users": users_db, "sessions": sessions_db})
                return
            route.fulfill(json={"users": users_db, "sessions": sessions_db})

        def handle_delete(route):
            deleted.append(route.request.post_data_json)
            users_db[:] = [u for u in users_db if u["id"] != route.request.post_data_json["id"]]
            route.fulfill(json={"ok": True, "users": users_db, "sessions": sessions_db})

        def handle_revoke(route):
            body = route.request.post_data_json
            revoked.append(body)
            if body.get("user_id") == 7:
                sessions_db.clear()
            route.fulfill(json={"ok": True, "removed": 2, "sessions": sessions_db})

        self.page.route("**/api/admin/users", handle_users)
        self.page.route("**/api/admin/users/delete", handle_delete)
        self.page.route("**/api/admin/sessions/revoke", handle_revoke)

        self.open_admin("panel-users")
        # Sessions card shows only one grouped row for Alice (not device names inline).
        sess_rows = self.page.locator("#sessions-list .entity-row")
        expect(sess_rows).to_have_count(1)
        expect(sess_rows.first).to_contain_text("Alice")
        expect(sess_rows.first).to_contain_text("2 sessions")
        expect(sess_rows.first).not_to_contain_text("Living Room TV")

        # Clicking Alice opens her active sessions modal with Revoke all.
        sess_rows.first.click()
        expect(self.page.locator("#sessions-modal")).to_be_visible()
        expect(self.page.locator("#sessions-modal-list")).to_contain_text("Living Room TV")
        expect(self.page.locator("#sessions-modal-list")).to_contain_text("Phone Browser")
        self.page.locator("#sessions-revoke-all").click()
        expect(self.page.locator("#sessions-modal-list")).to_contain_text("No active sessions")
        self.assertEqual(revoked[-1], {"user_id": 7})
        self.page.locator("#sessions-modal-close").click()

        # 3-step Create User modal.
        self.page.locator("#user-create-open").click()
        expect(self.page.locator("#user-create-modal")).to_be_visible()
        self.page.locator("#user-new-username").fill("bob")
        self.page.locator("#user-new-password").fill("short")
        self.page.locator("#user-create-next").click()
        expect(self.page.locator("#user-create-error")).to_contain_text("8 characters")
        self.page.locator("#user-new-password").fill("StrongPass1!")
        self.page.locator("#user-create-next").click()
        expect(self.page.locator("#user-new-display")).to_have_value("Bob")
        self.page.locator("#user-create-next").click()
        self.page.locator("#user-add").click()
        expect(self.page.locator("#user-create-modal")).to_be_hidden()
        self.assertEqual(created[0]["username"], "bob")

        # Click user row -> edit modal -> Hold-to-delete (short press cancels, 1.6s hold deletes).
        self.page.locator("#users-list .entity-row").first.click()
        expect(self.page.locator("#user-edit-modal")).to_be_visible()
        del_btn = self.page.locator("#user-edit-delete")
        box = del_btn.bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.mouse.down()
        self.page.wait_for_timeout(300)
        self.page.mouse.up()
        self.assertEqual(deleted, [])
        self.page.mouse.down()
        self.page.wait_for_timeout(1700)
        self.page.mouse.up()
        expect(self.page.locator("#user-edit-modal")).to_be_hidden()
        self.assertEqual(deleted[0]["id"], 7)

        # Unsaved changes warning modal on Back to library and Sign out.
        self.page.locator('.tab[data-panel="panel-general"]').click()
        self.page.locator("#net-modal-open").click()
        self.page.locator("#server_name").fill("Changed Name")
        self.page.locator("#server_name").dispatch_event("input")
        self.page.locator("#net-modal-done").click()
        self.page.locator(".bar-nav-btn").click()
        expect(self.page.locator("#unsaved-modal")).to_be_visible()
        self.page.locator("#unsaved-stay").click()
        expect(self.page.locator("#unsaved-modal")).to_be_hidden()
        self.page.locator("#sign-out").click()
        expect(self.page.locator("#unsaved-modal")).to_be_visible()
        self.page.locator("#unsaved-stay").click()


if __name__ == "__main__":
    unittest.main()
