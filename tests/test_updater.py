"""Unit tests for litejelly.updater and GET /api/admin/updates."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

from litejelly import updater
from litejelly.config import Config
from litejelly.web import Application, create_server


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


class UpdaterTests(unittest.TestCase):
    def test_detect_platform_and_check_dependencies(self):
        plat = updater.detect_platform()
        self.assertIsInstance(plat, str)
        deps = updater.check_dependencies(Path.cwd())
        self.assertTrue(deps["ffmpeg"]["mandatory"])
        self.assertIn("optional", deps)
        names = {p["id"] for p in deps["optional"]}
        self.assertEqual(names, {"pillow", "beautifulsoup4", "cryptography", "mutagen"})

    def test_non_git_directory_reports_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = updater.check_for_updates(Path(tmp), force=True)
            self.assertFalse(status["is_git_repo"])
            self.assertFalse(status["update_available"])
            self.assertTrue(status["error"])

    def test_update_check_and_fast_forward_apply_with_local_bare_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            work_a = root / "work_a"
            work_b = root / "work_b"
            _git(root, "init", "--bare", str(remote))
            _git(root, "clone", str(remote), str(work_a))
            _git(work_a, "config", "user.email", "test@example.com")
            _git(work_a, "config", "user.name", "Test")
            (work_a / "hello.txt").write_text("v1\n", encoding="utf-8")
            _git(work_a, "add", "hello.txt")
            _git(work_a, "commit", "-m", "initial")
            _git(work_a, "push", "-u", "origin", "HEAD")

            _git(root, "clone", str(remote), str(work_b))
            _git(work_b, "config", "user.email", "test@example.com")
            _git(work_b, "config", "user.name", "Test")

            # Initially up to date
            st0 = updater.check_for_updates(work_b, force=True)
            self.assertTrue(st0["is_git_repo"])
            self.assertFalse(st0["update_available"])
            self.assertEqual(st0["behind_count"], 0)
            self.assertEqual(st0["error"], "")

            # Push a new commit from work_a
            (work_a / "hello.txt").write_text("v2\n", encoding="utf-8")
            _git(work_a, "commit", "-am", "second release")
            _git(work_a, "push")

            # work_b sees 1 update available without touching working tree
            st1 = updater.check_for_updates(work_b, force=True)
            self.assertTrue(st1["update_available"])
            self.assertEqual(st1["behind_count"], 1)
            self.assertTrue(st1["can_auto_update"])
            self.assertIn("second release", st1["commits"][0])
            self.assertEqual((work_b / "hello.txt").read_text(encoding="utf-8"), "v1\n")

            # Dirty worktree blocks auto-update safely
            (work_b / "hello.txt").write_text("local edit\n", encoding="utf-8")
            ok_dirty, msg_dirty = updater.apply_update(work_b)
            self.assertFalse(ok_dirty)
            self.assertIn("local modifications", msg_dirty)
            (work_b / "hello.txt").write_text("v1\n", encoding="utf-8")

            # Clean fast-forward apply brings work_b up to date and stays quiet on success
            ok, msg = updater.apply_update(work_b)
            self.assertTrue(ok)
            self.assertEqual(msg, "")
            self.assertEqual((work_b / "hello.txt").read_text(encoding="utf-8"), "v2\n")
            st2 = updater.check_for_updates(work_b, force=True)
            self.assertFalse(st2["update_available"])

    def test_changelog_parsing_and_remote_version_diff(self):
        sample = """# Changelog

## 0.5.0 — 2026-12-26
- Added new feature X

## 0.4.0 — 2026-12-25
- Added feature Y
* Fixed bug Z

## 0.3.0 — 2026-12-20
- Initial release notes
"""
        entries = updater.parse_changelog(sample)
        self.assertEqual([e["version"] for e in entries], ["0.5.0", "0.4.0", "0.3.0"])
        self.assertEqual(entries[1]["notes"], ["Added feature Y", "Fixed bug Z"])

        diff = updater.changes_between(entries, "0.3.0", "0.5.0")
        self.assertEqual([e["version"] for e in diff], ["0.5.0", "0.4.0"])
        self.assertEqual(updater.changes_between(entries, "0.5.0", "0.5.0"), [])

        # End-to-end with bare remote containing litejelly/__init__.py + CHANGELOG.md
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            work_a = root / "work_a"
            work_b = root / "work_b"
            _git(root, "init", "--bare", str(remote))
            _git(root, "clone", str(remote), str(work_a))
            _git(work_a, "config", "user.email", "test@example.com")
            _git(work_a, "config", "user.name", "Test")
            (work_a / "litejelly").mkdir()
            (work_a / "litejelly" / "__init__.py").write_text('__version__ = "0.3.1"\n', encoding="utf-8")
            (work_a / "CHANGELOG.md").write_text("## 0.3.1 — 2026-12-25\n- Base\n", encoding="utf-8")
            _git(work_a, "add", ".")
            _git(work_a, "commit", "-m", "base")
            _git(work_a, "push", "-u", "origin", "HEAD")

            _git(root, "clone", str(remote), str(work_b))
            _git(work_b, "config", "user.email", "test@example.com")
            _git(work_b, "config", "user.name", "Test")

            (work_a / "litejelly" / "__init__.py").write_text('__version__ = "0.4.0"\n', encoding="utf-8")
            (work_a / "CHANGELOG.md").write_text(
                "## 0.4.0 — 2026-12-26\n- Better update sheet\n\n## 0.3.1 — 2026-12-25\n- Base\n",
                encoding="utf-8",
            )
            _git(work_a, "commit", "-am", "chore: internal commit subject")
            _git(work_a, "push")

            from unittest.mock import patch
            with patch.object(updater.litejelly, "__version__", "0.3.1"):
                st = updater.check_for_updates(work_b, force=True)
            self.assertTrue(st["update_available"])
            self.assertEqual(st["remote_version"], "0.4.0")
            self.assertEqual(len(st["changes"]), 1)
            self.assertEqual(st["changes"][0]["version"], "0.4.0")
            self.assertEqual(st["changes"][0]["notes"], ["Better update sheet"])

    def test_run_git_forces_utf8_decoding(self):
        from unittest.mock import patch
        with patch.object(updater.subprocess, "run") as run_mock:
            updater._run_git(Path("."), ["status"])
        self.assertEqual(run_mock.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(run_mock.call_args.kwargs.get("errors"), "replace")

    def test_admin_updates_endpoint_requires_admin(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp), port=0, host="127.0.0.1")
            app = Application(cfg)
            server = create_server(app)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/admin/updates")
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 401)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
