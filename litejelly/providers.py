"""Online metadata from free sources that need no API key.

Verified against the live services rather than their docs:

  TVmaze   /singlesearch/shows?q=NAME&embed[]=episodes&embed[]=cast returns the
           show, every episode and the billed cast in one request, with
           rating.average, externals.imdb and poster URLs. No key.
           CC BY-SA, so the UI credits it.
  AniList  GraphQL search returns idMal, averageScore and cover art. No key.
           404 means no match.
  AniSkip  /v2/skip-times/{malId}/{episode} returns opening and ending
           intervals, keyed by the MAL id AniList supplies. No key.

Everything is cached on disk and nothing here is ever called from a request
handler: a media server must not wait on someone else's website to draw a page.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .net import open_remote
from .provider_parsers import (
    ARTWORK_SUFFIXES, END_TOLERANCE, MIN_SKIP_SECONDS, SKIP_LABELS,
    TMDB_IMAGE, SeriesInfo, _collect_urls, _introdb_key, _introdb_seconds,
    artwork_digest, episode_key, image_magic_suffix, parse_anilist,
    parse_anilist_search, parse_aniskip, parse_introdb, parse_omdb,
    parse_tmdb, parse_tmdb_details, parse_tmdb_search, parse_tvmaze, parse_tvmaze_search,
    strip_html,
)

log = logging.getLogger("litejelly.providers")

USER_AGENT = "LiteJelly/0.2 (+https://github.com/surajb2000/LiteJelly)"

TVMAZE_ROOT = "https://api.tvmaze.com"
ANILIST_URL = "https://graphql.anilist.co"
ANISKIP_ROOT = "https://api.aniskip.com"
INTRODB_ROOT = "https://api.theintrodb.org/v3"
TMDB_ROOT = "https://api.themoviedb.org/3"
OMDB_ROOT = "https://www.omdbapi.com/"
ARTWORK_ALLOWED_HOSTS = ("image.tmdb.org", "static.tvmaze.com", "anilist.co", "anili.st")

_SECRET = re.compile(r"(api_?key=)[^&]+", re.IGNORECASE)


def redact(url: str) -> str:
    """Keys travel in the query string, so a logged URL would leak them."""
    return _SECRET.sub(r"\1***", url or "")

# TVmaze allows at least 20 calls per 10s; stay well inside it.
MIN_REQUEST_INTERVAL = 0.6
REQUEST_TIMEOUT = 15
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ARTWORK_BYTES = 8 * 1024 * 1024

CACHE_TTL = 30 * 24 * 3600
MISS_TTL = 3 * 24 * 3600

# Bump when the shape of a cached record changes. Without this, a record
# written before a field existed stays valid for its full month and the new
# field simply never appears, which is indistinguishable from a broken fetch.
CACHE_VERSION = 3

ANILIST_QUERY = """
query ($search: String) {
  Media(search: $search, type: ANIME) {
    idMal
    title { romaji english }
    startDate { year }
    averageScore
    genres
    description(asHtml: false)
    coverImage { large }
    bannerImage
  }
}
"""

ANILIST_SEARCH_QUERY = """
query ($search: String) {
  Page(perPage: 8) {
    media(search: $search, type: ANIME) {
      id
      idMal
      title { romaji english }
      startDate { year }
      averageScore
      description(asHtml: false)
      coverImage { large }
      bannerImage
    }
  }
}
"""


class ProviderError(Exception):
    """A lookup that failed, as opposed to one that found nothing."""

    def __init__(self, message: str, rejected: bool = False):
        super().__init__(message)
        self.rejected = rejected


def _provider_message(error: urllib.error.HTTPError) -> str:
    """The provider's own explanation, which says more than the status code."""
    try:
        body = error.read(4096) if getattr(error, "fp", None) is not None else b""
        payload = json.loads(body.decode("utf-8", "replace")) if body else {}
    except (OSError, ValueError, AttributeError):
        payload = {}
    if isinstance(payload, dict):
        # TMDb, OMDb and generic APIs respectively.
        for name in ("status_message", "Error", "message"):
            value = payload.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()[:200]
    return f"HTTP {error.code}"


