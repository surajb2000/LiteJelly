"""SSRF-safe streaming, HLS playlist rewriting, subtitle, and artwork proxy.

Keeps remote CDN custom headers (Referer, Origin, User-Agent, Cookie) on the
server side so laptops, phones, and budget TV browsers can play extension
streams reliably through chunked pipes without whole-file buffering.
"""

from __future__ import annotations

from http import HTTPStatus
import hashlib
import logging
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import urljoin, urlparse
import urllib.error
import urllib.request

from .net import open_remote, validate_remote_url
from .paths import prune_cache_bytes
from .streaming import CHUNK_SIZE, ResponseSink
from .subtitles import (
    ass_to_vtt,
    parse_ass_cues,
    shift_ass,
    shift_vtt_signed,
    sniff_format,
    srt_to_vtt,
)

log = logging.getLogger("litejelly.ext_proxy")

MAX_PLAYLIST_BYTES = 4 * 1024 * 1024
MAX_SUBTITLE_BYTES = 4 * 1024 * 1024
MAX_ARTWORK_BYTES = 4 * 1024 * 1024
MAX_SEGMENT_BYTES = 64 * 1024 * 1024
ART_CACHE_BYTES = 64 * 1024 * 1024

_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
_SAFE_CDN_HEADER_NAMES = {
    "referer", "origin", "user-agent", "cookie", "authorization",
    "accept", "accept-language",
}
_CREDENTIAL_HEADER_NAMES = {"cookie", "authorization"}


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlparse(str(url or ""))
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else (80 if scheme == "http" else 0))
    return (scheme, host, port)


