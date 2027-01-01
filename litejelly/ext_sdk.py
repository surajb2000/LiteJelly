"""Aniyomi-style extension SDK for LiteJelly sources and hoster extractors.

Provides data models, safe SSRF-validated HTTP client helpers, reusable media
link extractors, and optional pip dependency introspection without requiring any
external packages at baseline.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from http.cookiejar import CookieJar
import json
import re
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlencode, urljoin
import urllib.request
import zlib

from . import ext_crypto
from .ext_crypto import ExtensionDependencyError
from .ext_dom import BS4_AVAILABLE, BS4_VERSION, ExtDocument, require_bs4
from .net import open_remote, validate_remote_url

SDK_VERSION = 1

_M3U8_RE = re.compile(r"""https?://[^\s"'<>]+?\.m3u8(?:\?[^\s"'<>]*)?""", re.IGNORECASE)
_MP4_RE = re.compile(r"""https?://[^\s"'<>]+?\.(?:mp4|webm|mkv)(?:\?[^\s"'<>]*)?""", re.IGNORECASE)
_EXT_SAFE_MIME_VIDEO = ("mp4", "webm", "hls", "m3u8", "mkv")
MAX_DECODED_BODY_BYTES = 32 * 1024 * 1024
_READ_CHUNK_BYTES = 65536


