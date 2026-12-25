"""Regression tests for series enrichment with 'Season N' suffixes."""

from __future__ import annotations

import types
import unittest

from litejelly.ext_routes import _base_series_title_and_season, _enrich_extension_details
from litejelly.provider_parsers import SeriesInfo, episode_key


class _FakeProviders:
    def __init__(self, cache: dict[tuple[str, bool], SeriesInfo]) -> None:
        self._cache = cache
        self.looked_up: list[tuple[str, bool]] = []

    def cached_series(self, title: str, anime: bool = False) -> SeriesInfo | None:
        self.looked_up.append((title, anime))
        return self._cache.get((title, anime))

    def has_looked_up(self, title: str, anime: bool = False) -> bool:
        return (title, anime) in self._cache


class ExternalSeriesEnrichmentTests(unittest.TestCase):
    def test_base_series_title_and_season_parsing(self):
        self.assertEqual(_base_series_title_and_season("Black Clover Season 2"), ("Black Clover", 2))
        self.assertEqual(_base_series_title_and_season("Blue Lock - Season 3"), ("Blue Lock", 3))
        self.assertEqual(_base_series_title_and_season("Show S04"), ("Show", 4))
        self.assertEqual(_base_series_title_and_season("One Piece"), ("One Piece", 1))

    def test_enrich_falls_back_to_base_title_on_tvmaze_for_rating_and_episode_desc(self):
        tv_info = SeriesInfo(
            source="TVmaze",
            title="Black Clover",
            rating=8.4,
            year=2017,
            genres=["Action", "Fantasy"],
            episodes={
                episode_key(2, 1): {"title": "New Beginning", "summary": "Season 2 kicks off."},
            },
        )
        providers = _FakeProviders({("Black Clover", False): tv_info})
        app = types.SimpleNamespace(metadata=providers, enricher=None)
        payload = {
            "anime": {
                "title": "Black Clover Season 2",
                "media_type": "anime",
                "description": "The second season of Black Clover.",
                "rating": None,
                "genres": [],
                "year": None,
                "banner_url": "",
            },
            "episodes": [
                {"season_number": 1, "episode_number": 1.0, "title": "Episode 1", "description": ""},
            ],
        }
        _enrich_extension_details(app, payload)
        self.assertEqual(payload["anime"]["rating"], 8.4)
        self.assertEqual(payload["anime"]["genres"], ["Action", "Fantasy"])
        self.assertEqual(payload["anime"]["year"], 2017)
        self.assertEqual(payload["episodes"][0]["description"], "Season 2 kicks off.")
        self.assertEqual(payload["episodes"][0]["title"], "New Beginning")

    def test_application_exposes_metadata_and_enricher_attributes_used_by_ext_routes(self):
        import json
        import tempfile
        from pathlib import Path
        from litejelly.config import load_config
        from litejelly.web import Application

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            (root / "config.json").write_text(json.dumps({
                "port": 0, "host": "127.0.0.1", "media_dirs": [],
                "online_metadata": True,
            }), encoding="utf-8")
            cfg, _ = load_config(root)
            cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(cfg)
            try:
                self.assertIsNotNone(app.metadata)
                self.assertIsNotNone(app.enricher)
                self.assertFalse(hasattr(app, "providers"))
                self.assertFalse(hasattr(app, "enrich"))
            finally:
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