class RateLimitedFetcher:
    """Minimal HTTP client: one request at a time, spaced, with 429 backoff."""

    def __init__(self, interval: float = MIN_REQUEST_INTERVAL):
        self.interval = interval
        self._lock = threading.Lock()
        self._last = 0.0

    def _wait(self) -> None:
        with self._lock:
            gap = time.monotonic() - self._last
            if gap < self.interval:
                time.sleep(self.interval - gap)
            self._last = time.monotonic()

    def fetch(self, url: str, data: bytes | None = None,
              content_type: str = "", strict: bool = False) -> bytes | None:
        """Return the body, or None for no match; ``strict`` raises ProviderError on failure."""
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type

        for attempt in range(3):
            self._wait()
            request = urllib.request.Request(url, data=data, headers=headers)
            try:
                with open_remote(request, timeout=REQUEST_TIMEOUT) as response:
                    payload = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(payload) <= MAX_RESPONSE_BYTES:
                        return payload
                    if strict:
                        raise ProviderError("The reply was larger than allowed")
                    return None
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return None  # A clean "no match", not a failure.
                if exc.code == 429 and attempt < 2:
                    # The documented remedy is simply to pause and retry.
                    time.sleep(2 ** attempt * 2)
                    continue
                log.debug("%s returned HTTP %s", redact(url), exc.code)
                if strict:
                    message = _provider_message(exc)
                    # OMDb answers 401 for a spent daily quota too; that key is valid.
                    refused = exc.code in (401, 403) and "limit" not in message.lower()
                    raise ProviderError(message, rejected=refused) from exc
                return None
            except (urllib.error.URLError, OSError, ValueError) as exc:
                log.debug("%s failed: %s", redact(url), exc)
                if strict:
                    reason = getattr(exc, "reason", exc)
                    raise ProviderError(f"Could not reach the service: {reason}") from exc
                return None
        return None

    def fetch_json(self, url: str, data: bytes | None = None,
                   content_type: str = "", strict: bool = False) -> dict | None:
        raw = self.fetch(url, data, content_type, strict=strict)
        if not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            if strict:
                raise ProviderError("The reply was not JSON") from None
            return None
        return parsed if isinstance(parsed, dict) else None

    def fetch_json_list(self, url: str) -> list:
        """Some endpoints answer with an array, which fetch_json discards."""
        raw = self.fetch(url)
        if not raw:
            return []
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []


class MetadataCache:
    """JSON on disk. Misses are cached too, or every scan re-asks for nothing."""

    def __init__(self, root: Path):
        self.root = root
        self._lock = threading.Lock()

    def _path(self, namespace: str, key: str) -> Path:
        digest = hashlib.sha1(key.lower().encode("utf-8")).hexdigest()[:20]
        return self.root / namespace / f"{digest}.json"

    def get(self, namespace: str, key: str):
        path = self._path(namespace, key)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if payload.get("version") != CACHE_VERSION:
            return None
        age = time.time() - (payload.get("fetched_at") or 0)
        ttl = MISS_TTL if payload.get("miss") else CACHE_TTL
        if age > ttl:
            return None
        return payload.get("data") if not payload.get("miss") else {}

    def put(self, namespace: str, key: str, data, miss: bool = False) -> None:
        path = self._path(namespace, key)
        payload = {"fetched_at": time.time(), "key": key, "version": CACHE_VERSION,
                   "miss": miss, "data": data}
        with self._lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(temporary, path)
            except OSError as exc:
                log.debug("Could not cache %s/%s: %s", namespace, key, exc)

    def clear(self) -> int:
        removed = 0
        for path in self.root.rglob("*.json"):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def count(self) -> int:
        try:
            return sum(1 for _ in self.root.rglob("*.json"))
        except OSError:
            return 0

    def forget(self, namespace: str, key: str) -> int:
        path = self._path(namespace, key)
        try:
            path.unlink()
            return 1
        except OSError:
            return 0

    def forget_matching(self, namespace: str, matches) -> int:
        """Drop entries whose lookup key passes ``matches``.

        File names are digests, so the only way to find every episode of one
        show is to read the key each record stores.
        """
        removed = 0
        folder = self.root / namespace
        try:
            entries = list(folder.glob("*.json"))
        except OSError:
            return 0
        for path in entries:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if matches(str(payload.get("key") or "")):
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed


KEY_PROVIDERS = {"tmdb": "TMDb", "omdb": "OMDb"}
ALL_PROVIDERS = {
    "tvmaze": "TVmaze",
    "theintrodb": "TheIntroDB",
    "anilist": "AniList",
    "aniskip": "AniSkip",
    **KEY_PROVIDERS,
}


def check_key(provider: str, key: str, fetcher: RateLimitedFetcher | None = None) -> dict:
    """Ask the provider about a key; only its answer may call the key ready."""
    quoted = urllib.parse.quote(key)
    if provider == "tmdb":
        url = f"{TMDB_ROOT}/configuration?api_key={quoted}"
    elif provider == "omdb":
        url = f"{OMDB_ROOT}?apikey={quoted}&i=tt0111161"
    else:
        raise ValueError(f"Unknown provider: {provider}")
    label = KEY_PROVIDERS[provider]
    try:
        payload = (fetcher or RateLimitedFetcher(interval=0)).fetch_json(url, strict=True)
    except ProviderError as exc:
        if exc.rejected:
            return {"ok": False, "state": "rejected",
                    "detail": f"{label}: key is incorrect or rejected ({exc})"}
        return {"ok": False, "state": "failed",
                "detail": f"{label} server unreachable ({exc})"}
    if payload is None:
        return {"ok": False, "state": "failed", "detail": f"{label} gave no usable answer"}
    if provider == "omdb" and str(payload.get("Response")).lower() == "false":
        message = str(payload.get("Error") or "refused the request")
        refused = "key" in message.lower()
        return {"ok": False, "state": "rejected" if refused else "failed",
                "detail": f"{label}: {message}"}
    return {"ok": True, "state": "valid", "detail": ""}


def check_provider(provider: str, *, key: str = "", fetcher: RateLimitedFetcher | None = None) -> dict:
    """Check reachability (and API key validity when keyed) for any provider."""
    clean = str(provider or "").strip().lower()
    if clean not in ALL_PROVIDERS:
        raise ValueError(f"Unknown provider: {provider}")
    if clean in KEY_PROVIDERS:
        cleaned_key = str(key or "").strip()
        if not cleaned_key:
            return {"ok": False, "provider": clean, "state": "empty", "detail": "No API key set."}
        result = check_key(clean, cleaned_key, fetcher=fetcher)
        result["provider"] = clean
        return result

    label = ALL_PROVIDERS[clean]
    probe_fetcher = fetcher or RateLimitedFetcher(interval=0)
    try:
        if clean == "tvmaze":
            url = f"{TVMAZE_ROOT}/shows/1"
            ok_data = probe_fetcher.fetch_json(url, strict=True)
        elif clean == "theintrodb":
            url = f"{INTRODB_ROOT}/media?imdb_id=tt0944947&season=1&episode=1"
            ok_data = probe_fetcher.fetch_json(url, strict=True)
        elif clean == "anilist":
            body = json.dumps({"query": "{ Media(id: 1) { id } }"}).encode("utf-8")
            ok_data = probe_fetcher.fetch_json(ANILIST_URL, body, "application/json", strict=True)
        elif clean == "aniskip":
            url = f"{ANISKIP_ROOT}/v2/skip-times/1/1?types=op&episodeLength=1400"
            ok_data = probe_fetcher.fetch_json(url, strict=True)
        else:
            ok_data = None
    except ProviderError as exc:
        return {"ok": False, "provider": clean, "state": "failed",
                "detail": f"{label} server unreachable ({exc})"}
    if ok_data is None and clean not in ("aniskip", "theintrodb"):
        return {"ok": False, "provider": clean, "state": "failed",
                "detail": f"{label} server returned no response."}
    return {"ok": True, "provider": clean, "state": "valid", "detail": f"{label} is reachable."}