def _read_bounded(resp, max_bytes: int = MAX_DECODED_BODY_BYTES) -> bytes:
    """Read an HTTP response body in chunks, refusing payloads over ``max_bytes``."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("Remote response exceeds safety limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _decode_body(body: bytes, content_encoding: str) -> bytes:
    """Decode gzip/deflate response bodies with a bounded output size."""
    enc = str(content_encoding or "").strip().lower()
    if not body or enc not in ("gzip", "x-gzip", "deflate"):
        return body
    attempts = [zlib.MAX_WBITS | 16] if "gzip" in enc else [zlib.MAX_WBITS, -zlib.MAX_WBITS]
    for wbits in attempts:
        try:
            decoder = zlib.decompressobj(wbits)
            out = decoder.decompress(body, MAX_DECODED_BODY_BYTES)
        except zlib.error:
            continue
        if decoder.unconsumed_tail:
            raise ValueError("Decoded response exceeds safety limit")
        return out
    return body


def optional_dependency_status() -> dict[str, dict[str, Any]]:
    """Report optional extension pip package installation status for Admin & UI."""
    return {
        "beautifulsoup4": {
            "installed": BS4_AVAILABLE,
            "version": BS4_VERSION,
            "install_hint": "pip install beautifulsoup4",
            "purpose": "Full CSS4 HTML scraping compatibility for complex sources.",
        },
        "cryptography": {
            # Read through the module so the live value (and test patches) apply.
            "installed": ext_crypto.CRYPTOGRAPHY_AVAILABLE,
            "version": ext_crypto.CRYPTOGRAPHY_VERSION,
            "install_hint": "pip install cryptography",
            "purpose": "AES-CBC/CTR decryption used by encrypted stream hosters.",
        },
    }


def missing_dependencies_for(packages: tuple[str, ...] | list[str]) -> list[dict[str, str]]:
    """Return missing dependency descriptors for a given package declaration."""
    status = optional_dependency_status()
    missing: list[dict[str, str]] = []
    for raw_pkg in packages:
        pkg = str(raw_pkg or "").strip().lower()
        aliases = {
            "bs4": "beautifulsoup4",
            "beautifulsoup4": "beautifulsoup4",
            "cryptography": "cryptography",
        }
        canonical = aliases.get(pkg, pkg)
        info = status.get(canonical)
        if info is None or not info["installed"]:
            missing.append({
                "package": canonical,
                "install_hint": info["install_hint"] if info else f"pip install {canonical}",
                "purpose": info["purpose"] if info else "",
            })
    return missing


def require_dependency(package: str, feature: str = "") -> None:
    """Enforce availability of an optional pip dependency with actionable errors."""
    pkg = str(package or "").strip().lower()
    if pkg in ("bs4", "beautifulsoup4"):
        require_bs4(feature or "BeautifulSoup4 HTML parsing")
        return
    if pkg == "cryptography":
        from .ext_crypto import require_cryptography

        require_cryptography(feature or "AES stream decryption")
        return
    raise ExtensionDependencyError(package, f"Optional dependency '{package}' is unavailable.")


@dataclass
class RemoteAnime:
    """Show/movie catalog entry yielded by an extension."""

    id: str
    title: str
    url: str = ""
    poster_url: str = ""
    banner_url: str = ""
    description: str = ""
    genres: tuple[str, ...] = ()
    status: str = ""
    year: int | None = None
    media_type: str = "anime"
    external_ids: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["genres"] = list(self.genres)
        return out


@dataclass
class RemoteEpisode:
    """Playable episode or movie entry yielded by an extension."""

    id: str
    title: str
    episode_number: float = 0.0
    season_number: int = 1
    url: str = ""
    thumbnail_url: str = ""
    duration: float = 0.0
    upload_date: str = ""
    scanlator: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RemoteSubtitle:
    """Remote subtitle track attached to a ``VideoSource``."""

    url: str
    label: str = "English"
    language: str = "en"
    format: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SkipSegment:
    """Optional skip interval (intro, recap, outro/credits) attached to a ``VideoSource``."""

    start: float
    end: float
    kind: str = "intro"  # intro | op | opening | recap | outro | ed | ending | credits
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "start": self.start,
            "end": self.end,
            "kind": self.kind,
        }
        if self.label:
            out["label"] = self.label
        return out


@dataclass
class VideoSource:
    """Resolved media stream candidate from an extension or hoster extractor."""

    url: str
    quality: str = "Auto"
    server: str = "Default"
    format: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    subtitles: list[RemoteSubtitle] = field(default_factory=list)
    direct_ok: bool = False
    server_id: str = ""
    audio_type: str = ""
    skip_segments: list[SkipSegment | dict[str, Any]] = field(default_factory=list)

    def inferred_format(self) -> str:
        fmt = str(self.format or "").strip().lower()
        if fmt in _EXT_SAFE_MIME_VIDEO:
            return "hls" if fmt == "m3u8" else fmt
        low = self.url.lower().split("?", 1)[0]
        if low.endswith(".m3u8"):
            return "hls"
        if low.endswith(".webm"):
            return "webm"
        if low.endswith(".mkv"):
            return "mkv"
        return "mp4"

    def to_dict(self) -> dict[str, Any]:
        serialized_skips: list[dict[str, Any]] = []
        for seg in (self.skip_segments or ()):
            if isinstance(seg, SkipSegment):
                serialized_skips.append(seg.to_dict())
            elif isinstance(seg, dict):
                serialized_skips.append(dict(seg))
        return {
            "url": self.url,
            "quality": self.quality,
            "server": self.server,
            "server_id": self.server_id,
            "audio_type": self.audio_type,
            "format": self.inferred_format(),
            "headers": dict(self.headers),
            "subtitles": [sub.to_dict() for sub in self.subtitles],
            "direct_ok": bool(self.direct_ok),
            "skip_segments": serialized_skips,
        }


@dataclass
class PageResult:
    """Paginated listing result returned by popular/latest/search methods."""

    items: list[RemoteAnime] = field(default_factory=list)
    has_next: bool = False
    next_page: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "has_next": bool(self.has_next),
            "next_page": self.next_page,
        }


@dataclass
class ExtFilter:
    """UI filter control exposed by a source on the browse view."""

    key: str
    label: str
    kind: str = "select"  # select | text | checkbox
    options: list[dict[str, str]] = field(default_factory=list)
    default: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExtSetting:
    """Admin-editable configuration field declared by an extension."""

    key: str
    label: str
    kind: str = "text"  # text | password | url | toggle | select
    default: str = ""
    secret: bool = False
    help_text: str = ""
    options: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class HttpClient:
    """SSRF-protected HTTP client passed to every extension instance.

    Routes requests through ``net.open_remote`` by default. Unit tests may inject
    a custom callable ``_opener(request, timeout, allowed_hosts)`` for local mock
    fixtures without bypassing production SSRF checks.

    Like Aniyomi's shared OkHttp client, it keeps a per-source cookie jar,
    transparently decodes gzip/deflate bodies, and merges the owning source's
    ``default_headers()`` into every request.
    """

    def __init__(
        self,
        *,
        allowed_hosts: tuple[str, ...] = (),
        default_headers: dict[str, str] | None = None,
        timeout: float = 15.0,
        _opener=None,
    ) -> None:
        self.allowed_hosts = tuple(allowed_hosts)
        self.default_headers: dict[str, str] = {
            "User-Agent": "LiteJelly-Extension/1.0 (+https://github.com/suraj/LiteJelly)",
            "Accept-Encoding": "gzip, deflate",
        }
        if default_headers:
            self.default_headers.update(default_headers)
        self.timeout = timeout
        self._opener = _opener
        self.cookies = CookieJar()
        self.header_provider: Callable[[], dict[str, str]] | None = None

    def _merge_url_params(self, url: str, params: dict[str, Any] | None) -> str:
        if not params:
            return url
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}{urlencode(params, doseq=True)}"

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        data: bytes | dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        target_url = self._merge_url_params(url, params)
        req_headers = dict(self.default_headers)
        if self.header_provider is not None:
            req_headers.update(self.header_provider() or {})
        if headers:
            req_headers.update(headers)

        payload: bytes | None = None
        if json_body is not None:
            payload = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif isinstance(data, dict):
            payload = urlencode(data).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif isinstance(data, (bytes, bytearray)):
            payload = bytes(data)

        req = urllib.request.Request(
            target_url,
            data=payload,
            headers=req_headers,
            method=method.upper(),
        )
        eff_timeout = self.timeout if timeout is None else timeout
        self.cookies.add_cookie_header(req)
        if self._opener is not None:
            resp = self._opener(req, eff_timeout, self.allowed_hosts)
        else:
            validate_remote_url(target_url, self.allowed_hosts)
            resp = open_remote(req, timeout=eff_timeout, allowed_hosts=self.allowed_hosts)
        with resp:
            status = getattr(resp, "status", 200)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()} if getattr(resp, "headers", None) else {}
            body = _read_bounded(resp, MAX_DECODED_BODY_BYTES)
            try:
                self.cookies.extract_cookies(resp, req)
            except (AttributeError, TypeError):
                pass
        return int(status), resp_headers, _decode_body(body, resp_headers.get("content-encoding", ""))

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> str:
        _, _, body = self.request("GET", url, headers=headers, params=params, timeout=timeout)
        return body.decode("utf-8", errors="replace")

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: bytes | dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> str:
        _, _, body = self.request(
            "POST", url, headers=headers, data=data, json_body=json_body, timeout=timeout
        )
        return body.decode("utf-8", errors="replace")

    def get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        raw = self.get(url, headers=headers, params=params, timeout=timeout)
        return json.loads(raw)

    def get_html(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> ExtDocument:
        raw = self.get(url, headers=headers, params=params, timeout=timeout)
        return ExtDocument(raw)


class HosterExtractor:
    """Base plugin interface for extracting playable streams from embed/host URLs."""

    name: str = "generic"
    domains: tuple[str, ...] = ()

    def can_handle(self, url: str) -> bool:
        low = url.lower()
        return any(dom.lower() in low for dom in self.domains)

    def extract(
        self,
        url: str,
        http: HttpClient,
        *,
        headers: dict[str, str] | None = None,
    ) -> list[VideoSource]:
        return []


class GenericHtmlMediaExtractor(HosterExtractor):
    """Reusable HTML5 <video>/<source>/<track> + direct HLS/MP4 URL extractor."""

    name = "html_media"
    domains = ()

    def can_handle(self, url: str) -> bool:
        return True

    def extract(
        self,
        url: str,
        http: HttpClient,
        *,
        headers: dict[str, str] | None = None,
    ) -> list[VideoSource]:
        low = url.lower().split("?", 1)[0]
        cdn_headers = dict(headers or {})
        if low.endswith(".m3u8"):
            return [VideoSource(url=url, quality="Auto", server="Direct HLS", format="hls", headers=cdn_headers)]
        if low.endswith((".mp4", ".webm", ".mkv")):
            return [VideoSource(url=url, quality="Auto", server="Direct", headers=cdn_headers)]

        html = http.get(url, headers=cdn_headers)
        doc = ExtDocument(html)
        subs: list[RemoteSubtitle] = []
        for track in doc.select("video track[src], track[kind=subtitles][src]"):
            sub_url = urljoin(url, track.attr("src"))
            if sub_url:
                subs.append(RemoteSubtitle(
                    url=sub_url,
                    label=track.attr("label") or track.attr("srclang") or "Subtitles",
                    language=track.attr("srclang") or "en",
                    headers={"Referer": url, **cdn_headers},
                ))

        sources: list[VideoSource] = []
        seen_urls: set[str] = set()
        for src_el in doc.select("video source[src], video[src]"):
            raw_src = src_el.attr("src")
            if not raw_src:
                continue
            abs_src = urljoin(url, raw_src)
            if abs_src in seen_urls:
                continue
            seen_urls.add(abs_src)
            quality = src_el.attr("label") or src_el.attr("size") or src_el.attr("res") or "Auto"
            sources.append(VideoSource(
                url=abs_src,
                quality=quality,
                server="Embed",
                headers={"Referer": url, **cdn_headers},
                subtitles=list(subs),
            ))

        if not sources:
            for m in _M3U8_RE.findall(html):
                if m not in seen_urls:
                    seen_urls.add(m)
                    sources.append(VideoSource(
                        url=m, quality="Auto", server="HLS", format="hls",
                        headers={"Referer": url, **cdn_headers}, subtitles=list(subs),
                    ))
            for m in _MP4_RE.findall(html):
                if m not in seen_urls:
                    seen_urls.add(m)
                    sources.append(VideoSource(
                        url=m, quality="Auto", server="MP4", format="mp4",
                        headers={"Referer": url, **cdn_headers}, subtitles=list(subs),
                    ))
        return sources


class BaseHosterRegistry:
    """Registry that resolves embed URLs using registered extractors + fallback."""

    def __init__(self) -> None:
        self._custom: list[HosterExtractor] = []
        self._fallback = GenericHtmlMediaExtractor()

    def register(self, extractor: HosterExtractor) -> None:
        self._custom.append(extractor)

    def resolve(
        self,
        url: str,
        http: HttpClient,
        *,
        headers: dict[str, str] | None = None,
    ) -> list[VideoSource]:
        for extractor in self._custom:
            if extractor.can_handle(url):
                found = extractor.extract(url, http, headers=headers)
                if found:
                    return found
        return self._fallback.extract(url, http, headers=headers)


class TTLCache:
    """Thread-safe bounded TTL cache for extension authors."""

    def __init__(self, ttl_seconds: float = 300.0, max_entries: int = 256) -> None:
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._data: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any, default: Any = None) -> Any:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return default
            if (now - entry[0]) >= self.ttl_seconds:
                self._data.pop(key, None)
                return default
            return entry[1]

    def set(self, key: Any, value: Any) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._data) >= self.max_entries and key not in self._data:
                cutoff = now - self.ttl_seconds
                self._data = {k: v for k, v in self._data.items() if v[0] > cutoff}
                if len(self._data) >= self.max_entries:
                    oldest = min(self._data.items(), key=lambda kv: kv[1][0])[0]
                    self._data.pop(oldest, None)
            self._data[key] = (now, value)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class AnimeSource:
    """Base class for all LiteJelly Aniyomi-style Python extensions."""

    id: str = ""
    name: str = ""
    lang: str = "en"
    version: str = "1.0.0"
    supports_latest: bool = True
    supports_search: bool = True
    nsfw: bool = False
    serialized: bool = False
    allowed_hosts: tuple[str, ...] = ()
    required_packages: tuple[str, ...] = ()
    # Optional per-extension playback defaults applied when a viewer has not set overrides.
    default_server: str = ""
    default_audio_type: str = ""  # "" | "sub" | "dub" | "raw"
    default_quality: str = ""     # "" | "Auto" | "1080p" | "720p" | "480p" | "360p"
    default_direct_play: str = "auto"  # "auto" | "proxy" | "direct"

    def __init__(
        self,
        *,
        http: HttpClient | None = None,
        settings: dict[str, Any] | None = None,
        hosters: BaseHosterRegistry | None = None,
    ) -> None:
        self.http = http or HttpClient(allowed_hosts=self.allowed_hosts)
        self.settings: dict[str, Any] = dict(settings or {})
        self.hosters = hosters or BaseHosterRegistry()
        # Bound late so subclasses may read attributes they set after super().__init__().
        self.http.header_provider = self.default_headers

    def default_headers(self) -> dict[str, str]:
        """Headers merged into every request from this source (Aniyomi ``headersBuilder``)."""
        return {}

    def image_headers(self) -> dict[str, str]:
        """Headers LiteJelly sends when proxying this source's posters and thumbnails."""
        return self.default_headers()

    @staticmethod
    def resolve_parallel(
        fn: Callable[[Any], Any],
        items: Iterable[Any],
        *,
        max_workers: int = 4,
        timeout: float = 30.0,
    ) -> tuple[list[Any], list[tuple[Any, BaseException]]]:
        """Run ``fn(item)`` concurrently and return (results in input order, failures).

        Results for failed or timed-out items are ``None``. Use it to resolve
        several stream servers at once so one slow mirror cannot stall playback.
        """
        work = list(items)
        if not work:
            return [], []
        pool = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(work))))
        futures = [pool.submit(fn, item) for item in work]
        try:
            wait(futures, timeout=timeout)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        results: list[Any] = []
        failures: list[tuple[Any, BaseException]] = []
        for item, fut in zip(work, futures):
            if not fut.done() or fut.cancelled():
                fut.cancel()
                results.append(None)
                failures.append((item, TimeoutError("Timed out")))
                continue
            exc = fut.exception()
            if exc is not None:
                results.append(None)
                failures.append((item, exc))
            else:
                results.append(fut.result())
        return results, failures

    def filters(self) -> list[ExtFilter]:
        return []

    def settings_schema(self) -> list[ExtSetting]:
        return []

    def popular(self, page: int = 1, filters: dict[str, Any] | None = None) -> PageResult:
        raise NotImplementedError

    def latest(self, page: int = 1, filters: dict[str, Any] | None = None) -> PageResult:
        return self.popular(page=page, filters=filters)

    def search(self, query: str, page: int = 1, filters: dict[str, Any] | None = None) -> PageResult:
        raise NotImplementedError

    def details(self, anime_id: str) -> RemoteAnime:
        raise NotImplementedError

    def episodes(self, anime_id: str) -> list[RemoteEpisode]:
        raise NotImplementedError

    def video_links(self, episode_id: str) -> list[VideoSource]:
        raise NotImplementedError
