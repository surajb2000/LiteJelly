"""Unit & security tests for LiteJelly Aniyomi-style Extension Engine (Phase 2A+)."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from litejelly import ext_crypto, ext_dom, ext_sdk
from litejelly.config import Config
from litejelly.ext_crypto import (
    ExtensionDependencyError,
    aes_cbc_decrypt,
    aes_cbc_encrypt,
)
from litejelly.ext_dom import ExtDocument, require_bs4
from litejelly.ext_sdk import (
    BaseHosterRegistry,
    HttpClient,
    optional_dependency_status,
    require_dependency,
)
from litejelly.extensions import (
    ExtensionAccessError,
    ExtensionInstallError,
    ExtensionManager,
)
from litejelly.store import ProgressStore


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


def _make_zip_bytes(files: dict[str, bytes], *, symlink_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        if symlink_name:
            info = zipfile.ZipInfo(symlink_name)
            info.create_system = 3  # Unix
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, b"/etc/passwd")
    return buf.getvalue()


SAMPLE_EXT_MANIFEST = {
    "id": "mock_sample",
    "name": "Mock Sample Source",
    "version": "1.2.0",
    "lang": "en",
    "nsfw": False,
    "entry": "source.py",
    "class_name": "MockSampleSource",
    "description": "Local unit test source fixture.",
    "allowed_hosts": ["cdn.example.test"],
}

SAMPLE_EXT_PY = '''
from litejelly.ext_sdk import (
    AnimeSource,
    ExtFilter,
    PageResult,
    RemoteAnime,
    RemoteEpisode,
    RemoteSubtitle,
    VideoSource,
)


class MockSampleSource(AnimeSource):
    id = "mock_sample"
    name = "Mock Sample Source"
    lang = "en"
    version = "1.2.0"
    allowed_hosts = ("cdn.example.test",)

    def filters(self):
        return [
            ExtFilter(
                key="genre",
                label="Genre",
                kind="select",
                options=[{"value": "", "label": "All"}, {"value": "sci-fi", "label": "Sci-Fi"}],
            )
        ]

    def popular(self, page: int = 1, filters=None) -> PageResult:
        genre = (filters or {}).get("genre", "")
        items = [
            RemoteAnime(
                id="show_1",
                title="Public Test Series",
                poster_url="https://cdn.example.test/poster.jpg",
                genres=("Sci-Fi",),
                year=2025,
                media_type="anime",
            )
        ]
        if genre and genre != "sci-fi":
            items = []
        return PageResult(items=items, has_next=False)

    def search(self, query: str, page: int = 1, filters=None) -> PageResult:
        all_items = self.popular(page=page, filters=filters).items
        q = query.strip().lower()
        return PageResult(items=[i for i in all_items if q in i.title.lower()], has_next=False)

    def details(self, anime_id: str) -> RemoteAnime:
        return RemoteAnime(
            id=anime_id,
            title="Public Test Series",
            poster_url="https://cdn.example.test/poster.jpg",
            description="Sample show description.",
            genres=("Sci-Fi",),
            year=2025,
        )

    def episodes(self, anime_id: str):
        return [
            RemoteEpisode(id="ep_1", title="Pilot", episode_number=1.0, season_number=1),
            RemoteEpisode(id="ep_2", title="Second", episode_number=2.0, season_number=1),
        ]

    def video_links(self, episode_id: str):
        return [
            VideoSource(
                url="https://cdn.example.test/video/1080p.m3u8",
                quality="1080p",
                server="Primary",
                format="hls",
                headers={"Referer": "https://cdn.example.test/"},
                subtitles=[
                    RemoteSubtitle(url="https://cdn.example.test/subs/en.vtt", label="English", language="en")
                ],
            )
        ]
'''


class ExtensionDomAndCryptoTests(unittest.TestCase):
    def test_stdlib_dom_css_selectors_and_text(self):
        html = """
        <html><body>
          <div id="list" class="grid main">
            <a class="card featured" href="/item/42" data-kind="anime">
              <span class="title">Galaxy Orbit</span>
              <span class="ep">12</span>
            </a>
            <div class="nested"><span>Skip Direct Child</span></div>
          </div>
        </body></html>
        """
        doc = ExtDocument(html, force_stdlib=True)
        self.assertEqual(doc.backend, "stdlib")
        cards = doc.select("#list > a.card.featured[data-kind=anime]")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].attr("href"), "/item/42")
        title_el = doc.select_one("a[href^='/item/'] .title")
        self.assertIsNotNone(title_el)
        self.assertEqual(title_el.text, "Galaxy Orbit")
        # Direct child '>' must skip nested span inside div.nested
        direct_spans = doc.select("#list > span")
        self.assertEqual(direct_spans, [])

    def test_optional_dependencies_report_helpful_messages_when_missing(self):
        with patch.object(ext_dom, "BS4_AVAILABLE", False), patch.object(ext_dom, "BeautifulSoup", None):
            with self.assertRaises(ExtensionDependencyError) as cm:
                require_bs4("Custom extension")
            self.assertEqual(cm.exception.package, "beautifulsoup4")
            self.assertIn("pip install beautifulsoup4", str(cm.exception))

        with patch.object(ext_crypto, "CRYPTOGRAPHY_AVAILABLE", False), patch.object(ext_crypto, "Cipher", None):
            with self.assertRaises(ExtensionDependencyError) as cm:
                aes_cbc_decrypt(b"0" * 16, b"1" * 16, b"2" * 16)
            self.assertEqual(cm.exception.package, "cryptography")
            self.assertIn("pip install cryptography", str(cm.exception))

        status = optional_dependency_status()
        self.assertIn("beautifulsoup4", status)
        self.assertIn("cryptography", status)

    def test_aes_roundtrip_if_cryptography_installed_else_clear_error(self):
        if ext_crypto.CRYPTOGRAPHY_AVAILABLE:
            key = b"k" * 16
            iv = b"v" * 16
            cipher = aes_cbc_encrypt(key, iv, b"hello extension!")
            self.assertEqual(aes_cbc_decrypt(key, iv, cipher), b"hello extension!")
        else:
            with self.assertRaises(ExtensionDependencyError):
                require_dependency("cryptography")

    def test_generic_html_hoster_extractor(self):
        embed_html = """
        <video poster="poster.jpg">
          <source src="/hls/master.m3u8" label="1080p" />
          <track kind="subtitles" srclang="en" label="English" src="/subs/en.vtt" />
        </video>
        """

        def fake_opener(req, _timeout, _hosts):
            self.assertEqual(req.full_url, "https://cdn.example.test/embed/9")
            return _FakeResp(embed_html.encode("utf-8"))

        http = HttpClient(allowed_hosts=("cdn.example.test",), _opener=fake_opener)
        reg = BaseHosterRegistry()
        sources = reg.resolve("https://cdn.example.test/embed/9", http)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].url, "https://cdn.example.test/hls/master.m3u8")
        self.assertEqual(sources[0].inferred_format(), "hls")
        self.assertEqual(sources[0].headers["Referer"], "https://cdn.example.test/embed/9")
        self.assertEqual(len(sources[0].subtitles), 1)
        self.assertEqual(sources[0].subtitles[0].url, "https://cdn.example.test/subs/en.vtt")


class ExtensionManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.app_dir = Path(self._tmp.name)
        self.cfg = Config(app_dir=self.app_dir)
        (self.app_dir / "data").mkdir(parents=True, exist_ok=True)
        self.store = ProgressStore(self.cfg.db_path)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_zip_security_rejects_traversal_and_symlinks(self):
        mgr = ExtensionManager(self.store, self.cfg)
        bad_trav = _make_zip_bytes({"../../evil.txt": b"x"})
        with self.assertRaises(ExtensionInstallError):
            mgr.install_zip_bytes(bad_trav)

        bad_abs = _make_zip_bytes({"/tmp/evil.txt": b"x"})
        with self.assertRaises(ExtensionInstallError):
            mgr.install_zip_bytes(bad_abs)

        bad_sym = _make_zip_bytes({"manifest.json": json.dumps(SAMPLE_EXT_MANIFEST).encode()}, symlink_name="link")
        with self.assertRaises(ExtensionInstallError):
            mgr.install_zip_bytes(bad_sym)

    def test_repo_sync_sha256_and_install_lifecycle(self):
        zip_bytes = _make_zip_bytes({
            "manifest.json": json.dumps(SAMPLE_EXT_MANIFEST).encode("utf-8"),
            "source.py": SAMPLE_EXT_PY.encode("utf-8"),
        })
        good_sha = hashlib.sha256(zip_bytes).hexdigest()
        repo_index = {
            "name": "Test Repo",
            "packages": [
                {
                    "id": "mock_sample",
                    "name": "Mock Sample Source",
                    "version": "1.2.0",
                    "sha256": good_sha,
                    "download_url": "https://repo.example.test/mock_sample.zip",
                }
            ],
        }
        routes = {
            "https://repo.example.test/index.json": json.dumps(repo_index).encode("utf-8"),
            "https://repo.example.test/mock_sample.zip": zip_bytes,
        }

        def opener(req, _t, _h):
            return _FakeResp(routes[req.full_url])

        with patch("litejelly.extensions.validate_remote_url", return_value=None):
            mgr = ExtensionManager(self.store, self.cfg, _remote_opener=opener)
            repo = mgr.add_or_sync_repo("https://repo.example.test/index.json")
            self.assertEqual(repo["last_error"], "")
            self.assertEqual(len(repo["manifest"]["packages"]), 1)

            installed = mgr.install_from_repo(repo["id"], "mock_sample")
            self.assertEqual(installed["id"], "mock_sample")

            default_pid = self.store.default_profile()
            browse = mgr.browse(default_pid, "mock_sample", mode="popular")
            self.assertEqual(browse["items"][0]["title"], "Public Test Series")

            det = mgr.details(default_pid, "mock_sample", "show_1")
            self.assertEqual(len(det["episodes"]), 2)
            ep1_vid = det["episodes"][0]["video_id"]
            self.assertTrue(ep1_vid.startswith("ext:mock_sample:"))

            resolved = mgr.resolve_video_sources(default_pid, ep1_vid)
            self.assertEqual(resolved["sources"][0]["format"], "hls")

            # Tampered SHA-256 fails cleanly
            bad_index = json.loads(json.dumps(repo_index))
            bad_index["packages"][0]["sha256"] = "0" * 64
            routes["https://repo.example.test/index.json"] = json.dumps(bad_index).encode("utf-8")
            mgr.sync_repo(repo["id"])
            with self.assertRaises(ExtensionInstallError):
                mgr.install_from_repo(repo["id"], "mock_sample")

    def test_per_user_access_defaults_for_existing_vs_new_users(self):
        alice = self.store.create_user("alice", "hash1", display_name="Alice")
        bob = self.store.create_user("bob", "hash2", display_name="Bob")
        alice_pid = alice["profile_id"]
        bob_pid = bob["profile_id"]

        zip_bytes = _make_zip_bytes({
            "manifest.json": json.dumps(SAMPLE_EXT_MANIFEST).encode("utf-8"),
            "source.py": SAMPLE_EXT_PY.encode("utf-8"),
        })
        mgr = ExtensionManager(self.store, self.cfg)

        # Install with default selection -> enabled for all existing profiles
        mgr.install_zip_bytes(zip_bytes)
        self.assertTrue(self.store.user_can_access_extension(alice_pid, "mock_sample"))
        self.assertTrue(self.store.user_can_access_extension(bob_pid, "mock_sample"))

        # Any newly created user gets NO access by default
        charlie = self.store.create_user("charlie", "hash3", display_name="Charlie")
        charlie_pid = charlie["profile_id"]
        self.assertFalse(self.store.user_can_access_extension(charlie_pid, "mock_sample"))
        with self.assertRaises(ExtensionAccessError):
            mgr.browse(charlie_pid, "mock_sample")

        # Admin explicitly grants access to Charlie and revokes Bob
        self.store.set_extension_access("mock_sample", [alice_pid, charlie_pid])
        self.assertTrue(self.store.user_can_access_extension(charlie_pid, "mock_sample"))
        self.assertFalse(self.store.user_can_access_extension(bob_pid, "mock_sample"))
        browse_ok = mgr.browse(charlie_pid, "mock_sample")
        self.assertEqual(len(browse_ok["items"]), 1)

        # Install another extension selecting ONLY Alice
        manifest_2 = dict(SAMPLE_EXT_MANIFEST, id="mock_two", name="Mock Two")
        zip_2 = _make_zip_bytes({
            "manifest.json": json.dumps(manifest_2).encode("utf-8"),
            "source.py": SAMPLE_EXT_PY.replace('id = "mock_sample"', 'id = "mock_two"').encode("utf-8"),
        })
        mgr.install_zip_bytes(zip_2, allowed_profile_ids=[alice_pid])
        self.assertTrue(self.store.user_can_access_extension(alice_pid, "mock_two"))
        self.assertFalse(self.store.user_can_access_extension(bob_pid, "mock_two"))
        self.assertFalse(self.store.user_can_access_extension(charlie_pid, "mock_two"))

        # User deletion cleans up access/library/progress rows
        self.store.upsert_ext_library(charlie_pid, "mock_sample", "show_1", title="Public Test Series")
        self.store.delete_user(charlie["id"])
        self.assertFalse(self.store.user_can_access_extension(charlie_pid, "mock_sample"))
        self.assertEqual(self.store.list_ext_library(charlie_pid), [])

    def test_missing_dependency_flag_on_extension(self):
        manifest_dep = dict(SAMPLE_EXT_MANIFEST, id="needs_crypto", required_packages=["cryptography"])
        zip_dep = _make_zip_bytes({
            "manifest.json": json.dumps(manifest_dep).encode("utf-8"),
            "source.py": SAMPLE_EXT_PY.encode("utf-8"),
        })
        with patch.object(ext_crypto, "CRYPTOGRAPHY_AVAILABLE", False):
            mgr = ExtensionManager(self.store, self.cfg)
            info = mgr.install_zip_bytes(zip_dep)
            self.assertFalse(info["dependency_ok"])
            self.assertEqual(info["missing_dependencies"][0]["package"], "cryptography")
            with self.assertRaises(ExtensionDependencyError) as cm:
                mgr.browse(self.store.default_profile(), "needs_crypto")
            self.assertIn("pip install cryptography", str(cm.exception))

    def test_custom_feed_source_m3u_and_json(self):
        m3u_body = (
            '#EXTM3U\n'
            '#EXTINF:-1 tvg-logo="https://cdn.example.test/p.jpg" group-title="Public",Test Feed Clip\n'
            'https://cdn.example.test/stream.mp4\n'
        ).encode("utf-8")

        def opener(_req, _t, _h):
            return _FakeResp(m3u_body)

        with patch("litejelly.extensions.validate_remote_url", return_value=None):
            mgr = ExtensionManager(self.store, self.cfg, _remote_opener=opener)
            info = mgr.install_custom_feed(feed_url="https://cdn.example.test/list.m3u")
            self.assertEqual(info["id"], "custom_feed")
            pid = self.store.default_profile()
            res = mgr.browse(pid, "custom_feed", mode="popular")
            self.assertEqual(len(res["items"]), 1)
            self.assertEqual(res["items"][0]["title"], "Test Feed Clip")
            eps = mgr.details(pid, "custom_feed", res["items"][0]["id"])["episodes"]
            links = mgr.resolve_video_sources(pid, eps[0]["video_id"])
            self.assertEqual(links["sources"][0]["url"], "https://cdn.example.test/stream.mp4")


if __name__ == "__main__":
    unittest.main()
