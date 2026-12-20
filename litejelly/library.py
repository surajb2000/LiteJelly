"""Media library: scanning, title cleanup and the in-memory index."""

from __future__ import annotations

import datetime
import hashlib
import logging
import os
import re
import threading
from dataclasses import dataclass, asdict
from pathlib import Path

from .metadata import ArtworkIndex, read_folder_nfo, read_nfo

log = logging.getLogger("litejelly.library")

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".webm", ".mov", ".m4v",
    ".wmv", ".flv", ".ts", ".m2ts", ".mpg", ".mpeg", ".ogv", ".3gp",
}

SKIP_DIRS = {".cache", ".thumbnails", "@eaDir", "$RECYCLE.BIN", "System Volume Information"}

# Release-scene noise to strip out of display titles.
_NOISE = re.compile(
    r"\b(?:1080p|2160p|1440p|720p|480p|4k|uhd|hdr10?|sdr|hevc|x264|x265|h ?26[45]|"
    r"av1|xvid|divx|aac\d?|ac3|eac3|dts(?:[- ]hd)?|truehd|atmos|ddp?5 1|5 1|7 1|"
    r"bluray|blu ray|bdrip|brrip|webrip|web ?dl|hdrip|dvdrip|hdtv|remux|proper|repack|"
    r"extended|uncut|remastered|imax|10bit|8bit|dual audio|multi|subbed|dubbed)\b",
    re.IGNORECASE,
)
_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
_BRACKETED_YEAR = re.compile(r"[\(\[]\s*(19\d{2}|20\d{2})\s*[\)\]]")
_EPISODE = re.compile(r"\bS(\d{1,2})[ ._-]?E(\d{1,3})(?:v\d+)?\b", re.IGNORECASE)
_EPISODE_X = re.compile(r"\b([1-9]|[12]\d)x(\d{2,3})(?:v\d+)?\b", re.IGNORECASE)
_EPISODE_WORD = re.compile(r"\b(?:Episode|Ep\.?)[ ._-]?(\d{1,3})(?:v\d+)?\b", re.IGNORECASE)
_EPISODE_DASH = re.compile(r"\s+[-–—]\s+(\d{2,3})(?:v\d+)?\b(.*)$", re.IGNORECASE)
_FANSUB_PREFIX = re.compile(r"^\s*\[([^\]]+)\]")
_BRACKETS = re.compile(r"[\[\(\{][^\]\)\}]*[\]\)\}]")
_SEASON_DIR = re.compile(r"^(?:season[ ._-]*(\d{1,2})|s(\d{1,2})|specials?|extras?|bonus|subs?)$",
                         re.IGNORECASE)
_BARE_EP = re.compile(r"^\s*(?:ep(?:isode)?\.?[ ._-]*|part[ ._-]*)?(\d{1,3})(?:v\d+)?\s*$",
                      re.IGNORECASE)
_CATEGORY_DIRS = {"anime", "animes", "shows", "tv", "series", "movies", "films"}
_MOVIE_DIRS = {"movies", "films"}
_ACRONYMS = {"tv", "us", "uk", "hd", "3d", "ii", "iii", "iv", "vi", "vii", "viii", "ix"}


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0:
            return f"{num:3.1f} {unit}".strip()
        num /= 1024.0
    return f"{num:.1f} PB"


def _smart_title(text: str) -> str:
    words = []
    for word in text.split():
        lowered = word.lower()
        if lowered in _ACRONYMS:
            words.append(word.upper())
        elif word.isupper() and len(word) <= 4:
            words.append(word)
        else:
            words.append(word[:1].upper() + word[1:])
    return " ".join(words)


def _strip_release_group(stem: str) -> str:
    """Drop the trailing -GROUP tag scene releases end with.

    Left in place it becomes the episode title, so every episode of a show
    ends up captioned with the encoder's name.
    """
    match = re.search(r"-([A-Za-z0-9]{2,})$", stem)
    if not match:
        return stem
    before = stem[: match.start()]
    tag = match.group(1)
    if _EPISODE.fullmatch(tag):
        return stem
    # Not a group tag when it is half of a hyphenated format name (WEB-DL,
    # BLU-RAY, DTS-HD, H-264).
    if re.search(r"(?:web|blu|dts|h|x|true)$", before, re.IGNORECASE):
        return stem
    return before


