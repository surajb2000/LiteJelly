"""Unit & security tests for LiteJelly Aniyomi-style Extension Engine (Phase 2A+)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from litejelly import ext_crypto, ext_dom, ext_proxy, ext_sdk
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
from litejelly.web import Application, create_server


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


class _MemorySink:
    def __init__(self) -> None:
        self.status = None
        self.headers = {}
        self.body = bytearray()
        self.error = None

    def begin_response(self, status, headers: dict) -> None:
        self.status = int(status)
        self.headers = dict(headers)

    def write_body(self, data: bytes) -> bool:
        self.body.extend(data)
        return True

    def send_bytes(self, payload: bytes, content_type: str, status=200, cache_control: str = "no-store", extra=None):
        self.begin_response(status, {"Content-Type": content_type, **(extra or {})})
        self.write_body(payload)

    def send_api_error(self, status, message: str, extra=None) -> None:
        self.status = int(status)
        self.error = (int(status), message, extra)


class ExtensionProxyAndHttpTests(unittest.TestCase):
    def test_m3u8_rewrite_and_stream_range_and_subtitle_conversion(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp))
            (Path(tmp) / "data").mkdir(parents=True, exist_ok=True)
            store = ProgressStore(cfg.db_path)
            mgr = ExtensionManager(store, cfg)
            try:
                playlist = (
                    "#EXTM3U\n"
                    '#EXT-X-KEY:METHOD=AES-128,URI="keys/k1.key"\n'
                    "#EXTINF:6.0,\n"
                    "seg0.ts?auth=1\n"
                    "#EXT-X-STREAM-INF:BANDWIDTH=800000\n"
                    "720p/index.m3u8\n"
                )
                rewritten = ext_proxy.rewrite_m3u8_playlist(
                    playlist,
                    "https://cdn.example.test/hls/master.m3u8",
                    cdn_headers={"Referer": "https://cdn.example.test/"},
                    allowed_hosts=("cdn.example.test",),
                    issue_token=mgr.issue_media_token,
                )
                self.assertIn('/media/ext/hls-asset?tok=', rewritten)
                self.assertIn('/media/ext/hls?tok=', rewritten)
                # Key & segment tokens resolve to rewritten absolute URLs with headers
                asset_tokens = []
                for line in rewritten.splitlines():
                    if "hls-asset?tok=" in line:
                        tok = line.split("hls-asset?tok=")[1].split('"')[0]
                        asset_tokens.append(mgr.get_media_token(tok).url)
                self.assertIn("https://cdn.example.test/hls/keys/k1.key", asset_tokens)
                self.assertIn("https://cdn.example.test/hls/seg0.ts?auth=1", asset_tokens)

                # Range proxy forwards headers
                seen_headers = {}

                def mp4_opener(req, _t, _hosts):
                    seen_headers.update({k.lower(): v for k, v in req.headers.items()})
                    return _FakeResp(
                        b"BYTE_SLICE",
                        status=206,
                        headers={"Content-Type": "video/mp4", "Content-Range": "bytes 0-9/100"},
                    )

                sink = _MemorySink()
                ext_proxy.proxy_stream(
                    sink,
                    {"Range": "bytes=0-9"},
                    "https://cdn.example.test/clip.mp4",
                    cdn_headers={"Referer": "https://origin.example.test/"},
                    allowed_hosts=("cdn.example.test",),
                    opener=mp4_opener,
                )
                self.assertEqual(sink.status, 206)
                self.assertEqual(bytes(sink.body), b"BYTE_SLICE")
                self.assertEqual(seen_headers.get("range"), "bytes=0-9")
                self.assertEqual(seen_headers.get("referer"), "https://origin.example.test/")

                # Subtitle conversion (.srt -> WEBVTT)
                srt = b"1\n00:00:01,000 --> 00:00:03,000\nHello world\n"
                sub_sink = _MemorySink()
                ext_proxy.proxy_subtitle(
                    sub_sink,
                    "https://cdn.example.test/sub.srt",
                    opener=lambda *_a: _FakeResp(srt),
                )
                self.assertEqual(sub_sink.status, 200)
                vtt_text = bytes(sub_sink.body).decode("utf-8")
                self.assertIn("WEBVTT", vtt_text)
                self.assertIn("00:00:01.000 --> 00:00:03.000", vtt_text)
            finally:
                store.close()

    def test_end_to_end_http_admin_install_access_playback_progress_and_scrobble(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp), port=0, host="127.0.0.1")
            app = Application(cfg)
            server = create_server(app)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            remote_assets = {
                "https://cdn.example.test/video/1080p.m3u8": (
                    b"#EXTM3U\n#EXTINF:5.0,\nseg0.ts\n"
                ),
                "https://cdn.example.test/video/seg0.ts": b"TS_DATA",
                "https://cdn.example.test/subs/en.vtt": b"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nTest Cue\n",
                "https://cdn.example.test/poster.jpg": b"\xff\xd8\xff\xd9",
            }

            def mock_remote_opener(req, _t, _h):
                raw = remote_assets.get(req.full_url, b"")
                ctype = "image/jpeg" if req.full_url.endswith(".jpg") else "application/octet-stream"
                return _FakeResp(raw, status=200, headers={"Content-Type": ctype})

            app.extensions._remote_opener = mock_remote_opener

            def req(method: str, path: str, body: dict | None = None, cookie: str = "", origin: str = f"http://127.0.0.1:{port}"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                headers = {"Host": f"127.0.0.1:{port}"}
                if cookie:
                    headers["Cookie"] = cookie
                if method == "POST":
                    headers["Origin"] = origin
                    headers["Content-Type"] = "application/json"
                    raw = json.dumps(body or {}).encode("utf-8")
                else:
                    raw = None
                conn.request(method, path, body=raw, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                set_cookies = resp.getheader("Set-Cookie") or ""
                all_cookies = resp.headers.get_all("Set-Cookie") or ([set_cookies] if set_cookies else [])
                conn.close()
                return resp.status, data, all_cookies

            try:
                # 1. Setup admin and two viewers (alice, later bob)
                st, _d, cookies = req("POST", "/api/admin/setup", {"username": "admin", "password": "Password123!"})
                self.assertEqual(st, 200)
                admin_cookie = cookies[0].split(";", 1)[0]

                st, _d, _c = req("POST", "/api/admin/users", {
                    "username": "alice", "display_name": "Alice", "password": "Password123!", "role": "member",
                }, cookie=admin_cookie)
                self.assertEqual(st, 200)

                # Sign in alice
                st, _d, v_cookies = req("POST", "/api/auth/login", {"username": "alice", "password": "Password123!"})
                self.assertEqual(st, 200)
                alice_cookie = "; ".join(c.split(";", 1)[0] for c in v_cookies)

                # 2. Unauthenticated admin extension endpoint fails
                st, _d, _c = req("GET", "/api/admin/extensions")
                self.assertEqual(st, 401)

                # 3. Admin installs sample ZIP base64
                zip_bytes = _make_zip_bytes({
                    "manifest.json": json.dumps(SAMPLE_EXT_MANIFEST).encode("utf-8"),
                    "source.py": SAMPLE_EXT_PY.encode("utf-8"),
                })
                st, data, _c = req("POST", "/api/admin/extensions/install", {
                    "action": "zip_base64",
                    "zip_base64": base64.b64encode(zip_bytes).decode("ascii"),
                }, cookie=admin_cookie)
                self.assertEqual(st, 200)

                # Create Bob AFTER installation -> Bob gets NO access by default!
                st, u_data, _c = req("POST", "/api/admin/users", {
                    "username": "bob", "display_name": "Bob", "password": "Password123!", "role": "member",
                }, cookie=admin_cookie)
                self.assertEqual(st, 200)
                bob_pid = next(u["profile_id"] for u in json.loads(u_data)["users"] if u["username"] == "bob")

                st, _d, b_cookies = req("POST", "/api/auth/login", {"username": "bob", "password": "Password123!"})
                self.assertEqual(st, 200)
                bob_cookie = "; ".join(c.split(";", 1)[0] for c in b_cookies)

                # Bob is forbidden from browsing mock_sample
                st, _d, _c = req("GET", "/api/extensions/browse?ext=mock_sample&mode=popular", cookie=bob_cookie)
                self.assertEqual(st, 403)

                # Alice browses -> sees rewritten poster artwork proxy -> inspects details -> plays!
                st, browse_raw, _c = req("GET", "/api/extensions/browse?ext=mock_sample&mode=popular", cookie=alice_cookie)
                self.assertEqual(st, 200)
                browse_json = json.loads(browse_raw)
                self.assertTrue(browse_json["items"][0]["poster_url"].startswith("/media/ext/art?tok="))

                st, det_raw, _c = req("GET", "/api/extensions/details?ext=mock_sample&item=show_1", cookie=alice_cookie)
                self.assertEqual(st, 200)
                det_json = json.loads(det_raw)
                ep1_vid = det_json["episodes"][0]["video_id"]
                item_key = det_json["item_key"]

                # Alice adds to extension library with the proxied poster the hub shows;
                # the server must keep the upstream URL, not the 1-hour token.
                st, _d, _c = req("POST", "/api/extensions/library", {
                    "action": "add", "ext_id": "mock_sample", "item_id": "show_1", "title": "Public Test Series",
                    "poster_url": det_json["anime"]["poster_url"],
                }, cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertTrue(det_json["anime"]["poster_url"].startswith("/media/ext/art?tok="))
                saved_pid = next(u["profile_id"] for u in app.progress.list_users() if u["username"] == "alice")
                self.assertEqual(
                    app.progress.get_ext_library_item(saved_pid, "mock_sample", "show_1")["poster_url"],
                    "https://cdn.example.test/poster.jpg",
                )

                # Play endpoint returns HLS proxy + proxied subtitle + sibling next_id
                st, play_raw, _c = req("GET", f"/api/playback?id={ep1_vid}", cookie=alice_cookie)
                self.assertEqual(st, 200)
                play = json.loads(play_raw)
                self.assertTrue(play["hls_url"].startswith("/media/ext/hls?tok="))
                self.assertTrue(play["next_id"].startswith("ext:mock_sample:"))
                self.assertEqual(play["subtitles"][0]["id"], "extsub:0:0")

                # Rewritten playlist & segment download
                st, m3u_raw, _c = req("GET", play["hls_url"], cookie=alice_cookie)
                self.assertEqual(st, 200)
                seg_line = next(l for l in m3u_raw.decode().splitlines() if l.startswith("/media/ext/hls-asset?tok="))
                st, seg_raw, _c = req("GET", seg_line, cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertEqual(seg_raw, b"TS_DATA")

                # Remote subtitle fetch via /api/subtitle
                st, sub_raw, _c = req("GET", f"/api/subtitle?id={ep1_vid}&track=extsub:0:0&format=vtt", cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertIn(b"Test Cue", sub_raw)

                # Tracker link + progress post queues automatic AniList scrobble
                alice_pid = next(u["profile_id"] for u in app.progress.list_users() if u["username"] == "alice")
                app.progress.upsert_tracker_account(alice_pid, "anilist", access_token="tok_alice", external_username="alice_al")
                app.progress.set_tracker_link(alice_pid, item_key, "anilist", "999", media_type="anime", title="Public Test Series")
                with patch.object(app.trackers, "trigger") as mock_trigger:
                    st, prog_raw, _c = req("POST", "/api/progress", {
                        "id": ep1_vid, "position": 900, "duration": 1000, "finished": True,
                    }, cookie=alice_cookie)
                    self.assertEqual(st, 200)
                    self.assertTrue(json.loads(prog_raw)["finished"])
                    self.assertTrue(mock_trigger.called)
                    self.assertGreaterEqual(app.progress.count_tracker_queue(alice_pid), 1)

                # Home library data (category rails): source name, proxied poster, and one resume
                # entry per show that skips finished episodes.
                ep2_vid = det_json["episodes"][1]["video_id"]
                st, _d, _c = req("POST", "/api/progress", {
                    "id": ep2_vid, "position": 300, "duration": 1000,
                }, cookie=alice_cookie)
                self.assertEqual(st, 200)
                st, lib_raw, _c = req("GET", "/api/extensions/library", cookie=alice_cookie)
                self.assertEqual(st, 200)
                lib = json.loads(lib_raw)
                self.assertEqual(lib["items"][0]["ext_name"], "Mock Sample Source")
                self.assertEqual(lib["items"][0]["item_key"], item_key)
                self.assertEqual([r["video_id"] for r in lib["recent"]], [ep2_vid])
                self.assertEqual(lib["recent"][0]["item_id"], "show_1")
                self.assertTrue(lib["recent"][0]["poster_url"].startswith("/media/ext/art?tok="))

                app.config.extensions_enabled = False
                try:
                    st, off_raw, _c = req("GET", "/api/extensions/library", cookie=alice_cookie)
                    self.assertEqual(json.loads(off_raw), {"items": [], "recent": []})
                finally:
                    app.config.extensions_enabled = True

                # Admin grants Bob access -> Bob can now browse!
                alice_pid_val = alice_pid
                st, _d, _c = req("POST", "/api/admin/extensions/toggle", {
                    "ext_id": "mock_sample", "allowed_profile_ids": [alice_pid_val, bob_pid],
                }, cookie=admin_cookie)
                self.assertEqual(st, 200)
                st, _d, _c = req("GET", "/api/extensions/browse?ext=mock_sample&mode=popular", cookie=bob_cookie)
                self.assertEqual(st, 200)
            finally:
                server.shutdown()
                server.server_close()
                app.shutdown()


class ExtensionStreamControlsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.app_dir = Path(self._tmp.name)
        self.cfg = Config(app_dir=self.app_dir)
        (self.app_dir / "data").mkdir(parents=True, exist_ok=True)
        self.store = ProgressStore(self.cfg.db_path)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_separates_server_audio_and_quality_with_preferences(self):
        from litejelly.playback import build_extension_payload

        ext_py = '''
from litejelly.ext_sdk import AnimeSource, PageResult, RemoteAnime, RemoteEpisode, RemoteSubtitle, VideoSource

class MultiServerSource(AnimeSource):
    id = "multi_srv"
    name = "Multi Server"
    version = "1.0.0"
    allowed_hosts = ("cdn.example.test",)
    def popular(self, page=1, filters=None):
        return PageResult(items=[RemoteAnime(id="s1", title="Show 1")])
    def details(self, anime_id):
        return RemoteAnime(id=anime_id, title="Show 1")
    def episodes(self, anime_id):
        return [RemoteEpisode(id="ep1", title="Ep 1", episode_number=1)]
    def video_links(self, episode_id):
        return [
            VideoSource(url="https://cdn.example.test/s1-sub-720.mp4", quality="720p", server="HD-1 - H-Sub"),
            VideoSource(url="https://cdn.example.test/s1-sub-1080.mp4", quality="1080p", server="HD-1 - H-Sub"),
            VideoSource(url="https://cdn.example.test/s2-sub.m3u8", quality="Auto", server="HD-2", server_id="hd_2", audio_type="sub", format="hls",
                        subtitles=[RemoteSubtitle(url="https://cdn.example.test/s2.vtt", label="English")]),
            VideoSource(url="https://cdn.example.test/s2-dub.m3u8", quality="Auto", server="HD-2", server_id="hd_2", audio_type="dub", format="hls"),
        ]
'''
        manifest = {
            "id": "multi_srv",
            "name": "Multi Server",
            "version": "1.0.0",
            "entry": "source.py",
            "class_name": "MultiServerSource",
            "allowed_hosts": ["cdn.example.test"],
        }
        mgr = ExtensionManager(self.store, self.cfg)
        mgr.install_zip_bytes(_make_zip_bytes({
            "manifest.json": json.dumps(manifest).encode("utf-8"),
            "source.py": ext_py.encode("utf-8"),
        }))
        pid = self.store.default_profile()
        ep_vid = mgr.details(pid, "multi_srv", "s1")["episodes"][0]["video_id"]

        # Default picks first server/audio and exposes ONLY that server's qualities.
        p1 = build_extension_payload(mgr, pid, ep_vid, {}, self.store)
        self.assertTrue(p1["is_extension"])
        self.assertEqual(p1["server"], "hd_1")
        self.assertEqual(p1["server_label"], "HD-1")
        self.assertEqual(p1["audio_type"], "sub")
        self.assertEqual([s["id"] for s in p1["servers"]], ["hd_1", "hd_2"])
        self.assertEqual([a["id"] for a in p1["audio_versions"]], ["sub", "dub"])
        self.assertEqual([q["id"] for q in p1["qualities"]], ["720p", "1080p"])

        # Saved preferences pick HD-2 + Dub and defer HLS Auto quality checks to manifest parse.
        self.store.set_ext_stream_preferences(pid, "multi_srv", server_id="hd_2", audio_type="dub", quality="1080p")
        p2 = build_extension_payload(mgr, pid, ep_vid, {}, self.store)
        self.assertEqual(p2["server"], "hd_2")
        self.assertEqual(p2["audio_type"], "dub")
        self.assertEqual(p2["quality"], "Auto")
        self.assertEqual([q["id"] for q in p2["qualities"]], ["Auto"])
        self.assertEqual(p2["fallback_note"], "")

        # Static non-Auto quality fallback reports clearly when requested resolution is missing.
        p2b = build_extension_payload(mgr, pid, ep_vid, {"server": ["hd_1"], "audio_type": ["sub"], "quality": ["480p"]}, self.store)
        self.assertEqual(p2b["quality"], "720p")
        self.assertIn("480p unavailable", p2b["fallback_note"])

        # Explicit query overrides saved preferences and preserves extsub index mapping.
        p3 = build_extension_payload(mgr, pid, ep_vid, {"server": ["hd_2"], "audio_type": ["sub"]}, self.store)
        self.assertEqual(p3["server"], "hd_2")
        self.assertEqual(p3["audio_type"], "sub")
        self.assertEqual(p3["subtitles"][0]["id"], "extsub:2:0")

        # Uninstall cleans up saved preferences.
        mgr.uninstall_extension("multi_srv")
        self.assertEqual(
            self.store.get_ext_stream_preferences(pid, "multi_srv"),
            {"server_id": "", "audio_type": "", "quality": "", "direct_play": ""},
        )

    def test_settings_schema_validation_and_secret_redaction(self):
        ext_py = '''
from litejelly.ext_sdk import AnimeSource, ExtSetting, PageResult

class MirrorSource(AnimeSource):
    id = "mirror_ext"
    name = "Mirror Ext"
    version = "1.0.0"
    def settings_schema(self):
        return [
            ExtSetting(
                key="mirror",
                label="Site mirror",
                kind="select",
                default="https://a.example.test",
                options=[
                    {"value": "https://a.example.test", "label": "a.example.test"},
                    {"value": "https://b.example.test", "label": "b.example.test"},
                ],
            ),
            ExtSetting(key="api_key", label="API key", kind="password", secret=True),
        ]
    def popular(self, page=1, filters=None):
        return PageResult(items=[])
'''
        manifest = {
            "id": "mirror_ext",
            "name": "Mirror Ext",
            "version": "1.0.0",
            "entry": "source.py",
            "class_name": "MirrorSource",
            "allowed_hosts": ["a.example.test", "b.example.test"],
        }
        mgr = ExtensionManager(self.store, self.cfg)
        mgr.install_zip_bytes(_make_zip_bytes({
            "manifest.json": json.dumps(manifest).encode("utf-8"),
            "source.py": ext_py.encode("utf-8"),
        }))

        clean, err = mgr.validate_extension_settings("mirror_ext", {"mirror": "https://evil.example.test"})
        self.assertEqual(clean, {})
        self.assertIn("Invalid option", err)

        clean, err = mgr.validate_extension_settings("mirror_ext", {
            "mirror": "https://b.example.test",
            "api_key": "super-secret",
            "ignored_unknown": "nope",
        })
        self.assertEqual(err, "")
        self.assertEqual(clean, {"mirror": "https://b.example.test", "api_key": "super-secret"})
        self.store.update_extension_flags("mirror_ext", settings=clean)

        # Leaving secret blank keeps saved secret.
        clean2, err2 = mgr.validate_extension_settings("mirror_ext", {"api_key": ""})
        self.assertEqual(err2, "")
        self.assertEqual(clean2["api_key"], "super-secret")

        # Enriched status exposes schema & masks secret value.
        status = mgr.enrich_extension_status(self.store.get_installed_extension("mirror_ext"))
        self.assertEqual(status["settings"]["mirror"], "https://b.example.test")
        self.assertEqual(status["settings"]["api_key"], "")
        self.assertTrue(status["secret_set"]["api_key"])
        self.assertEqual(status["settings_schema"][0]["kind"], "select")
        self.assertEqual(len(status["settings_schema"][0]["options"]), 2)

        # Viewers never receive settings, server paths or other profiles' access.
        viewer_view = mgr.list_sources_for_profile(self.store.default_profile())[0]
        for admin_only in ("settings", "secret_set", "source_dir", "user_access"):
            self.assertNotIn(admin_only, viewer_view)

        # Without a loadable schema nothing is known to be safe, so every value is masked.
        with patch.object(mgr, "_extension_settings_schema", return_value=[]):
            blind = mgr.enrich_extension_status(self.store.get_installed_extension("mirror_ext"))
        self.assertEqual(blind["settings"]["api_key"], "")
        self.assertTrue(blind["secret_set"]["api_key"])


class ExtensionNetworkPolicyTests(unittest.TestCase):
    """Aniyomi-style networking: advisory host lists, cookies, gzip, parallel resolution."""

    def test_allowed_hosts_are_advisory_unless_manifest_opts_into_strict(self):
        rec = {"allowed_hosts": ["site.example.test"], "strict_hosts": False}
        self.assertEqual(ExtensionManager.host_policy(rec, ("cls.example.test",)), ())
        rec["strict_hosts"] = True
        self.assertEqual(
            ExtensionManager.host_policy(rec, ("cls.example.test",)),
            ("site.example.test", "cls.example.test"),
        )
        self.assertEqual(ExtensionManager.host_policy(None), ())

    def test_strict_hosts_round_trips_through_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp))
            (Path(tmp) / "data").mkdir(parents=True, exist_ok=True)
            store = ProgressStore(cfg.db_path)
            try:
                mgr = ExtensionManager(store, cfg)
                manifest = dict(SAMPLE_EXT_MANIFEST, strict_hosts=True)
                info = mgr.install_zip_bytes(_make_zip_bytes({
                    "manifest.json": json.dumps(manifest).encode("utf-8"),
                    "source.py": SAMPLE_EXT_PY.encode("utf-8"),
                }))
                self.assertTrue(info["strict_hosts"])
                rec = store.get_installed_extension("mock_sample")
                self.assertIn("cdn.example.test", ExtensionManager.host_policy(rec))
            finally:
                store.close()

    def test_http_client_keeps_cookies_merges_source_headers_and_decodes_gzip(self):
        import gzip

        seen: list[dict[str, str]] = []

        def opener(req, _t, _h):
            seen.append({k.lower(): v for k, v in req.header_items()})
            if len(seen) == 1:
                resp = _FakeResp(gzip.compress(b"hello"), headers={"Content-Encoding": "gzip"})
                resp.info = lambda: _Msg({"Set-Cookie": "sid=abc; Path=/"})
                return resp
            return _FakeResp(b"second")

        class _Msg(dict):
            def get_all(self, name, default=None):
                val = self.get(name)
                return [val] if val is not None else default

        http = HttpClient(_opener=opener)
        http.header_provider = lambda: {"Referer": "https://site.example.test/"}
        self.assertEqual(http.get("https://site.example.test/a"), "hello")
        self.assertEqual(http.get("https://site.example.test/b"), "second")
        self.assertEqual(seen[0]["referer"], "https://site.example.test/")
        self.assertIn("gzip", seen[0]["accept-encoding"])
        self.assertEqual(seen[1].get("cookie"), "sid=abc")

    def test_resolve_parallel_keeps_order_and_reports_failures(self):
        def work(n):
            if n == 2:
                raise ValueError("boom")
            return n * 10

        results, failures = ext_sdk.AnimeSource.resolve_parallel(work, [1, 2, 3])
        self.assertEqual(results, [10, None, 30])
        self.assertEqual([item for item, _exc in failures], [2])

    def test_disguised_hls_segments_get_a_media_content_type(self):
        self.assertEqual(ext_proxy._segment_content_type("https://c.test/s1.jpg", "image/jpeg"), "video/mp2t")
        self.assertEqual(
            ext_proxy._segment_content_type("https://c.test/x", "text/vnd.trolltech.linguist; charset=utf-8"),
            "video/mp2t",
        )
        self.assertEqual(ext_proxy._segment_content_type("https://c.test/s.m4s", ""), "video/iso.segment")
        self.assertEqual(ext_proxy._segment_content_type("https://c.test/s.ts", "video/mp2t"), "video/mp2t")

    def test_http_client_rejects_oversized_uncompressed_response(self):
        def opener(_req, _t, _h):
            return _FakeResp(b"x" * (ext_sdk.MAX_DECODED_BODY_BYTES + 1024))

        http = HttpClient(_opener=opener)
        with self.assertRaises(ValueError):
            http.get("https://site.example.test/huge")

    def test_rewrite_m3u8_strips_credentials_cross_origin(self):
        issued = []

        def issue_token(*, url, headers, allowed_hosts, kind):
            issued.append((url, dict(headers), kind))
            return f"t{len(issued)}"

        playlist = (
            "#EXTM3U\n"
            "#EXTINF:6,\n"
            "same.ts\n"
            "#EXTINF:6,\n"
            "https://other-cdn.example.net/seg.ts\n"
        )
        ext_proxy.rewrite_m3u8_playlist(
            playlist,
            "https://origin.example.test/live/index.m3u8",
            cdn_headers={
                "Authorization": "Bearer secret",
                "Cookie": "sid=xyz",
                "Referer": "https://origin.example.test/",
                "User-Agent": "CustomUA/1.0",
            },
            allowed_hosts=(),
            issue_token=issue_token,
        )
        self.assertEqual(len(issued), 2)
        same_hdrs = {k.lower(): v for k, v in issued[0][1].items()}
        cross_hdrs = {k.lower(): v for k, v in issued[1][1].items()}
        self.assertEqual(same_hdrs.get("authorization"), "Bearer secret")
        self.assertEqual(same_hdrs.get("cookie"), "sid=xyz")
        self.assertNotIn("authorization", cross_hdrs)
        self.assertNotIn("cookie", cross_hdrs)
        self.assertEqual(cross_hdrs.get("referer"), "https://origin.example.test/")
        self.assertEqual(cross_hdrs.get("user-agent"), "CustomUA/1.0")

    def test_resolve_parallel_handles_cancelled_queued_futures_as_timeout(self):
        import threading

        gate = threading.Event()

        def slow(_n):
            gate.wait(2.0)
            return 1

        try:
            results, failures = ext_sdk.AnimeSource.resolve_parallel(slow, [1, 2], max_workers=1, timeout=0.05)
        finally:
            gate.set()
        self.assertEqual(results, [None, None])
        self.assertEqual(len(failures), 2)
        self.assertTrue(all(isinstance(exc, TimeoutError) for _item, exc in failures))

    def test_global_search_does_not_block_past_timeout_and_settings_preserve_secrets(self):
        import threading
        import time as _time

        gate = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp))
            (Path(tmp) / "data").mkdir(parents=True, exist_ok=True)
            store = ProgressStore(cfg.db_path)
            try:
                mgr = ExtensionManager(store, cfg)
                manifest = dict(SAMPLE_EXT_MANIFEST, id="slow_ext", name="Slow Ext")
                mgr.install_zip_bytes(_make_zip_bytes({
                    "manifest.json": json.dumps(manifest).encode("utf-8"),
                    "source.py": SAMPLE_EXT_PY.encode("utf-8"),
                }))
                store.update_extension_flags("slow_ext", settings={"api_key": "keep-me"})

                # When load_error is present and schema cannot load, saving settings refuses to wipe secrets.
                with mgr._lock:
                    mgr._load_errors["slow_ext"] = "syntax error"
                with patch.object(mgr, "_extension_settings_schema", return_value=[]):
                    clean, err = mgr.validate_extension_settings("slow_ext", {"other": "1"})
                self.assertEqual(clean, {})
                self.assertIn("failed to load", err)
                with mgr._lock:
                    mgr._load_errors.pop("slow_ext", None)

                # When no load error or missing dep, empty schema merges over existing settings.
                with patch.object(mgr, "_extension_settings_schema", return_value=[]):
                    clean, err = mgr.validate_extension_settings("slow_ext", {"other": "1"})
                self.assertEqual(err, "")
                self.assertEqual(clean, {"api_key": "keep-me", "other": "1"})

                # global_search returns promptly even if a source stalls.
                def slow_browse(*_a, **_kw):
                    gate.wait(5.0)
                    return {"items": []}

                t0 = _time.monotonic()
                try:
                    with patch.object(mgr, "browse", side_effect=slow_browse):
                        groups = mgr.global_search(store.default_profile(), "test", timeout=0.08)
                finally:
                    gate.set()
                elapsed = _time.monotonic() - t0
                self.assertLess(elapsed, 1.5)
                self.assertEqual(groups[0]["error"], "Timed out")
            finally:
                store.close()

    def test_artwork_rejects_svg_sandboxes_images_and_keys_cache_by_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)

            svg_sink = _MemorySink()
            ext_proxy.proxy_artwork(
                svg_sink, cache_dir, "https://cdn.example.test/evil.svg",
                opener=lambda _req, _t, _h: _FakeResp(b"<svg></svg>", headers={"Content-Type": "image/svg+xml"}),
            )
            self.assertEqual(svg_sink.status, 415)

            seen = []

            def img_opener(req, _t, _h):
                auth = req.get_header("Authorization") or ""
                seen.append(auth)
                return _FakeResp(f"img:{auth}".encode("utf-8"), headers={"Content-Type": "image/png"})

            sink1 = _MemorySink()
            ext_proxy.proxy_artwork(
                sink1, cache_dir, "https://cdn.example.test/poster.png",
                cdn_headers={"Authorization": "Bearer a"}, opener=img_opener,
            )
            self.assertEqual(sink1.status, 200)
            self.assertEqual(sink1.headers.get("Content-Security-Policy"), "sandbox")
            self.assertEqual(bytes(sink1.body), b"img:Bearer a")

            sink2 = _MemorySink()
            ext_proxy.proxy_artwork(
                sink2, cache_dir, "https://cdn.example.test/poster.png",
                cdn_headers={"Authorization": "Bearer b"}, opener=img_opener,
            )
            self.assertEqual(bytes(sink2.body), b"img:Bearer b")
            self.assertEqual(seen, ["Bearer a", "Bearer b"])

    def test_rewrite_m3u8_handles_iframe_playlist_and_propagates_ext_id(self):
        issued = []

        def issue_token(*, url, headers, allowed_hosts, kind, ext_id=""):
            issued.append((url, kind, ext_id))
            return f"t{len(issued)}"

        manifest = (
            "#EXTM3U\n"
            '#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=86000,URI="iframes.m3u8"\n'
            "#EXT-X-STREAM-INF:BANDWIDTH=1000000\n"
            "main.m3u8\n"
        )
        out = ext_proxy.rewrite_m3u8_playlist(
            manifest,
            "https://origin.example.test/v/master.m3u8",
            cdn_headers={},
            allowed_hosts=(),
            issue_token=issue_token,
            ext_id="demo_ext",
        )
        self.assertIn('/media/ext/hls?tok=t1', out)
        self.assertEqual(issued, [
            ("https://origin.example.test/v/iframes.m3u8", "hls", "demo_ext"),
            ("https://origin.example.test/v/main.m3u8", "hls", "demo_ext"),
        ])

    def test_revoking_extension_access_blocks_existing_media_token(self):
        from types import SimpleNamespace
        from litejelly.ext_routes import _check_media_token_access

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp))
            (Path(tmp) / "data").mkdir(parents=True, exist_ok=True)
            store = ProgressStore(cfg.db_path)
            try:
                mgr = ExtensionManager(store, cfg)
                alice = store.create_user("alice", "hash")
                pid = int(alice["profile_id"])
                manifest = dict(SAMPLE_EXT_MANIFEST, id="tok_ext", name="Tok Ext")
                mgr.install_zip_bytes(
                    _make_zip_bytes({
                        "manifest.json": json.dumps(manifest).encode("utf-8"),
                        "source.py": SAMPLE_EXT_PY.encode("utf-8"),
                    }),
                    allowed_profile_ids=[pid],
                )
                tok = mgr.issue_media_token(url="https://cdn.example.test/a.mp4", ext_id="tok_ext")
                entry = mgr.get_media_token(tok)

                class _FakeHandler:
                    def __init__(self):
                        self.errors = []
                        self.app = SimpleNamespace(extensions=mgr)

                    def resolve_profile(self, _raw, viewer=None):
                        return int(viewer["profile_id"])

                    def send_api_error(self, status, message, extra=None):
                        self.errors.append((int(status), message))

                h_ok = _FakeHandler()
                self.assertTrue(_check_media_token_access(h_ok, alice, entry))

                store.set_extension_access("tok_ext", [])
                h_revoked = _FakeHandler()
                self.assertFalse(_check_media_token_access(h_revoked, alice, entry))
                self.assertEqual(h_revoked.errors[0][0], 403)
            finally:
                store.close()

    def test_extension_skip_segments_normalization(self):
        from litejelly.ext_sdk import SkipSegment, VideoSource
        from litejelly.playback import _normalize_ext_skip_segments, build_extension_payload

        segs = _normalize_ext_skip_segments({
            "skip_segments": [
                {"start": 10, "end": 95, "type": "op"},
                {"start": 10, "end": 95, "kind": "intro"},  # duplicate
                {"start": 100, "end": 101, "kind": "intro"},  # too short
                {"start": 5, "end": "bad"},  # invalid
                {"start": 1300, "end": 1400, "kind": "outro"},
            ],
            "recap": {"start": 0, "end": 12},
        }, duration=1380.0)
        self.assertEqual(len(segs), 3)
        self.assertEqual(segs[0], {"start": 0.0, "end": 12.0, "label": "Skip recap", "kind": "intro"})
        self.assertEqual(segs[1], {"start": 10.0, "end": 95.0, "label": "Skip intro", "kind": "intro"})
        self.assertEqual(segs[2], {"start": 1300.0, "end": 1380.0, "label": "Skip credits", "kind": "credits"})

        # End-to-end through VideoSource.to_dict() and build_extension_payload()
        # accepting both typed SkipSegment instances and plain dicts.
        src = VideoSource(
            url="https://cdn.example.test/master.m3u8",
            server="HD-1",
            format="hls",
            skip_segments=[
                SkipSegment(start=60, end=149, kind="intro"),
                {"start": 1337, "end": 1420, "kind": "outro", "label": "Skip ED"},
            ],
        )
        serialized = src.to_dict()
        self.assertEqual(len(serialized["skip_segments"]), 2)
        self.assertEqual(serialized["skip_segments"][0], {"start": 60, "end": 149, "kind": "intro"})

        class _FakeExtMgr:
            def resolve_video_sources(self, _pid, _vid):
                return {
                    "episode": {
                        "ext_id": "test_ext",
                        "item_id": "show_1",
                        "episode_id": "ep_1",
                        "title": "Episode 1",
                        "series_title": "Test Show",
                        "duration": 0.0,
                    },
                    "sources": [serialized],
                    "allowed_hosts": (),
                }

            def issue_media_token(self, **_kw):
                return "tok123"

        class _FakeStore:
            def list_ext_episode_index_for_item(self, *_a):
                return []

            def get_ext_progress(self, *_a):
                return {}

        payload = build_extension_payload(_FakeExtMgr(), 1, "ext:test_ext:ep1", {}, _FakeStore())
        self.assertEqual(payload["skip_segments"], [
            {"start": 60.0, "end": 149.0, "label": "Skip intro", "kind": "intro"},
            {"start": 1337.0, "end": 1420.0, "label": "Skip ED", "kind": "credits"},
        ])
        self.assertFalse(payload["skip_pending"])

    def test_extension_subtitle_ass_metadata_for_jassub(self):
        from litejelly.ext_sdk import RemoteSubtitle, VideoSource
        from litejelly.playback import build_extension_payload

        src = VideoSource(
            url="https://cdn.example.test/master.m3u8",
            server="HD-1",
            format="hls",
            subtitles=[
                RemoteSubtitle(url="https://cdn.example.test/en.ass", label="English ASS", language="en"),
                RemoteSubtitle(url="https://cdn.example.test/ja", label="Japanese SSA", language="ja", format="ssa"),
                RemoteSubtitle(url="https://cdn.example.test/es.vtt", label="Spanish", language="es"),
            ],
        )

        class _FakeExtMgr:
            def resolve_video_sources(self, _pid, _vid):
                return {
                    "episode": {
                        "ext_id": "test_ext",
                        "item_id": "show_1",
                        "episode_id": "ep_1",
                        "title": "Episode 1",
                        "series_title": "Test Show",
                        "duration": 0.0,
                    },
                    "sources": [src.to_dict()],
                    "allowed_hosts": (),
                }

            def issue_media_token(self, **_kw):
                return "tok123"

        class _FakeStore:
            def list_ext_episode_index_for_item(self, *_a):
                return []

            def get_ext_progress(self, *_a):
                return {}

        payload = build_extension_payload(_FakeExtMgr(), 1, "ext:test_ext:ep1", {}, _FakeStore())
        subs = payload["subtitles"]
        self.assertEqual([(s["codec"], s["format"], s["is_ass"]) for s in subs], [
            ("ass", "ass", True),
            ("ssa", "ssa", True),
            ("vtt", "vtt", False),
        ])

    def test_details_cache_serves_cached_immediately_refreshes_in_background_and_supports_force_refresh(self):
        import time as _time
        from litejelly.extensions import ext_item_key

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp))
            store = ProgressStore(cfg.db_path)
            try:
                mgr = ExtensionManager(store, cfg)
                pid = store.default_profile()

                calls = {"details": 0, "episodes": 0}
                ep_count = {"n": 2}
                gate = threading.Event()
                gate.set()

                src_py = """
