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

    def test_playback_payload_enriches_episode_plot_and_title_from_cache(self):
        from litejelly.ext_routes import enrich_extension_playback_payload

        tv_info = SeriesInfo(
            source="TVmaze",
            title="Black Clover",
            summary="A boy without magic aims to become Wizard King.",
            episodes={
                episode_key(2, 6): {"title": "Beyond the Limit", "summary": "Asta pushes past his limit."},
            },
        )

        class _FakeProgress:
            def get_ext_details_cache(self, _key):
                return {
                    "anime": {"title": "Black Clover Season 2", "description": "Season 2 synopsis."},
                    "episodes": [
                        {"video_id": "ext:anikoto:ep6", "season_number": 1, "episode_number": 6, "title": "Episode 6", "description": ""},
                    ],
                }

        app = types.SimpleNamespace(
            progress=_FakeProgress(),
            metadata=_FakeProviders({("Black Clover", False): tv_info}),
        )
        payload = {
            "id": "ext:anikoto:ep6",
            "item_key": "ext:anikoto:/watch/black-clover-season-2",
            "is_extension": True,
            "series_title": "Black Clover Season 2",
            "season": 1,
            "episode": 6,
            "episode_title": "Episode 6",
            "plot": "",
        }
        enrich_extension_playback_payload(app, payload)
        self.assertEqual(payload["plot"], "Asta pushes past his limit.")
        self.assertEqual(payload["episode_title"], "Beyond the Limit")
        self.assertEqual(payload["season"], 2)

    def test_details_meta_only_omits_episode_list(self):
        from litejelly.ext_routes import ExtRoutes

        sent = []

        class _FakeExt:
            def require_profile_access(self, _p, _ext):
                return {}

            def artwork_policy(self, _rec):
                return None, {}

            def details(self, _p, _ext, _item, refresh=False):
                del refresh
                return {
                    "anime": {"title": "One Piece", "rating": 8.9, "poster_url": ""},
                    "episodes": [{"id": f"ep-{i}", "title": f"Ep {i}", "description": ""} for i in range(100)],
                    "cached_at": 12345,
                    "refreshing": False,
                }

        class _FakeHandler:
            app = types.SimpleNamespace(extensions=_FakeExt(), metadata=None, enricher=None)

            def require_viewer(self):
                return True, {"id": 1}

            def resolve_profile(self, _raw, viewer=None):
                del viewer
                return 1

            def send_json(self, body):
                sent.append(body)

        ExtRoutes.details(_FakeHandler(), {"ext": ["anikoto"], "item": ["/watch/one-piece"], "meta_only": ["1"]})
        self.assertEqual(len(sent), 1)
        body = sent[0]
        self.assertTrue(body["meta_only"])
        self.assertNotIn("episodes", body)
        self.assertEqual(body["anime"]["rating"], 8.9)
        self.assertEqual(body["cached_at"], 12345)


if __name__ == "__main__":
    unittest.main()
