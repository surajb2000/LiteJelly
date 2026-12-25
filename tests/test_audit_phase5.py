"""Regression tests for Phase 5 audit items (T2, T3)."""

from __future__ import annotations

import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from litejelly import updater
from litejelly.ext_sdk import AnimeSource, PageResult, RemoteAnime, RemoteEpisode
from litejelly.extensions import ExtensionManager
from litejelly.store import ProgressStore


class _MutableEpisodeSource(AnimeSource):
    id = "mutsrc"
    name = "Mutable Source"
    version = "1.0.0"
    allowed_hosts = ()

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.episode_list: list[RemoteEpisode] = []

    def popular(self, page: int = 1, filters=None) -> PageResult:
        return PageResult(items=[], has_next=False)

    def search(self, query: str, page: int = 1, filters=None) -> PageResult:
        return PageResult(items=[], has_next=False)

    def details(self, anime_id: str) -> RemoteAnime:
        return RemoteAnime(id=anime_id, title="Test Show", url="https://example.invalid/show")

    def episodes(self, anime_id: str) -> list[RemoteEpisode]:
        return list(self.episode_list)

    def videos(self, episode_id: str):
        return []


class Phase5AuditTests(unittest.TestCase):
    def test_empty_refresh_preserves_cached_episodes_and_shrink_updates_count(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            store = ProgressStore(root / "progress.db")
            try:
                cfg = types.SimpleNamespace(app_dir=root, extensions_enabled=True)
                mgr = ExtensionManager(store, cfg)
                src = _MutableEpisodeSource()
                src.episode_list = [
                    RemoteEpisode(id="ep1", title="Ep 1", episode_number=1.0),
                    RemoteEpisode(id="ep2", title="Ep 2", episode_number=2.0),
                    RemoteEpisode(id="ep3", title="Ep 3", episode_number=3.0),
                ]
                store.upsert_installed_extension(
                    ext_id="mutsrc",
                    name="Mutable Source",
                    version="1.0.0",
                    entry="source.py",
                    class_name="_MutableEpisodeSource",
                    source_dir=str(root / "data" / "extensions" / "mutsrc"),
                    enabled=True,
                )
                mgr._loaded["mutsrc"] = src
                profile = store.default_profile()

                first = mgr.details(profile, "mutsrc", "show-1")
                self.assertEqual(first["total_episodes"], 3)

                # Mark episode 3 watched, then simulate a transient empty scrape.
                ep3_vid = first["episodes"][2]["video_id"]
                store.upsert_ext_progress(
                    profile,
                    ext_item_key=first["item_key"],
                    episode_id="ep3",
                    video_id=ep3_vid,
                    position=600.0,
                    duration=600.0,
                    finished=True,
                )
                src.episode_list = []
                after_empty = mgr.details(profile, "mutsrc", "show-1", refresh=True)
                self.assertEqual(after_empty["total_episodes"], 3)

                # Real shrink to 2 episodes updates total_episodes and watched_count cleanly.
                src.episode_list = [
                    RemoteEpisode(id="ep1", title="Ep 1", episode_number=1.0),
                    RemoteEpisode(id="ep2", title="Ep 2", episode_number=2.0),
                ]
                after_shrink = mgr.details(profile, "mutsrc", "show-1", refresh=True)
                self.assertEqual(after_shrink["total_episodes"], 2)
                self.assertEqual(after_shrink["watched_count"], 0)
            finally:
                store.close()

    def test_updater_reports_friendly_auth_error_on_git_fetch(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            repo = Path(tmp)
            (repo / ".git").mkdir()

            def fake_run_git(_repo, args, timeout=12.0):
                if args[:2] == ["rev-parse", "--short"]:
                    return subprocess.CompletedProcess(["git", *args], 0, "abc1234\n", "")
                if args[:3] == ["rev-parse", "--abbrev-ref", "HEAD"]:
                    return subprocess.CompletedProcess(["git", *args], 0, "main\n", "")
                if args[0] == "status":
                    return subprocess.CompletedProcess(["git", *args], 0, "", "")
                if args[:2] == ["rev-parse", "--abbrev-ref"]:
                    return subprocess.CompletedProcess(["git", *args], 0, "origin/main\n", "")
                if args[0] == "fetch":
                    return subprocess.CompletedProcess(
                        ["git", *args], 128, "",
                        "fatal: could not read Username for 'https://github.com': terminal prompts disabled\n",
                    )
                return subprocess.CompletedProcess(["git", *args], 0, "", "")

            with (
                mock.patch("litejelly.updater._git_available", return_value=True),
                mock.patch("litejelly.updater._run_git", side_effect=fake_run_git),
            ):
                status = updater.check_for_updates(repo, force=True)

            self.assertIn("credentials", status["error"].lower())
            self.assertNotIn("fatal:", status["error"].lower())


if __name__ == "__main__":
    unittest.main()