from litejelly.ext_sdk import AnimeSource, PageResult, RemoteAnime, RemoteEpisode

class CacheTestSource(AnimeSource):
    id = "cache_src"
    name = "Cache Test"
    lang = "en"
    version = "1.0.0"

    def popular(self, page=1, filters=None):
        return PageResult(items=[], has_next=False)

    def search(self, query, page=1, filters=None):
        return PageResult(items=[], has_next=False)

    def details(self, anime_id):
        return RemoteAnime(id=anime_id, title="Cached Show", media_type="anime")

    def episodes(self, anime_id):
        return [RemoteEpisode(id="ep1", title="Ep 1", episode_number=1.0)]

    def video_links(self, episode_id):
        return []
"""
                manifest = {
                    "id": "cache_src", "name": "Cache Test", "version": "1.0.0",
                    "lang": "en", "entry": "source.py", "class_name": "CacheTestSource",
                }
                bundle = _make_zip_bytes({
                    "manifest.json": json.dumps(manifest).encode("utf-8"),
                    "source.py": src_py.encode("utf-8"),
                })
                mgr.install_zip_bytes(bundle)

                src = mgr._get_source("cache_src")
                orig_details = src.details

                def fake_details(anime_id):
                    calls["details"] += 1
                    gate.wait(timeout=3.0)
                    return orig_details(anime_id)

                def fake_episodes(anime_id):
                    calls["episodes"] += 1
                    gate.wait(timeout=3.0)
                    return [
                        ext_sdk.RemoteEpisode(id=f"ep_{i}", title=f"Episode {i}", episode_number=float(i))
                        for i in range(1, ep_count["n"] + 1)
                    ]

                src.details = fake_details
                src.episodes = fake_episodes

                # 1. Cold open fetches live and writes SQLite cache
                first = mgr.details(pid, "cache_src", "show_1")
                self.assertFalse(first["cached"])
                self.assertFalse(first["refreshing"])
                self.assertEqual(first["total_episodes"], 2)
                self.assertEqual(calls["episodes"], 1)

                # 2. Simulate cooldown elapsed and slow upstream; cached open returns immediately
                ikey = ext_item_key("cache_src", "show_1")
                mgr._details_last_refresh[ikey] = 0.0
                ep_count["n"] = 3
                gate.clear()
                t0 = _time.monotonic()
                second = mgr.details(pid, "cache_src", "show_1")
                elapsed = _time.monotonic() - t0
                self.assertLess(elapsed, 0.5)
                self.assertTrue(second["cached"])
                self.assertTrue(second["refreshing"])
                self.assertEqual(second["total_episodes"], 2)

                # Release background worker and confirm cache updates to 3 episodes
                gate.set()
                deadline = _time.monotonic() + 3.0
                while _time.monotonic() < deadline:
                    cached = store.get_ext_details_cache(ikey)
                    if cached and cached["episode_count"] == 3:
                        break
                    _time.sleep(0.05)
                self.assertEqual(store.get_ext_details_cache(ikey)["episode_count"], 3)

                # 3. Manual refresh=True bypasses cache/cooldown immediately
                ep_count["n"] = 4
                refreshed = mgr.details(pid, "cache_src", "show_1", refresh=True)
                self.assertFalse(refreshed["cached"])
                self.assertEqual(refreshed["total_episodes"], 4)

                # 4. Uninstall clears ext_details_cache
                mgr.uninstall_extension("cache_src")
                self.assertIsNone(store.get_ext_details_cache(ikey))
            finally:
                gate.set()
                store.close()

    def test_continue_watching_advances_to_next_episode_and_reports_watched_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp), port=0, host="127.0.0.1")
            app = Application(cfg)
            server = create_server(app)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def req(method: str, path: str, body: dict | None = None, cookie: str = ""):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                headers = {"Host": f"127.0.0.1:{port}"}
                if cookie:
                    headers["Cookie"] = cookie
                raw = None
                if method == "POST":
                    headers["Origin"] = f"http://127.0.0.1:{port}"
                    headers["Content-Type"] = "application/json"
                    raw = json.dumps(body or {}).encode("utf-8")
                conn.request(method, path, body=raw, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                cookies = resp.headers.get_all("Set-Cookie") or []
                conn.close()
                return resp.status, json.loads(data or b"{}"), cookies

            try:
                st, _d, admin_cookies = req("POST", "/api/admin/setup", {"username": "admin", "password": "Password123!"})
                self.assertEqual(st, 200)
                admin_cookie = admin_cookies[0].split(";", 1)[0]

                st, _d, _c = req("POST", "/api/admin/users", {
                    "username": "alice", "display_name": "Alice", "password": "Password123!", "role": "member",
                }, cookie=admin_cookie)
                self.assertEqual(st, 200)
                st, _d, v_cookies = req("POST", "/api/auth/login", {"username": "alice", "password": "Password123!"})
                self.assertEqual(st, 200)
                alice_cookie = "; ".join(c.split(";", 1)[0] for c in v_cookies)

                zip_bytes = _make_zip_bytes({
                    "manifest.json": json.dumps(SAMPLE_EXT_MANIFEST).encode("utf-8"),
                    "source.py": SAMPLE_EXT_PY.encode("utf-8"),
                })
                st, _d, _c = req("POST", "/api/admin/extensions/install", {
                    "action": "zip_base64",
                    "zip_base64": base64.b64encode(zip_bytes).decode("ascii"),
                }, cookie=admin_cookie)
                self.assertEqual(st, 200)

                st, det, _c = req("GET", "/api/extensions/details?ext=mock_sample&item=show_1", cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertEqual(det["total_episodes"], 2)
                self.assertEqual(det["watched_count"], 0)
                ep1 = det["episodes"][0]
                ep2 = det["episodes"][1]
                ikey = det["item_key"]

                st, _d, _c = req("POST", "/api/extensions/library", {
                    "action": "add", "ext_id": "mock_sample", "item_id": "show_1",
                    "title": "Public Test Series", "media_type": "anime",
                }, cookie=alice_cookie)
                self.assertEqual(st, 200)

                alice_pid = next(u["profile_id"] for u in app.progress.list_users() if u["username"] == "alice")
                # Finish episode 1 -> show stays in Continue watching pointing to episode 2!
                app.progress.upsert_ext_progress(
                    alice_pid,
                    ext_item_key=ikey,
                    episode_id=ep1["id"],
                    video_id=ep1["video_id"],
                    position=120.0,
                    duration=120.0,
                    finished=True,
                    title=ep1["title"],
                    series_title="Public Test Series",
                    season=1,
                    episode=1.0,
                )
                st, lib, _c = req("GET", "/api/extensions/library", cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertEqual(len(lib["items"]), 1)
                self.assertEqual(lib["items"][0]["watched_count"], 1)
                self.assertEqual(lib["items"][0]["total_episodes"], 2)
                self.assertEqual(len(lib["recent"]), 1)
                self.assertEqual(lib["recent"][0]["video_id"], ep2["video_id"])
                self.assertTrue(lib["recent"][0]["is_next_up"])
                self.assertEqual(lib["recent"][0]["watched_count"], 1)
                self.assertEqual(lib["recent"][0]["total_episodes"], 2)

                # Finish final episode 2 -> removed from Continue watching, library shows 2/2
                app.progress.upsert_ext_progress(
                    alice_pid,
                    ext_item_key=ikey,
                    episode_id=ep2["id"],
                    video_id=ep2["video_id"],
                    position=120.0,
                    duration=120.0,
                    finished=True,
                    title=ep2["title"],
                    series_title="Public Test Series",
                    season=1,
                    episode=2.0,
                )
                st, lib2, _c = req("GET", "/api/extensions/library", cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertEqual(len(lib2["recent"]), 0)
                self.assertEqual(lib2["items"][0]["watched_count"], 2)
                self.assertEqual(lib2["items"][0]["total_episodes"], 2)

                # Bulk unmark and re-mark extension episodes via POST /api/progress/bulk
                st, bulk_off, _c = req("POST", "/api/progress/bulk", {
                    "items": [{"id": ep1["video_id"], "duration": 120}, {"id": ep2["video_id"], "duration": 120}],
                    "finished": False,
                }, cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertEqual(len(bulk_off["updated"]), 2)
                st, lib3, _c = req("GET", "/api/extensions/library", cookie=alice_cookie)
                self.assertEqual(lib3["items"][0]["watched_count"], 0)
                st, bulk_on, _c = req("POST", "/api/progress/bulk", {
                    "items": [{"id": ep1["video_id"], "duration": 120}, {"id": ep2["video_id"], "duration": 120}],
                    "finished": True,
                }, cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertEqual(len(bulk_on["updated"]), 2)
                st, lib4, _c = req("GET", "/api/extensions/library", cookie=alice_cookie)
                self.assertEqual(lib4["items"][0]["watched_count"], 2)

                # Legacy progress row saved under a different key ("show_1#999") must NOT
                # produce a duplicate Continue watching card for the same show/episode.
                from litejelly.extensions import ext_item_key as _ext_item_key
                app.progress.upsert_ext_progress(
                    alice_pid,
                    ext_item_key=_ext_item_key("mock_sample", "show_1#999"),
                    episode_id=ep1["id"],
                    video_id=ep1["video_id"],
                    position=120.0,
                    duration=120.0,
                    finished=True,
                    title=ep1["title"],
                    series_title="Public Test Series",
                    season=1,
                    episode=1.0,
                )
                app.progress.upsert_ext_progress(
                    alice_pid,
                    ext_item_key=ikey,
                    episode_id=ep2["id"],
                    video_id=ep2["video_id"],
                    position=40.0,
                    duration=120.0,
                    finished=False,
                    title=ep2["title"],
                    series_title="Public Test Series",
                    season=1,
                    episode=2.0,
                )
                st, lib5, _c = req("GET", "/api/extensions/library", cookie=alice_cookie)
                self.assertEqual(st, 200)
                self.assertEqual(len(lib5["recent"]), 1)
                self.assertEqual(lib5["recent"][0]["video_id"], ep2["video_id"])
                self.assertEqual(lib5["recent"][0]["position"], 40.0)
                self.assertEqual(lib5["recent"][0]["total_episodes"], 2)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                app.shutdown()

    def test_migrate_moves_library_progress_and_tracker_links_and_enriches_metadata(self):
        from litejelly.ext_routes import _enrich_extension_details
        from litejelly.extensions import ext_item_key, ext_video_id
        from litejelly.provider_parsers import SeriesInfo

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp))
            store = ProgressStore(cfg.db_path)
            try:
                mgr = ExtensionManager(store, cfg)
                pid = store.default_profile()

                src_py = """