def _match_episode(dashed: str, working: str, has_fansub: bool):
    """Find (season, episode, cleaned_show_text, episode_title) or None."""
    match = _EPISODE.search(working)
    if match:
        return (
            {"season": int(match.group(1)), "episode": int(match.group(2))},
            working[: match.start()].strip() or working,
            _clean_fragment(working[match.end():]),
        )

    match = _EPISODE_X.search(working)
    if match:
        return (
            {"season": int(match.group(1)), "episode": int(match.group(2))},
            working[: match.start()].strip() or working,
            _clean_fragment(working[match.end():]),
        )

    match = _EPISODE_WORD.search(working)
    if match:
        return (
            {"season": 1, "episode": int(match.group(1))},
            working[: match.start()].strip() or working,
            _clean_fragment(working[match.end():]),
        )

    match = _EPISODE_DASH.search(dashed)
    if match:
        ep_num = int(match.group(1))
        tail_raw = match.group(2).replace("_", " ").replace(".", " ").replace("-", " ")
        tail_clean = _clean_fragment(tail_raw)
        if 1 <= ep_num < 1900 and (not tail_clean or has_fansub):
            head = dashed[: match.start()].replace("_", " ").replace(".", " ").replace("-", " ")
            head = re.sub(r"\s+", " ", head).strip()
            return ({"season": 1, "episode": ep_num}, head or working, tail_clean)

    return None


def _is_fansub_name(filename: str) -> bool:
    match = _FANSUB_PREFIX.match(filename)
    if not match:
        return False
    tag = match.group(1).strip()
    if not tag or _NOISE.fullmatch(tag) or re.match(r"^\d+(?:\.\d+)?\s*[mg]b\b", tag, re.I):
        return False
    return True


def is_anime_release(filename: str, rel: str = "") -> bool:
    """True when folder hierarchy or fansub naming clearly marks an episode as anime."""
    parts = [part.strip().lower() for part in Path(rel).parts[:-1]]
    if any(part in ("anime", "animes") for part in parts):
        return True
    if _is_fansub_name(filename):
        return True
    if any(_is_fansub_name(part) for part in Path(rel).parts[:-1]):
        return True
    return False


def parse_title(filename: str) -> dict:
    """Derive a display title (plus year/episode info) from a filename."""
    stem = os.path.splitext(filename)[0]
    dashed = _strip_release_group(_BRACKETS.sub(" ", stem).strip())
    working = dashed.replace("_", " ").replace(".", " ").replace("-", " ")
    working = re.sub(r"\s+", " ", working).strip()

    episode = None
    episode_title = ""
    found = _match_episode(dashed, working, _is_fansub_name(filename))
    if found is not None:
        episode, working, episode_title = found

    year = None
    year_match = _YEAR.search(working)
    if year_match:
        year = int(year_match.group(1))
        if year_match.start() > 2:
            working = working[: year_match.start()].strip()
    else:
        bracketed_year = _BRACKETED_YEAR.search(stem)
        if bracketed_year:
            year = int(bracketed_year.group(1))

    working = _NOISE.sub(" ", working)
    working = re.sub(r"\s+", " ", working).strip(" -–—")

    if not working:
        working = re.sub(r"[._-]+", " ", stem).strip()

    return {
        "title": _smart_title(working),
        "year": year,
        "episode": episode,
        "episode_title": episode_title,
    }


def _clean_fragment(text: str) -> str:
    """Tidy the text trailing an SxxExx marker into an episode name."""
    cleaned = _NOISE.sub(" ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—")
    if not cleaned or cleaned.isdigit():
        return ""
    return _smart_title(cleaned)


def resolve_category(content_type: str, has_episode: bool, anime_hint: bool = False) -> str:
    """A tagged folder wins; an untagged one is judged by the filename."""
    if content_type in ("movies", "shows", "anime"):
        return content_type
    if not has_episode:
        return "movies"
    return "anime" if anime_hint else "shows"


def series_key(category: str, title: str) -> str:
    """Stable id so episodes group together across folders and rescans.

    Separators are removed rather than collapsed so that "S.H.I.E.L.D." and
    "SHIELD" resolve to the same show.
    """
    normalised = re.sub(r"[^a-z0-9]+", "", title.lower())
    digest = hashlib.sha1(f"{category}\x00{normalised}".encode("utf-8")).hexdigest()
    return digest[:16]


def _merge_nfo(parsed: dict, nfo, folder_nfo=None) -> dict:
    """Let .nfo metadata override what the filename guessed, field by field.

    ``folder_nfo`` (e.g. tvshow.nfo) provides series/folder defaults first, then
    per-file ``nfo`` overrides episode-specific details.
    """
    merged = dict(parsed)
    merged.setdefault("category_override", "")
    merged.setdefault("kind_override", "")

    for layer in (folder_nfo, nfo):
        if layer is None:
            continue
        episode = dict(merged.get("episode") or {})
        if layer.season is not None:
            episode["season"] = layer.season
        if layer.episode is not None:
            episode["episode"] = layer.episode
        if episode.get("season") is not None and episode.get("episode") is not None:
            merged["episode"] = episode
        elif layer.season is not None and episode.get("episode") is not None:
            merged["episode"] = episode

        if layer.category in ("movies", "shows", "anime"):
            merged["category_override"] = layer.category

        tag = getattr(layer, "root_tag", "")
        if tag == "movie" and layer.season is None and layer.episode is None and not layer.showtitle:
            merged["kind_override"] = "movie"
            merged["category_override"] = layer.category or "movies"
            merged["episode"] = None
            merged["episode_title"] = ""
        elif tag in ("tvshow", "episodedetails"):
            merged["kind_override"] = "series"
            if layer.category in ("shows", "anime"):
                merged["category_override"] = layer.category
            elif merged.get("category_override") == "movies":
                merged["category_override"] = ""

        if getattr(layer, "showtitle", ""):
            merged["title"] = layer.showtitle
        if layer.title:
            if tag == "tvshow":
                merged["title"] = layer.title
            elif merged.get("episode") or tag == "episodedetails":
                merged["episode_title"] = layer.title
            else:
                merged["title"] = layer.title
        if layer.year is not None:
            merged["year"] = layer.year
    return merged


