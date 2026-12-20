"""Tests for the online metadata providers.

No test here touches the network: every response is a recorded shape captured
from the live services. What matters is that a slow, broken or absent service
degrades the library rather than breaking it.

Run with:  python -m unittest discover -s tests
"""

import json
import logging
import sys
import tempfile
import time
import unittest
import urllib.error
from io import BytesIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from litejelly.providers import (
    MetadataCache, MetadataProviders, ProviderError, RateLimitedFetcher, SeriesInfo,
    artwork_digest, check_key, download_local_artwork, episode_key,
    parse_anilist, parse_aniskip, parse_introdb, parse_omdb, parse_tmdb,
    parse_tvmaze, redact, strip_html,
)
from litejelly.provider_parsers import (
    parse_anilist_search,
    parse_tmdb_search,
    parse_tvmaze_search,
)

logging.getLogger("litejelly.providers").setLevel(logging.CRITICAL)

# Trimmed from a real api.tvmaze.com response.
TVMAZE = {
    "name": "The Mentalist",
    "premiered": "2008-09-23",
    "rating": {"average": 8.2},
    "genres": ["Drama", "Crime", "Mystery"],
    "externals": {"thetvdb": 82459, "imdb": "tt1196946"},
    "image": {"medium": "https://static.tvmaze.com/m.jpg",
              "original": "https://static.tvmaze.com/o.jpg"},
    "summary": "<p>Patrick Jane, an <b>independent</b> consultant.</p>",
    "_embedded": {"episodes": [
        {"season": 1, "number": 1, "name": "Pilot", "airdate": "2008-09-23",
         "rating": {"average": 7.9}, "summary": "<p>First case.</p>",
         "image": {"original": "https://static.tvmaze.com/e1.jpg"}},
        {"season": 1, "number": 2, "name": "Red Hair and Silver Tape",
         "airdate": "2008-09-30", "rating": {"average": None},
         "summary": None, "image": None},
    ]},
}

# Trimmed from a real graphql.anilist.co response.
ANILIST = {"data": {"Media": {
    "idMal": 269,
    "title": {"romaji": "BLEACH", "english": "Bleach"},
    "averageScore": 79,
    "description": "Ichigo Kurosaki is a <i>rather normal</i> student.",
    "coverImage": {"large": "https://s4.anilist.co/cover.png"},
}}}

# Trimmed from a real api.aniskip.com response.
ANISKIP = {"found": True, "results": [
    {"interval": {"startTime": 28.783, "endTime": 118.783}, "skipType": "op"},
    {"interval": {"startTime": 1389.96, "endTime": 1461.0}, "skipType": "ed"},
], "statusCode": 200}

# From TMDb's own documented example response.
TMDB_MOVIE = {"page": 1, "results": [{
    "id": 550,
    "title": "Fight Club",
    "original_title": "Fight Club",
    "overview": "A ticking-time-bomb insomniac and a slippery soap salesman.",
    "poster_path": "/pB8BM7pdSp6B6Ih7QZ4DrQ3PmJK.jpg",
    "backdrop_path": "/hZkgoQYus5vegHoetLkCJzb17zJ.jpg",
    "release_date": "1999-10-15",
    "vote_average": 8.433,
    "vote_count": 26279,
}]}

# OMDb's documented response shape.
OMDB = {"Title": "Fight Club", "Year": "1999", "imdbRating": "8.8",
        "imdbID": "tt0137523", "Response": "True"}

# Recorded live from api.theintrodb.org: Breaking Bad s2e1 (tt0903747).
INTRODB_TV = {
    "tmdb_id": 1396,
    "type": "tv",
    "season": 2,
    "episode": 1,
    "intro": [{"start_ms": 77000, "end_ms": 123369}],
    "credits": [{"start_ms": 2785000, "end_ms": None}],
}

# Recorded live: Fight Club (tt0137523). Note the null intro start.
INTRODB_MOVIE = {
    "tmdb_id": 550,
    "type": "movie",
    "intro": [{"start_ms": None, "end_ms": 119000}],
    "credits": [{"start_ms": 8177000, "end_ms": 8348000}],
}


class StripHtmlTests(unittest.TestCase):
    def test_tags_are_removed(self):
        self.assertEqual(strip_html("<p>Hello <b>there</b></p>"), "Hello there")

    def test_entities_are_decoded(self):
        self.assertEqual(strip_html("Tom &amp; Jerry&#39;s"), "Tom & Jerry's")

    def test_whitespace_is_collapsed(self):
        self.assertEqual(strip_html("<p>a</p>\n\n   <p>b</p>"), "a b")

    def test_empty_input(self):
        self.assertEqual(strip_html(""), "")
        self.assertEqual(strip_html(None), "")


class TvMazeParsingTests(unittest.TestCase):
    def setUp(self):
        self.info = parse_tvmaze(TVMAZE)

    def test_show_fields(self):
        self.assertEqual(self.info.source, "TVmaze")
        self.assertEqual(self.info.title, "The Mentalist")
        self.assertEqual(self.info.rating, 8.2)
        self.assertEqual(self.info.year, 2008)
        self.assertEqual(self.info.imdb_id, "tt1196946")
        self.assertEqual(self.info.genres, ["Drama", "Crime", "Mystery"])

    def test_summary_is_plain_text(self):
        self.assertNotIn("<", self.info.summary)
        self.assertIn("independent", self.info.summary)

    def test_prefers_the_original_image(self):
        self.assertTrue(self.info.poster_url.endswith("o.jpg"))

    def test_episodes_are_keyed_by_number(self):
        self.assertIn("s1e1", self.info.episodes)
        self.assertEqual(self.info.episodes["s1e1"]["title"], "Pilot")
        self.assertEqual(self.info.episodes["s1e1"]["rating"], 7.9)

    def test_missing_episode_fields_do_not_raise(self):
        second = self.info.episodes["s1e2"]
        self.assertIsNone(second["rating"])
        self.assertEqual(second["summary"], "")
        self.assertEqual(second["image"], "")

    def test_round_trips_through_the_cache_format(self):
        restored = SeriesInfo.from_dict(self.info.to_dict())
        self.assertEqual(restored.title, self.info.title)
        self.assertEqual(restored.episodes, self.info.episodes)

    def test_garbage_does_not_raise(self):
        self.assertEqual(parse_tvmaze({}).title, "")