from litejelly.ext_sdk import AnimeSource, PageResult, RemoteAnime, RemoteEpisode

class MismatchSource(AnimeSource):
    id = "src_a"
    name = "Source A"
    lang = "en"
    version = "1.0.0"

    def popular(self, page=1, filters=None):
        return PageResult(items=[], has_next=False)

    def search(self, query, page=1, filters=None):
        return PageResult(items=[], has_next=False)

    def details(self, anime_id):
        return RemoteAnime(id=anime_id, title="Frieren", media_type="anime")

    def episodes(self, anime_id):
        return [
            RemoteEpisode(id="old_ep1", title="Episode 1", episode_number=1.0),
            RemoteEpisode(id="old_ep2", title="Episode 2", episode_number=2.0),
        ]

    def video_links(self, episode_id):
        return []
"""
                manifest = {
                    "id": "src_a", "name": "Source A", "version": "1.0.0",
                    "lang": "en", "entry": "source.py", "class_name": "MismatchSource",
                }
                mgr.install_zip_bytes(_make_zip_bytes({
                    "manifest.json": json.dumps(manifest).encode("utf-8"),
                    "source.py": src_py.encode("utf-8"),
                }))

                old_key = ext_item_key("src_a", "old-slug")
                new_key = ext_item_key("src_a", "new-slug")
                det = mgr.details(pid, "src_a", "old-slug")
                store.upsert_ext_library(pid, "src_a", "old-slug", title="Frieren", status="watching", category="favs")
                store.upsert_ext_progress(
                    pid, ext_item_key=old_key, episode_id="old_ep1",
                    video_id=ext_video_id("src_a", "old_ep1"),
                    position=120.0, duration=120.0, finished=True,
                    title="Episode 1", series_title="Frieren", season=1, episode=1.0,
                )
                store.upsert_ext_progress(
                    pid, ext_item_key=old_key, episode_id="old_ep2",
                    video_id=ext_video_id("src_a", "old_ep2"),
                    position=45.0, duration=120.0, finished=False,
                    title="Episode 2", series_title="Frieren", season=1, episode=2.0,
                )
                with store._lock, store._conn:
                    store._conn.execute(
                        "INSERT INTO tracker_links (profile_id, item_key, provider, external_id, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (pid, old_key, "anilist", "154587", 1.0),
                    )

                new_eps = [
                    {"id": "new_ep1", "video_id": ext_video_id("src_a", "new_ep1"), "title": "The Journey's End", "season_number": 1, "episode_number": 1.0, "duration": 120.0},
                    {"id": "new_ep2", "video_id": ext_video_id("src_a", "new_ep2"), "title": "It Didn't Have to Be Magic", "season_number": 1, "episode_number": 2.0, "duration": 120.0},
                ]
                mig = store.migrate_ext_item(
                    pid,
                    old_ext_id="src_a", old_item_id="old-slug", old_item_key=old_key,
                    new_ext_id="src_a", new_item_id="new-slug", new_item_key=new_key,
                    new_title="Frieren", new_poster_url="https://cdn.example.test/f.jpg",
                    new_media_type="anime", new_episodes=new_eps,
                )
                self.assertEqual(mig["migrated_episodes"], 2)
                self.assertEqual(mig["tracker_links_moved"], 1)
                self.assertIsNone(store.get_ext_library_item(pid, "src_a", "old-slug"))
                saved_new = store.get_ext_library_item(pid, "src_a", "new-slug")
                self.assertIsNotNone(saved_new)
                self.assertEqual(saved_new["category"], "favs")
                self.assertEqual(store.list_ext_progress_for_item(pid, old_key), {})
                new_prog = store.list_ext_progress_for_item(pid, new_key)
                self.assertTrue(new_prog[ext_video_id("src_a", "new_ep1")]["finished"])
                self.assertEqual(new_prog[ext_video_id("src_a", "new_ep2")]["position"], 45.0)
                link_row = store._conn.execute(
                    "SELECT item_key FROM tracker_links WHERE profile_id = ? AND provider = 'anilist'", (pid,)
                ).fetchone()
                self.assertEqual(link_row["item_key"], new_key)

                # Verify metadata enrichment fills rating, description, genres, year, and episode description
                class _FakeProviders:
                    def cached_series(self, _title, anime=False):
                        if anime:
                            return SeriesInfo(
                                source="AniList", title="Frieren", summary="An elf mage journeys north.",
                                rating=9.1, year=2023, genres=["Fantasy", "Adventure"],
                                backdrop_url="https://cdn.anilist.test/banner.jpg",
                            )
                        return SeriesInfo(
                            source="TVmaze", title="Frieren",
                            episodes={"s1e1": {"title": "The Journey's End", "summary": "The party defeats the Demon King."}},
                        )

                    def has_looked_up(self, _title, anime=False):
                        return True

                class _FakeApp:
                    metadata = _FakeProviders()
                    enricher = None

                pending = _enrich_extension_details(_FakeApp(), det)
                self.assertFalse(pending)
                self.assertEqual(det["anime"]["rating"], 9.1)
                self.assertEqual(det["anime"]["description"], "An elf mage journeys north.")
                self.assertEqual(det["anime"]["year"], 2023)
                self.assertEqual(det["anime"]["genres"], ["Fantasy", "Adventure"])
                self.assertEqual(det["anime"]["meta_source"], "AniList")
                self.assertEqual(det["episodes"][0]["title"], "The Journey's End")
                self.assertEqual(det["episodes"][0]["description"], "The party defeats the Demon King.")
            finally:
                store.close()


class ExtensionHealthTests(unittest.TestCase):
    def test_health_status_transitions_and_playback_error_recording(self):
        from litejelly.config import load_config
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_text(json.dumps({"port": 0, "media_dirs": []}), encoding="utf-8")
            cfg, _ = load_config(root)
            store = ProgressStore(root / "progress.db")
            try:
                mgr = ExtensionManager(store, cfg)
                self.assertEqual(mgr.health_snapshot("demo")["status"], "unknown")
                mgr._record_health("demo", True, 120.0)
                snap = mgr.health_snapshot("demo")
                self.assertEqual(snap["status"], "ok")
                self.assertEqual(snap["avg_latency_ms"], 120.0)
                mgr.record_playback_error("demo", "srv-a", "timeout")
                self.assertEqual(mgr.health_snapshot("demo")["status"], "degraded")
                self.assertIn("srv-a", mgr.health_snapshot("demo")["last_error"])
                mgr._record_health("demo", False, 50.0, "502")
                mgr._record_health("demo", False, 50.0, "503")
                self.assertEqual(mgr.health_snapshot("demo")["status"], "down")
                # Recovery on next healthy call clears consecutive errors.
                mgr._record_health("demo", True, 80.0)
                self.assertEqual(mgr.health_snapshot("demo")["consecutive_errors"], 0)
            finally:
                store.close()


class ExtensionPlaybackDefaultsTests(unittest.TestCase):
    def test_install_seeds_schema_defaults_and_playback_uses_defaults_and_overrides(self):
        from litejelly.config import load_config
        from litejelly.playback import build_extension_payload

        ext_code = """