def sanitize_cdn_headers(headers: dict[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not headers:
        return out
    for key, val in headers.items():
        low = str(key or "").strip().lower()
        if low in _SAFE_CDN_HEADER_NAMES and val is not None:
            text = str(val).replace("\r", "").replace("\n", "")
            if text:
                out[key.strip()] = text
    return out


def _open(url: str, headers: dict[str, str], allowed_hosts: tuple[str, ...],
          timeout: float = 20.0, opener=None):
    req = urllib.request.Request(url, headers=headers, method="GET")
    if opener is not None:
        return opener(req, timeout, allowed_hosts)
    validate_remote_url(url, allowed_hosts)
    return open_remote(req, timeout=timeout, allowed_hosts=allowed_hosts)


def _read_bounded(resp, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("Remote response exceeds safety limit")
        chunks.append(chunk)
    return b"".join(chunks)


MAX_EXT_PROXY_STREAMS = 12
_EXT_PROXY_SEM = threading.BoundedSemaphore(MAX_EXT_PROXY_STREAMS)


def proxy_stream(
    sink: ResponseSink,
    client_headers: Any,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    *,
    opener=None,
) -> None:
    """Stream remote MP4/WebM media through LiteJelly with HTTP Range forwarding."""
    if not _EXT_PROXY_SEM.acquire(blocking=False):
        sink.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "Too many active external streams; retry shortly")
        return
    try:
        _proxy_stream_inner(sink, client_headers, url, cdn_headers, allowed_hosts, opener=opener)
    finally:
        _EXT_PROXY_SEM.release()


def _proxy_stream_inner(
    sink: ResponseSink,
    client_headers: Any,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    *,
    opener=None,
) -> None:
    req_headers = sanitize_cdn_headers(cdn_headers)
    req_headers.setdefault("User-Agent", "LiteJelly/1.0")
    range_hdr = client_headers.get("Range") if client_headers is not None else None
    if range_hdr:
        req_headers["Range"] = str(range_hdr).replace("\r", "").replace("\n", "")

    try:
        resp = _open(url, req_headers, allowed_hosts, timeout=25.0, opener=opener)
    except urllib.error.HTTPError as exc:
        sink.send_api_error(
            HTTPStatus.BAD_GATEWAY if exc.code >= 500 else exc.code,
            f"Upstream media returned HTTP {exc.code}",
        )
        return
    except Exception as exc:
        host = urlparse(str(url or "")).hostname or "unknown-host"
        sink.send_api_error(HTTPStatus.BAD_GATEWAY, f"Upstream stream failed ({host}): {exc}")
        return

    with resp:
        raw_status = int(getattr(resp, "status", 200) or 200)
        status = HTTPStatus.PARTIAL_CONTENT if raw_status == 206 else HTTPStatus.OK
        resp_hdrs = getattr(resp, "headers", None) or {}
        ctype = (resp_hdrs.get("Content-Type") or "video/mp4").split(";")[0].strip()
        if not (ctype.startswith("video/") or ctype.startswith("audio/") or ctype == "application/octet-stream"):
            ctype = "video/mp4"
        out_headers: dict[str, Any] = {
            "Content-Type": ctype,
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
        if resp_hdrs.get("Content-Range"):
            out_headers["Content-Range"] = resp_hdrs["Content-Range"]
        if resp_hdrs.get("Content-Length"):
            out_headers["Content-Length"] = resp_hdrs["Content-Length"]
        else:
            out_headers["Connection"] = "close"
            if hasattr(sink, "close_connection"):
                sink.close_connection = True
        sink.begin_response(status, out_headers)
        if getattr(sink, "_head_only", False):
            return
        while True:
            chunk = resp.read(CHUNK_SIZE)
            if not chunk:
                break
            if not sink.write_body(chunk):
                break


def rewrite_m3u8_playlist(
    playlist_text: str,
    base_url: str,
    *,
    cdn_headers: dict[str, str] | None,
    allowed_hosts: tuple[str, ...],
    issue_token,
    ext_id: str = "",
    hls_route: str = "/media/ext/hls-asset",
    playlist_route: str = "/media/ext/hls",
) -> str:
    """Rewrite HLS playlist segment, key, map, and variant URLs onto LiteJelly tokens."""
    headers = sanitize_cdn_headers(cdn_headers)
    cross_origin_headers = {
        k: v for k, v in headers.items() if k.lower() not in _CREDENTIAL_HEADER_NAMES
    }
    base_origin = _origin_tuple(base_url)
    out_lines: list[str] = []
    expect_variant = False

    def _tokenize(raw_uri: str, *, is_playlist: bool = False) -> str:
        abs_url = urljoin(base_url, raw_uri.strip())
        kind = "hls" if is_playlist else "hls-asset"
        eff_headers = headers if _origin_tuple(abs_url) == base_origin else cross_origin_headers
        tok_kwargs = {
            "url": abs_url,
            "headers": eff_headers,
            "allowed_hosts": allowed_hosts,
            "kind": kind,
        }
        if ext_id:
            tok_kwargs["ext_id"] = ext_id
        tok = issue_token(**tok_kwargs)
        route = playlist_route if is_playlist else hls_route
        return f"{route}?tok={tok}"

    for raw_line in playlist_text.splitlines():
        line = raw_line.strip()
        if not line:
            out_lines.append("")
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            expect_variant = True
            out_lines.append(line)
            continue
        if (line.startswith("#EXT-X-MEDIA:") or line.startswith("#EXT-X-I-FRAME-STREAM-INF:")) and 'URI="' in line:
            out_lines.append(_URI_ATTR_RE.sub(
                lambda m: f'URI="{_tokenize(m.group(1), is_playlist=True)}"',
                line,
            ))
            continue
        if (line.startswith("#EXT-X-KEY:") or line.startswith("#EXT-X-MAP:")) and 'URI="' in line:
            out_lines.append(_URI_ATTR_RE.sub(
                lambda m: f'URI="{_tokenize(m.group(1), is_playlist=False)}"',
                line,
            ))
            continue
        if line.startswith("#"):
            out_lines.append(line)
            continue

        is_variant_pl = expect_variant or line.lower().split("?", 1)[0].endswith(".m3u8")
        expect_variant = False
        out_lines.append(_tokenize(line, is_playlist=is_variant_pl))

    return "\n".join(out_lines) + "\n"


def proxy_hls_playlist(
    sink: ResponseSink,
    ext_mgr,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    *,
    ext_id: str = "",
    opener=None,
) -> None:
    req_headers = sanitize_cdn_headers(cdn_headers)
    req_headers.setdefault("User-Agent", "LiteJelly/1.0")
    try:
        resp = _open(url, req_headers, allowed_hosts, timeout=20.0, opener=opener)
        with resp:
            raw = _read_bounded(resp, MAX_PLAYLIST_BYTES)
    except Exception as exc:
        host = urlparse(str(url or "")).hostname or "unknown-host"
        sink.send_api_error(HTTPStatus.BAD_GATEWAY, f"Failed to fetch HLS playlist ({host}): {exc}")
        return

    text = raw.decode("utf-8", errors="replace")
    rewritten = rewrite_m3u8_playlist(
        text,
        url,
        cdn_headers=cdn_headers,
        allowed_hosts=allowed_hosts,
        issue_token=ext_mgr.issue_media_token,
        ext_id=ext_id,
    )
    sink.send_bytes(
        rewritten.encode("utf-8"),
        content_type="application/vnd.apple.mpegurl; charset=utf-8",
        cache_control="no-store",
    )


def _segment_content_type(url: str, upstream: str) -> str:
    """Pick a media type for an HLS segment or key.

    Some CDNs disguise MPEG-TS segments as images, text or HTML, so only media
    types are passed through; anything else is inferred from the path.
    """
    ctype = str(upstream or "").split(";")[0].strip().lower()
    if ctype.startswith(("video/", "audio/")) or ctype == "application/octet-stream":
        return ctype
    low = str(url or "").lower().split("?", 1)[0]
    if low.endswith((".m4s", ".mp4", ".cmfv", ".cmfa")):
        return "video/iso.segment"
    if low.endswith(".aac"):
        return "audio/aac"
    if low.endswith((".key", ".bin")):
        return "application/octet-stream"
    return "video/mp2t"


def proxy_hls_asset(
    sink: ResponseSink,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    *,
    opener=None,
) -> None:
    if not _EXT_PROXY_SEM.acquire(blocking=False):
        sink.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "Too many active external segment requests; retry shortly")
        return
    try:
        _proxy_hls_asset_inner(sink, url, cdn_headers, allowed_hosts, opener=opener)
    finally:
        _EXT_PROXY_SEM.release()


def _proxy_hls_asset_inner(
    sink: ResponseSink,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    *,
    opener=None,
) -> None:
    req_headers = sanitize_cdn_headers(cdn_headers)
    req_headers.setdefault("User-Agent", "LiteJelly/1.0")
    try:
        resp = _open(url, req_headers, allowed_hosts, timeout=20.0, opener=opener)
    except Exception as exc:
        host = urlparse(str(url or "")).hostname or "unknown-host"
        sink.send_api_error(HTTPStatus.BAD_GATEWAY, f"Failed to fetch HLS segment ({host}): {exc}")
        return

    with resp:
        resp_hdrs = getattr(resp, "headers", None) or {}
        ctype = _segment_content_type(url, resp_hdrs.get("Content-Type") or "")
        headers: dict[str, Any] = {
            "Content-Type": ctype,
            "Cache-Control": "no-store",
        }
        if resp_hdrs.get("Content-Length"):
            headers["Content-Length"] = resp_hdrs["Content-Length"]
        else:
            headers["Connection"] = "close"
            if hasattr(sink, "close_connection"):
                sink.close_connection = True
        sink.begin_response(HTTPStatus.OK, headers)
        if getattr(sink, "_head_only", False):
            return
        total = 0
        while True:
            chunk = resp.read(CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SEGMENT_BYTES:
                break
            if not sink.write_body(chunk):
                break


def proxy_subtitle(
    sink: ResponseSink,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    *,
    fmt: str = "vtt",
    offset: float = 0.0,
    opener=None,
) -> None:
    """Fetch remote subtitle and convert/normalize to LiteJelly VTT, ASS, or JSON cues."""
    req_headers = sanitize_cdn_headers(cdn_headers)
    req_headers.setdefault("User-Agent", "LiteJelly/1.0")
    try:
        resp = _open(url, req_headers, allowed_hosts, timeout=15.0, opener=opener)
        with resp:
            raw = _read_bounded(resp, MAX_SUBTITLE_BYTES)
    except Exception as exc:
        sink.send_api_error(HTTPStatus.BAD_GATEWAY, f"Failed to fetch subtitle: {exc}")
        return

    text = raw.decode("utf-8-sig", errors="replace")
    detected = sniff_format(text) or ("ass" if url.lower().endswith((".ass", ".ssa")) else "vtt")
    req_fmt = (fmt or "vtt").strip().lower()

    if req_fmt == "json" and detected == "ass":
        import json as _json

        parsed = parse_ass_cues(text, shift_seconds=offset)
        sink.send_bytes(
            _json.dumps(parsed, ensure_ascii=False).encode("utf-8"),
            content_type="application/json; charset=utf-8",
            cache_control="no-cache",
        )
        return

    if req_fmt == "ass" and detected == "ass":
        shifted = shift_ass(text, offset) if abs(offset) > 1e-4 else text
        sink.send_bytes(
            shifted.encode("utf-8"),
            content_type="text/plain; charset=utf-8",
            cache_control="no-cache",
        )
        return

    if detected == "srt":
        vtt = srt_to_vtt(text)
    elif detected == "ass":
        vtt = ass_to_vtt(text, shift_seconds=offset)
        offset = 0.0
    else:
        vtt = text if text.lstrip().startswith("WEBVTT") else f"WEBVTT\n\n{text}"

    if abs(offset) > 1e-4:
        vtt = shift_vtt_signed(vtt, offset)

    sink.send_bytes(
        vtt.encode("utf-8"),
        content_type="text/vtt; charset=utf-8",
        cache_control="no-cache",
    )


def proxy_artwork(
    sink: ResponseSink,
    cache_dir: Path,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    *,
    opener=None,
) -> None:
    """Proxy and bounded-cache extension poster/thumbnail artwork."""
    art_dir = cache_dir / "ext_art"
    art_dir.mkdir(parents=True, exist_ok=True)
    req_headers = sanitize_cdn_headers(cdn_headers)
    hdr_key = "\n".join(f"{k.lower()}:{v}" for k, v in sorted(req_headers.items(), key=lambda kv: kv[0].lower()))
    digest = hashlib.sha256(f"{url}\0{hdr_key}".encode("utf-8")).hexdigest()[:32]
    data_path = art_dir / f"{digest}.bin"
    meta_path = art_dir / f"{digest}.ctype"
    art_extra = {"Content-Security-Policy": "sandbox"}

    if data_path.is_file() and meta_path.is_file():
        try:
            ctype = meta_path.read_text(encoding="utf-8").strip() or "image/jpeg"
            if ctype == "image/svg+xml":
                sink.send_api_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "SVG artwork is not permitted")
                return
            payload = data_path.read_bytes()
            sink.send_bytes(payload, content_type=ctype, cache_control="public, max-age=86400", extra=art_extra)
            return
        except OSError:
            pass

    req_headers.setdefault("User-Agent", "LiteJelly/1.0")
    try:
        resp = _open(url, req_headers, allowed_hosts, timeout=15.0, opener=opener)
        with resp:
            ctype = ((getattr(resp, "headers", None) or {}).get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
            if not ctype.startswith("image/") or ctype == "image/svg+xml":
                sink.send_api_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Remote asset is not a supported image")
                return
            payload = _read_bounded(resp, MAX_ARTWORK_BYTES)
    except Exception as exc:
        sink.send_api_error(HTTPStatus.BAD_GATEWAY, f"Artwork fetch failed: {exc}")
        return

    try:
        data_path.write_bytes(payload)
        meta_path.write_text(ctype, encoding="utf-8")
        prune_cache_bytes(art_dir, ART_CACHE_BYTES)
    except OSError:
        pass
    sink.send_bytes(payload, content_type=ctype, cache_control="public, max-age=86400", extra=art_extra)


def build_remote_ffmpeg_cmd(
    ffmpeg_bin: str,
    url: str,
    cdn_headers: dict[str, str] | None = None,
    *,
    start: float = 0.0,
) -> list[str]:
    """Build a safe stdin-free FFmpeg command for remote streams with CDN headers."""
    cmd = [ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "warning"]
    headers = sanitize_cdn_headers(cdn_headers)
    if headers:
        header_blob = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        cmd.extend(["-headers", header_blob])
    if start > 0:
        cmd.extend(["-ss", f"{start:.3f}"])
    cmd.extend(["-i", url])
    return cmd