class AniListParsingTests(unittest.TestCase):
    def test_fields(self):
        info = parse_anilist(ANILIST)
        self.assertEqual(info.source, "AniList")
        self.assertEqual(info.title, "Bleach")
        self.assertEqual(info.mal_id, 269)
        self.assertNotIn("<", info.summary)

    def test_score_is_converted_to_ten_point(self):
        # AniList scores out of 100; everything else here is out of 10.
        self.assertEqual(parse_anilist(ANILIST).rating, 7.9)

    def test_empty_response(self):
        self.assertEqual(parse_anilist({"data": {"Media": None}}).title, "")
        self.assertEqual(parse_anilist({}).title, "")


class AniSkipParsingTests(unittest.TestCase):
    def test_opening_and_ending(self):
        segments = parse_aniskip(ANISKIP, 1500)
        self.assertEqual([s["label"] for s in segments],
                         ["Skip intro", "Skip credits"])
        self.assertAlmostEqual(segments[0]["start"], 28.783)

    def test_not_found(self):
        self.assertEqual(parse_aniskip({"found": False, "results": []}), [])
        self.assertEqual(parse_aniskip({}), [])

    def test_segments_past_the_end_are_refused(self):
        # Another release can be cut differently. Clamping would turn "skip the
        # opening" into "skip to the end of the file".
        self.assertEqual(parse_aniskip(ANISKIP, 100), [])

    def test_a_small_overrun_is_tolerated(self):
        payload = {"found": True, "results": [
            {"interval": {"startTime": 1400, "endTime": 1502}, "skipType": "ed"}]}
        self.assertEqual(len(parse_aniskip(payload, 1500)), 1)

    def test_unknown_duration_keeps_the_segments(self):
        self.assertEqual(len(parse_aniskip(ANISKIP, 0)), 2)

    def test_unknown_skip_types_are_ignored(self):
        payload = {"found": True, "results": [
            {"interval": {"startTime": 0, "endTime": 60}, "skipType": "mixed-op-ed"}]}
        self.assertEqual(parse_aniskip(payload, 1500), [])

    def test_tiny_segments_are_ignored(self):
        payload = {"found": True, "results": [
            {"interval": {"startTime": 10, "endTime": 12}, "skipType": "op"}]}
        self.assertEqual(parse_aniskip(payload, 1500), [])

    def test_malformed_intervals_do_not_raise(self):
        payload = {"found": True, "results": [
            {"interval": {"startTime": "x", "endTime": 60}, "skipType": "op"},
            {"skipType": "op"},
            "nonsense",
        ]}
        self.assertEqual(parse_aniskip(payload, 1500), [])


class TmdbParsingTests(unittest.TestCase):
    def test_movie_fields(self):
        info = parse_tmdb(TMDB_MOVIE, "movie")
        self.assertEqual(info.source, "TMDb")
        self.assertEqual(info.title, "Fight Club")
        self.assertEqual(info.year, 1999)
        self.assertEqual(info.rating, 8.4)
        self.assertTrue(info.poster_url.startswith("https://image.tmdb.org/t/p/"))
        self.assertIn("insomniac", info.summary)

    def test_tv_uses_name_and_first_air_date(self):
        payload = {"results": [{"name": "Breaking Bad", "first_air_date": "2008-01-20",
                                "overview": "Chemistry.", "vote_average": 8.9,
                                "poster_path": "/x.jpg"}]}
        info = parse_tmdb(payload, "tv")
        self.assertEqual(info.title, "Breaking Bad")
        self.assertEqual(info.year, 2008)

    def test_no_results(self):
        self.assertIsNone(parse_tmdb({"results": []}, "movie"))
        self.assertIsNone(parse_tmdb({}, "movie"))

    def test_untitled_result_is_refused(self):
        self.assertIsNone(parse_tmdb({"results": [{"overview": "x"}]}, "movie"))

    def test_zero_votes_is_not_a_rating(self):
        payload = {"results": [{"title": "Unrated", "vote_average": 0}]}
        self.assertIsNone(parse_tmdb(payload, "movie").rating)

    def test_a_relative_poster_path_is_required(self):
        payload = {"results": [{"title": "X", "poster_path": "http://evil/x.jpg"}]}
        self.assertEqual(parse_tmdb(payload, "movie").poster_url, "")


class OmdbParsingTests(unittest.TestCase):
    def test_rating_and_id(self):
        rating, imdb_id = parse_omdb(OMDB)
        self.assertEqual(rating, 8.8)
        self.assertEqual(imdb_id, "tt0137523")

    def test_failed_response(self):
        self.assertEqual(parse_omdb({"Response": "False", "Error": "Movie not found!"}),
                         (None, ""))
        self.assertEqual(parse_omdb({}), (None, ""))

    def test_not_available_rating(self):
        rating, imdb_id = parse_omdb({"Response": "True", "imdbID": "tt1",
                                      "imdbRating": "N/A"})
        self.assertIsNone(rating)
        self.assertEqual(imdb_id, "tt1")

    def test_nonsense_rating_does_not_raise(self):
        self.assertEqual(parse_omdb({"Response": "True", "imdbRating": "great"})[0], None)

    def test_out_of_range_rating_is_refused(self):
        self.assertIsNone(parse_omdb({"Response": "True", "imdbRating": "88"})[0])