def _combine_nfo_meta(folder_nfo, file_nfo):
    """Build combined Metadata for rating/plot/genres lookup from folder + file NFOs."""
    if folder_nfo is None:
        return file_nfo
    if file_nfo is None:
        return folder_nfo
    data = folder_nfo.to_dict()
    for key, value in file_nfo.to_dict().items():
        if value not in (None, "", []):
            data[key] = value
    return type(file_nfo)(**data)


def _series_folder_info(rel: str) -> tuple[str, int | None]:
    """Derive (clean_series_title, season_hint) from the parent folders of ``rel``."""
    parts = Path(rel).parts[:-1]
    folder_season = None
    for part in reversed(parts):
        season_match = _SEASON_DIR.match(part.strip())
        if season_match:
            num = season_match.group(1) or season_match.group(2)
            if num and folder_season is None:
                folder_season = int(num)
            continue
        if part.strip().lower() in _CATEGORY_DIRS:
            continue
        cleaned = parse_title(part)["title"]
        if cleaned:
            return cleaned, folder_season
    return "", folder_season


def _has_anonymous_title(filename: str) -> bool:
    """True when filename has no show name (e.g. '01.mkv', 'Episode 02.mkv', 'S01E01.mkv')."""
    stem = os.path.splitext(filename)[0]
    cleaned = _NOISE.sub(" ", _strip_release_group(_BRACKETS.sub(" ", stem).strip()))
    cleaned = re.sub(r"[._-]+", " ", cleaned).strip()
    if not cleaned:
        return True
    if _BARE_EP.fullmatch(cleaned):
        return True
    for pattern in (_EPISODE, _EPISODE_X, _EPISODE_WORD):
        match = pattern.search(cleaned)
        if match and not cleaned[: match.start()].strip():
            return True
    return False


def display_name(parsed: dict) -> str:
    """Flat label for search results and the player, where there is no series
    heading to give an episode its context."""
    episode = parsed.get("episode")
    if not episode:
        return parsed["title"]
    code = f"S{episode['season']:02d}E{episode['episode']:02d}"
    if parsed.get("episode_title"):
        return f"{parsed['title']} \u00b7 {code} \u00b7 {parsed['episode_title']}"
    return f"{parsed['title']} \u00b7 {code}"


@dataclass
class Video:
    id: str
    name: str
    title: str
    filename: str
    path: str
    dir_index: int
    folder: str
    content_type: str
    category: str
    series_id: str
    size: int
    size_human: str
    modified: str
    modified_ts: float
    extension: str
    episode_title: str = ""
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    rating: float | None = None
    imdb_rating: float | None = None
    has_poster: bool = False
    mal_id: int | None = None
    # Kept in memory for /api/details and artwork serving. Plots run to
    # thousands of characters, so they must not ride along in the listing.
    meta: dict | None = None
    poster_path: str = ""
    backdrop_path: str = ""
    root_path: str = ""
    legacy_id: str = ""
    has_nfo_title: bool = False

    def to_dict(self) -> dict:
        data = asdict(self)
        # The hero needs to know a backdrop exists without asking per item.
        data["has_backdrop"] = bool(self.backdrop_path)
        # Enough of the metadata to filter by, without the plot's thousands
        # of characters riding along in every listing.
        genres = (self.meta or {}).get("genres") or []
        data["genres"] = [str(name) for name in genres[:6] if str(name).strip()]
        for internal in ("meta", "poster_path", "backdrop_path", "mal_id", "has_nfo_title"):
            data.pop(internal, None)
        # Nothing in the client reads these, and the listing is unauthenticated:
        # sending absolute paths hands every device on the network a map of the
        # filesystem. Media is addressed by opaque id everywhere else.
        for private in ("path", "dir_index", "content_type", "root_path", "legacy_id"):
            data.pop(private, None)
        return data


def _make_id(root_key: str | int, rel_path: str) -> str:
    digest = hashlib.sha1(f"{root_key}\x00{rel_path}".encode("utf-8")).hexdigest()
    return digest[:16]


