"""Tests for settings validation, admin access control and the library rebuild.

Run with:  python -m unittest discover -s tests
"""

import json
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from litejelly import admin, settings
from litejelly.config import MediaDir, load_config
from litejelly.library import Library
import server

# Several tests deliberately feed in bad input; their warnings are not failures.
logging.getLogger("litejelly").setLevel(logging.CRITICAL)
logging.getLogger("litejelly.settings").setLevel(logging.CRITICAL)
logging.getLogger("litejelly.admin").setLevel(logging.CRITICAL)
logging.getLogger("litejelly.library").setLevel(logging.CRITICAL)


class _Headers:
    """Minimal stand-in for http.client.HTTPMessage."""

    def __init__(self, **values):
        self._values = {k.lower(): v for k, v in values.items()}

    def get(self, name, default=None):
        return self._values.get(name.lower().replace("_", "-"), default)


class LoopbackTests(unittest.TestCase):
    def test_ipv4_loopback(self):
        self.assertTrue(admin.is_loopback("127.0.0.1"))
        self.assertTrue(admin.is_loopback("127.1.2.3"))

    def test_ipv6_loopback(self):
        self.assertTrue(admin.is_loopback("::1"))
        self.assertTrue(admin.is_loopback("[::1]"))

    def test_mapped_ipv4_loopback(self):
        self.assertTrue(admin.is_loopback("::ffff:127.0.0.1"))

    def test_lan_addresses_are_not_loopback(self):
        for address in ("192.168.1.50", "10.0.0.2", "172.16.4.4", "8.8.8.8"):
            self.assertFalse(admin.is_loopback(address), address)

    def test_garbage_is_not_loopback(self):
        for address in ("", "localhost", "not-an-ip", "127.0.0.1.1"):
            self.assertFalse(admin.is_loopback(address), address)


class CookieTests(unittest.TestCase):
    def test_reads_the_session_cookie(self):
        headers = _Headers(Cookie="a=1; litejelly_admin=abc123; b=2")
        self.assertEqual(admin.session_token(headers), "abc123")

    def test_missing_cookie_is_empty(self):
        self.assertEqual(admin.session_token(_Headers()), "")
        self.assertEqual(admin.session_token(_Headers(Cookie="other=1")), "")

    def test_malformed_cookie_does_not_raise(self):
        self.assertEqual(admin.session_token(_Headers(Cookie="=;;;")), "")

    def test_cookie_is_http_only_and_same_site(self):
        cookie = admin.build_cookie("tok", 3600)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Max-Age=3600", cookie)

    def test_clearing_expires_immediately(self):
        self.assertIn("Max-Age=0", admin.clear_cookie())


class CsrfTests(unittest.TestCase):
    def test_same_origin_accepted(self):
        headers = _Headers(Origin="http://127.0.0.1:8000", Host="127.0.0.1:8000")
        self.assertTrue(admin.same_origin(headers, "127.0.0.1:8000"))

    def test_foreign_origin_rejected(self):
        headers = _Headers(Origin="http://evil.example", Host="127.0.0.1:8000")
        self.assertFalse(admin.same_origin(headers, "127.0.0.1:8000"))

    def test_missing_origin_needs_custom_header(self):
        self.assertFalse(admin.same_origin(_Headers(), "127.0.0.1:8000"))
        self.assertTrue(admin.same_origin(
            _Headers(**{"X-LiteJelly-Admin": "1"}), "127.0.0.1:8000"))


class SettingsValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_unknown_keys_are_ignored(self):
        clean, errors = settings.validate({"totally_made_up": 1, "server_name": "Hi"})
        self.assertEqual(clean, {"server_name": "Hi"})
        self.assertEqual(errors, [])

    def test_empty_server_name_rejected(self):
        _, errors = settings.validate({"server_name": "   "})
        self.assertTrue(errors)

    def test_overlong_server_name_rejected(self):
        _, errors = settings.validate({"server_name": "x" * 65})
        self.assertTrue(errors)

    def test_scan_interval_bounds(self):
        _, errors = settings.validate({"scan_interval": 1})
        self.assertTrue(errors)
        clean, errors = settings.validate({"scan_interval": 30})
        self.assertEqual(clean["scan_interval"], 30)
        self.assertEqual(errors, [])

    def test_non_numeric_rejected(self):
        _, errors = settings.validate({"thumbnail_workers": "many"})
        self.assertTrue(errors)

    def test_port_bounds(self):
        _, errors = settings.validate({"port": 0})
        self.assertTrue(errors)
        _, errors = settings.validate({"port": 70000})
        self.assertTrue(errors)
        clean, _ = settings.validate({"port": 8123})
        self.assertEqual(clean["port"], 8123)

    def test_media_dir_accepts_plain_string(self):
        clean, errors = settings.validate({"media_dirs": [str(self.media)]})
        self.assertEqual(errors, [])
        self.assertEqual(clean["media_dirs"][0]["content_type"], "mixed")

    def test_media_dir_content_type_whitelist(self):
        clean, errors = settings.validate({
            "media_dirs": [{"path": str(self.media), "content_type": "rootkit"}]})
        self.assertTrue(errors)
        self.assertEqual(clean["media_dirs"][0]["content_type"], "mixed")

    def test_media_dir_valid_content_type(self):
        clean, errors = settings.validate({
            "media_dirs": [{"path": str(self.media), "content_type": "anime"}]})
        self.assertEqual(errors, [])
        self.assertEqual(clean["media_dirs"][0]["content_type"], "anime")

    def test_missing_media_dir_reported(self):
        _, errors = settings.validate({"media_dirs": [str(self.root / "nope")]})
        self.assertTrue(any("Not found" in e for e in errors))

    def test_file_is_not_a_directory(self):
        target = self.root / "movie.mkv"
        target.write_text("x", encoding="utf-8")
        _, errors = settings.validate({"media_dirs": [str(target)]})
        self.assertTrue(errors)

    def test_duplicate_media_dirs_collapse(self):
        clean, _ = settings.validate({
            "media_dirs": [str(self.media), str(self.media) + "//"]})
        self.assertEqual(len(clean["media_dirs"]), 1)

    def test_empty_media_dirs_allowed(self):
        # The server now starts with no library and sends the user to /admin,
        # so clearing the list is a legitimate state rather than an error.
        clean, errors = settings.validate({"media_dirs": []})
        self.assertEqual(errors, [])
        self.assertEqual(clean["media_dirs"], [])

    def test_media_dirs_must_be_a_list(self):
        _, errors = settings.validate({"media_dirs": {"path": str(self.media)}})
        self.assertTrue(errors)

    def test_resolution_format(self):
        _, errors = settings.validate({"transcode": {"resolution": "big"}})
        self.assertTrue(errors)
        clean, errors = settings.validate({"transcode": {"resolution": "1920X1080"}})
        self.assertEqual(errors, [])
        self.assertEqual(clean["transcode"]["resolution"], "1920x1080")

    def test_preset_whitelist(self):
        _, errors = settings.validate({"transcode": {"preset": "turbo"}})
        self.assertTrue(errors)
        clean, errors = settings.validate({"transcode": {"preset": "Slow"}})
        self.assertEqual(clean["transcode"]["preset"], "slow")

    def test_crf_bounds(self):
        _, errors = settings.validate({"transcode": {"crf": 99}})
        self.assertTrue(errors)
        clean, _ = settings.validate({"transcode": {"crf": 20}})
        self.assertEqual(clean["transcode"]["crf"], 20)

    def test_ffmpeg_path_must_exist(self):
        _, errors = settings.validate({"ffmpeg_path": str(self.root / "ffmpeg.exe")})
        self.assertTrue(errors)

    def test_blank_ffmpeg_path_means_autodetect(self):
        clean, errors = settings.validate({"ffmpeg_path": "  "})
        self.assertEqual(errors, [])
        self.assertEqual(clean["ffmpeg_path"], "")

    def test_body_must_be_an_object(self):
        _, errors = settings.validate(["media_dirs"])
        self.assertTrue(errors)

    def test_admin_token_is_no_longer_a_setting(self):
        # Credentials live in their own file, never in settings.json.
        clean, _ = settings.validate({"admin_token": "anything-at-all"})
        self.assertNotIn("admin_token", clean)


