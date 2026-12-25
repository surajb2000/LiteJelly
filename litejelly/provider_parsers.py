"""Pure metadata response parsers, data models and URL digest helpers."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

TMDB_IMAGE = "https://image.tmdb.org/t/p/w500"

# How far past the end of the file a skip segment may reach before the data is
# assumed to describe a different cut.
END_TOLERANCE = 5.0

# Shortest segment worth offering a button for.
MIN_SKIP_SECONDS = 5.0

# Ordered: a marker drawn earlier sits left of a later one on the seek bar.
SKIP_LABELS = {
    "intro": "Skip intro",
    "recap": "Skip recap",
    "credits": "Skip credits",
    "preview": "Skip preview",
}

ARTWORK_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")

_TAGS = re.compile(r"<[^>]+>")
_WHITESPACE = re.compile(r"\s+")


def strip_html(text: str) -> str:
    """Strip inline HTML markup from TVmaze and AniList summaries."""
    if not text:
        return ""
    cleaned = _TAGS.sub(" ", text)
    cleaned = (cleaned.replace("&nbsp;", " ").replace("&amp;", "&")
               .replace("&quot;", '"').replace("&#39;", "'")
               .replace("&lt;", "<").replace("&gt;", ">"))
    return _WHITESPACE.sub(" ", cleaned).strip()


@dataclass
class SeriesInfo:
    source: str = ""
    title: str = ""
    summary: str = ""
    rating: float | None = None
    imdb_rating: float | None = None
    year: int | None = None
    genres: list[str] = field(default_factory=list)
    imdb_id: str = ""
    mal_id: int | None = None
    poster_url: str = ""
    backdrop_url: str = ""
    runtime: int | None = None
    # "s1e2" -> {"title", "summary", "rating", "image", "runtime"}
    episodes: dict = field(default_factory=dict)
    # [{"name", "character", "image"}]
    cast: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "source": self.source, "title": self.title, "summary": self.summary,
            "rating": self.rating, "imdb_rating": self.imdb_rating,
            "year": self.year, "genres": self.genres,
            "imdb_id": self.imdb_id, "mal_id": self.mal_id,
            "poster_url": self.poster_url, "episodes": self.episodes,
            "backdrop_url": self.backdrop_url,
            "runtime": self.runtime,
            "cast": self.cast,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SeriesInfo":
        info = cls()
        if not isinstance(data, dict):
            return info
        info.source = str(data.get("source") or "")
        info.title = str(data.get("title") or "")
        info.summary = str(data.get("summary") or "")
        info.rating = data.get("rating")
        info.imdb_rating = data.get("imdb_rating")
        info.year = data.get("year")
        info.genres = list(data.get("genres") or [])
        info.imdb_id = str(data.get("imdb_id") or "")
        info.mal_id = data.get("mal_id")
        info.poster_url = str(data.get("poster_url") or "")
        info.backdrop_url = str(data.get("backdrop_url") or "")
        info.runtime = data.get("runtime")
        info.episodes = dict(data.get("episodes") or {})
        info.cast = list(data.get("cast") or [])
        return info


def episode_key(season, episode) -> str:
    """Canonical episode lookup key in SeriesInfo.episodes."""
    return f"s{int(season or 0)}e{int(episode or 0)}"


def parse_tvmaze(payload: dict) -> SeriesInfo:
    """Parse TVmaze single-search payload with embedded episodes and cast."""
    info = SeriesInfo(source="TVmaze")
    info.title = str(payload.get("name") or "")
    info.summary = strip_html(payload.get("summary") or "")
    rating = (payload.get("rating") or {}).get("average")
    if isinstance(rating, (int, float)):
        info.rating = round(float(rating), 1)
    premiered = str(payload.get("premiered") or "")
    if premiered[:4].isdigit():
        info.year = int(premiered[:4])
    info.genres = [str(g) for g in (payload.get("genres") or [])][:8]
    info.imdb_id = str((payload.get("externals") or {}).get("imdb") or "")
    image = payload.get("image") or {}
    info.poster_url = str(image.get("original") or image.get("medium") or "")

    for raw in ((payload.get("_embedded") or {}).get("episodes") or []):
        if not isinstance(raw, dict):
            continue
        season, number = raw.get("season"), raw.get("number")
        if season is None or number is None:
            continue
        episode_rating = (raw.get("rating") or {}).get("average")
        info.episodes[episode_key(season, number)] = {
            "title": str(raw.get("name") or ""),
            "summary": strip_html(raw.get("summary") or ""),
            "rating": round(float(episode_rating), 1)
            if isinstance(episode_rating, (int, float)) else None,
            "airdate": str(raw.get("airdate") or ""),
            "image": str((raw.get("image") or {}).get("original") or ""),
            "runtime": raw.get("runtime") if isinstance(raw.get("runtime"), int) else None,
        }

    # A long-running show can list a hundred guest actors; the billed few are
    # the ones anyone recognises.
    for member in ((payload.get("_embedded") or {}).get("cast") or [])[:12]:
        if not isinstance(member, dict):
            continue
        person = member.get("person") or {}
        character = member.get("character") or {}
        image = (person.get("image") or {})
        name = str(person.get("name") or "").strip()
        if not name:
            continue
        info.cast.append({
            "name": name,
            "character": str(character.get("name") or "").strip(),
            "image": str(image.get("medium") or image.get("original") or ""),
        })
    return info


def parse_anilist(payload: dict) -> SeriesInfo:
    """Parse AniList GraphQL anime response."""
    media = ((payload.get("data") or {}).get("Media")) or {}
    info = SeriesInfo(source="AniList")
    titles = media.get("title") or {}
    info.title = str(titles.get("english") or titles.get("romaji") or "")
    info.summary = strip_html(media.get("description") or "")
    score = media.get("averageScore")
    if isinstance(score, (int, float)):
        # AniList scores out of 100; everything else here is out of 10.
        info.rating = round(float(score) / 10.0, 1)
    start_year = (media.get("startDate") or {}).get("year")
    if isinstance(start_year, int):
        info.year = start_year
    genres = media.get("genres")
    if isinstance(genres, list):
        info.genres = [str(g).strip() for g in genres if str(g).strip()]
    info.mal_id = media.get("idMal") if isinstance(media.get("idMal"), int) else None
    info.poster_url = str((media.get("coverImage") or {}).get("large") or "")
    info.backdrop_url = str(media.get("bannerImage") or "")
    return info


def parse_tmdb(payload: dict, kind: str = "movie") -> SeriesInfo | None:
    """First result of a TMDb search. Movies use title/release_date, TV uses name/first_air_date."""
    results = payload.get("results") or []
    if not results or not isinstance(results[0], dict):
        return None
    top = results[0]

    info = SeriesInfo(source="TMDb")
    info.title = str(top.get("title") or top.get("name") or "")
    info.summary = str(top.get("overview") or "").strip()
    score = top.get("vote_average")
    if isinstance(score, (int, float)) and score > 0:
        info.rating = round(float(score), 1)
    released = str(top.get("release_date") or top.get("first_air_date") or "")
    if released[:4].isdigit():
        info.year = int(released[:4])
    poster = top.get("poster_path")
    if isinstance(poster, str) and poster.startswith("/"):
        info.poster_url = f"{TMDB_IMAGE}{poster}"
    backdrop = top.get("backdrop_path")
    if isinstance(backdrop, str) and backdrop.startswith("/"):
        info.backdrop_url = f"https://image.tmdb.org/t/p/w1280{backdrop}"
    return info if info.title else None


def parse_tmdb_details(payload: dict, info: SeriesInfo) -> SeriesInfo:
    """Enrich a matched TMDb item with genres, runtime, imdb_id and credits."""
    if not isinstance(payload, dict):
        return info
    overview = str(payload.get("overview") or "").strip()
    if overview and not info.summary:
        info.summary = overview
    genres = [
        str(g.get("name") or "").strip()
        for g in (payload.get("genres") or [])
        if isinstance(g, dict) and str(g.get("name") or "").strip()
    ][:6]
    if genres:
        info.genres = genres
    imdb_id = str(payload.get("imdb_id") or "").strip()
    if imdb_id:
        info.imdb_id = imdb_id
    runtime = payload.get("runtime")
    if isinstance(runtime, (int, float)) and runtime > 0:
        info.runtime = int(runtime)
    poster = payload.get("poster_path")
    if not info.poster_url and isinstance(poster, str) and poster.startswith("/"):
        info.poster_url = f"{TMDB_IMAGE}{poster}"
    backdrop = payload.get("backdrop_path")
    if not info.backdrop_url and isinstance(backdrop, str) and backdrop.startswith("/"):
        info.backdrop_url = f"https://image.tmdb.org/t/p/w1280{backdrop}"

    credits_data = payload.get("credits") or {}
    cast = []
    if isinstance(credits_data, dict):
        for member in (credits_data.get("cast") or [])[:12]:
            if not isinstance(member, dict) or not member.get("name"):
                continue
            profile = member.get("profile_path")
            cast.append({
                "name": str(member["name"]),
                "character": str(member.get("character") or ""),
                "image": (f"{TMDB_IMAGE}{profile}"
                          if isinstance(profile, str) and profile.startswith("/") else ""),
            })
    if cast:
        info.cast = cast
    return info


def parse_omdb(payload: dict) -> tuple[float | None, str]:
    """OMDb's IMDb rating and id. Returns (rating, imdb_id)."""
    if not payload or str(payload.get("Response") or "").lower() != "true":
        return None, ""
    imdb_id = str(payload.get("imdbID") or "")
    raw = str(payload.get("imdbRating") or "").strip()
    if not raw or raw.upper() == "N/A":
        return None, imdb_id
    try:
        value = float(raw)
    except ValueError:
        return None, imdb_id
    return (round(value, 1) if 0 <= value <= 10 else None), imdb_id