class SecretRedactionTests(unittest.TestCase):
    """Keys travel in the query string, and failures log the URL."""

    def test_api_key_is_hidden(self):
        self.assertNotIn("s3cret", redact(
            "https://api.themoviedb.org/3/search/movie?api_key=s3cret&query=x"))

    def test_omdb_key_is_hidden(self):
        self.assertNotIn("s3cret", redact("https://www.omdbapi.com/?apikey=s3cret&t=x"))

    def test_the_rest_of_the_url_survives(self):
        self.assertIn("query=fight", redact(
            "https://api.themoviedb.org/3/search/movie?api_key=s3cret&query=fight"))

    def test_urls_without_keys_are_untouched(self):
        url = "https://api.tvmaze.com/singlesearch/shows?q=x"
        self.assertEqual(redact(url), url)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = MetadataCache(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_round_trip(self):
        self.cache.put("tvmaze", "The Mentalist", {"title": "x"})
        self.assertEqual(self.cache.get("tvmaze", "The Mentalist"), {"title": "x"})

    def test_missing_entry(self):
        self.assertIsNone(self.cache.get("tvmaze", "Nothing"))

    def test_keys_are_case_insensitive(self):
        self.cache.put("tvmaze", "The Mentalist", {"title": "x"})
        self.assertIsNotNone(self.cache.get("tvmaze", "the mentalist"))

    def test_a_miss_is_remembered(self):
        # Otherwise every scan re-asks for a show that does not exist.
        self.cache.put("tvmaze", "Unknown Show", None, miss=True)
        self.assertEqual(self.cache.get("tvmaze", "Unknown Show"), {})

    def test_namespaces_do_not_collide(self):
        self.cache.put("tvmaze", "Bleach", {"source": "tv"})
        self.cache.put("anilist", "Bleach", {"source": "anilist"})
        self.assertEqual(self.cache.get("tvmaze", "Bleach")["source"], "tv")
        self.assertEqual(self.cache.get("anilist", "Bleach")["source"], "anilist")

    def test_a_record_from_an_older_shape_is_refetched(self):
        """A field added after a record was written must not be invisible.

        Without this, adding backdrop_url meant existing servers kept serving
        month-old records that could not contain it, which looks exactly like
        a broken download.
        """
        self.cache.put("tvmaze", "Breaking Bad", {"title": "Breaking Bad"})
        path = next(Path(self._tmp.name).rglob("*.json"))
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["version"]
        path.write_text(json.dumps(payload), encoding="utf-8")

        self.assertIsNone(self.cache.get("tvmaze", "Breaking Bad"))

    def test_a_record_from_a_future_shape_is_also_refetched(self):
        self.cache.put("tvmaze", "Breaking Bad", {"title": "Breaking Bad"})
        path = next(Path(self._tmp.name).rglob("*.json"))
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["version"] = 999
        path.write_text(json.dumps(payload), encoding="utf-8")

        self.assertIsNone(self.cache.get("tvmaze", "Breaking Bad"))

    def test_a_current_record_still_hits(self):
        self.cache.put("tvmaze", "Breaking Bad", {"title": "Breaking Bad"})
        self.assertIsNotNone(self.cache.get("tvmaze", "Breaking Bad"))

    def test_corrupt_entry_is_ignored(self):
        self.cache.put("tvmaze", "X", {"a": 1})
        for path in Path(self._tmp.name).rglob("*.json"):
            path.write_text("{ broken", encoding="utf-8")
        self.assertIsNone(self.cache.get("tvmaze", "X"))

    def test_stale_entry_is_ignored(self):
        path = Path(self._tmp.name) / "tvmaze"
        path.mkdir(parents=True, exist_ok=True)
        self.cache.put("tvmaze", "X", {"a": 1})
        for entry in path.glob("*.json"):
            payload = json.loads(entry.read_text(encoding="utf-8"))
            payload["fetched_at"] = time.time() - 400 * 24 * 3600
            entry.write_text(json.dumps(payload), encoding="utf-8")
        self.assertIsNone(self.cache.get("tvmaze", "X"))

    def test_clear_removes_everything(self):
        self.cache.put("tvmaze", "X", {"a": 1})
        self.assertGreaterEqual(self.cache.clear(), 1)
        self.assertIsNone(self.cache.get("tvmaze", "X"))

    def test_count_reports_stored_records(self):
        self.assertEqual(self.cache.count(), 0)
        self.cache.put("tvmaze", "X", {"a": 1})
        self.cache.put("anilist", "Y", {"a": 2})
        self.assertEqual(self.cache.count(), 2)

    def test_forget_removes_only_that_key(self):
        self.cache.put("tvmaze", "Keep", {"a": 1})
        self.cache.put("tvmaze", "Drop", {"a": 2})
        self.assertEqual(self.cache.forget("tvmaze", "Drop"), 1)
        self.assertIsNone(self.cache.get("tvmaze", "Drop"))
        self.assertIsNotNone(self.cache.get("tvmaze", "Keep"))

    def test_forgetting_an_absent_key_is_not_an_error(self):
        self.assertEqual(self.cache.forget("tvmaze", "Never stored"), 0)

    def test_forget_matching_reads_the_stored_key(self):
        # File names are digests, so every episode of one show can only be
        # found by reading the key back out of each record.
        for episode in (1, 2, 3):
            self.cache.put("aniskip", f"1535-{episode}", {"n": episode})
        self.cache.put("aniskip", "999-1", {"other": True})

        removed = self.cache.forget_matching("aniskip", lambda key: key.startswith("1535-"))
        self.assertEqual(removed, 3)
        self.assertIsNone(self.cache.get("aniskip", "1535-2"))
        self.assertIsNotNone(self.cache.get("aniskip", "999-1"))

    def test_forget_matching_survives_a_corrupt_record(self):
        self.cache.put("aniskip", "1535-1", {"n": 1})
        broken = Path(self._tmp.name) / "aniskip" / "broken.json"
        broken.write_text("{ not json", encoding="utf-8")
        self.assertEqual(
            self.cache.forget_matching("aniskip", lambda key: key.startswith("1535-")), 1)
        self.assertTrue(broken.exists())


class _FakeFetcher:
    """Stands in for the network, and records what would have been called."""

    def __init__(self, responses=None, raise_on_call=False):
        self.responses = responses or {}
        self.calls = []
        self.raise_on_call = raise_on_call

    def _match(self, url):
        for fragment, payload in self.responses.items():
            if fragment in url:
                return payload
        return None

    def fetch_json(self, url, data=None, content_type="", strict=False):
        if self.raise_on_call:
            raise AssertionError("the network must not be used here")
        self.calls.append(url)
        payload = self._match(url)
        if isinstance(payload, Exception):
            raise payload
        return payload

    def fetch(self, url, data=None, content_type="", strict=False):
        if self.raise_on_call:
            raise AssertionError("the network must not be used here")
        self.calls.append(url)
        payload = self._match(url)
        return b"image-bytes" if payload is None else json.dumps(payload).encode()


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _providers(self, responses=None, **kwargs):
        return MetadataProviders(self.root, _FakeFetcher(responses, **kwargs))

    def test_series_lookup_and_cache(self):
        providers = self._providers({"singlesearch": TVMAZE})
        info = providers.series("The Mentalist")
        self.assertEqual(info.title, "The Mentalist")
        self.assertEqual(len(providers.fetcher.calls), 1)

        # Second call must be served from disk.
        again = providers.series("The Mentalist")
        self.assertEqual(again.title, "The Mentalist")
        self.assertEqual(len(providers.fetcher.calls), 1)

    def test_anime_uses_anilist(self):
        providers = self._providers({"graphql": ANILIST})
        info = providers.series("Bleach", anime=True)
        self.assertEqual(info.mal_id, 269)
        self.assertIn("graphql", providers.fetcher.calls[0])

    def test_forgetting_a_show_takes_its_skip_times_with_it(self):
        # A show matched to the wrong title carries wrong opening times too,
        # and those are keyed by an id that only the series record holds.
        providers = self._providers({"graphql": ANILIST})
        providers.series("Bleach", anime=True)
        mal_id = providers.cached_series("Bleach", anime=True).mal_id
        for episode in (1, 2):
            providers.cache.put("aniskip", f"{mal_id}-{episode}", {"n": episode})
        providers.cache.put("aniskip", "4242-1", {"other": True})

        removed = providers.forget_series("Bleach", anime=True)

        self.assertGreaterEqual(removed, 3)
        self.assertIsNone(providers.cached_series("Bleach", anime=True))
        self.assertFalse(providers.has_looked_up_skip(mal_id, 1))
        self.assertIsNotNone(providers.cache.get("aniskip", "4242-1"))

    def test_forgetting_a_show_leaves_the_others_alone(self):
        providers = self._providers({"singlesearch": TVMAZE})
        providers.series("The Mentalist")
        providers.cache.put("tvmaze", "Another Show", {"title": "Another Show"})

        providers.forget_series("The Mentalist")

        self.assertIsNone(providers.cached_series("The Mentalist"))
        self.assertIsNotNone(providers.cache.get("tvmaze", "Another Show"))

    def test_forgetting_an_unknown_show_is_harmless(self):
        providers = self._providers()
        self.assertEqual(providers.forget_series("Never Watched"), 0)
        self.assertEqual(providers.forget_series("   "), 0)

    def test_a_miss_is_not_retried(self):
        providers = self._providers({})
        self.assertIsNone(providers.series("Nothing At All"))
        self.assertIsNone(providers.series("Nothing At All"))
        self.assertEqual(len(providers.fetcher.calls), 1)

    def test_cached_series_never_calls_out(self):
        # Scanning uses this, so it must be incapable of blocking.
        providers = self._providers({"singlesearch": TVMAZE})
        providers.series("The Mentalist")
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertEqual(offline.cached_series("The Mentalist").title, "The Mentalist")

    def test_cached_series_is_none_when_unknown(self):
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertIsNone(offline.cached_series("Never Heard Of It"))

    def test_has_looked_up_reports_a_remembered_miss(self):
        providers = self._providers({})
        self.assertFalse(providers.has_looked_up("Nothing"))
        providers.series("Nothing")
        self.assertTrue(providers.has_looked_up("Nothing"))

    def test_skip_times_are_cached(self):
        providers = self._providers({"skip-times": ANISKIP})
        first = providers.skip_times(269, 1, 1500)
        self.assertEqual(len(first), 2)
        providers.skip_times(269, 1, 1500)
        self.assertEqual(len(providers.fetcher.calls), 1)

    def test_cached_skip_times_never_calls_out(self):
        providers = self._providers({"skip-times": ANISKIP})
        providers.skip_times(269, 1, 1500)
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertEqual(len(offline.cached_skip_times(269, 1, 1500)), 2)

    def test_cached_skip_times_empty_when_unknown(self):
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertEqual(offline.cached_skip_times(1, 1), [])

    def test_empty_titles_are_not_looked_up(self):
        providers = self._providers({}, raise_on_call=True)
        self.assertIsNone(providers.series("   "))

    def test_artwork_is_downloaded_once(self):
        providers = self._providers({})
        path = providers.artwork("https://static.tvmaze.com/o.jpg")
        self.assertIsNotNone(path)
        self.assertTrue(path.is_file())
        calls = len(providers.fetcher.calls)
        providers.artwork("https://static.tvmaze.com/o.jpg")
        self.assertEqual(len(providers.fetcher.calls), calls)

    def test_artwork_must_be_https(self):
        providers = self._providers({}, raise_on_call=True)
        self.assertIsNone(providers.artwork("http://example.com/x.jpg"))
        self.assertIsNone(providers.artwork("file:///etc/passwd"))
        self.assertIsNone(providers.artwork(""))

    def test_artwork_path_does_not_download(self):
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertIsNone(offline.artwork_path("https://static.tvmaze.com/o.jpg"))

    def test_episode_key(self):
        self.assertEqual(episode_key(1, 2), "s1e2")
        self.assertEqual(episode_key(None, None), "s0e0")


class KeyedProviderTests(unittest.TestCase):
    """TMDb and OMDb need a key, so they must stay inert without one."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_films_are_skipped_without_a_tmdb_key(self):
        providers = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertIsNone(providers.movie("Fight Club", 1999))

    def test_film_lookup_with_a_key(self):
        fetcher = _FakeFetcher({"search/movie": TMDB_MOVIE})
        providers = MetadataProviders(self.root, fetcher, tmdb_key="k")
        info = providers.movie("Fight Club", 1999)
        self.assertEqual(info.title, "Fight Club")
        self.assertEqual(info.source, "TMDb")

    def test_film_lookup_is_cached(self):
        fetcher = _FakeFetcher({
            "search/movie": TMDB_MOVIE,
            "movie/550": {
                "id": 550,
                "runtime": 139,
                "imdb_id": "tt0137523",
                "genres": [{"id": 18, "name": "Drama"}],
                "credits": {
                    "cast": [
                        {"name": "Brad Pitt", "character": "Tyler Durden", "profile_path": "/brad.jpg"},
                        {"name": "Edward Norton", "character": "The Narrator", "profile_path": "/ed.jpg"},
                    ]
                },
            },
        })
        providers = MetadataProviders(self.root, fetcher, tmdb_key="k")
        info = providers.movie("Fight Club", 1999)
        self.assertEqual(info.runtime, 139)
        self.assertEqual(info.imdb_id, "tt0137523")
        self.assertEqual(info.genres, ["Drama"])
        self.assertEqual(len(info.cast), 2)
        self.assertEqual(info.cast[0]["name"], "Brad Pitt")
        after_first = len(fetcher.calls)
        providers.movie("Fight Club", 1999)
        self.assertEqual(len(fetcher.calls), after_first)

    def test_cached_movie_never_calls_out(self):
        fetcher = _FakeFetcher({"search/movie": TMDB_MOVIE})
        MetadataProviders(self.root, fetcher, tmdb_key="k").movie("Fight Club", 1999)
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertEqual(offline.cached_movie("Fight Club", 1999).title, "Fight Club")

    def test_tmdb_backs_up_tvmaze_for_shows(self):
        # TVmaze misses; TMDb answers because a key is present.
        fetcher = _FakeFetcher({"search/tv": {"results": [
            {"name": "Obscure Show", "first_air_date": "2020-01-01",
             "vote_average": 7.0, "overview": "x"}]}})
        providers = MetadataProviders(self.root, fetcher, tmdb_key="k")
        info = providers.series("Obscure Show")
        self.assertEqual(info.source, "TMDb")

    def test_imdb_rating_is_added_when_omdb_has_a_key(self):
        fetcher = _FakeFetcher({"singlesearch": TVMAZE, "omdbapi": OMDB})
        providers = MetadataProviders(self.root, fetcher, omdb_key="k")
        info = providers.series("The Mentalist")
        self.assertEqual(info.imdb_rating, 8.8)
        self.assertEqual(info.rating, 8.2, "the source's own rating is kept too")

    def test_no_omdb_key_means_no_imdb_rating(self):
        fetcher = _FakeFetcher({"singlesearch": TVMAZE})
        providers = MetadataProviders(self.root, fetcher)
        self.assertIsNone(providers.series("The Mentalist").imdb_rating)

    def test_imdb_rating_survives_the_cache(self):
        fetcher = _FakeFetcher({"singlesearch": TVMAZE, "omdbapi": OMDB})
        MetadataProviders(self.root, fetcher, omdb_key="k").series("The Mentalist")
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertEqual(offline.cached_series("The Mentalist").imdb_rating, 8.8)

    def test_the_key_is_sent_but_not_in_the_cache_key(self):
        fetcher = _FakeFetcher({"search/movie": TMDB_MOVIE})
        providers = MetadataProviders(self.root, fetcher, tmdb_key="s3cret")
        providers.movie("Fight Club", 1999)
        self.assertIn("api_key=s3cret", fetcher.calls[0])
        for path in self.root.rglob("*.json"):
            self.assertNotIn("s3cret", path.read_text(encoding="utf-8"))

    def test_a_refused_key_is_not_remembered_as_no_match(self):
        """A mistyped key used to cache every film as unknown for three days."""
        refused = ProviderError("Invalid API key", rejected=True)
        fetcher = _FakeFetcher({"search/movie": refused})
        providers = MetadataProviders(self.root, fetcher, tmdb_key="wrong")
        self.assertIsNone(providers.movie("Fight Club", 1999))
        self.assertFalse(providers.has_looked_up_movie("Fight Club", 1999))
        self.assertIsNone(providers.movie("Inception", 2010))
        self.assertEqual(len(fetcher.calls), 1, "a refused key must not be sent again")

    def test_an_unreachable_provider_is_asked_again_later(self):
        unreachable = ProviderError("Could not reach the service: reset")
        fetcher = _FakeFetcher({"search/movie": unreachable})
        providers = MetadataProviders(self.root, fetcher, tmdb_key="k")
        self.assertIsNone(providers.movie("Fight Club", 1999))
        self.assertFalse(providers.has_looked_up_movie("Fight Club", 1999))
        providers.movie("Fight Club", 1999)
        self.assertEqual(len(fetcher.calls), 2)

    def test_a_refused_tmdb_does_not_cache_a_show_as_unknown(self):
        refused = ProviderError("Invalid API key", rejected=True)
        fetcher = _FakeFetcher({"search/tv": refused})
        providers = MetadataProviders(self.root, fetcher, tmdb_key="wrong")
        self.assertIsNone(providers.series("Obscure Show"))
        self.assertFalse(providers.has_looked_up("Obscure Show"))

    def test_a_refused_omdb_key_keeps_the_rest_of_the_show(self):
        refused = ProviderError("Invalid API key!", rejected=True)
        fetcher = _FakeFetcher({"singlesearch": TVMAZE, "omdbapi": refused})
        info = MetadataProviders(self.root, fetcher, omdb_key="wrong").series("The Mentalist")
        self.assertEqual(info.title, "The Mentalist")
        self.assertIsNone(info.imdb_rating)


class StrictFetchTests(unittest.TestCase):
    """Strict fetches separate a refused key and a dead network from 'no match'."""

    def _fail_with(self, error):
        fetcher = RateLimitedFetcher(interval=0)
        with mock.patch("litejelly.providers.open_remote", side_effect=error):
            with self.assertRaises(ProviderError) as caught:
                fetcher.fetch("https://api.themoviedb.org/3/configuration", strict=True)
        return caught.exception

    def _http(self, code, body):
        return urllib.error.HTTPError("u", code, "x", {}, BytesIO(body))

    def test_a_refused_key_carries_the_providers_message(self):
        error = self._fail_with(self._http(401, b'{"status_code":7,"status_message":'
                                                b'"Invalid API key: You must be granted a valid key."}'))
        self.assertTrue(error.rejected)
        self.assertIn("Invalid API key", str(error))

    def test_omdb_measured_reply_to_a_wrong_key(self):
        """Measured 2026-10-01: OMDb answers 401 {"Error":"Invalid API key!"}."""
        error = self._fail_with(self._http(401, b'{"Response":"False","Error":"Invalid API key!"}'))
        self.assertTrue(error.rejected)
        self.assertEqual(str(error), "Invalid API key!")

    def test_a_spent_quota_is_not_a_refused_key(self):
        error = self._fail_with(self._http(401, b'{"Response":"False","Error":"Request limit reached!"}'))
        self.assertFalse(error.rejected)

    def test_a_reset_connection_is_unreachable_not_refused(self):
        """Measured 2026-10-01: TMDb reset the connection from this network."""
        error = self._fail_with(urllib.error.URLError(ConnectionResetError(10054, "reset")))
        self.assertFalse(error.rejected)
        self.assertIn("Could not reach", str(error))

    def test_lenient_fetch_still_returns_none(self):
        fetcher = RateLimitedFetcher(interval=0)
        with mock.patch("litejelly.providers.open_remote", side_effect=self._http(401, b"{}")):
            self.assertIsNone(fetcher.fetch("https://api.tvmaze.com/x"))


class CheckKeyTests(unittest.TestCase):
    def test_a_working_tmdb_key_is_ready(self):
        fetcher = _FakeFetcher({"configuration": {"images": {}}})
        self.assertEqual(check_key("tmdb", "good", fetcher)["state"], "valid")
        self.assertIn("api_key=good", fetcher.calls[0])

    def test_a_refused_key_is_rejected_with_the_reason(self):
        fetcher = _FakeFetcher({"configuration": ProviderError("Invalid API key", rejected=True)})
        result = check_key("tmdb", "bad", fetcher)
        self.assertEqual((result["ok"], result["state"]), (False, "rejected"))
        self.assertIn("Invalid API key", result["detail"])

    def test_an_unreachable_provider_is_not_called_a_bad_key(self):
        fetcher = _FakeFetcher({"configuration": ProviderError("Could not reach the service")})
        self.assertEqual(check_key("tmdb", "k", fetcher)["state"], "failed")

    def test_omdb_refusal_inside_a_200_reply(self):
        fetcher = _FakeFetcher({"omdbapi": {"Response": "False", "Error": "Invalid API key!"}})
        self.assertEqual(check_key("omdb", "bad", fetcher)["state"], "rejected")

    def test_a_working_omdb_key_is_ready(self):
        fetcher = _FakeFetcher({"omdbapi": OMDB})
        self.assertTrue(check_key("omdb", "good", fetcher)["ok"])

    def test_no_answer_is_not_ready(self):
        self.assertEqual(check_key("tmdb", "k", _FakeFetcher({}))["state"], "failed")

    def test_only_known_providers_are_checked(self):
        with self.assertRaises(ValueError):
            check_key("elsewhere", "k", _FakeFetcher({}))


class IntroDbParsingTests(unittest.TestCase):
    """Fixtures recorded from live api.theintrodb.org responses."""

    def test_breaking_bad_episode(self):
        segments = parse_introdb(INTRODB_TV, duration=2820.0)
        self.assertEqual([s["kind"] for s in segments], ["intro", "credits"])
        intro = segments[0]
        self.assertAlmostEqual(intro["start"], 77.0)
        self.assertAlmostEqual(intro["end"], 123.369)
        self.assertEqual(intro["label"], "Skip intro")

    def test_null_end_means_the_end_of_the_file(self):
        credits = parse_introdb(INTRODB_TV, duration=2820.0)[1]
        self.assertAlmostEqual(credits["start"], 2785.0)
        self.assertAlmostEqual(credits["end"], 2820.0)

    def test_null_end_is_unusable_without_a_duration(self):
        # Nothing to resolve "to the end" against, so it must not be guessed.
        segments = parse_introdb(INTRODB_TV, duration=0.0)
        self.assertEqual([s["kind"] for s in segments], ["intro"])

    def test_null_start_means_the_beginning(self):
        segments = parse_introdb(INTRODB_MOVIE, duration=8400.0)
        self.assertAlmostEqual(segments[0]["start"], 0.0)
        self.assertAlmostEqual(segments[0]["end"], 119.0)

    def test_movie_credits_with_both_ends(self):
        credits = parse_introdb(INTRODB_MOVIE, duration=8400.0)[1]
        self.assertAlmostEqual(credits["start"], 8177.0)
        self.assertAlmostEqual(credits["end"], 8348.0)

    def test_absent_segment_types_are_simply_missing(self):
        payload = {"credits": [{"start_ms": 2666000, "end_ms": None}]}
        segments = parse_introdb(payload, duration=2700.0)
        self.assertEqual([s["kind"] for s in segments], ["credits"])

    def test_empty_and_junk_payloads(self):
        self.assertEqual(parse_introdb({}, 100.0), [])
        self.assertEqual(parse_introdb(None, 100.0), [])
        self.assertEqual(parse_introdb({"intro": "nonsense"}, 100.0), [])
        self.assertEqual(parse_introdb({"intro": [None, 7]}, 100.0), [])

    def test_segments_shorter_than_five_seconds_are_dropped(self):
        payload = {"intro": [{"start_ms": 1000, "end_ms": 4000}]}
        self.assertEqual(parse_introdb(payload, 600.0), [])

    def test_times_past_the_end_mean_a_different_cut(self):
        # Clamping would turn "skip the intro" into "skip the episode".
        payload = {"intro": [{"start_ms": 700000, "end_ms": 760000}]}
        self.assertEqual(parse_introdb(payload, 600.0), [])

    def test_an_end_just_past_the_file_is_tolerated(self):
        payload = {"intro": [{"start_ms": 500000, "end_ms": 602000}]}
        segment = parse_introdb(payload, 600.0)[0]
        self.assertAlmostEqual(segment["end"], 600.0)

    def test_reversed_times_are_dropped(self):
        payload = {"intro": [{"start_ms": 90000, "end_ms": 10000}]}
        self.assertEqual(parse_introdb(payload, 600.0), [])

    def test_unparsable_times_are_dropped(self):
        payload = {"intro": [{"start_ms": "soon", "end_ms": 90000}]}
        self.assertEqual(parse_introdb(payload, 600.0), [])

    def test_segments_come_back_in_playback_order(self):
        payload = {
            "credits": [{"start_ms": 500000, "end_ms": 560000}],
            "intro": [{"start_ms": 10000, "end_ms": 70000}],
            "recap": [{"start_ms": 80000, "end_ms": 140000}],
        }
        order = [s["kind"] for s in parse_introdb(payload, 600.0)]
        self.assertEqual(order, ["intro", "recap", "credits"])

    def test_every_segment_carries_a_kind_and_a_label(self):
        for segment in parse_introdb(INTRODB_MOVIE, 8400.0):
            self.assertIn(segment["kind"], ("intro", "recap", "credits", "preview"))
            self.assertTrue(segment["label"].startswith("Skip "))


class IntroDbLookupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_episode_lookup(self):
        fetcher = _FakeFetcher({"theintrodb": INTRODB_TV})
        providers = MetadataProviders(self.root, fetcher)
        segments = providers.intro_times("tt0903747", 2, 1, 2820.0)
        self.assertEqual(len(segments), 2)
        self.assertIn("imdb_id=tt0903747", fetcher.calls[0])
        self.assertIn("season=2", fetcher.calls[0])
        self.assertIn("episode=1", fetcher.calls[0])

    def test_duration_is_sent_to_identify_the_release(self):
        fetcher = _FakeFetcher({"theintrodb": INTRODB_TV})
        MetadataProviders(self.root, fetcher).intro_times("tt0903747", 2, 1, 2820.0)
        self.assertIn("duration_ms=2820000", fetcher.calls[0])

    def test_film_lookup_sends_no_episode(self):
        fetcher = _FakeFetcher({"theintrodb": INTRODB_MOVIE})
        providers = MetadataProviders(self.root, fetcher)
        self.assertEqual(len(providers.intro_times("tt0137523", None, None, 8400.0)), 2)
        self.assertNotIn("season=", fetcher.calls[0])

    def test_the_answer_is_cached(self):
        fetcher = _FakeFetcher({"theintrodb": INTRODB_TV})
        providers = MetadataProviders(self.root, fetcher)
        providers.intro_times("tt0903747", 2, 1, 2820.0)
        providers.intro_times("tt0903747", 2, 1, 2820.0)
        self.assertEqual(len(fetcher.calls), 1)

    def test_cached_answer_needs_no_network(self):
        MetadataProviders(self.root, _FakeFetcher({"theintrodb": INTRODB_TV})) \
            .intro_times("tt0903747", 2, 1, 2820.0)
        offline = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertEqual(len(offline.cached_intro_times("tt0903747", 2, 1, 2820.0)), 2)

    def test_a_miss_is_remembered_so_it_is_not_re_asked(self):
        fetcher = _FakeFetcher({"theintrodb": {}})
        providers = MetadataProviders(self.root, fetcher)
        self.assertEqual(providers.intro_times("tt0903747", 9, 9, 2820.0), [])
        self.assertTrue(providers.has_looked_up_intro("tt0903747", 9, 9))
        providers.intro_times("tt0903747", 9, 9, 2820.0)
        self.assertEqual(len(fetcher.calls), 1)

    def test_unasked_episodes_are_not_marked_as_looked_up(self):
        providers = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        self.assertFalse(providers.has_looked_up_intro("tt0903747", 1, 1))

    def test_episodes_are_cached_separately(self):
        fetcher = _FakeFetcher({"theintrodb": INTRODB_TV})
        providers = MetadataProviders(self.root, fetcher)
        providers.intro_times("tt0903747", 2, 1, 2820.0)
        providers.intro_times("tt0903747", 2, 2, 2820.0)
        self.assertEqual(len(fetcher.calls), 2)

    def test_a_bad_imdb_id_never_reaches_the_network(self):
        providers = MetadataProviders(self.root, _FakeFetcher(raise_on_call=True))
        for bad in ("", "550", "tt", "nope", "tt12", "'; DROP TABLE --"):
            self.assertEqual(providers.intro_times(bad, 1, 1, 100.0), [], bad)
            self.assertEqual(providers.cached_intro_times(bad, 1, 1), [], bad)

    def test_uppercase_imdb_ids_are_accepted(self):
        fetcher = _FakeFetcher({"theintrodb": INTRODB_MOVIE})
        providers = MetadataProviders(self.root, fetcher)
        self.assertTrue(providers.intro_times("TT0137523", None, None, 8400.0))


if __name__ == "__main__":
    unittest.main()


class ArtworkPruneTests(unittest.TestCase):
    """Pruning deletes files, so the guards matter more than the happy path."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.providers = MetadataProviders(self.root)
        self.providers.artwork_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _image(self, url):
        path = self.providers.artwork_dir / f"{artwork_digest(url)}.jpg"
        path.write_bytes(b"x")
        return path

    def _record(self, data):
        self.providers.cache.put("tvmaze", "show", data)

    def test_keeps_referenced_and_removes_orphans(self):
        kept = self._image("https://example.test/poster.jpg")
        orphan = self._image("https://example.test/gone.jpg")
        self._record({"poster_url": "https://example.test/poster.jpg"})

        self.assertEqual(self.providers.prune_artwork(), 1)
        self.assertTrue(kept.exists())
        self.assertFalse(orphan.exists())

    def test_finds_urls_nested_in_lists(self):
        """Cast portraits live several levels down; a field-by-field sweep
        would have missed them and deleted every face."""
        face = self._image("https://example.test/actor.jpg")
        self._record({"cast": [{"name": "A", "image": "https://example.test/actor.jpg"}]})

        self.assertEqual(self.providers.prune_artwork(), 0)
        self.assertTrue(face.exists())

    def test_does_nothing_when_metadata_was_never_written(self):
        """No cache directory means nothing has been looked up yet, not that
        every picture is an orphan."""
        stray = self._image("https://example.test/poster.jpg")
        self.assertFalse(self.providers.cache.root.exists())

        self.assertEqual(self.providers.prune_artwork(), 0)
        self.assertTrue(stray.exists())

    def test_unreadable_records_stop_the_prune(self):
        """A disk that cannot be read is not a cache full of orphans."""
        stray = self._image("https://example.test/poster.jpg")
        self._record({"poster_url": "https://example.test/poster.jpg"})
        for path in self.providers.cache.root.rglob("*.json"):
            path.write_text("{not json", encoding="utf-8")

        self.assertEqual(self.providers.prune_artwork(), 0)
        self.assertTrue(stray.exists())

    def test_cleared_cache_removes_everything(self):
        self._image("https://example.test/a.jpg")
        self._image("https://example.test/b.jpg")
        self._record({"poster_url": "https://example.test/a.jpg"})
        self.providers.cache.clear()

        self.assertEqual(self.providers.prune_artwork(), 2)

    def test_leaves_files_it_did_not_name(self):
        """Only sha1-named files are ours; anything else is someone's data."""
        mine = self.providers.artwork_dir / "0123456789abcdef0123.jpg"
        mine.write_bytes(b"x")
        theirs = self.providers.artwork_dir / "holiday-photo.jpg"
        theirs.write_bytes(b"x")
        notes = self.providers.artwork_dir / "notes.txt"
        notes.write_bytes(b"x")
        self._record({"poster_url": "https://example.test/other.jpg"})

        self.assertEqual(self.providers.prune_artwork(), 1)
        self.assertFalse(mine.exists())
        self.assertTrue(theirs.exists())
        self.assertTrue(notes.exists())

    def test_expired_record_still_protects_its_artwork(self):
        """get() refuses a stale record, but the file is still on disk and the
        poster is still on screen, so it must survive."""
        kept = self._image("https://example.test/poster.jpg")
        self._record({"poster_url": "https://example.test/poster.jpg"})
        for path in self.providers.cache.root.rglob("*.json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["fetched_at"] = 0
            path.write_text(json.dumps(payload), encoding="utf-8")

        self.assertEqual(self.providers.prune_artwork(), 0)
        self.assertTrue(kept.exists())


class SearchAndLocalArtworkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_search_parsers_normalize_tvmaze_anilist_and_tmdb(self):
        tvmaze = parse_tvmaze_search([
            {
                "show": {
                    "id": 42,
                    "name": "Frieren",
                    "premiered": "2023-09-29",
                    "summary": "<p>Elven mage journey.</p>",
                    "image": {"original": "https://static.tvmaze.com/frieren.jpg"},
                }
            }
        ])
        self.assertEqual(len(tvmaze), 1)
        self.assertEqual(tvmaze[0]["year"], 2023)
        self.assertEqual(tvmaze[0]["provider"], "TVmaze")
        self.assertEqual(tvmaze[0]["overview"], "Elven mage journey.")

        anilist = parse_anilist_search({
            "data": {
                "Page": {
                    "media": [
                        {
                            "id": 154587,
                            "title": {"english": "Dandadan", "romaji": "Dandadan"},
                            "startDate": {"year": 2024},
                            "description": "<i>Aliens</i> and ghosts.",
                            "coverImage": {"large": "https://s4.anilist.co/dan.jpg"},
                            "bannerImage": "https://s4.anilist.co/dan-bg.jpg",
                        }
                    ]
                }
            }
        })
        self.assertEqual(len(anilist), 1)
        self.assertEqual(anilist[0]["title"], "Dandadan")
        self.assertEqual(anilist[0]["year"], 2024)
        self.assertEqual(anilist[0]["backdrop_url"], "https://s4.anilist.co/dan-bg.jpg")
        self.assertEqual(anilist[0]["provider"], "AniList")

        tmdb = parse_tmdb_search({
            "results": [
                {
                    "id": 129,
                    "title": "Spirited Away",
                    "release_date": "2001-07-20",
                    "overview": "Chihiro enters a spirit world.",
                    "poster_path": "/spirited.jpg",
                    "backdrop_path": "/spirited-bg.jpg",
                }
            ]
        }, "movie")
        self.assertEqual(len(tmdb), 1)
        self.assertEqual(tmdb[0]["year"], 2001)
        self.assertTrue(tmdb[0]["poster_url"].endswith("/spirited.jpg"))
        self.assertTrue(tmdb[0]["backdrop_url"].endswith("/spirited-bg.jpg"))

    def test_search_candidates_respects_category_and_tmdb_key(self):
        fetcher = _FakeFetcher({
            "graphql.anilist.co": {
                "data": {"Page": {"media": [
                    {"id": 1, "title": {"english": "Spirited Away"}, "startDate": {"year": 2001}}
                ]}}
            },
            "search/movie": {
                "results": [
                    {"id": 129, "title": "Spirited Away", "release_date": "2001-07-20"}
                ]
            },
            "search/tv": {
                "results": [
                    {"id": 99, "name": "Fallback Show", "first_air_date": "2020-01-01"}
                ]
            },
        })
        no_key = MetadataProviders(self.root, fetcher)
        anime_res = no_key.search_candidates("Spirited Away", "anime")
        self.assertEqual(anime_res["results"][0]["provider"], "AniList")
        movie_needs_key = no_key.search_candidates("Spirited Away", "movies")
        self.assertTrue(movie_needs_key["needs_key"])
        self.assertEqual(movie_needs_key["results"], [])

        with_key = MetadataProviders(self.root, fetcher, tmdb_key="k")
        movie_res = with_key.search_candidates("Spirited Away", "movies")
        self.assertFalse(movie_res["needs_key"])
        self.assertEqual(movie_res["results"][0]["provider"], "TMDb")
        tv_fallback = with_key.search_candidates("Fallback Show", "shows")
        self.assertEqual(tv_fallback["results"][0]["title"], "Fallback Show")

    def test_download_local_artwork_validates_host_and_magic_bytes(self):
        dest = self.root / "media"
        dest.mkdir()
        self.assertIsNone(download_local_artwork("https://evil.example/poster.jpg", dest, "poster"))

        class _FakeResp:
            def __init__(self, payload):
                self._payload = payload
            def read(self, n=-1):
                return self._payload[:n] if n >= 0 else self._payload
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
        with mock.patch("litejelly.providers.open_remote", return_value=_FakeResp(jpeg)):
            saved = download_local_artwork("https://s4.anilist.co/poster.jpg", dest, "poster")
        self.assertEqual(saved, dest / "poster.jpg")
        self.assertEqual(saved.read_bytes(), jpeg)

        with mock.patch("litejelly.providers.open_remote", return_value=_FakeResp(b"not an image")):
            self.assertIsNone(download_local_artwork("https://s4.anilist.co/bad.jpg", dest, "fanart"))

    def test_online_match_updates_display_title_without_overriding_nfo_or_series_id(self):
        from litejelly.config import Config, MediaDir
        from litejelly.library import Library, series_key

        shows_dir = self.root / "shows" / "mentalis"
        shows_dir.mkdir(parents=True)
        (shows_dir / "mentalis.S04E01.mkv").write_bytes(b"0" * 1024)
        movies_dir = self.root / "movies"
        movies_dir.mkdir(parents=True)
        (movies_dir / "Spirited.2001.mkv").write_bytes(b"0" * 1024)

        series_info = mock.Mock(
            title="The Mentalist", episodes={}, rating=8.2, imdb_rating=8.2,
            poster_url="", backdrop_url="", summary="Plot", genres=["Crime"],
            source="tvmaze", imdb_id="tt1196946", mal_id=None,
        )
        movie_info = mock.Mock(
            title="Spirited Away", rating=8.6, imdb_rating=8.6, year=2001,
            poster_url="", backdrop_url="", summary="Film plot", genres=["Animation"],
            runtime=125, source="tmdb", imdb_id="tt0245429",
        )
        meta = mock.Mock()
        meta.cached_series.return_value = series_info
        meta.cached_movie.return_value = movie_info
        meta.artwork_path.return_value = None

        cfg = Config(
            app_dir=self.root,
            media_dirs=[
                MediaDir(path=str(self.root / "shows"), content_type="shows"),
                MediaDir(path=str(movies_dir), content_type="movies"),
            ],
        )
        lib = Library(cfg.media_dirs, metadata=meta)
        lib.scan(force=True)

        ep = next(v for v in lib.videos if v.category == "shows")
        self.assertEqual(ep.title, "The Mentalist")
        self.assertTrue(ep.name.startswith("The Mentalist"))
        # series_id stays anchored on the parsed title so progress/tracker links never break.
        self.assertEqual(ep.series_id, series_key("shows", "Mentalis"))
        self.assertNotIn("has_nfo_title", ep.to_dict())

        film = next(v for v in lib.videos if v.category == "movies")
        self.assertEqual(film.title, "Spirited Away")
        self.assertEqual(film.name, "Spirited Away")

        # An explicit .nfo title must always win over the online match.
        (shows_dir / "tvshow.nfo").write_text("<tvshow><title>My Custom Title</title></tvshow>", encoding="utf-8")
        lib.scan(force=True)
        ep_nfo = next(v for v in lib.videos if v.category == "shows")
        self.assertEqual(ep_nfo.title, "My Custom Title")