def episode_order(video: Video) -> tuple:
    """Sort key inside a series. Filename breaks ties so order is stable."""
    return (video.season or 0, video.episode or 0, video.filename.lower())


def _sibling_episode(videos, current: Video | None, step: int) -> Video | None:
    """The episode ``step`` places from ``current`` inside its series.

    Lives on the server because the edge cases deserve tests: the first and
    last episodes of a show, numbering with gaps, and films, which have no
    neighbours at all.
    """
    if current is None or not current.series_id:
        return None
    siblings = sorted((v for v in videos if v.series_id == current.series_id),
                      key=episode_order)
    for index, video in enumerate(siblings):
        if video.id == current.id:
            target = index + step
            return siblings[target] if 0 <= target < len(siblings) else None
    return None


def next_episode(videos, current: Video) -> Video | None:
    return _sibling_episode(videos, current, 1)


def previous_episode(videos, current: Video) -> Video | None:
    return _sibling_episode(videos, current, -1)


def build_continue_watching(videos, progress: dict, limit: int = 12) -> list[dict]:
    """One entry per series, newest first.

    A show with twenty part-watched episodes should occupy one row, not twenty.
    When the last thing watched in a series is finished, the row becomes the
    next episode instead, which is the thing the viewer actually wants next.
    """
    by_id: dict[str, Video] = {}
    by_series: dict[str, list[Video]] = {}
    successors: dict[str, dict[str, Video]] = {}
    for video in videos:
        by_id[video.id] = video
        if video.series_id:
            by_series.setdefault(video.series_id, []).append(video)
    entries = sorted(
        (entry for entry in progress.values() if entry.get("video_id") in by_id),
        key=lambda entry: entry.get("updated_at") or 0,
        reverse=True,
    )

    seen: set[str] = set()
    out: list[dict] = []
    for entry in entries:
        video = by_id[entry["video_id"]]
        key = video.series_id or video.id
        if key in seen:
            continue

        if entry.get("finished"):
            if not video.series_id:
                continue
            if key not in successors:
                siblings = sorted(by_series[key], key=episode_order)
                successors[key] = {before.id: after for before, after in
                                   zip(siblings, siblings[1:])}
            following = successors[key].get(video.id)
            if following is None:
                continue
            if (progress.get(following.id) or {}).get("finished"):
                continue
            seen.add(key)
            out.append({"id": following.id, "position": 0.0,
                        "duration": 0.0, "next_up": True})
        else:
            # A few seconds in is an accident, not something to resume.
            if (entry.get("position") or 0) < 15:
                continue
            seen.add(key)
            out.append({"id": video.id,
                        "position": entry.get("position") or 0.0,
                        "duration": entry.get("duration") or 0.0,
                        "next_up": False})

        if len(out) >= limit:
            break
    return out


