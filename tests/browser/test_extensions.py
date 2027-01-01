"""Playwright E2E tests & responsive visual audit for LiteJelly Extensions."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import zipfile

from playwright.sync_api import expect, sync_playwright

from litejelly.config import Config
from litejelly.web import Application, create_server

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS_DIR = ROOT / "test-results" / "browser"

# Valid 1x1 transparent PNG
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

SAMPLE_MANIFEST = {
    "id": "demo_source",
    "name": "Demo Community Source",
    "version": "1.0.0",
    "lang": "en",
    "nsfw": False,
    "entry": "source.py",
    "class_name": "DemoCommunitySource",
    "description": "Playwright verification fixture source.",
    "allowed_hosts": ["cdn.example.test"],
}

SAMPLE_SOURCE_PY = '''
from litejelly.ext_sdk import (
    AnimeSource,
    ExtFilter,
    PageResult,
    RemoteAnime,
    RemoteEpisode,
    RemoteSubtitle,
    VideoSource,
)


class DemoCommunitySource(AnimeSource):
    id = "demo_source"
    name = "Demo Community Source"
    lang = "en"
    version = "1.0.0"
    allowed_hosts = ("cdn.example.test",)

    def filters(self):
        return [
            ExtFilter(
                key="genre",
                label="Genre",
                kind="select",
                options=[{"value": "", "label": "All Genres"}, {"value": "sci-fi", "label": "Sci-Fi"}],
            )
        ]

    def popular(self, page: int = 1, filters=None) -> PageResult:
        return PageResult(items=[
            RemoteAnime(
                id="demo_show_1",
                title="Starlight Voyager",
                poster_url="https://cdn.example.test/poster.png",
                banner_url="https://cdn.example.test/poster.png",
                description="A crew crosses an uncharted nebula looking for home.",
                genres=("Sci-Fi", "Adventure"),
                status="Ongoing",
                year=2025,
                media_type="anime",
            )
        ], has_next=False)

    def latest(self, page: int = 1, filters=None) -> PageResult:
        return self.popular(page=page, filters=filters)

    def search(self, query: str, page: int = 1, filters=None) -> PageResult:
        items = self.popular().items
        q = query.strip().lower()
        return PageResult(items=[i for i in items if q in i.title.lower()], has_next=False)

    def details(self, anime_id: str) -> RemoteAnime:
        return self.popular().items[0]

    def episodes(self, anime_id: str):
        return [
            RemoteEpisode(id="ep_1", title="Departure", episode_number=1.0, season_number=1, duration=120.0),
            RemoteEpisode(id="ep_2", title="Horizon", episode_number=2.0, season_number=1, duration=120.0),
        ]

    def video_links(self, episode_id: str):
        return [
            VideoSource(
                url="https://cdn.example.test/video/ep.mp4",
                quality="1080p",
                server="Primary",
                format="mp4",
                headers={"Referer": "https://cdn.example.test/"},
                subtitles=[
                    RemoteSubtitle(url="https://cdn.example.test/subs/en.vtt", label="English", language="en")
                ],
            )
        ]
'''


class _FakeResp:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _make_demo_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(SAMPLE_MANIFEST).encode("utf-8"))
        zf.writestr("source.py", SAMPLE_SOURCE_PY.encode("utf-8"))
    return buf.getvalue()


class ExtensionsBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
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
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        (tmp_path / "static").symlink_to(ROOT / "static")
        self.cfg = Config(app_dir=tmp_path, port=0, host="127.0.0.1")
        self.app = Application(self.cfg)
        self.server = create_server(self.app)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._srv_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._srv_thread.start()

        self.zip_bytes = _make_demo_zip()
        repo_index = {
            "name": "Demo Repo",
            "packages": [{
                "id": "demo_source",
                "name": "Demo Community Source",
                "version": "1.0.0",
                "lang": "en",
                "sha256": hashlib.sha256(self.zip_bytes).hexdigest(),
                "download_url": "https://repo.example.test/demo_source.zip",
                "description": "Demo fixture package.",
            }],
        }
        self._remote_assets = {
            "https://repo.example.test/index.json": (json.dumps(repo_index).encode("utf-8"), "application/json"),
            "https://repo.example.test/demo_source.zip": (self.zip_bytes, "application/zip"),
            "https://cdn.example.test/poster.png": (_PNG_1X1, "image/png"),
            "https://cdn.example.test/subs/en.vtt": (b"WEBVTT\n\n00:00:00.000 --> 00:00:05.000\nSample cue\n", "text/vtt"),
            "https://cdn.example.test/video/ep.mp4": (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom", "video/mp4"),
        }

        def fake_opener(req, _t, _h):
            payload, ctype = self._remote_assets[req.full_url]
            return _FakeResp(payload, status=200, headers={
                "Content-Type": ctype,
                "Content-Length": str(len(payload)),
            })

        self.app.extensions._remote_opener = fake_opener
        # Allow local fixture URLs during browser tests without changing validate_remote_url globally elsewhere
        import litejelly.extensions as ext_mod
        self._orig_validate = ext_mod.validate_remote_url
        ext_mod.validate_remote_url = lambda *_a, **_kw: None

        self.page_errors: list[str] = []

    def tearDown(self):
        import litejelly.extensions as ext_mod
        ext_mod.validate_remote_url = self._orig_validate
        self.server.shutdown()
        self.server.server_close()
        self.app.shutdown()
        self._tmp.cleanup()
        self.assertEqual(self.page_errors, [])

    def _new_page(self, *, width: int = 1280, height: int = 900):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        page.set_default_timeout(7000)
        page.on("pageerror", lambda err: self.page_errors.append(str(err)))
        return page

    def test_admin_install_access_control_and_extensions_hub_journey(self):
        # 1. Create admin + alice via admin flow, install via UI
        admin_page = self._new_page(width=1280, height=900)
        admin_page.goto(f"{self.base_url}/admin")
        # Complete setup wizard step 1 -> step 2 -> step 3 -> open admin console
        admin_page.fill("#setup-username", "admin")
        admin_page.fill("#setup-password", "Password123!")
        admin_page.fill("#setup-confirm", "Password123!")
        admin_page.click("#setup-submit-btn")
        admin_page.click("#setup-folders-skip")
        admin_page.click("#setup-open-admin")

        # Create Alice BEFORE installing extension -> Alice gets access by default
        admin_page.click('button[data-panel="panel-users"]')
        admin_page.click("#user-create-open")
        admin_page.fill("#user-new-username", "alice")
        admin_page.fill("#user-new-password", "Password123!")
        admin_page.click("#user-create-next")
        admin_page.fill("#user-new-display", "Alice")
        admin_page.click("#user-create-next")
        admin_page.click("#user-add")
        expect(admin_page.locator("#users-list")).to_contain_text("Alice")

        # Open Extensions tab in Admin
        admin_page.click('button[data-panel="panel-extensions"]')
        expect(admin_page.locator("#ext-deps-list")).to_contain_text("beautifulsoup4")
        expect(admin_page.locator("#ext-deps-list")).to_contain_text("cryptography")

        # Sync mock repo & install demo_source via button
        admin_page.click("#ext-repo-open")
        admin_page.fill("#ext-repo-url", "https://repo.example.test/index.json")
        admin_page.click("#ext-repo-add")
        expect(admin_page.locator("#ext-available-list")).to_contain_text("Demo Community Source")
        admin_page.locator("#ext-available-list button").first.click()
        expect(admin_page.locator("#ext-installed-list")).to_contain_text("Demo Community Source")

        # Capture Admin Extensions screenshot for UI guide
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        admin_page.screenshot(path=str(ARTIFACTS_DIR / "26b-admin-extensions.png"))

        # Create Charlie AFTER installation via Users tab -> verify Charlie starts denied!
        admin_page.click('button[data-panel="panel-users"]')
        admin_page.click("#user-create-open")
        admin_page.fill("#user-new-username", "charlie")
        admin_page.fill("#user-new-password", "Password123!")
        admin_page.click("#user-create-next")
        admin_page.fill("#user-new-display", "Charlie")
        admin_page.click("#user-create-next")
        admin_page.click("#user-add")
        expect(admin_page.locator("#users-list")).to_contain_text("Charlie")

        admin_page.click('button[data-panel="panel-extensions"]')
        # Confirm Charlie checkbox inside installed extension Edit modal is UNCHECKED by default
        admin_page.locator('#ext-installed-list .ext-edit-btn').first.click()
        expect(admin_page.locator("#ext-edit-modal")).to_be_visible()
        charlie_cb = admin_page.locator('#ext-edit-modal label.ext-access-item:has-text("Charlie") input')
        expect(charlie_cb).not_to_be_checked()
        admin_page.click("#ext-edit-close")

        # Verify Charlie sees empty extensions hub while Alice can browse!
        charlie_page = self._new_page(width=1280, height=820)
        charlie_page.goto(f"{self.base_url}/")
        charlie_page.fill("#auth-username", "charlie")
        charlie_page.fill("#auth-password", "Password123!")
        charlie_page.click("#auth-submit")
        charlie_page.wait_for_selector("#nav-extensions")
        charlie_page.click("#nav-extensions")
        expect(charlie_page.locator("#ext-source-empty")).to_be_visible()

        # 2. Alice signs in & uses /extensions + Player return
        alice_page = self._new_page(width=1280, height=900)
        alice_page.goto(f"{self.base_url}/")
        alice_page.fill("#auth-username", "alice")
        alice_page.fill("#auth-password", "Password123!")
        alice_page.click("#auth-submit")
        alice_page.wait_for_selector("#nav-extensions")
        alice_page.click("#nav-extensions")
        expect(alice_page.locator("#ext-browse-grid")).to_contain_text("Starlight Voyager")

        # Verify 0 horizontal overflow on desktop
        overflow_desktop = alice_page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_desktop, 0)
        alice_page.screenshot(path=str(ARTIFACTS_DIR / "29-extensions-sources.png"))

        # Check phone width 375x812 responsiveness
        alice_page.set_viewport_size({"width": 375, "height": 812})
        overflow_phone = alice_page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_phone, 0)
        alice_page.set_viewport_size({"width": 1280, "height": 900})

        # Open per-extension Settings modal, save overrides, verify persistence, then reset to defaults.
        alice_page.click("#ext-src-settings-btn")
        expect(alice_page.locator("#ext-settings-modal")).to_be_visible()
        alice_page.fill("#ext-pref-server", "primary")
        alice_page.select_option("#ext-pref-audio", "dub")
        alice_page.select_option("#ext-pref-quality", "720p")
        alice_page.select_option("#ext-pref-direct", "proxy")
        alice_page.click("#ext-settings-save")
        expect(alice_page.locator("#ext-settings-status")).to_contain_text("Saved for your profile")
        alice_page.click("#ext-settings-close")
        expect(alice_page.locator("#ext-settings-modal")).to_be_hidden()

        alice_page.click("#ext-src-settings-btn")
        expect(alice_page.locator("#ext-pref-server")).to_have_value("primary")
        expect(alice_page.locator("#ext-pref-audio")).to_have_value("dub")
        expect(alice_page.locator("#ext-pref-quality")).to_have_value("720p")
        expect(alice_page.locator("#ext-pref-direct")).to_have_value("proxy")
        alice_page.click("#ext-settings-reset")
        expect(alice_page.locator("#ext-settings-status")).to_contain_text("Reset to extension defaults")
        expect(alice_page.locator("#ext-pref-server")).to_have_value("")
        alice_page.click("#ext-settings-close")

        # Open Starlight Voyager details, favorite it, check focus trap on Tracker modal
        alice_page.locator("#ext-browse-grid .ext-card").first.click()
        expect(alice_page.locator("#ext-detail-title")).to_have_text("Starlight Voyager")
        expect(alice_page.locator("#ext-detail-progress-text")).to_have_text("0 / 2 watched")
        expect(alice_page.locator("#ext-refresh-btn")).to_be_visible()
        alice_page.click("#ext-refresh-btn")
        expect(alice_page.locator("#ext-alert")).to_contain_text("Episodes refreshed.")
        alice_page.screenshot(path=str(ARTIFACTS_DIR / "30-extensions-detail.png"))

        alice_page.click("#ext-fav-btn")
        expect(alice_page.locator("#ext-fav-btn")).to_contain_text("In library")

        # Mark episode 1 watched via shared .episode-watch SVG button without launching player, then bulk mark/unmark
        expect(alice_page.locator("#ext-episodes-list .episode-watch svg").first).to_be_visible()
        alice_page.locator("#ext-episodes-list .episode-watch").first.click()
        expect(alice_page.locator("#ext-detail-progress-text")).to_have_text("1 / 2 watched")
        expect(alice_page.locator("#ext-play-btn")).to_contain_text("Ep 2")
        alice_page.click("#ext-mark-all-btn")
        expect(alice_page.locator("#ext-detail-progress-text")).to_have_text("2 / 2 watched")
        expect(alice_page.locator("#ext-mark-all-btn")).to_have_text("Mark all unwatched")
        alice_page.click("#ext-mark-all-btn")
        expect(alice_page.locator("#ext-detail-progress-text")).to_have_text("0 / 2 watched")
        expect(alice_page.locator("#ext-mark-all-btn")).to_have_text("Mark all watched")

        alice_page.click("#ext-tracker-btn")
        expect(alice_page.locator(".ts-overlay")).to_be_visible()
        alice_page.keyboard.press("Escape")
        expect(alice_page.locator(".ts-overlay")).to_have_count(0)

        # Return to hub: Browse card is dimmed with "In library" badge, Library tab contains it
        alice_page.click("#ext-detail-back")
        expect(alice_page.locator("#ext-browse-grid .ext-card").first).to_have_class("ext-card in-library")
        expect(alice_page.locator("#ext-browse-grid .ext-card .ext-card-inlib").first).to_contain_text("In library")
        alice_page.click("#ext-tab-library")
        expect(alice_page.locator("#ext-fav-grid")).to_contain_text("Starlight Voyager")
        alice_page.click("#ext-fav-grid .ext-card")
        expect(alice_page.locator("#ext-detail-title")).to_have_text("Starlight Voyager")

        # Launch episode 1 into LiteJelly Player & test back return to /extensions
        alice_page.locator("#ext-episodes-list .ext-ep-row").first.click()
        alice_page.wait_for_selector("#player:not(.hidden)")
        expect(alice_page.locator("#osd-title")).to_contain_text("Departure")
        alice_page.click("#player-back-btn")
        alice_page.wait_for_url("**/extensions**")
        expect(alice_page.locator("#ext-detail-title")).to_have_text("Starlight Voyager")


if __name__ == "__main__":
    unittest.main()