def parse_aniskip(payload: dict, duration: float = 0.0) -> list[dict]:
    """Parse AniSkip opening/ending intervals, validating bounds against duration."""
    if not payload or not payload.get("found"):
        return []
    kinds = {"op": "intro", "ed": "credits"}
    segments = []
    for result in payload.get("results") or []:
        if not isinstance(result, dict):
            continue
        interval = result.get("interval") or {}
        try:
            start = float(interval.get("startTime"))
            end = float(interval.get("endTime"))
        except (TypeError, ValueError):
            continue
        if end <= start or end - start < MIN_SKIP_SECONDS:
            continue
        kind = kinds.get(str(result.get("skipType") or "").lower())
        if not kind:
            continue
        # These times describe AniSkip's copy of the episode. If they run past
        # the end of this file it is a different cut, and clamping would turn
        # "skip the opening" into "skip to the end".
        if duration and (start >= duration or end > duration + END_TOLERANCE):
            continue
        segments.append({"start": start, "end": min(end, duration or end),
                         "label": SKIP_LABELS[kind], "kind": kind})
    segments.sort(key=lambda item: item["start"])
    return segments


def parse_introdb(payload: dict, duration: float = 0.0) -> list[dict]:
    """TheIntroDB reports milliseconds, and uses null for the obvious edges.

    A null start means the segment opens the file; a null end means it runs to
    the end of it. The second case needs a real duration to be usable at all,
    so without one those segments are dropped rather than guessed at.
    """
    if not isinstance(payload, dict):
        return []

    segments = []
    for kind, label in SKIP_LABELS.items():
        for entry in payload.get(kind) or []:
            if not isinstance(entry, dict):
                continue
            start = _introdb_seconds(entry.get("start_ms"), 0.0)
            end = _introdb_seconds(entry.get("end_ms"), duration)
            if start is None or end is None or end <= 0:
                continue
            if end <= start or end - start < MIN_SKIP_SECONDS:
                continue
            if duration and (start >= duration or end > duration + END_TOLERANCE):
                continue
            segments.append({"start": start, "end": min(end, duration or end),
                             "label": label, "kind": kind})

    segments.sort(key=lambda item: item["start"])
    return segments