from litejelly.ext_sdk import AnimeSource, ExtSetting, PageResult, RemoteAnime, VideoSource

class DefaultsSource(AnimeSource):
    id = "defsrc"
    name = "Defaults Source"
    default_server = "srv_b"
    default_audio_type = "dub"
    default_quality = "720p"
    default_direct_play = "proxy"

    def settings_schema(self):
        return [
            ExtSetting(key="mirror", label="Mirror", kind="text", default="https://mirror.example.org"),
            ExtSetting(key="api_key", label="Key", kind="password", secret=True, default="should-not-seed"),
        ]

    def popular(self, page=1, filters=None):
        return PageResult(items=[RemoteAnime(id="a1", title="Show A")])

    def video_links(self, episode_id):
        return [
            VideoSource(url="https://cdn.example.net/a_sub_1080.mp4", server="Server A", server_id="srv_a", audio_type="sub", quality="1080p", direct_ok=True),
            VideoSource(url="https://cdn.example.net/b_dub_720.mp4", server="Server B", server_id="srv_b", audio_type="dub", quality="720p", direct_ok=True),
            VideoSource(url="https://cdn.example.net/a_sub_hdr.mp4", server="Server C", server_id="srv_c", audio_type="sub", quality="480p", headers={"Referer": "https://ref.example.net/"}),
        ]
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_text(json.dumps({"port": 0, "media_dirs": []}), encoding="utf-8")
            ext_dir = root / "src_pkg"
            ext_dir.mkdir()
            (ext_dir / "manifest.json").write_text(json.dumps({
                "id": "defsrc", "name": "Defaults Source", "entry": "source.py",
                "class_name": "DefaultsSource", "allowed_hosts": ["cdn.example.net", "ref.example.net"],
            }), encoding="utf-8")
            (ext_dir / "source.py").write_text(ext_code, encoding="utf-8")

            cfg, _ = load_config(root)
            store = ProgressStore(root / "progress.db")
            try:
                mgr = ExtensionManager(store, cfg)
                profile_id = store.list_profiles()[0]["id"]
                rec = mgr.install_local_dir(ext_dir, allowed_profile_ids=[profile_id])
                self.assertEqual(rec["settings"]["mirror"], "https://mirror.example.org")
                self.assertFalse(rec["secret_set"].get("api_key"))
                self.assertEqual(rec["playback_defaults"], {
                    "server_id": "srv_b", "audio_type": "dub", "quality": "720p", "direct_play": "proxy",
                })

                # Re-install must keep admin's edited mirror instead of overwriting with default.
                store.update_extension_flags("defsrc", settings={"mirror": "https://custom.example.org"})
                rec2 = mgr.install_local_dir(ext_dir, allowed_profile_ids=[profile_id])
                self.assertEqual(rec2["settings"]["mirror"], "https://custom.example.org")

                # Store episode so resolve_video_sources works.
                video_id = "ext:defsrc:ep1"
                store.upsert_ext_episode_index(
                    video_id=video_id, ext_id="defsrc", item_id="a1", episode_id="ep1",
                    title="Ep 1", series_title="Show A", episode=1.0,
                )

                # No viewer overrides -> uses extension defaults (srv_b, dub, 720p, proxy).
                p_default = build_extension_payload(mgr, profile_id, video_id, {}, store)
                self.assertTrue(p_default["url"].startswith("/media/ext/stream?tok="))
                self.assertIn("Server B", p_default["badge"])

                # Viewer override to direct play + srv_a/sub/1080p -> direct CDN URL.
                store.set_ext_stream_preferences(
                    profile_id, "defsrc",
                    server_id="srv_a", audio_type="sub", quality="1080p", direct_play="direct",
                )
                p_direct = build_extension_payload(mgr, profile_id, video_id, {}, store)
                self.assertEqual(p_direct["url"], "https://cdn.example.net/a_sub_1080.mp4")
                self.assertIn("Ext Direct", p_direct["badge"])

                # Viewer override to direct play on a source requiring custom headers -> proxies safely with note.
                store.set_ext_stream_preferences(
                    profile_id, "defsrc",
                    server_id="srv_c", audio_type="sub", quality="480p", direct_play="direct",
                )
                p_hdr = build_extension_payload(mgr, profile_id, video_id, {}, store)
                self.assertTrue(p_hdr["url"].startswith("/media/ext/stream?tok="))
                self.assertIn("Custom headers", p_hdr.get("fallback_note", ""))

                # Reset clears overrides back to extension defaults.
                store.delete_ext_stream_preferences(profile_id, "defsrc")
                self.assertEqual(store.get_ext_stream_preferences(profile_id, "defsrc"), {
                    "server_id": "", "audio_type": "", "quality": "", "direct_play": "",
                })
                p_reset = build_extension_payload(mgr, profile_id, video_id, {}, store)
                self.assertIn("Server B", p_reset["badge"])
                self.assertTrue(p_reset["url"].startswith("/media/ext/stream?tok="))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