class MetadataProviders:
    """Looks things up once, remembers the answer, and never blocks a request."""

    def __init__(self, cache_dir: Path, fetcher: RateLimitedFetcher | None = None,
                 tmdb_key: str = "", omdb_key: str = ""):
        self.cache = MetadataCache(cache_dir / "metadata")
        self.artwork_dir = cache_dir / "artwork"
        self.fetcher = fetcher or RateLimitedFetcher()
        self.tmdb_key = (tmdb_key or "").strip()
        self.omdb_key = (omdb_key or "").strip()
        # Providers that refused their key; a settings change builds a fresh instance.
        self._refused: dict[str, str] = {}
        self._mem_lock = threading.Lock()
        self._series_mem: dict[tuple[str, str], SeriesInfo | bool] = {}

    def _keyed_json(self, provider: str, url: str) -> dict | None:
        """Fetch with a configured key, and stop sending a key once it is refused."""
        if provider in self._refused:
            raise ProviderError(self._refused[provider], rejected=True)
        try:
            return self.fetcher.fetch_json(url, strict=True)
        except ProviderError as exc:
            if exc.rejected:
                self._refused[provider] = str(exc)
                log.warning("%s refused the configured API key: %s",
                            KEY_PROVIDERS[provider], exc)
            raise

    # -- series -----------------------------------------------------------
    def _mem_get(self, namespace: str, title: str):
        with self._mem_lock:
            return self._series_mem.get((namespace, title.strip().lower()))

    def _mem_put(self, namespace: str, title: str, value: SeriesInfo | bool) -> None:
        key = (namespace, title.strip().lower())
        with self._mem_lock:
            if len(self._series_mem) >= 128 and key not in self._series_mem:
                self._series_mem.pop(next(iter(self._series_mem)))
            self._series_mem[key] = value

    def _mem_drop(self, title: str) -> None:
        low = title.strip().lower()
        with self._mem_lock:
            self._series_mem.pop(("anilist", low), None)
            self._series_mem.pop(("tvmaze", low), None)

    def cached_series(self, title: str, anime: bool = False) -> SeriesInfo | None:
        """What we already know. Never goes near the network.

        Scanning calls this, so a scan cannot be slowed by a third party.
        """
        if not title.strip():
            return None
        namespace = "anilist" if anime else "tvmaze"
        hit = self._mem_get(namespace, title)
        if hit is not None:
            return hit if isinstance(hit, SeriesInfo) else None
        cached = self.cache.get(namespace, title)
        if cached is None:
            return None
        parsed = SeriesInfo.from_dict(cached) if cached else False
        self._mem_put(namespace, title, parsed)
        return parsed if isinstance(parsed, SeriesInfo) else None

    def has_looked_up(self, title: str, anime: bool = False) -> bool:
        """True once a lookup happened, hit or miss, so it is not repeated."""
        if not title.strip():
            return False
        namespace = "anilist" if anime else "tvmaze"
        if self._mem_get(namespace, title) is not None:
            return True
        return self.cache.get(namespace, title) is not None

    def cached_skip_times(self, mal_id: int, episode: int,
                          duration: float = 0.0) -> list[dict]:
        if not mal_id or not episode:
            return []
        cached = self.cache.get("aniskip", f"{mal_id}-{episode}")
        return parse_aniskip(cached, duration) if cached else []

    def has_looked_up_skip(self, mal_id: int, episode: int) -> bool:
        """True once asked, hit or miss, so a client knows to stop waiting."""
        if not mal_id or not episode:
            return False
        return self.cache.get("aniskip", f"{mal_id}-{episode}") is not None

    def cached_intro_times(self, imdb_id: str, season=None, episode=None,
                           duration: float = 0.0) -> list[dict]:
        key = _introdb_key(imdb_id, season, episode)
        if not key:
            return []
        cached = self.cache.get("introdb", key)
        return parse_introdb(cached, duration) if cached else []

    def has_looked_up_intro(self, imdb_id: str, season=None,
                            episode=None) -> bool:
        key = _introdb_key(imdb_id, season, episode)
        if not key:
            return False
        return self.cache.get("introdb", key) is not None

    def artwork_path(self, url: str) -> Path | None:
        """Where a poster would be, if it has already been downloaded."""
        if not url:
            return None
        suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
        if suffix not in (".jpg", ".jpeg", ".png", ".webp"):
            suffix = ".jpg"
        digest = artwork_digest(url)
        target = self.artwork_dir / f"{digest}{suffix}"
        try:
            return target if target.is_file() and target.stat().st_size else None
        except OSError:
            return None

    def cached_image(self, digest: str) -> Path | None:
        """Look a downloaded image up by digest alone.

        The name is derived from a sha1, so a caller cannot walk out of the
        cache directory with it.
        """
        if not re.fullmatch(r"[0-9a-f]{20}", str(digest or "")):
            return None
        for suffix in ARTWORK_SUFFIXES:
            target = self.artwork_dir / f"{digest}{suffix}"
            try:
                if target.is_file() and target.stat().st_size:
                    return target
            except OSError:
                continue
        return None

    def forget_series(self, title: str, anime: bool = False) -> int:
        """Drop everything cached about one show so the next scan re-asks.

        The skip and intro records are keyed by the ids inside the series
        record, so they have to be read before it is deleted.
        """
        if not title.strip():
            return 0
        info = self.cached_series(title, anime)
        self._mem_drop(title)
        removed = self.cache.forget("anilist" if anime else "tvmaze", title)
        removed += self.cache.forget("tvmaze" if anime else "anilist", title)
        if info is None:
            return removed
        if info.mal_id:
            prefix = f"{info.mal_id}-"
            removed += self.cache.forget_matching(
                "aniskip", lambda key: key.startswith(prefix))
        if info.imdb_id:
            imdb = info.imdb_id.lower()
            removed += self.cache.forget_matching(
                "introdb", lambda key: key.lower().startswith(imdb))
        return removed

    def prune_artwork(self) -> int:
        """Delete downloaded images no cached record mentions any more.

        Posters and portraits were only ever added. Replacing a record - a
        show matched to a better title, a provider changing its URLs - left
        the old picture on disk for good.
        """
        if not self.cache.root.is_dir() or not self.artwork_dir.is_dir():
            return 0

        try:
            records = list(self.cache.root.rglob("*.json"))
        except OSError:
            return 0

        wanted: set[str] = set()
        parsed = 0
        for path in records:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            parsed += 1
            _collect_urls(payload, wanted)

        # Records that exist but cannot be read mean a disk problem, not a
        # cache full of orphans. Deleting on that reading would be wrong.
        if records and not parsed:
            return 0

        removed = 0
        for image in self.artwork_dir.glob("*"):
            if image.suffix.lower() not in ARTWORK_SUFFIXES:
                continue
            # Only files this cache named itself are ours to delete.
            if not re.fullmatch(r"[0-9a-f]{20}", image.stem):
                continue
            if image.stem in wanted:
                continue
            try:
                image.unlink()
                removed += 1
            except OSError:
                pass
        if removed:
            log.info("Removed %d unused artwork file%s",
                     removed, "" if removed == 1 else "s")
        return removed

    def series(self, title: str, anime: bool = False) -> SeriesInfo | None:
        if not title.strip():
            return None
        namespace = "anilist" if anime else "tvmaze"
        cached = self.cache.get(namespace, title)
        if cached is not None:
            return SeriesInfo.from_dict(cached) if cached else None

        info = self._fetch_anilist(title) if anime else self._fetch_tvmaze(title)
        if info is None and not anime:
            # TMDb covers shows TVmaze does not, but only with a key.
            try:
                info = self._fetch_tmdb(title, kind="tv")
            except ProviderError as exc:
                # A refused or unreachable TMDb is not evidence the show is unknown.
                log.debug("TMDb lookup for %r not cached: %s", title, exc)
                return None
        if info is None:
            self.cache.put(namespace, title, None, miss=True)
            self._mem_put(namespace, title, False)
            return None
        self._attach_imdb_rating(info)
        self.cache.put(namespace, title, info.to_dict())
        self._mem_put(namespace, title, info)
        return info

    def movie(self, title: str, year: int | None = None) -> SeriesInfo | None:
        """Films have no keyless source, so this needs a TMDb key."""
        if not title.strip() or not self.tmdb_key:
            return None
        key = f"{title}|{year or ''}"
        cached = self.cache.get("tmdb-movie", key)
        if cached is not None:
            return SeriesInfo.from_dict(cached) if cached else None

        try:
            info = self._fetch_tmdb(title, year, kind="movie")
        except ProviderError as exc:
            log.debug("TMDb lookup for %r not cached: %s", title, exc)
            return None
        if info is None:
            self.cache.put("tmdb-movie", key, None, miss=True)
            return None
        self._attach_imdb_rating(info)
        self.cache.put("tmdb-movie", key, info.to_dict())
        return info

    def cached_movie(self, title: str, year: int | None = None) -> SeriesInfo | None:
        if not title.strip():
            return None
        cached = self.cache.get("tmdb-movie", f"{title}|{year or ''}")
        return SeriesInfo.from_dict(cached) if cached else None

    def has_looked_up_movie(self, title: str, year: int | None = None) -> bool:
        if not title.strip():
            return False
        return self.cache.get("tmdb-movie", f"{title}|{year or ''}") is not None

    def _fetch_tmdb(self, title: str, year: int | None = None,
                    kind: str = "movie") -> SeriesInfo | None:
        if not self.tmdb_key:
            return None
        path = "movie" if kind == "movie" else "tv"
        url = (f"{TMDB_ROOT}/search/{path}"
               f"?api_key={urllib.parse.quote(self.tmdb_key)}"
               f"&query={urllib.parse.quote(title)}&include_adult=false")
        if year:
            url += f"&year={int(year)}"
        payload = self._keyed_json("tmdb", url)
        info = parse_tmdb(payload, kind) if payload else None
        if info is None:
            return None
        results = (payload.get("results") or []) if isinstance(payload, dict) else []
        top_id = results[0].get("id") if results and isinstance(results[0], dict) else None
        if isinstance(top_id, int) and top_id > 0:
            detail_url = (
                f"{TMDB_ROOT}/{path}/{top_id}"
                f"?api_key={urllib.parse.quote(self.tmdb_key)}"
                f"&append_to_response=credits"
            )
            try:
                details_payload = self._keyed_json("tmdb", detail_url)
                if details_payload:
                    parse_tmdb_details(details_payload, info)
            except ProviderError as exc:
                log.debug("TMDb credits for %r skipped: %s", title, exc)
        return info

    def _attach_imdb_rating(self, info: SeriesInfo) -> None:
        """OMDb is the only free way to the actual IMDb score, and needs a key."""
        if not self.omdb_key or info.imdb_rating is not None:
            return
        query = (f"i={urllib.parse.quote(info.imdb_id)}" if info.imdb_id
                 else f"t={urllib.parse.quote(info.title)}"
                      + (f"&y={info.year}" if info.year else ""))
        url = f"{OMDB_ROOT}?apikey={urllib.parse.quote(self.omdb_key)}&{query}"
        try:
            payload = self._keyed_json("omdb", url)
        except ProviderError as exc:
            log.debug("OMDb rating for %r skipped: %s", info.title, exc)
            return
        if not payload:
            return
        rating, imdb_id = parse_omdb(payload)
        if rating is not None:
            info.imdb_rating = rating
        if imdb_id and not info.imdb_id:
            info.imdb_id = imdb_id

    def _fetch_tvmaze(self, title: str) -> SeriesInfo | None:
        url = (f"{TVMAZE_ROOT}/singlesearch/shows"
               f"?q={urllib.parse.quote(title)}&embed[]=episodes&embed[]=cast")
        payload = self.fetcher.fetch_json(url)
        if not payload or not payload.get("name"):
            return None
        info = parse_tvmaze(payload)
        self._attach_tvmaze_backdrop(info, payload.get("id"))
        return info

    def _attach_tvmaze_backdrop(self, info: SeriesInfo, show_id) -> None:
        """A landscape backdrop, which the show record itself does not carry.

        Worth one extra request per show: the alternative is stretching a
        portrait poster across a wide hero, which is what it was built to
        avoid. Cached with the rest of the series record.
        """
        if not show_id:
            return
        fetch = getattr(self.fetcher, "fetch_json_list", None)
        payload = fetch(f"{TVMAZE_ROOT}/shows/{int(show_id)}/images") if fetch else []
        if not isinstance(payload, list):
            return
        best = ""
        for image in payload:
            if not isinstance(image, dict) or image.get("type") != "background":
                continue
            url = ((image.get("resolutions") or {}).get("original") or {}).get("url")
            if not url:
                continue
            # A show can carry several; the one marked main is the chosen art.
            if image.get("main"):
                best = str(url)
                break
            if not best:
                best = str(url)
        info.backdrop_url = best

    def _fetch_anilist(self, title: str) -> SeriesInfo | None:
        body = json.dumps({"query": ANILIST_QUERY,
                           "variables": {"search": title}}).encode("utf-8")
        payload = self.fetcher.fetch_json(ANILIST_URL, body, "application/json")
        if not payload or not ((payload.get("data") or {}).get("Media")):
            return None
        return parse_anilist(payload)

    # -- skip times -------------------------------------------------------
    def skip_times(self, mal_id: int, episode: int, duration: float = 0.0) -> list[dict]:
        if not mal_id or not episode:
            return []
        key = f"{mal_id}-{episode}"
        cached = self.cache.get("aniskip", key)
        if cached is not None:
            return parse_aniskip(cached, duration) if cached else []

        url = (f"{ANISKIP_ROOT}/v2/skip-times/{int(mal_id)}/{int(episode)}"
               f"?types=op&types=ed&episodeLength=0")
        payload = self.fetcher.fetch_json(url)
        if not payload or not payload.get("found"):
            self.cache.put("aniskip", key, None, miss=True)
            return []
        self.cache.put("aniskip", key, payload)
        return parse_aniskip(payload, duration)

    def intro_times(self, imdb_id: str, season=None, episode=None,
                    duration: float = 0.0) -> list[dict]:
        """TheIntroDB: live-action intros, recaps and credits. No key needed.

        Looked up by the IMDb id TVmaze already gave us, so this costs no
        extra provider and cannot match the wrong show by title.
        """
        key = _introdb_key(imdb_id, season, episode)
        if not key:
            return []
        cached = self.cache.get("introdb", key)
        if cached is not None:
            return parse_introdb(cached, duration) if cached else []

        params = {"imdb_id": imdb_id}
        if season is not None and episode is not None:
            params["season"] = int(season)
            params["episode"] = int(episode)
        if duration:
            params["duration_ms"] = int(duration * 1000)
        url = f"{INTRODB_ROOT}/media?" + urllib.parse.urlencode(params)

        payload = self.fetcher.fetch_json(url)
        if not payload or not any(payload.get(kind) for kind in SKIP_LABELS):
            self.cache.put("introdb", key, None, miss=True)
            return []
        self.cache.put("introdb", key, payload)
        return parse_introdb(payload, duration)

    # -- artwork ----------------------------------------------------------
    def artwork(self, url: str) -> Path | None:
        """Download a poster once and keep it.

        The page's CSP is img-src 'self', so a remote URL simply would not
        render; it has to be served from here.
        """
        if not url.startswith("https://"):
            return None
        suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
        if suffix not in (".jpg", ".jpeg", ".png", ".webp"):
            suffix = ".jpg"
        digest = artwork_digest(url)
        target = self.artwork_dir / f"{digest}{suffix}"
        if target.is_file() and target.stat().st_size > 0:
            return target

        raw = self.fetcher.fetch(url)
        if not raw or len(raw) > MAX_ARTWORK_BYTES:
            return None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".tmp")
            temporary.write_bytes(raw)
            os.replace(temporary, target)
        except OSError as exc:
            log.debug("Could not save artwork: %s", exc)
            return None
        return target

    def search_candidates(self, query: str, kind: str) -> dict:
        """Explicit user-initiated search across AniList, TVmaze, or TMDb."""
        cleaned = (query or "").strip()
        if not cleaned:
            return {"results": [], "needs_key": False, "message": ""}

        if kind == "anime":
            body = json.dumps({"query": ANILIST_SEARCH_QUERY,
                               "variables": {"search": cleaned}}).encode("utf-8")
            payload = self.fetcher.fetch_json(ANILIST_URL, body, "application/json")
            results = parse_anilist_search(payload) if payload else []
            return {"results": results, "needs_key": False,
                    "message": "" if results else "No anime matches found on AniList."}

        if kind == "movies":
            if not self.tmdb_key:
                return {"results": [], "needs_key": True,
                        "message": "Films require a free TMDb API key in Settings to search online."}
            url = (f"{TMDB_ROOT}/search/movie"
                   f"?api_key={urllib.parse.quote(self.tmdb_key)}"
                   f"&query={urllib.parse.quote(cleaned)}&include_adult=false")
            try:
                payload = self._keyed_json("tmdb", url)
            except ProviderError as exc:
                return {"results": [], "needs_key": False, "message": str(exc)}
            results = parse_tmdb_search(payload, "movie") if payload else []
            return {"results": results, "needs_key": False,
                    "message": "" if results else "No film matches found on TMDb."}

        # Default: shows (TVmaze first, falling back to TMDb if configured).
        url = f"{TVMAZE_ROOT}/search/shows?q={urllib.parse.quote(cleaned)}"
        raw_list = getattr(self.fetcher, "fetch_json_list", None)
        payload = raw_list(url) if raw_list else []
        results = parse_tvmaze_search(payload) if payload else []
        if not results and self.tmdb_key:
            tmdb_url = (f"{TMDB_ROOT}/search/tv"
                        f"?api_key={urllib.parse.quote(self.tmdb_key)}"
                        f"&query={urllib.parse.quote(cleaned)}&include_adult=false")
            try:
                tmdb_payload = self._keyed_json("tmdb", tmdb_url)
                if tmdb_payload:
                    results = parse_tmdb_search(tmdb_payload, "tv")
            except ProviderError:
                pass
        return {"results": results, "needs_key": False,
                "message": "" if results else "No series matches found on TVmaze."}


def download_local_artwork(url: str, dest_dir: Path, stem: str) -> Path | None:
    """Fetch poster/fanart from allowlisted provider CDNs and save beside media."""
    text = str(url or "").strip()
    if not text.startswith("https://"):
        return None
    parsed = urllib.parse.urlparse(text)
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not any(hostname == host or hostname.endswith("." + host)
               for host in ARTWORK_ALLOWED_HOSTS):
        return None
    try:
        request = urllib.request.Request(text, headers={"User-Agent": USER_AGENT})
        with open_remote(request, timeout=REQUEST_TIMEOUT,
                         allowed_hosts=ARTWORK_ALLOWED_HOSTS) as response:
            raw = response.read(MAX_ARTWORK_BYTES + 1)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        log.debug("Artwork download failed for %s: %s", text, exc)
        return None
    if not raw or len(raw) > MAX_ARTWORK_BYTES:
        return None
    suffix = image_magic_suffix(raw)
    if not suffix:
        return None
    target = dest_dir / f"{stem}{suffix}"
    tmp = dest_dir / f".{stem}.{os.getpid()}.tmp"
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, target)
    except OSError as exc:
        log.debug("Could not write artwork %s: %s", target, exc)
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return None
    return target