class Library:
    """Holds an immutable snapshot of the scanned media, refreshed in the background."""

    def __init__(self, media_dirs, scan_interval: int = 60,
                 metadata=None, enricher=None, identify=None,
                 auto_scan: bool = True, save_catalog=None, on_scan=None):
        self.media_dirs = list(media_dirs)
        self.scan_interval = scan_interval
        self.auto_scan = bool(auto_scan)
        # Both optional: without them the library works entirely from local files.
        self.metadata = metadata
        self.enricher = enricher
        self._identify = identify
        self._save_catalog = save_catalog
        self.on_scan = on_scan
        self._videos: list[Video] = []
        self._by_id: dict[str, Video] = {}
        self._listing: tuple[list[Video], list[dict]] | None = None
        self._signature: dict[str, tuple] = {}
        self._dirs_version = 0
        self._version = 0
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._scanning = False
        self._last_scan: float = 0.0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # -- public API -------------------------------------------------------
    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def videos(self) -> list[Video]:
        with self._lock:
            return self._videos

    @property
    def status(self) -> dict:
        with self._lock:
            return {
                "count": len(self._videos),
                "scanning": self._scanning,
                "last_scan": self._last_scan,
                "version": self._version,
            }

    def load_cached(self, rows: list[dict]) -> int:
        """Warm the in-memory index from SQLite before the first background scan."""
        if not rows or not self.media_dirs:
            return 0
        allowed_roots = {os.path.normcase(str(Path(d.path).resolve()))
                         for d in self.media_dirs if Path(d.path).exists()}
        videos: list[Video] = []
        valid_fields = {f.name for f in Video.__dataclass_fields__.values()}
        for row in rows:
            if not isinstance(row, dict):
                continue
            if allowed_roots and row.get("root_path") not in allowed_roots:
                continue
            try:
                filtered = {k: v for k, v in row.items() if k in valid_fields}
                videos.append(Video(**filtered))
            except (TypeError, ValueError):
                continue
        if not videos:
            return 0
        videos.sort(key=lambda v: v.modified_ts, reverse=True)
        with self._lock:
            if self._videos:
                return len(self._videos)
            self._videos = videos
            self._by_id = {v.id: v for v in videos}
            self._listing = None
            self._version += 1
        return len(videos)

    def get(self, video_id: str) -> Video | None:
        with self._lock:
            return self._by_id.get(video_id)

    def listing(self) -> list[dict]:
        """Public fields for the current snapshot, built once per scan.

        Rebuilding them took 97 ms per library request at 10,000 files, and
        a published snapshot is never modified, only replaced.
        """
        with self._lock:
            videos = self._videos
            cached = self._listing
        if cached is not None and cached[0] is videos:
            return cached[1]
        listing = [video.to_dict() for video in videos]
        with self._lock:
            if self._videos is videos:
                self._listing = (videos, listing)
        return listing

    def set_media_dirs(self, media_dirs, scan_interval: int | None = None,
                       auto_scan: bool | None = None) -> None:
        """Swap the scanned directories and force a rescan.

        Bumping the version invalidates any scan already in flight: its results
        carry dir_index values that point into the old list.
        """
        with self._lock:
            self.media_dirs = list(media_dirs)
            if scan_interval is not None:
                self.scan_interval = scan_interval
            if auto_scan is not None:
                self.auto_scan = bool(auto_scan)
            self._signature = {}
            self._dirs_version += 1
        self.request_scan()
    def root_for(self, video: Video) -> Path | None:
        """Return the item's original root only while that root remains configured."""
        with self._lock:
            dirs = list(self.media_dirs)
        if video.root_path:
            for directory in dirs:
                root = Path(directory.path).resolve()
                if os.path.normcase(str(root)) == video.root_path:
                    return root
            return None
        if 0 <= video.dir_index < len(dirs):
            return Path(dirs[video.dir_index].path)
        return None

    def absolute_path(self, video: Video) -> Path | None:
        """Resolve inside the captured root, never an index from a newer configuration."""
        from .paths import resolve_within

        root = self.root_for(video)
        return resolve_within(root, video.path) if root is not None else None

    def request_scan(self, force: bool = False) -> None:
        """Wake the scanner. ``force`` also re-reads unchanged folders.

        The fingerprint only notices file changes, so metadata arriving from a
        lookup needs the force flag or the scan would skip the re-read.
        """
        if force:
            with self._lock:
                self._signature = {}
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="library-scanner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    # -- internals --------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            timeout = self.scan_interval if self.auto_scan else None
            self._wake.wait(timeout)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self.scan()
            except Exception:
                log.exception("Library scan failed")

    def _apply_online(self, video: Video) -> None:
        """Fill gaps from the cached online lookup, and queue a missing one.

        Anything found locally wins: a .nfo and a poster.jpg were put there
        deliberately, and a fuzzy title match should not override them.
        """
        if self.metadata is None:
            return
        if not video.series_id:
            if video.category == "movies":
                self._apply_online_movie(video)
            return

        anime = video.category == "anime"
        info = self.metadata.cached_series(video.title, anime)
        if info is None:
            if self.enricher is not None and not self.metadata.has_looked_up(
                    video.title, anime):
                self.enricher.enqueue_series(video.title, anime)
            return

        episode = info.episodes.get(f"s{video.season or 0}e{video.episode or 0}") or {}
        title_changed = False
        if not video.has_nfo_title and info.title and info.title != video.title:
            # Keep series_id and lookup key on the parsed filename title so watch
            # progress, resume points, and tracker links stay stable across rescans.
            video.title = info.title
            title_changed = True
        if not video.episode_title and episode.get("title"):
            video.episode_title = episode["title"]
            title_changed = True
        if title_changed:
            video.name = display_name({
                "title": video.title,
                "episode": {"season": video.season, "episode": video.episode},
                "episode_title": video.episode_title,
            })
        if video.rating is None:
            video.rating = episode.get("rating") or info.rating
        if video.imdb_rating is None:
            video.imdb_rating = info.imdb_rating

        if not video.poster_path and info.poster_url:
            downloaded = self.metadata.artwork_path(info.poster_url)
            if downloaded is not None:
                video.poster_path = str(downloaded)
                video.has_poster = True

        if not video.backdrop_path and info.backdrop_url:
            downloaded = self.metadata.artwork_path(info.backdrop_url)
            if downloaded is not None:
                video.backdrop_path = str(downloaded)

        merged = dict(video.meta or {})
        merged.setdefault("plot", episode.get("summary") or info.summary)
        merged.setdefault("genres", info.genres)
        merged.setdefault("aired", episode.get("airdate") or "")
        if episode.get("runtime"):
            merged.setdefault("runtime", episode["runtime"])
        merged["source"] = info.source
        merged["imdb_id"] = info.imdb_id
        merged["series_plot"] = info.summary
        video.meta = merged

        if anime and info.mal_id:
            video.mal_id = info.mal_id
            if self.enricher is not None and video.episode:
                self.enricher.enqueue_skip(info.mal_id, video.episode)

    def _apply_online_movie(self, video: Video) -> None:
        info = self.metadata.cached_movie(video.title, video.year)
        if info is None:
            if (self.enricher is not None
                    and not self.metadata.has_looked_up_movie(video.title, video.year)):
                self.enricher.enqueue_movie(video.title, video.year)
            return

        if not video.has_nfo_title and info.title and info.title != video.title:
            video.title = info.title
            video.name = info.title
        if video.rating is None:
            video.rating = info.rating
        if video.imdb_rating is None:
            video.imdb_rating = info.imdb_rating
        if video.year is None:
            video.year = info.year
        if not video.poster_path and info.poster_url:
            downloaded = self.metadata.artwork_path(info.poster_url)
            if downloaded is not None:
                video.poster_path = str(downloaded)
                video.has_poster = True

        if not video.backdrop_path and info.backdrop_url:
            downloaded = self.metadata.artwork_path(info.backdrop_url)
            if downloaded is not None:
                video.backdrop_path = str(downloaded)

        merged = dict(video.meta or {})
        merged.setdefault("plot", info.summary)
        merged.setdefault("genres", info.genres)
        if info.runtime and not merged.get("runtime") and not merged.get("runtime_minutes"):
            merged["runtime_minutes"] = info.runtime
        merged["source"] = info.source
        merged["imdb_id"] = info.imdb_id
        video.meta = merged

    def _directory_signature(self, dirs) -> dict[str, tuple]:
        """Fingerprint file versions via os.scandir() to minimize FUSE/Termux syscalls."""
        signature: dict[str, tuple] = {}
        for entry in dirs:
            root_dir = entry.path
            digest = hashlib.sha256()
            stack = [root_dir]
            while stack:
                current = stack.pop()
                if self._stop.is_set():
                    return signature
                subdirs: list[str] = []
                files: list[tuple[str, int, int]] = []
                try:
                    with os.scandir(current) as it:
                        for item in it:
                            name = item.name
                            if item.is_dir(follow_symlinks=True):
                                if name not in SKIP_DIRS and not name.startswith("."):
                                    subdirs.append(item.path)
                            else:
                                try:
                                    st = item.stat()
                                except OSError:
                                    continue
                                files.append((item.path, st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
                for sub in sorted(subdirs, reverse=True):
                    stack.append(sub)
                for fpath, mtime_ns, size in sorted(files):
                    digest.update(f"{fpath}\0{mtime_ns}\0{size}\n".encode("utf-8"))
            signature[root_dir] = (digest.hexdigest(),)
        return signature

    def scan(self, force: bool = False) -> list[Video]:
        with self._lock:
            if self._scanning:
                return self._videos
            self._scanning = True
            dirs = list(self.media_dirs)
            version = self._dirs_version

        try:
            signature = self._directory_signature(dirs)
            with self._lock:
                unchanged = signature == self._signature and self._videos
            if unchanged and not force:
                return self.videos

            log.info("Scanning %d media director%s...",
                     len(dirs), "y" if len(dirs) == 1 else "ies")
            videos = self._walk(dirs)
            videos.sort(key=lambda v: v.modified_ts, reverse=True)

            with self._lock:
                if version != self._dirs_version or self._stop.is_set():
                    log.info("Media directories changed during the scan; discarding results")
                    return self._videos
                if self._identify is not None:
                    self._identify(videos)
                self._videos = videos
                self._by_id = {v.id: v for v in videos}
                self._listing = None
                self._signature = signature
                self._last_scan = datetime.datetime.now().timestamp()
                self._version += 1
                lib_version = self._version
            log.info("Indexed %d videos", len(videos))
            if self._save_catalog is not None:
                try:
                    self._save_catalog(videos)
                except Exception as exc:
                    log.debug("Catalog cache save skipped: %s", exc)
            if self.on_scan is not None:
                try:
                    self.on_scan(len(videos), lib_version)
                except Exception as exc:
                    log.debug("Scan callback skipped: %s", exc)
            if self.metadata is not None:
                # A scan is the one moment we know what the library still
                # contains, so it is when unused pictures can go.
                try:
                    self.metadata.prune_artwork()
                except Exception as exc:  # never let housekeeping fail a scan
                    log.debug("Artwork prune skipped: %s", exc)
            return videos
        finally:
            with self._lock:
                self._scanning = False

    def _apply_folder_fallback(self, drafts: list[dict]) -> None:
        """Keep files in a series/mixed subfolder grouped when names are missing or messy."""
        by_folder: dict[tuple[int, str], list[dict]] = {}
        for item in drafts:
            if item["folder"] and item["content_type"] != "movies":
                by_folder.setdefault((item["dir_index"], item["folder"]), []).append(item)

        for group in by_folder.values():
            folder_title = group[0]["folder_title"]
            folder_season = group[0]["folder_season"]

            # 1. Anonymous numbered filenames (01.mkv, Episode 02.mkv, S01E01.mkv) inherit folder name.
            for item in group:
                if item["kind_override"] == "movie":
                    continue
                if item["ep"] and item["anonymous_title"] and folder_title and not item["has_explicit_show"]:
                    item["parsed"]["title"] = folder_title
                    if item["ep"]["season"] == 1 and folder_season is not None:
                        item["ep"]["season"] = folder_season

            # 2. Identify whether siblings in this folder belong to one series.
            named_series = [
                item for item in group
                if item["ep"] and item["kind_override"] != "movie" and not item["anonymous_title"]
            ]
            if not named_series:
                named_series = [
                    item for item in group
                    if item["ep"] and item["kind_override"] != "movie" and item["parsed"]["title"]
                ]
            dominant_title = ""
            dominant_category = ""
            if named_series:
                title_counts: dict[str, int] = {}
                for item in named_series:
                    t = item["parsed"]["title"]
                    title_counts[t] = title_counts.get(t, 0) + 1
                dominant_title = max(title_counts, key=title_counts.get)
                dominant_category = next(
                    item["category"] for item in named_series
                    if item["parsed"]["title"] == dominant_title
                )
            elif any(item["kind_override"] == "series" for item in group):
                series_item = next(item for item in group if item["kind_override"] == "series")
                dominant_title = series_item["parsed"]["title"] or folder_title
                dominant_category = series_item["category"]

            unnumbered = [
                item for item in group
                if not item["ep"] and item["kind_override"] != "movie"
                and (item["parsed"]["year"] is None or item["kind_override"] == "series")
            ]
            should_group = bool(
                (dominant_title and unnumbered)
                or (len(group) >= 2 and len(unnumbered) >= 2 and folder_title)
                or any(item["kind_override"] == "series" and not item["ep"] for item in group)
            )
            if not should_group:
                continue

            series_title = dominant_title or folder_title
            if not series_title:
                continue
            max_ep = max((item["ep"]["episode"] for item in group if item["ep"]), default=0)
            next_ep = max_ep + 1
            for item in sorted(unnumbered, key=lambda d: d["filename"].lower()):
                orig_title = item["parsed"]["title"]
                if (orig_title and orig_title.lower() != series_title.lower()
                        and not _BARE_EP.fullmatch(orig_title)):
                    item["parsed"]["episode_title"] = item["parsed"]["episode_title"] or orig_title
                item["parsed"]["title"] = series_title
                season_num = folder_season if folder_season is not None else 1
                item["ep"] = {"season": season_num, "episode": next_ep}
                item["parsed"]["episode"] = item["ep"]
                next_ep += 1
                if item["category_override"]:
                    item["category"] = item["category_override"]
                elif dominant_category:
                    item["category"] = dominant_category
                else:
                    item["category"] = resolve_category(
                        item["content_type"], True,
                        anime_hint=is_anime_release(item["filename"], item["rel"]),
                    )

    @staticmethod
    def _has_real_unbracketed_title(filename: str) -> bool:
        """True when a filename leaves at least one non-noise word outside brackets."""
        stem = os.path.splitext(filename)[0]
        stripped = _BRACKETS.sub(" ", stem).replace("_", " ").replace(".", " ").replace("-", " ")
        cleaned = re.sub(r"\s+", " ", _NOISE.sub(" ", stripped)).strip(" -–—")
        return bool(cleaned and not cleaned.isdigit())

    def _is_confident_movie(self, filename: str, rel: str, parsed: dict) -> bool:
        """True when an untagged non-episodic file carries strong film evidence.

        Release markers alone (like DVDRip/BluRay) and bracket-only tag filenames
        are not enough without a release year or explicit Movies/Films folder.
        """
        parts = [part.strip().lower() for part in Path(rel).parts[:-1]]
        if any(part in _MOVIE_DIRS for part in parts):
            return True
        if self.metadata is not None and self.metadata.cached_movie(
            parsed.get("title", ""), parsed.get("year")
        ) is not None:
            return True
        return parsed.get("year") is not None and self._has_real_unbracketed_title(filename)

    def _walk(self, dirs) -> list[Video]:
        drafts: list[dict] = []
        artwork = ArtworkIndex()
        folder_nfo_cache: dict[tuple[str, Path], object] = {}
        for index, entry in enumerate(dirs):
            if entry.content_type in ("music", "books", "comics"):
                continue
            root_dir = entry.path
            base = Path(root_dir)
            root_key = os.path.normcase(str(base.resolve()))
            try:
                for root, dirs, files in os.walk(root_dir):
                    if self._stop.is_set():
                        return []
                    dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
                    for filename in files:
                        if os.path.splitext(filename)[1].lower() not in VIDEO_EXTENSIONS:
                            continue
                        full = Path(root) / filename
                        try:
                            stat = full.stat()
                        except OSError as exc:
                            log.debug("Skipping %s: %s", full, exc)
                            continue
                        if stat.st_size == 0:
                            continue
                        rel = full.relative_to(base).as_posix()
                        folder = str(Path(rel).parent.as_posix()) if "/" in rel else ""
                        folder_title, folder_season = _series_folder_info(rel)

                        parsed = parse_title(filename)
                        anonymous_title = _has_anonymous_title(filename)
                        if parsed["episode"] is None and folder and entry.content_type != "movies":
                            stem_clean = _NOISE.sub(" ", _BRACKETS.sub(" ", Path(filename).stem)).strip()
                            bare_match = _BARE_EP.fullmatch(stem_clean)
                            if bare_match:
                                parsed["episode"] = {
                                    "season": folder_season or 1,
                                    "episode": int(bare_match.group(1)),
                                }
                                anonymous_title = True

                        # Sidecar & folder .nfo metadata beats filename heuristics.
                        nfo_cache_key = (root_key, full.parent)
                        if nfo_cache_key not in folder_nfo_cache:
                            folder_nfo_cache[nfo_cache_key] = read_folder_nfo(full, base)
                        folder_nfo = folder_nfo_cache[nfo_cache_key]
                        nfo = read_nfo(full)
                        combined_nfo = _combine_nfo_meta(folder_nfo, nfo)
                        has_explicit_show = bool(
                            (nfo and (nfo.showtitle or nfo.root_tag == "tvshow"))
                            or (folder_nfo and (folder_nfo.showtitle or folder_nfo.root_tag == "tvshow"))
                        )
                        if combined_nfo is not None:
                            parsed = _merge_nfo(parsed, nfo, folder_nfo)

                        ep = parsed.get("episode") or None
                        cat_override = parsed.get("category_override") or ""
                        kind_override = parsed.get("kind_override") or ""
                        if cat_override:
                            category = cat_override
                        elif entry.content_type in ("mixed", "") and not ep and kind_override not in ("series", "movie"):
                            category = "movies" if self._is_confident_movie(filename, rel, parsed) else "unrecognized"
                        else:
                            category = resolve_category(
                                entry.content_type,
                                bool(ep) or kind_override == "series",
                                anime_hint=(bool(ep) or kind_override == "series") and is_anime_release(filename, rel),
                            )

                        drafts.append({
                            "entry": entry,
                            "root_key": root_key,
                            "dir_index": index,
                            "content_type": entry.content_type,
                            "full": full,
                            "rel": rel,
                            "folder": folder,
                            "filename": filename,
                            "stat": stat,
                            "parsed": parsed,
                            "ep": ep,
                            "category": category,
                            "folder_title": folder_title,
                            "folder_season": folder_season,
                            "anonymous_title": anonymous_title,
                            "has_explicit_show": has_explicit_show,
                            "category_override": cat_override,
                            "kind_override": kind_override,
                            "nfo": combined_nfo,
                        })
            except OSError as exc:
                log.warning("Could not scan %s: %s", root_dir, exc)

        self._apply_folder_fallback(drafts)

        videos: list[Video] = []
        for item in drafts:
            full = item["full"]
            parsed = item["parsed"]
            ep = item["ep"] or {}
            category = item["category"]
            nfo = item["nfo"]
            stat = item["stat"]
            poster = artwork.find(full, "poster")
            backdrop = artwork.find(full, "backdrop")
            modified = datetime.datetime.fromtimestamp(
                stat.st_mtime, tz=datetime.timezone.utc)
            is_series = bool(ep) or item["kind_override"] == "series"
            video = Video(
                id=_make_id(item["root_key"], item["rel"]),
                legacy_id=_make_id(item["dir_index"], item["rel"]),
                root_path=item["root_key"],
                has_nfo_title=bool(nfo and (nfo.title or nfo.showtitle)),
                name=display_name(parsed),
                title=parsed["title"],
                filename=item["filename"],
                path=item["rel"],
                dir_index=item["dir_index"],
                folder=item["folder"],
                content_type=item["content_type"],
                category=category,
                # Only episodes form a series; a movie stands alone.
                series_id=series_key(category, parsed["title"]) if is_series else "",
                size=stat.st_size,
                size_human=human_size(stat.st_size),
                modified=modified.isoformat(),
                modified_ts=stat.st_mtime,
                extension=full.suffix.lstrip(".").lower(),
                episode_title=parsed["episode_title"],
                year=parsed["year"],
                rating=nfo.rating if nfo else None,
                has_poster=poster is not None,
                meta=nfo.to_dict() if nfo else None,
                poster_path=str(poster) if poster else "",
                backdrop_path=str(backdrop) if backdrop else "",
                season=ep.get("season"),
                episode=ep.get("episode"),
            )
            self._apply_online(video)
            videos.append(video)
        return videos
