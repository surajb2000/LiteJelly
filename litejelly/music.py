"""Audio library scanner, cached FFprobe tag reader, and album/artist index."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .paths import prune_cache_bytes

try:
    import mutagen  # type: ignore[import-not-found]
    MUTAGEN_AVAILABLE = True
    MUTAGEN_VERSION = str(getattr(mutagen, "version_string", "") or "")
except ImportError:
    mutagen = None  # type: ignore[assignment]
    MUTAGEN_AVAILABLE = False
    MUTAGEN_VERSION = ""

log = logging.getLogger("litejelly.music")

AUDIO_EXTENSIONS = {
    ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav",
    ".wma", ".ape", ".wv", ".dsf", ".dff", ".aiff", ".aif",
}

BROWSER_TRANSCODE_EXTS = {".wma", ".ape", ".wv", ".dsf", ".dff", ".aiff", ".aif"}
LOSSLESS_EXTS = {".flac", ".wav", ".ape", ".wv", ".dsf", ".dff", ".aiff", ".aif"}
LOSSLESS_CODECS = {"flac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "wavpack", "ape", "dsd_lsbf", "dsd_msbf", "dsd_lsbf_planar", "dsd_msbf_planar"}
MUSIC_COVER_CACHE_BYTES = 128 * 1024 * 1024

AUDIO_MIMES = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg; codecs=opus",
    ".wav": "audio/wav",
    ".wma": "audio/x-ms-wma",
    ".ape": "audio/x-ape",
    ".wv": "audio/x-wavpack",
    ".dsf": "audio/x-dsf",
    ".dff": "audio/x-dff",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
}


def format_quality_badge(
    ext: str,
    *,
    codec: str = "",
    sample_rate: int = 0,
    bit_depth: int = 0,
    bitrate: int = 0,
) -> tuple[bool, bool, str]:
    """Return ``(lossless, hi_res, label)`` for an audio track."""
    clean_ext = str(ext or "").lower().lstrip(".")
    clean_codec = str(codec or "").lower()
    lossless = (f".{clean_ext}" in LOSSLESS_EXTS) or (clean_codec in LOSSLESS_CODECS)
    hi_res = bool(lossless and (bit_depth >= 24 or sample_rate > 48000))
    label_codec = clean_codec.upper() if clean_codec and not clean_codec.startswith("pcm_") else clean_ext.upper()
    if lossless and sample_rate > 0:
        khz = f"{sample_rate / 1000:.1f}".rstrip("0").rstrip(".")
        if bit_depth > 0:
            return lossless, hi_res, f"{bit_depth}-bit/{khz} kHz {label_codec}".strip()
        return lossless, hi_res, f"{khz} kHz {label_codec}".strip()
    if bitrate > 0:
        kbps = round(bitrate / 1000) if bitrate > 2000 else round(bitrate)
        return lossless, hi_res, f"{kbps} kbps {label_codec}".strip()
    return lossless, hi_res, label_codec

COVER_NAMES = (
    "cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
    "folder.jpg", "folder.jpeg", "folder.png", "folder.webp",
    "front.jpg", "front.jpeg", "front.png", "album.jpg", "album.png",
)

SKIP_DIRS = {".cache", ".thumbnails", "@eaDir", "$RECYCLE.BIN", "System Volume Information"}

_TRACK_PREFIX_RE = re.compile(r"^\s*(\d{1,3})\s*[-._)\]]+\s*(.+)$")
_LRC_TIME_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_TAG_CACHE_FILE = "music_tags.json"


def find_lyrics_path(track_path: str) -> str:
    """Return sidecar ``.lrc`` path beside an audio file if one exists."""
    p = Path(track_path)
    for ext in (".lrc", ".LRC"):
        cand = p.with_suffix(ext)
        if cand.is_file():
            return str(cand)
    return ""


def extract_embedded_lyrics(track_path: str) -> str:
    """Read embedded lyrics from FLAC/MP3/M4A/OGG tags when mutagen is installed."""
    if not MUTAGEN_AVAILABLE or mutagen is None:
        return ""
    try:
        audio = mutagen.File(track_path)
    except Exception:
        return ""
    tags = getattr(audio, "tags", None)
    if not tags:
        return ""
    try:
        # Vorbis comments (FLAC / OGG / Opus)
        for key in ("lyrics", "unsyncedlyrics"):
            val = tags.get(key) or tags.get(key.upper())
            if val:
                raw = val[0] if isinstance(val, (list, tuple)) else val
                text = str(raw).strip()
                if text:
                    return text
        # MP4 / M4A ©lyr
        mp4_val = tags.get("\xa9lyr")
        if mp4_val:
            raw = mp4_val[0] if isinstance(mp4_val, (list, tuple)) else mp4_val
            text = str(raw).strip()
            if text:
                return text
        # ID3 SYLT (synced) first, then USLT (unsynced)
        for key in list(tags.keys()):
            low = str(key).lower()
            if low.startswith("sylt"):
                frame = tags[key]
                entries = getattr(frame, "text", None) or []
                lrc_lines = []
                for item in entries:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        txt, ms = str(item[0]).strip(), int(item[1] or 0)
                        if txt:
                            mins, rem_ms = divmod(max(0, ms), 60000)
                            secs, centi = divmod(rem_ms, 1000)
                            lrc_lines.append(f"[{mins:02d}:{secs:02d}.{centi // 10:02d}]{txt}")
                if lrc_lines:
                    return "\n".join(lrc_lines)
        for key in list(tags.keys()):
            if str(key).lower().startswith("uslt"):
                frame = tags[key]
                text = str(getattr(frame, "text", "") or "").strip()
                if text:
                    return text
    except Exception:
        return ""
    return ""


def parse_lrc(text: str) -> dict[str, Any]:
    """Parse LRC synced lyrics into ordered ``{synced, lines}`` payload."""
    timed: list[dict[str, Any]] = []
    plain: list[dict[str, Any]] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matches = list(_LRC_TIME_RE.finditer(line))
        if not matches:
            # Skip LRC metadata tags like [ar:Artist], [ti:Title].
            if re.match(r"^\[[a-zA-Z]{2,}:", line):
                continue
            plain.append({"time": None, "text": line})
            continue
        content = _LRC_TIME_RE.sub("", line).strip()
        for m in matches:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac_raw = m.group(3) or "0"
            frac = int(frac_raw) / (10 ** len(frac_raw))
            timed.append({"time": round(mins * 60 + secs + frac, 2), "text": content})
    if timed:
        timed.sort(key=lambda item: item["time"])
        return {"synced": True, "lines": timed}
    return {"synced": False, "lines": plain}


_LYRICS_MISS_TTL_SEC = 7 * 24 * 3600
_LYRICS_HIT_TTL_SEC = 365 * 24 * 3600
_LYRICS_CACHE_MAX_BYTES = 16 * 1024 * 1024
_UNKNOWN_ARTISTS = {"", "unknown", "unknown artist", "various", "various artists"}


def _lyrics_cache_key(artist: str, title: str, album: str, duration: float) -> str:
    dur_bucket = int(round(duration)) if duration and duration > 0 else 0
    raw = f"{artist.strip().lower()}\0{title.strip().lower()}\0{album.strip().lower()}\0{dur_bucket}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _lrclib_get_json(url: str, timeout: float = 5.0) -> tuple[int, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"LiteJelly/{__import__('litejelly').__version__} (+https://github.com/surajb2000/LiteJelly)",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(512 * 1024).decode("utf-8", errors="replace")
            return status, json.loads(body) if body.strip() else None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0, None


def _pick_lrclib_result(data: Any, title: str, artist: str, duration: float) -> tuple[str, bool]:
    """Return ``(raw_lyrics_text, from_synced)`` from an LRCLIB track dict or search list."""
    if isinstance(data, dict):
        synced = str(data.get("syncedLyrics") or "").strip()
        plain = str(data.get("plainLyrics") or "").strip()
        if synced:
            return synced, True
        if plain:
            return plain, False
        return "", False
    if isinstance(data, list):
        t_low = title.strip().lower()
        a_low = artist.strip().lower()
        best_score = -1
        best_text = ""
        best_synced = False
        for item in data[:12]:
            if not isinstance(item, dict):
                continue
            synced = str(item.get("syncedLyrics") or "").strip()
            plain = str(item.get("plainLyrics") or "").strip()
            if not synced and not plain:
                continue
            it_title = str(item.get("trackName") or item.get("name") or "").strip().lower()
            it_artist = str(item.get("artistName") or "").strip().lower()
            if t_low and it_title and t_low not in it_title and it_title not in t_low:
                continue
            if a_low and it_artist and a_low not in it_artist and it_artist not in a_low:
                continue
            score = 10 if synced else 4
            if it_title == t_low:
                score += 4
            if it_artist == a_low:
                score += 4
            item_dur = item.get("duration")
            if duration > 0 and isinstance(item_dur, (int, float)):
                diff = abs(float(item_dur) - duration)
                if diff <= 3:
                    score += 5
                elif diff <= 10:
                    score += 2
                elif diff > 30:
                    score -= 4
            if score > best_score:
                best_score = score
                best_text = synced or plain
                best_synced = bool(synced)
        return best_text, best_synced
    return "", False


def fetch_online_lyrics(
    artist: str,
    title: str,
    *,
    album: str = "",
    duration: float = 0.0,
    cache_dir: Path | None = None,
    refresh: bool = False,
    timeout: float = 5.0,
    fetcher=None,
) -> dict[str, Any]:
    """Fetch synced/plain lyrics from LRCLIB with local JSON caching.

    Negative misses are cached for 7 days; transient offline/network errors
    are returned as ``offline=True`` without polluting the cache.
    """
    clean_artist = str(artist or "").strip()
    clean_title = str(title or "").strip()
    clean_album = str(album or "").strip()
    if not clean_title or clean_artist.lower() in _UNKNOWN_ARTISTS:
        return {"found": False, "synced": False, "lines": []}

    cache_file: Path | None = None
    now = time.time()
    if cache_dir is not None:
        cdir = Path(cache_dir) / "lyrics_cache"
        cache_file = cdir / f"{_lyrics_cache_key(clean_artist, clean_title, clean_album, duration)}.json"
        if not refresh and cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                ts = float(cached.get("fetched_at") or 0)
                ttl = _LYRICS_HIT_TTL_SEC if cached.get("found") else _LYRICS_MISS_TTL_SEC
                if now - ts < ttl:
                    if cached.get("found"):
                        return {
                            "found": True,
                            "source": str(cached.get("source") or "lrclib"),
                            "synced": bool(cached.get("synced")),
                            "lines": list(cached.get("lines") or []),
                        }
                    return {"found": False, "synced": False, "lines": []}
            except (OSError, ValueError, TypeError):
                pass

    http_get = fetcher or _lrclib_get_json
    params: dict[str, str] = {"artist_name": clean_artist, "track_name": clean_title}
    if clean_album:
        params["album_name"] = clean_album
    if duration and duration > 0:
        params["duration"] = str(int(round(duration)))
    status, data = http_get(
        "https://lrclib.net/api/get?" + urllib.parse.urlencode(params),
        timeout=timeout,
    )
    saw_network_err = status == 0
    raw_lyrics, _ = _pick_lrclib_result(data, clean_title, clean_artist, duration) if status == 200 else ("", False)

    if not raw_lyrics and status in (200, 404):
        search_params = {"artist_name": clean_artist, "track_name": clean_title}
        s_status, s_data = http_get(
            "https://lrclib.net/api/search?" + urllib.parse.urlencode(search_params),
            timeout=timeout,
        )
        if s_status == 0:
            saw_network_err = True
        elif s_status == 200:
            raw_lyrics, _ = _pick_lrclib_result(s_data, clean_title, clean_artist, duration)

    if raw_lyrics:
        parsed = parse_lrc(raw_lyrics)
        result = {"found": True, "source": "lrclib", **parsed}
        if cache_file is not None:
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(
                    json.dumps({**result, "fetched_at": now}, ensure_ascii=False),
                    encoding="utf-8",
                )
                prune_cache_bytes(cache_file.parent, _LYRICS_CACHE_MAX_BYTES)
            except OSError:
                pass
        return result

    if saw_network_err:
        return {"found": False, "synced": False, "lines": [], "offline": True}

    if cache_file is not None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps({"found": False, "synced": False, "lines": [], "fetched_at": now}),
                encoding="utf-8",
            )
            prune_cache_bytes(cache_file.parent, _LYRICS_CACHE_MAX_BYTES)
        except OSError:
            pass
    return {"found": False, "synced": False, "lines": []}


def _make_id(root_key: str, rel_path: str) -> str:
    return hashlib.sha256(f"music\0{root_key}\0{rel_path}".encode("utf-8")).hexdigest()[:16]


def _make_album_id(album_artist: str, album: str) -> str:
    norm = f"{album_artist.strip().lower()}\0{album.strip().lower()}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _parse_int_pair(raw: Any) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    head = text.split("/", 1)[0].strip()
    return int(head) if head.isdigit() else 0


def _parse_year(raw: Any) -> int | None:
    text = str(raw or "").strip()
    match = re.search(r"\b(19\d{2}|20\d{2})\b", text)
    return int(match.group(1)) if match else None


def _parse_replaygain_db(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?)", text)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if val != val:  # NaN
        return None
    return max(-24.0, min(24.0, round(val, 2)))


def _parse_replaygain_peak(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if val != val or val <= 0.0:
        return None
    return min(2.0, round(val, 4))


def _parse_filename_meta(rel_path: str) -> dict[str, Any]:
    """Derive sensible artist/album/track/title fallbacks from folder layout."""
    p = Path(rel_path)
    stem = p.stem.replace("_", " ").strip()
    track_no = 0
    title = stem
    m = _TRACK_PREFIX_RE.match(stem)
    if m:
        track_no = int(m.group(1))
        title = m.group(2).strip() or stem
    artist = ""
    album = ""
    if " - " in title and len(p.parts) <= 2:
        left, right = title.split(" - ", 1)
        if left.strip() and right.strip():
            artist, title = left.strip(), right.strip()
    parts = p.parts[:-1]
    if len(parts) >= 2:
        artist = artist or parts[-2].strip()
        album = parts[-1].strip()
    elif len(parts) == 1:
        album = parts[0].strip()
    return {
        "title": title or p.stem,
        "artist": artist or "Unknown Artist",
        "album": album or "Singles",
        "album_artist": artist or "Unknown Artist",
        "track_no": track_no,
        "disc_no": 0,
        "year": None,
        "genre": "",
        "duration": 0.0,
    }


def _find_folder_cover(folder: Path, stop_root: Path) -> str:
    """Locate cover artwork in the track folder (or its parent album folder)."""
    current = folder
    root_resolved = stop_root.resolve()
    for _ in range(2):
        try:
            entries = {entry.name.lower(): entry.path for entry in os.scandir(current) if entry.is_file()}
        except OSError:
            break
        for name in COVER_NAMES:
            hit = entries.get(name)
            if hit:
                return hit
        if current.resolve() == root_resolved:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return ""


@dataclass
class MusicTrack:
    id: str
    title: str
    artist: str
    album: str
    album_artist: str
    album_id: str
    track_no: int
    disc_no: int
    year: int | None
    genre: str
    duration: float
    mime: str
    size: int
    mtime: float
    extension: str
    folder: str
    dir_index: int
    path: str
    root_path: str
    cover_path: str = ""
    has_cover: bool = False
    sample_rate: int = 0
    bit_depth: int = 0
    bitrate: int = 0
    codec: str = ""
    lossless: bool = False
    hi_res: bool = False
    quality_badge: str = ""
    needs_transcode: bool = False
    rg_track_gain: float | None = None
    rg_album_gain: float | None = None
    rg_track_peak: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for internal in ("path", "root_path", "cover_path"):
            data.pop(internal, None)
        return data


class MusicLibrary:
    """Thread-safe in-memory audio catalog backed by a cached FFprobe tag file."""

    def __init__(
        self,
        media_dirs: list,
        *,
        cache_dir: Path | None = None,
        ffprobe_bin: str = "",
        ffmpeg_bin: str = "",
    ) -> None:
        self._lock = threading.RLock()
        self._scan_cv = threading.Condition(threading.Lock())
        self._scanning = False
        self._rescan_pending = False
        self.media_dirs = list(media_dirs or [])
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.ffprobe_bin = str(ffprobe_bin or "")
        self.ffmpeg_bin = str(ffmpeg_bin or "")
        self._tracks: list[MusicTrack] = []
        self._by_id: dict[str, MusicTrack] = {}
        self._tag_cache: dict[str, dict[str, Any]] = {}
        self._load_tag_cache()

    @property
    def has_dirs(self) -> bool:
        return any(getattr(d, "content_type", "") == "music" for d in self.media_dirs)

    @property
    def tracks(self) -> list[MusicTrack]:
        with self._lock:
            return list(self._tracks)

    def get(self, track_id: str) -> MusicTrack | None:
        with self._lock:
            return self._by_id.get(str(track_id or ""))

    def reconfigure(
        self,
        media_dirs: list,
        *,
        cache_dir: Path | None = None,
        ffprobe_bin: str = "",
        ffmpeg_bin: str = "",
    ) -> None:
        with self._lock:
            self.media_dirs = list(media_dirs or [])
            self.cache_dir = Path(cache_dir) if cache_dir else None
            self.ffprobe_bin = str(ffprobe_bin or "")
            self.ffmpeg_bin = str(ffmpeg_bin or "")
            self._load_tag_cache()
        with self._scan_cv:
            if self._scanning:
                self._rescan_pending = True

    def _cache_path(self) -> Path | None:
        return (self.cache_dir / _TAG_CACHE_FILE) if self.cache_dir else None

    def _load_tag_cache(self) -> None:
        path = self._cache_path()
        if path is None or not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._tag_cache = raw
        except (OSError, json.JSONDecodeError):
            self._tag_cache = {}

    def _save_tag_cache(self) -> None:
        path = self._cache_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._tag_cache), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            log.debug("Could not persist music tag cache: %s", exc)

    def _extract_mutagen_cover(self, audio_file: Any, full_path: Path) -> str:
        if self.cache_dir is None:
            return ""
        raw_bytes: bytes | None = None
        mime = "image/jpeg"
        try:
            pics = getattr(audio_file, "pictures", None)
            if pics:
                raw_bytes = bytes(pics[0].data)
                mime = str(getattr(pics[0], "mime", "") or mime).lower()
            elif getattr(audio_file, "tags", None):
                tags = audio_file.tags
                for key in list(tags.keys()):
                    low = str(key).lower()
                    if low.startswith("apic"):
                        frame = tags[key]
                        raw_bytes = bytes(frame.data)
                        mime = str(getattr(frame, "mime", "") or mime).lower()
                        break
                    if low == "covr" and tags[key]:
                        item = tags[key][0]
                        raw_bytes = bytes(item)
                        fmt = getattr(item, "imageformat", 0)
                        mime = "image/png" if fmt == 14 else "image/jpeg"
                        break
        except Exception:
            return ""
        if not raw_bytes:
            return ""
        suffix = ".png" if "png" in mime else (".webp" if "webp" in mime else ".jpg")
        digest = hashlib.sha256(str(full_path).encode("utf-8")).hexdigest()[:24]
        cover_dir = self.cache_dir / "music_covers"
        out_path = cover_dir / f"{digest}{suffix}"
        try:
            cover_dir.mkdir(parents=True, exist_ok=True)
            if not out_path.is_file():
                out_path.write_bytes(raw_bytes)
                prune_cache_bytes(cover_dir, MUSIC_COVER_CACHE_BYTES)
            return str(out_path)
        except OSError:
            return ""

    def _probe_with_mutagen(self, full_path: Path) -> tuple[dict[str, Any], str] | None:
        if not MUTAGEN_AVAILABLE or mutagen is None:
            return None
        try:
            audio = mutagen.File(str(full_path), easy=False)
            easy = mutagen.File(str(full_path), easy=True)
        except Exception:
            return None
        if audio is None:
            return None

        def _first(key: str) -> str:
            if easy is None:
                return ""
            val = easy.get(key)
            if isinstance(val, (list, tuple)) and val:
                return str(val[0]).strip()
            return str(val).strip() if val is not None else ""

        info = getattr(audio, "info", None)
        duration = float(getattr(info, "length", 0.0) or 0.0)
        sample_rate = int(getattr(info, "sample_rate", 0) or 0)
        bit_depth = int(getattr(info, "bits_per_sample", 0) or 0)
        bitrate = int(getattr(info, "bitrate", 0) or 0)
        codec = str(getattr(info, "codec", "") or type(audio).__name__.replace("MP4", "alac" if bit_depth else "aac")).lower()
        def _raw_tag(name: str) -> str:
            raw_tags = getattr(audio, "tags", None)
            if not raw_tags:
                return ""
            for cand in (name, name.upper(), f"TXXX:{name.upper()}", f"TXXX:{name}",
                         f"----:com.apple.iTunes:{name.upper()}", f"----:com.apple.iTunes:{name}"):
                val = raw_tags.get(cand)
                if val is None:
                    continue
                if isinstance(val, (list, tuple)) and val:
                    item = val[0]
                    return item.decode("utf-8", "replace").strip() if isinstance(item, (bytes, bytearray)) else str(item).strip()
                text_attr = getattr(val, "text", None)
                if text_attr:
                    return str(text_attr[0]).strip()
                return str(val).strip()
            return ""

        tags = {
            "title": _first("title"),
            "artist": _first("artist"),
            "album": _first("album"),
            "album_artist": _first("albumartist"),
            "track_no": _parse_int_pair(_first("tracknumber")),
            "disc_no": _parse_int_pair(_first("discnumber")),
            "year": _parse_year(_first("date") or _first("originaldate")),
            "genre": _first("genre"),
            "duration": round(max(0.0, duration), 2),
            "sample_rate": sample_rate,
            "bit_depth": bit_depth,
            "bitrate": bitrate,
            "codec": codec,
            "rg_track_gain": _parse_replaygain_db(_raw_tag("replaygain_track_gain")),
            "rg_album_gain": _parse_replaygain_db(_raw_tag("replaygain_album_gain")),
            "rg_track_peak": _parse_replaygain_peak(_raw_tag("replaygain_track_peak")),
        }
        embedded_cover = self._extract_mutagen_cover(audio, full_path)
        return tags, embedded_cover

    def _extract_ffmpeg_cover(self, full_path: Path) -> str:
        if self.cache_dir is None or not self.ffmpeg_bin:
            return ""
        digest = hashlib.sha256(str(full_path).encode("utf-8")).hexdigest()[:24]
        cover_dir = self.cache_dir / "music_covers"
        out_path = cover_dir / f"{digest}.jpg"
        try:
            cover_dir.mkdir(parents=True, exist_ok=True)
            if out_path.is_file() and out_path.stat().st_size > 0:
                return str(out_path)
            proc = subprocess.run(
                [
                    self.ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(full_path), "-an", "-map", "0:v:0", "-frames:v", "1",
                    "-c:v", "mjpeg", "-q:v", "3", str(out_path),
                ],
                capture_output=True,
                timeout=8.0,
                check=False,
            )
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                prune_cache_bytes(cover_dir, MUSIC_COVER_CACHE_BYTES)
                return str(out_path)
            if out_path.is_file():
                out_path.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError):
            return ""
        return ""

    def _probe_tags(self, full_path: Path, size: int, mtime: float) -> tuple[dict[str, Any], str]:
        key = f"{full_path}"
        cached = self._tag_cache.get(key)
        if cached and cached.get("size") == size and cached.get("mtime") == mtime:
            if cached.get("v") == 4:
                return cached.get("tags") or {}, str(cached.get("cover") or "")

        mut_res = self._probe_with_mutagen(full_path)
        if mut_res is not None:
            tags, emb_cover = mut_res
            if not emb_cover:
                emb_cover = self._extract_ffmpeg_cover(full_path)
            self._tag_cache[key] = {"v": 4, "size": size, "mtime": mtime, "tags": tags, "cover": emb_cover}
            return tags, emb_cover

        if not self.ffprobe_bin:
            return {}, ""
        try:
            proc = subprocess.run(
                [
                    self.ffprobe_bin, "-v", "quiet", "-print_format", "json",
                    "-show_format", "-show_streams", str(full_path),
                ],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout:
                return {}, ""
            data = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            return {}, ""
        fmt = data.get("format") or {}
        streams = data.get("streams") if isinstance(data.get("streams"), list) else []
        audio_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
        stream = audio_streams[0] if audio_streams else (streams[0] if streams and isinstance(streams[0], dict) else {})
        has_pic = any(
            isinstance(s, dict) and (
                s.get("codec_type") == "video"
                or (isinstance(s.get("disposition"), dict) and s["disposition"].get("attached_pic") == 1)
            )
            for s in streams
        )
        raw_tags = {str(k).lower(): str(v).strip() for k, v in (fmt.get("tags") or {}).items() if v is not None}
        if not raw_tags and isinstance(stream.get("tags"), dict):
            raw_tags = {str(k).lower(): str(v).strip() for k, v in stream["tags"].items() if v is not None}
        try:
            duration = max(0.0, float(fmt.get("duration") or stream.get("duration") or 0.0))
        except (TypeError, ValueError):
            duration = 0.0
        try:
            sample_rate = int(stream.get("sample_rate") or 0)
        except (TypeError, ValueError):
            sample_rate = 0
        try:
            bit_depth = int(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample") or 0)
        except (TypeError, ValueError):
            bit_depth = 0
        try:
            bitrate = int(stream.get("bit_rate") or fmt.get("bit_rate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        codec = str(stream.get("codec_name") or "").lower()
        tags = {
            "title": raw_tags.get("title", ""),
            "artist": raw_tags.get("artist", ""),
            "album": raw_tags.get("album", ""),
            "album_artist": raw_tags.get("album_artist") or raw_tags.get("albumartist") or "",
            "track_no": _parse_int_pair(raw_tags.get("track") or raw_tags.get("tracknumber")),
            "disc_no": _parse_int_pair(raw_tags.get("disc") or raw_tags.get("discnumber")),
            "year": _parse_year(raw_tags.get("date") or raw_tags.get("year") or raw_tags.get("originaldate")),
            "genre": raw_tags.get("genre", ""),
            "duration": round(duration, 2),
            "sample_rate": sample_rate,
            "bit_depth": bit_depth,
            "bitrate": bitrate,
            "codec": codec,
            "rg_track_gain": _parse_replaygain_db(raw_tags.get("replaygain_track_gain")),
            "rg_album_gain": _parse_replaygain_db(raw_tags.get("replaygain_album_gain")),
            "rg_track_peak": _parse_replaygain_peak(raw_tags.get("replaygain_track_peak")),
        }
        emb_cover = self._extract_ffmpeg_cover(full_path) if has_pic else ""
        self._tag_cache[key] = {"v": 4, "size": size, "mtime": mtime, "tags": tags, "cover": emb_cover}
        return tags, emb_cover

    def scan(self, force: bool = False) -> list[MusicTrack]:
        with self._scan_cv:
            if self._scanning:
                if force:
                    self._rescan_pending = True
                while self._scanning:
                    self._scan_cv.wait()
                return self.tracks
            self._scanning = True
        try:
            while True:
                tracks = self._scan_inner(force=force)
                with self._scan_cv:
                    if self._rescan_pending:
                        self._rescan_pending = False
                        force = True
                        continue
                    self._scanning = False
                    self._scan_cv.notify_all()
                    return tracks
        except BaseException:
            with self._scan_cv:
                self._scanning = False
                self._scan_cv.notify_all()
            raise

    def _scan_inner(self, force: bool = False) -> list[MusicTrack]:
        del force
        with self._lock:
            dirs = list(self.media_dirs)
        tracks: list[MusicTrack] = []
        cover_cache: dict[Path, str] = {}
        dirty = False
        for index, entry in enumerate(dirs):
            if getattr(entry, "content_type", "") != "music":
                continue
            base = Path(entry.path)
            if not base.is_dir():
                continue
            root_key = os.path.normcase(str(base.resolve()))
            try:
                for root, subdirs, files in os.walk(base):
                    subdirs[:] = sorted(d for d in subdirs if d not in SKIP_DIRS and not d.startswith("."))
                    folder_path = Path(root)
                    for filename in sorted(files):
                        ext = os.path.splitext(filename)[1].lower()
                        if ext not in AUDIO_EXTENSIONS:
                            continue
                        full = folder_path / filename
                        try:
                            stat = full.stat()
                        except OSError:
                            continue
                        if stat.st_size <= 0:
                            continue
                        rel = full.relative_to(base).as_posix()
                        fallback = _parse_filename_meta(rel)
                        before_len = len(self._tag_cache)
                        probed, embedded_cover = self._probe_tags(full, stat.st_size, stat.st_mtime)
                        if len(self._tag_cache) != before_len:
                            dirty = True

                        title = probed.get("title") or fallback["title"]
                        artist = probed.get("artist") or fallback["artist"]
                        album = probed.get("album") or fallback["album"]
                        album_artist = probed.get("album_artist") or artist
                        track_no = int(probed.get("track_no") or fallback["track_no"] or 0)
                        disc_no = int(probed.get("disc_no") or fallback["disc_no"] or 0)
                        year = probed.get("year") or fallback["year"]
                        genre = str(probed.get("genre") or "")
                        duration = float(probed.get("duration") or 0.0)
                        sample_rate = int(probed.get("sample_rate") or 0)
                        bit_depth = int(probed.get("bit_depth") or 0)
                        bitrate = int(probed.get("bitrate") or 0)
                        codec = str(probed.get("codec") or "").lower()
                        lossless, hi_res, quality_badge = format_quality_badge(
                            ext, codec=codec, sample_rate=sample_rate, bit_depth=bit_depth, bitrate=bitrate,
                        )
                        needs_transcode = ext in BROWSER_TRANSCODE_EXTS

                        if folder_path not in cover_cache:
                            cover_cache[folder_path] = _find_folder_cover(folder_path, base)
                        cover_path = embedded_cover if (embedded_cover and Path(embedded_cover).is_file()) else cover_cache[folder_path]

                        tracks.append(MusicTrack(
                            id=_make_id(root_key, rel),
                            title=title,
                            artist=artist,
                            album=album,
                            album_artist=album_artist,
                            album_id=_make_album_id(album_artist, album),
                            track_no=track_no,
                            disc_no=disc_no,
                            year=year,
                            genre=genre,
                            duration=duration,
                            mime=AUDIO_MIMES.get(ext, "application/octet-stream"),
                            size=stat.st_size,
                            mtime=stat.st_mtime,
                            extension=ext.lstrip("."),
                            folder=str(Path(rel).parent.as_posix()) if "/" in rel else "",
                            dir_index=index,
                            path=str(full),
                            root_path=root_key,
                            cover_path=cover_path,
                            has_cover=bool(cover_path),
                            sample_rate=sample_rate,
                            bit_depth=bit_depth,
                            bitrate=bitrate,
                            codec=codec,
                            lossless=lossless,
                            hi_res=hi_res,
                            quality_badge=quality_badge,
                            needs_transcode=needs_transcode,
                            rg_track_gain=probed.get("rg_track_gain"),
                            rg_album_gain=probed.get("rg_album_gain"),
                            rg_track_peak=probed.get("rg_track_peak"),
                        ))
            except OSError as exc:
                log.warning("Could not scan music directory %s: %s", entry.path, exc)

        tracks.sort(key=lambda t: (t.album_artist.lower(), t.album.lower(), t.disc_no, t.track_no, t.title.lower()))
        with self._lock:
            self._tracks = tracks
            self._by_id = {t.id: t for t in tracks}
        if dirty:
            self._save_tag_cache()
        if tracks:
            log.info("Indexed %d audio tracks", len(tracks))
        return tracks


def build_music_payload(tracks: list[MusicTrack]) -> dict[str, Any]:
    """Build grouped albums, artists, and tracks JSON for /api/music/library."""
    albums_map: dict[str, dict[str, Any]] = {}
    artists_map: dict[str, dict[str, Any]] = {}
    for t in tracks:
        alb = albums_map.get(t.album_id)
        if alb is None:
            alb = {
                "id": t.album_id,
                "title": t.album,
                "artist": t.album_artist,
                "year": t.year,
                "cover_track_id": t.id if t.has_cover else "",
                "has_cover": t.has_cover,
                "track_count": 0,
                "duration": 0.0,
            }
            albums_map[t.album_id] = alb
        elif not alb["has_cover"] and t.has_cover:
            alb["has_cover"] = True
            alb["cover_track_id"] = t.id
        if alb["year"] is None and t.year is not None:
            alb["year"] = t.year
        alb["track_count"] += 1
        alb["duration"] = round(alb["duration"] + t.duration, 2)

        art_key = t.album_artist.strip().lower()
        art = artists_map.get(art_key)
        if art is None:
            art = {
                "name": t.album_artist,
                "album_ids": set(),
                "track_count": 0,
                "cover_track_id": t.id if t.has_cover else "",
            }
            artists_map[art_key] = art
        elif not art["cover_track_id"] and t.has_cover:
            art["cover_track_id"] = t.id
        art["album_ids"].add(t.album_id)
        art["track_count"] += 1

    albums = sorted(albums_map.values(), key=lambda a: (a["title"].lower(), a["artist"].lower()))
    artists = sorted(
        (
            {
                "name": a["name"],
                "album_count": len(a["album_ids"]),
                "track_count": a["track_count"],
                "cover_track_id": a["cover_track_id"],
            }
            for a in artists_map.values()
        ),
        key=lambda a: a["name"].lower(),
    )
    return {
        "tracks": [t.to_dict() for t in tracks],
        "albums": albums,
        "artists": artists,
    }