class RestartRequiredTests(unittest.TestCase):
    def test_changed_port_needs_restart(self):
        self.assertEqual(settings.restart_required({"port": 8000}, {"port": 9000}), ["port"])

    def test_unchanged_port_does_not(self):
        self.assertEqual(settings.restart_required({"port": 8000}, {"port": 8000}), [])

    def test_absent_key_does_not(self):
        self.assertEqual(settings.restart_required({"port": 8000}, {}), [])

    def test_other_fields_apply_live(self):
        self.assertEqual(settings.restart_required({}, {"server_name": "New"}), [])

    def test_host_and_port_reported_together(self):
        changed = settings.restart_required(
            {"port": 8000, "host": "0.0.0.0"},
            {"port": 9000, "host": "127.0.0.1"})
        self.assertEqual(sorted(changed), ["host", "port"])

    def test_log_file_fields_require_restart(self):
        changed = settings.restart_required(
            {"log_to_file": True, "log_max_mb": 2, "log_backups": 3},
            {"log_to_file": False, "log_max_mb": 5, "log_backups": 3},
        )
        self.assertEqual(sorted(changed), ["log_max_mb", "log_to_file"])

    def test_admin_ui_separates_trackers_card_and_profile_sync(self):
        static_dir = Path(__file__).resolve().parent.parent / "static"
        admin_html = (static_dir / "admin.html").read_text(encoding="utf-8")
        admin_js = (static_dir / "admin.js").read_text(encoding="utf-8")
        self.assertIn('id="card-trackers"', admin_html)
        self.assertIn('id="card-profiles"', admin_html)
        self.assertIn("function syncProfilesCard()", admin_js)

    def test_auto_deinterlace_and_codecs_exposed_in_admin_config(self):
        from litejelly.config import Config
        clean, errors = settings.validate({
            "auto_deinterlace": True,
            "transcode": {"video_codec": "libx265", "audio_codec": "libopus"},
        })
        self.assertEqual(errors, [])
        self.assertTrue(clean["auto_deinterlace"])
        self.assertEqual(clean["transcode"]["video_codec"], "libx265")
        self.assertEqual(clean["transcode"]["audio_codec"], "libopus")
        cfg = Config(auto_deinterlace=True)
        self.assertTrue(cfg.to_admin_dict()["auto_deinterlace"])

    def test_admin_tab_order_has_general_first_and_dedicated_users_and_integrations(self):
        import re
        static_dir = Path(__file__).resolve().parent.parent / "static"
        admin_html = (static_dir / "admin.html").read_text(encoding="utf-8")
        admin_js = (static_dir / "admin.js").read_text(encoding="utf-8")
        tabs = re.findall(r'data-panel="([^"]+)"', admin_html)
        self.assertEqual(
            tabs,
            [
                "panel-general",
                "panel-users",
                "panel-library",
                "panel-integrations",
                "panel-extensions",
                "panel-playback",
                "panel-logs",
                "panel-advanced",
            ],
        )
        self.assertIn("Admin sign in", admin_html)
        self.assertIn("function syncDirtyState()", admin_js)
        self.assertIn("remembered : 'panel-general'", admin_js)


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def test_settings_live_beside_config_not_in_cache(self):
        path = settings.settings_path(self.root)
        self.assertEqual(path.parent, self.root)
        self.assertNotIn(".cache", str(path))

    def test_round_trip(self):
        settings.save_overrides(self.root, {"server_name": "Den", "port": 9001})
        self.assertEqual(settings.load_overrides(self.root),
                         {"server_name": "Den", "port": 9001})

    def test_missing_file_is_empty(self):
        self.assertEqual(settings.load_overrides(self.root), {})

    def test_corrupt_file_is_ignored(self):
        settings.settings_path(self.root).write_text("{ not json", encoding="utf-8")
        self.assertEqual(settings.load_overrides(self.root), {})

    def test_non_object_file_is_ignored(self):
        settings.settings_path(self.root).write_text("[1, 2]", encoding="utf-8")
        self.assertEqual(settings.load_overrides(self.root), {})

    def test_byte_order_mark_is_tolerated(self):
        # Notepad and PowerShell's Set-Content write a BOM; plain utf-8 chokes
        # on it and the file would be silently ignored.
        settings.settings_path(self.root).write_text(
            '{"server_name": "Den"}', encoding="utf-8-sig")
        self.assertEqual(settings.load_overrides(self.root), {"server_name": "Den"})

    def test_save_does_not_leave_temp_files(self):
        settings.save_overrides(self.root, {"server_name": "Den"})
        leftovers = [p.name for p in self.root.iterdir() if p.suffix == ".tmp"]
        self.assertEqual(leftovers, [])


class ConfigLayeringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.movies = self.root / "movies"
        self.shows = self.root / "shows"
        self.movies.mkdir()
        self.shows.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _write_config(self, data):
        (self.root / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def test_plain_string_dirs_still_work(self):
        self._write_config({"media_dirs": [str(self.movies)]})
        config, warnings = load_config(self.root)
        self.assertEqual(len(config.media_dirs), 1)
        self.assertEqual(config.media_dirs[0].content_type, "mixed")
        self.assertEqual(warnings, [])

    def test_tagged_dirs_are_parsed(self):
        self._write_config({"media_dirs": [
            {"path": str(self.movies), "content_type": "movies"},
            {"path": str(self.shows), "content_type": "shows", "label": "TV"},
        ]})
        config, _ = load_config(self.root)
        self.assertEqual([d.content_type for d in config.media_dirs], ["movies", "shows"])
        self.assertEqual(config.media_dirs[1].display_name, "TV")

    def test_unknown_content_type_falls_back_with_a_warning(self):
        self._write_config({"media_dirs": [
            {"path": str(self.movies), "content_type": "everything"}]})
        config, warnings = load_config(self.root)
        self.assertEqual(config.media_dirs[0].content_type, "mixed")
        self.assertTrue(any("everything" in w for w in warnings))

    def test_settings_override_config_file(self):
        self._write_config({"server_name": "FromConfig", "media_dirs": [str(self.movies)]})
        settings.save_overrides(self.root, {"server_name": "FromSettings"})
        config, _ = load_config(self.root)
        self.assertEqual(config.server_name, "FromSettings")

    def test_settings_override_media_dirs(self):
        self._write_config({"media_dirs": [str(self.movies)]})
        settings.save_overrides(self.root, {
            "media_dirs": [{"path": str(self.shows), "content_type": "anime"}]})
        config, _ = load_config(self.root)
        self.assertEqual(config.media_paths, [str(self.shows)])
        self.assertEqual(config.media_dirs[0].content_type, "anime")

    def test_transcode_overrides_merge_rather_than_replace(self):
        self._write_config({
            "media_dirs": [str(self.movies)],
            "transcode": {"crf": 18, "preset": "slow"},
        })
        settings.save_overrides(self.root, {"transcode": {"crf": 24}})
        config, _ = load_config(self.root)
        self.assertEqual(config.transcode.crf, 24)
        self.assertEqual(config.transcode.preset, "slow")

    def test_cli_arguments_beat_settings(self):
        class Args:
            port = 7777
            host = None
            dir = None

        self._write_config({"media_dirs": [str(self.movies)]})
        settings.save_overrides(self.root, {"server_name": "FromSettings", "port": 9001})
        config, _ = load_config(self.root, Args())
        self.assertEqual(config.port, 7777)
        self.assertEqual(config.server_name, "FromSettings")

    def test_dir_argument_says_it_replaces_saved_folders(self):
        class Args:
            port = None
            host = None
            dir = [str(self.shows)]

        settings.save_overrides(self.root, {"media_dirs": [str(self.movies)]})
        config, warnings = load_config(self.root, Args())
        self.assertEqual(config.media_paths, [str(self.shows.resolve())])
        self.assertTrue(any("--dir replaces" in warning for warning in warnings))
        self.assertEqual(settings.load_overrides(self.root)["media_dirs"], [str(self.movies)])

    def test_local_flag_forces_loopback_without_overwriting_saved_settings(self):
        self._write_config({"media_dirs": [str(self.movies)]})
        settings.save_overrides(self.root, {"host": "0.0.0.0"})
        args = server.parse_args(["--local"])
        config, _ = load_config(self.root, args)
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(settings.load_overrides(self.root)["host"], "0.0.0.0")

    def test_local_and_host_are_mutually_exclusive(self):
        import contextlib
        import io

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                server.parse_args(["--local", "--host", "0.0.0.0"])

    def test_banner_hides_network_address_in_local_mode(self):
        import contextlib
        import io
        from types import SimpleNamespace

        self._write_config({"host": "127.0.0.1", "port": 8123, "media_dirs": [str(self.movies)]})
        config, _ = load_config(self.root)
        fake_app = SimpleNamespace(
            tools=SimpleNamespace(available=True, describe=lambda _name: "ffmpeg"),
            credentials=object(),
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            server.print_banner(config, fake_app, 1)
        output = buf.getvalue()
        self.assertTrue(server.is_loopback_host(config.host))
        self.assertFalse(server.is_loopback_host("0.0.0.0"))
        self.assertIn("Local:   http://127.0.0.1:8123", output)
        self.assertIn("Network: disabled (localhost only)", output)
        self.assertNotIn("Network: http://", output)

    def test_dir_argument_on_a_first_run_is_quiet(self):
        class Args:
            port = None
            host = None
            dir = [str(self.shows)]

        _config, warnings = load_config(self.root, Args())
        self.assertEqual(warnings, [])

    def test_no_media_dirs_is_a_valid_first_run_state(self):
        # Previously this silently fell back to ~/Videos, which indexed files
        # the user never asked to share.
        self._write_config({})
        config, warnings = load_config(self.root)
        self.assertEqual(config.media_dirs, [])
        self.assertEqual(warnings, [])

    def test_duplicate_dirs_collapse(self):
        self._write_config({"media_dirs": [str(self.movies), str(self.movies)]})
        config, _ = load_config(self.root)
        self.assertEqual(len(config.media_dirs), 1)

    def test_config_with_a_byte_order_mark_still_loads(self):
        (self.root / "config.json").write_text(
            json.dumps({"server_name": "Den"}), encoding="utf-8-sig")
        config, warnings = load_config(self.root)
        self.assertEqual(config.server_name, "Den")
        self.assertEqual(warnings, [])


class VersionGuardTests(unittest.TestCase):
    def test_old_python_gets_a_plain_message(self):
        import runpy
        from unittest import mock

        server = Path(__file__).resolve().parent.parent / "server.py"
        with mock.patch.object(sys, "version_info", (3, 9, 18)):
            with self.assertRaises(SystemExit) as caught:
                runpy.run_path(str(server), run_name="version_guard_check")
        self.assertIn("needs Python 3.10", str(caught.exception.code))


class DamagedCredentialsTests(unittest.TestCase):
    def test_a_damaged_file_keeps_first_run_setup_closed(self):
        """A corrupt credentials.json used to reopen setup to anyone at the keyboard."""
        from unittest import mock
        from litejelly import auth
        from litejelly.config import Config
        from litejelly.admin_routes import AdminRoutes as Routes
        from litejelly.web import Application

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            auth.credentials_path(root).write_text("{ broken", encoding="utf-8")
            app = Application(Config(app_dir=root))
            try:
                handler = mock.Mock(app=app, client_address=("127.0.0.1", 1))
                Routes.admin_session(handler, {})
                handler.send_json.assert_called_once_with({"state": "damaged"})
                Routes.admin_setup(handler, {})
                self.assertEqual(int(handler.send_api_error.call_args.args[0]), 409)
                handler.read_json_body.assert_not_called()
            finally:
                app.shutdown()
            self.assertIn("{ broken", auth.credentials_path(root).read_text(encoding="utf-8"))


class PublicConfigTests(unittest.TestCase):
    """The library API is unauthenticated, so it must not describe the host."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "movies").mkdir()
        (self.root / "config.json").write_text(json.dumps({
            "media_dirs": [str(self.root / "movies")],
            "ffmpeg_path": "",
        }), encoding="utf-8")
        self.config, _ = load_config(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_public_dict_has_no_paths_or_secrets(self):
        public = self.config.to_public_dict()
        self.assertEqual(set(public), {"server_name", "version"})
        self.assertNotIn(str(self.root), json.dumps(public))

    def test_admin_dict_has_the_details(self):
        admin_view = self.config.to_admin_dict()
        self.assertIn("media_dirs", admin_view)
        self.assertIn("transcode", admin_view)

    def test_no_credentials_are_exposed_anywhere_in_config(self):
        blob = json.dumps(self.config.to_admin_dict())
        for field in ("password", "admin_token", "password_hash"):
            self.assertNotIn(field, blob)


class LibraryReconfigureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.first = self.root / "first"
        self.second = self.root / "second"
        self.first.mkdir()
        self.second.mkdir()
        (self.first / "Alpha.2020.1080p.mkv").write_bytes(b"x" * 32)
        (self.second / "Beta.S01E02.mkv").write_bytes(b"x" * 32)

    def tearDown(self):
        self._tmp.cleanup()

    def test_scan_tags_videos_with_the_directory_content_type(self):
        library = Library([MediaDir(str(self.first), "movies")])
        videos = library.scan()
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0].content_type, "movies")

    def test_set_media_dirs_changes_what_is_indexed(self):
        library = Library([MediaDir(str(self.first), "movies")])
        library.scan()
        self.assertEqual([v.filename for v in library.videos], ["Alpha.2020.1080p.mkv"])

        library.set_media_dirs([MediaDir(str(self.second), "shows")])
        library.scan()
        self.assertEqual([v.filename for v in library.videos], ["Beta.S01E02.mkv"])
        self.assertEqual(library.videos[0].content_type, "shows")

    def test_set_media_dirs_clears_the_signature_so_the_rescan_is_not_skipped(self):
        library = Library([MediaDir(str(self.first), "movies")])
        library.scan()
        library.set_media_dirs([MediaDir(str(self.second), "shows")])
        # Without clearing the fingerprint the second scan would short-circuit
        # and keep serving the previous directory's files.
        self.assertEqual(library._signature, {})

    def test_absolute_path_resolves_against_the_new_directory(self):
        library = Library([MediaDir(str(self.first), "movies")])
        library.scan()
        library.set_media_dirs([MediaDir(str(self.second), "shows")])
        library.scan()
        video = library.videos[0]
        self.assertEqual(library.absolute_path(video),
                         (self.second / "Beta.S01E02.mkv").resolve())

    def test_absolute_path_returns_none_for_a_stale_dir_index(self):
        library = Library([MediaDir(str(self.first)), MediaDir(str(self.second))])
        library.scan()
        stale = [v for v in library.videos if v.dir_index == 1][0]
        library.set_media_dirs([MediaDir(str(self.first))])
        self.assertIsNone(library.absolute_path(stale))

    def test_concurrent_reconfigure_does_not_raise(self):
        library = Library([MediaDir(str(self.first), "movies")])
        errors = []

        def flip(index):
            try:
                for _ in range(20):
                    target = self.first if index % 2 else self.second
                    library.set_media_dirs([MediaDir(str(target))])
                    library.scan()
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=flip, args=(i,)) for i in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

    def test_allow_viewer_identify_defaults_true_and_persists_in_settings(self):
        cfg, _ = load_config(self.root)
        self.assertTrue(cfg.allow_viewer_identify)
        self.assertTrue(cfg.to_admin_dict()["allow_viewer_identify"])

        merged = dict(cfg.to_admin_dict(), allow_viewer_identify=False)
        clean, errors = settings.validate(merged)
        self.assertEqual(errors, [])
        settings.save_overrides(self.root, clean)
        reloaded, _ = load_config(self.root)
        self.assertFalse(reloaded.allow_viewer_identify)

    def test_saving_settings_keeps_startup_flags_for_the_run(self):
        from types import SimpleNamespace
        from litejelly.admin_routes import _save_and_apply
        applied = []
        app = SimpleNamespace(
            cli_args=server.parse_args(["--local", "--port", "8765"]),
            apply_config=applied.append,
        )
        _save_and_apply(app, self.root, {}, {"server_name": "Den", "port": 8000, "host": "0.0.0.0"})
        self.assertEqual((applied[0].host, applied[0].port, applied[0].server_name),
                         ("127.0.0.1", 8765, "Den"))


class DatabaseBackupRestoreTests(unittest.TestCase):
    def test_backup_export_restore_and_validation(self):
        import base64
        import http.client
        from litejelly import auth
        from litejelly.web import Application, create_server

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_text(
                json.dumps({"port": 0, "host": "127.0.0.1", "media_dirs": []}),
                encoding="utf-8",
            )
            cfg, _ = load_config(root)
            cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(cfg)
            app.credentials = auth.Credentials(
                username="admin",
                password_hash=auth.hash_password("AdminPass123!", iterations=1000),
            )
            app.progress.save("vid1", 123.0, 600.0, False, profile=1)
            httpd = create_server(app)
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                origin = f"http://127.0.0.1:{port}"
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                # Unauthenticated rejected
                conn.request("GET", "/api/admin/backup/export")
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 401)

                # Sign in as admin
                conn.request(
                    "POST", "/api/admin/login",
                    body=json.dumps({"username": "admin", "password": "AdminPass123!"}),
                    headers={"Content-Type": "application/json", "Origin": origin},
                )
                r = conn.getresponse()
                r.read()
                cookie = (r.getheader("Set-Cookie") or "").split(";", 1)[0]

                # Seed sensitive data across users, sessions, trackers, and extension settings
                with app.progress._lock, app.progress._conn:
                    app.progress._conn.execute(
                        "INSERT INTO users "
                        "(username, display_name, profile_id, role, password_hash, created_at, updated_at) "
                        "VALUES ('alice', 'Alice', 1, 'member', 'pbkdf2_sha256$1000$aa$SUPER_SECRET_HASH', 1.0, 1.0)"
                    )
                    uid = app.progress._conn.execute(
                        "SELECT id FROM users WHERE username = 'alice'"
                    ).fetchone()[0]
                    app.progress._conn.execute(
                        "INSERT INTO user_sessions "
                        "(token_hash, user_id, profile_id, username, display_name, role, created_at, expires_at, last_seen_at) "
                        "VALUES ('SUPER_SECRET_SESSION', ?, 1, 'alice', 'Alice', 'member', 1.0, 9999999999.0, 1.0)",
                        (uid,),
                    )
                    app.progress._conn.execute(
                        "INSERT INTO tracker_accounts "
                        "(profile_id, provider, external_user_id, external_username, access_token, refresh_token, updated_at) "
                        "VALUES (1, 'anilist', '1', 'alice', 'SUPER_SECRET_TOKEN', 'SUPER_SECRET_REFRESH', 1.0)"
                    )
                    app.progress._conn.execute(
                        "INSERT INTO tracker_app_configs "
                        "(profile_id, provider, client_id, client_secret, updated_at) "
                        "VALUES (1, 'anilist', 'cid', 'SUPER_SECRET_CLIENT', 1.0)"
                    )
                    app.progress._conn.execute(
                        "INSERT INTO ext_installed "
                        "(id, name, source_dir, settings_json, installed_at, updated_at) "
                        "VALUES ('demo', 'Demo', '/tmp', ?, 1.0, 1.0)",
                        (json.dumps({"region": "us", "api_key": "SUPER_SECRET_EXT_KEY"}),),
                    )

                # Default export MUST be redacted and contain zero secret bytes (even in freelist)
                conn.request("GET", "/api/admin/backup/export", headers={"Cookie": cookie})
                r = conn.getresponse()
                redacted = r.read()
                self.assertEqual(r.status, 200)
                self.assertTrue(redacted.startswith(b"SQLite format 3\x00"))
                self.assertIn("-redacted.db", r.getheader("Content-Disposition") or "")
                for needle in (b"SUPER_SECRET_HASH", b"SUPER_SECRET_SESSION",
                               b"SUPER_SECRET_TOKEN", b"SUPER_SECRET_REFRESH",
                               b"SUPER_SECRET_CLIENT", b"SUPER_SECRET_EXT_KEY"):
                    self.assertNotIn(needle, redacted)

                # Inspect redacted DB schema contents (watch history preserved; secrets wiped)
                import sqlite3
                rpath = root / "redacted.db"
                rpath.write_bytes(redacted)
                rconn = sqlite3.connect(str(rpath))
                try:
                    self.assertEqual(rconn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0], 0)
                    self.assertEqual(rconn.execute("SELECT COUNT(*) FROM tracker_accounts").fetchone()[0], 0)
                    self.assertEqual(rconn.execute("SELECT COUNT(*) FROM tracker_app_configs").fetchone()[0], 0)
                    hashes = [row[0] for row in rconn.execute("SELECT password_hash FROM users").fetchall()]
                    self.assertTrue(hashes and all(h == "!redacted" for h in hashes))
                    ext_cfg = json.loads(rconn.execute(
                        "SELECT settings_json FROM ext_installed WHERE id = 'demo'"
                    ).fetchone()[0])
                    self.assertEqual(ext_cfg, {"region": "us"})
                    self.assertAlmostEqual(
                        rconn.execute("SELECT position FROM progress WHERE video_id = 'vid1'").fetchone()[0],
                        123.0, places=1,
                    )
                finally:
                    rconn.close()

                # Selective export (?include=trackers) keeps trackers but strips the rest
                conn.request("GET", "/api/admin/backup/export?include=trackers", headers={"Cookie": cookie})
                r = conn.getresponse()
                custom = r.read()
                self.assertEqual(r.status, 200)
                self.assertIn("-custom.db", r.getheader("Content-Disposition") or "")
                self.assertIn(b"SUPER_SECRET_TOKEN", custom)
                self.assertIn(b"SUPER_SECRET_CLIENT", custom)
                self.assertNotIn(b"SUPER_SECRET_EXT_KEY", custom)

                # Full export (?mode=full) keeps everything and live DB was never modified
                conn.request("GET", "/api/admin/backup/export?mode=full", headers={"Cookie": cookie})
                r = conn.getresponse()
                snap = r.read()
                self.assertEqual(r.status, 200)
                self.assertIn("-full.db", r.getheader("Content-Disposition") or "")
                self.assertIn(b"SUPER_SECRET_TOKEN", snap)
                self.assertIn(b"SUPER_SECRET_EXT_KEY", snap)
                with app.progress._lock:
                    self.assertEqual(
                        app.progress._conn.execute("SELECT COUNT(*) FROM tracker_accounts").fetchone()[0], 1
                    )
                    self.assertGreater(
                        app.progress._conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0], 0
                    )

                # Reject garbage payload
                conn.request(
                    "POST", "/api/admin/backup/import",
                    body=json.dumps({"data": base64.b64encode(b"not a sqlite db").decode("ascii")}),
                    headers={"Content-Type": "application/json", "Origin": origin, "Cookie": cookie},
                )
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 400)

                # Mutate live DB then restore from snapshot
                app.progress.save("vid1", 555.0, 600.0, True, profile=1)
                self.assertTrue(app.progress.get("vid1", 1)["finished"])

                conn.request(
                    "POST", "/api/admin/backup/import",
                    body=json.dumps({"data": base64.b64encode(snap).decode("ascii")}),
                    headers={"Content-Type": "application/json", "Origin": origin, "Cookie": cookie},
                )
                r = conn.getresponse()
                res_body = json.loads(r.read().decode("utf-8"))
                self.assertEqual(r.status, 200)
                self.assertTrue(res_body["ok"])
                restored = app.progress.get("vid1", 1)
                self.assertAlmostEqual(restored["position"], 123.0, places=1)
                self.assertFalse(restored["finished"])
                self.assertTrue((cfg.app_dir / "litejelly.pre-restore.db").is_file())
                conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