def _introdb_seconds(value, fallback: float) -> float | None:
    """None means "the natural edge": 0 for a start, the duration for an end."""
    if value is None:
        return fallback
    try:
        return max(0.0, float(value) / 1000.0)
    except (TypeError, ValueError):
        return None


def _introdb_key(imdb_id: str, season=None, episode=None) -> str:
    """A film is keyed by id alone; an episode needs its place in the run."""
    imdb_id = str(imdb_id or "").strip().lower()
    if not re.fullmatch(r"tt\d{7,9}", imdb_id):
        return ""
    if season is None or episode is None:
        return imdb_id
    try:
        return f"{imdb_id}-s{int(season)}e{int(episode)}"
    except (TypeError, ValueError):
        return ""


def artwork_digest(url: str) -> str:
    """Stable name for a downloaded image, so the client can ask for it."""
    return hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:20]


def _collect_urls(node, found: set[str]) -> None:
    """Collect every http(s) string in a cached record as artwork digests."""
    if isinstance(node, dict):
        for value in node.values():
            _collect_urls(value, found)
    elif isinstance(node, list):
        for value in node:
            _collect_urls(value, found)
    elif isinstance(node, str) and node[:8].lower().startswith(("http://", "https:/")):
        found.add(artwork_digest(node))


def image_magic_suffix(payload: bytes) -> str:
    """Sniff JPEG, PNG, or WebP magic bytes; empty string when not an image."""
    if len(payload) >= 3 and payload[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if len(payload) >= 8 and payload[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if len(payload) >= 12 and payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return ".webp"
    return ""


def parse_tvmaze_search(payload: list) -> list[dict]:
    """Parse TVmaze `/search/shows` results into Identify candidates."""
    out: list[dict] = []
    if not isinstance(payload, list):
        return out
    for row in payload[:8]:
        if not isinstance(row, dict):
            continue
        show = row.get("show") or {}
        if not isinstance(show, dict):
            continue
        title = str(show.get("name") or "").strip()
        if not title:
            continue
        premiered = str(show.get("premiered") or "")
        year = int(premiered[:4]) if premiered[:4].isdigit() else None
        image = show.get("image") or {}
        poster_url = str(image.get("original") or image.get("medium") or "")
        out.append({
            "title": title,
            "year": year,
            "poster_url": poster_url,
            "backdrop_url": "",
            "overview": strip_html(show.get("summary") or "")[:240],
            "external_id": str(show.get("id") or ""),
            "provider": "TVmaze",
        })
    return out


def parse_anilist_search(payload: dict) -> list[dict]:
    """Parse AniList `Page.media` anime search results into Identify candidates."""
    media_list = (((payload or {}).get("data") or {}).get("Page") or {}).get("media") or []
    out: list[dict] = []
    if not isinstance(media_list, list):
        return out
    for item in media_list[:8]:
        if not isinstance(item, dict):
            continue
        titles = item.get("title") or {}
        title = str(titles.get("english") or titles.get("romaji") or "").strip()
        if not title:
            continue
        year_val = (item.get("startDate") or {}).get("year")
        year = int(year_val) if isinstance(year_val, int) else None
        poster_url = str((item.get("coverImage") or {}).get("large") or "")
        backdrop_url = str(item.get("bannerImage") or "")
        ext_id = item.get("idMal") or item.get("id") or ""
        out.append({
            "title": title,
            "year": year,
            "poster_url": poster_url,
            "backdrop_url": backdrop_url,
            "overview": strip_html(item.get("description") or "")[:240],
            "external_id": str(ext_id),
            "provider": "AniList",
        })
    return out


def parse_tmdb_search(payload: dict, kind: str = "movie") -> list[dict]:
    """Parse TMDb `/search/movie` or `/search/tv` results into Identify candidates."""
    results = (payload or {}).get("results") or []
    out: list[dict] = []
    if not isinstance(results, list):
        return out
    backdrop_base = "https://image.tmdb.org/t/p/w1280"
    for item in results[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        if not title:
            continue
        released = str(item.get("release_date") or item.get("first_air_date") or "")
        year = int(released[:4]) if released[:4].isdigit() else None
        poster = item.get("poster_path")
        backdrop = item.get("backdrop_path")
        out.append({
            "title": title,
            "year": year,
            "poster_url": f"{TMDB_IMAGE}{poster}" if isinstance(poster, str) and poster.startswith("/") else "",
            "backdrop_url": f"{backdrop_base}{backdrop}" if isinstance(backdrop, str) and backdrop.startswith("/") else "",
            "overview": str(item.get("overview") or "").strip()[:240],
            "external_id": str(item.get("id") or ""),
            "provider": "TMDb",
        })
    return out
