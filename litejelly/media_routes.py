"""HTTP handlers for video streaming, HLS sessions, artwork, trickplay, and playback diagnostics."""

from __future__ import annotations

import logging
import math
import re
import time
import urllib.parse
from http import HTTPStatus
from pathlib import Path

from . import playback
from .hls import HlsSupersededError
from .paths import is_within

log = logging.getLogger("litejelly.media_routes")

def _query_seconds(handler, query, name: str) -> float | None:
    """Validate bounded finite media time before probing or starting a process."""
    from .store import MAX_SECONDS

    try:
        value = float(query.get(name, ["0"])[0])
        if not math.isfinite(value) or value > MAX_SECONDS:
            raise ValueError("Time out of range")
    except (TypeError, ValueError, OverflowError):
        handler.send_api_error(HTTPStatus.BAD_REQUEST, f"{name} must be finite media seconds")
        return None
    return max(0.0, value)


_HLS_CLIENT_RE = re.compile(r"^[a-z0-9]{8,64}$")


def _hls_client(client, seq) -> tuple[str, int]:
    """A player's id and request number, or ("", 0) when either is unusable."""
    try:
        number = int(seq)
    except (TypeError, ValueError, OverflowError):
        return "", 0
    client = str(client or "")
    if number < 0 or not _HLS_CLIENT_RE.match(client):
        return "", 0
    return client, number



class MediaRoutes:
    """Media delivery, artwork, and playback diagnostic route handlers."""

    @staticmethod
    def playback_diag(h, query):
        """Record a bounded, PII-free playback fallback or extension failure summary."""
        ok, _viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if not isinstance(body, dict):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Expected JSON object")
            return
        allowed_modes = {"", "hls", "mse", "classic", "direct", "transcode", "remux", "failed"}
        from_mode = str(body.get("from_mode") or "")[:24].lower()
        to_mode = str(body.get("to_mode") or "")[:24].lower()
        if from_mode not in allowed_modes or to_mode not in allowed_modes:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Invalid playback mode")
            return
        try:
            resume_sec = float(body.get("resume_sec") or 0.0)
        except (TypeError, ValueError):
            resume_sec = 0.0
        if not math.isfinite(resume_sec) or resume_sec < 0:
            resume_sec = 0.0
        entry = {
            "at": int(time.time()),
            "from_mode": from_mode,
            "to_mode": to_mode,
            "reason": str(body.get("reason") or "")[:120],
            "codec": str(body.get("codec") or "")[:32],
            "resume_sec": round(min(resume_sec, 86400.0), 1),
        }
        ext_id = str(body.get("ext_id") or "")[:48].strip()
        server = str(body.get("server") or "")[:48].strip()
        event = str(body.get("event") or "")[:32].strip()
        if ext_id:
            entry["ext_id"] = ext_id
        if server:
            entry["server"] = server
        if event:
            entry["event"] = event
        with h.app.playback_diag_lock:
            h.app.playback_diag.append(entry)
        ext_mgr = getattr(h.app, "extensions", None)
        if ext_id and to_mode == "failed" and ext_mgr is not None and hasattr(ext_mgr, "record_playback_error"):
            ext_mgr.record_playback_error(ext_id, server, entry["reason"])
        h.send_json({"ok": True})

    @staticmethod
    def seekpoint(h, query):
        """Where a restarted stream will really begin for a given seek target."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        target = _query_seconds(h, query, "t")
        if target is None:
            return

        h.send_json(playback.seek_payload(app.tools, app.config, path, query, target))

    @staticmethod
    def stream(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        h.serve_file_range(path)

    @staticmethod
    def transcode(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        if not app.tools.available:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg is not available")
            return

        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        start = _query_seconds(h, query, "ss")
        if start is None:
            return

        cmd, label = playback.build_stream(app.tools, app.config, video, path, query, start)
        app.hls.reclaim_if_full()
        h.pump_process(cmd, label=label)

    @staticmethod
    def hls_session(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        if not getattr(app.config, "hls_enabled", True):
            h.send_api_error(HTTPStatus.NOT_FOUND, "HLS streaming is disabled")
            return
        if not app.tools.available:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg is not available")
            return

        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        start = _query_seconds(h, query, "ss") if "ss" in query else 0.0
        if start is None:
            return
        anchor = _query_seconds(h, query, "anchor") if "anchor" in query else start
        if anchor is None:
            return

        stream_key, info, quality, audio_index, audio_mode, plan, burn_index, delay_ms = (
            playback.hls_stream_key(app.tools, app.config, video, path, query)
        )
        client, seq = _hls_client(query.get("client", [""])[0], query.get("seq", [""])[0])
        caps = playback.caps_from_query(query)
        try:
            sess = app.hls.ensure_session(
                video.id, stream_key, anchor,
                lambda out_dir: app.tools.build_hls_command(
                    path, plan, app.config.transcode, out_dir, start=start,
                    burn_subtitle_index=burn_index, quality=quality,
                    audio_delay_ms=delay_ms, info=info,
                    audio_index=audio_index, audio_mode=audio_mode,
                    caps=caps,
                ),
                client=client, seq=seq,
            )
        except HlsSupersededError as exc:
            h.send_api_error(HTTPStatus.CONFLICT, str(exc))
            return
        except RuntimeError as exc:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
            return

        sess, playlist = app.hls.wait_playlist(sess.run_id, timeout=15.0)
        if sess is None or playlist is None:
            msg = (sess.error if sess and sess.error else "HLS stream timed out")
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, msg)
            return

        h.send_json({
            "ok": True,
            "run_id": sess.run_id,
            "anchor": sess.anchor,
            "playlist_url": f"/media/hls/{sess.run_id}/stream.m3u8",
            "video_start_pts": sess.video_start_pts,
            "audio_start_pts": sess.audio_start_pts,
            "av_delta_ms": sess.av_delta_ms,
        })

    @staticmethod
    def hls_release(h, query):
        """A player has left its HLS stream, so the encoder need not keep its slot."""
        if h.cross_site_write():
            return
        ok, _viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        client, seq = _hls_client(body.get("client"), body.get("seq"))
        if client:
            h.app.hls.release(client, seq)
        h.send_json({"ok": True})

    @staticmethod
    def hls_asset(h, path: str, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        parts = path.strip("/").split("/")
        # Expected: ["media", "hls", "<run_id>", "<filename>"]
        if len(parts) != 4:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        run_id, filename = parts[2], parts[3]
        app = h.app
        sess = app.hls.get_session(run_id)
        if sess is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "HLS session not found")
            return
        video, _ = app.resolve_video({"id": [sess.video_id]}, viewer=viewer)
        if video is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        if filename == "stream.m3u8":
            _, playlist = app.hls.wait_playlist(run_id, timeout=10.0)
            if playlist is None:
                if sess.failed or (sess.done and not sess.complete):
                    h.send_api_error(HTTPStatus.GONE, "HLS session ended early")
                else:
                    h.send_api_error(HTTPStatus.NOT_FOUND, "Playlist not ready")
                return
            h.send_bytes(
                playlist.encode("utf-8"),
                "application/vnd.apple.mpegurl",
                cache_control="no-store",
            )
            return

        _, target = app.hls.wait_file(run_id, filename, timeout=15.0)
        if target is None:
            if sess.failed or (sess.done and not sess.complete):
                h.send_api_error(HTTPStatus.GONE, "HLS session ended early")
            else:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Segment not found")
            return
        h.serve_static_file(
            target,
            cache_control="public, max-age=3600",
            content_type="video/mp4",
        )

    @staticmethod
    def _serve_image_variant(h, target: Path, query, default_content_type: str | None = None):
        raw_width = query.get("w", [""])[0]
        if raw_width and getattr(h.app, "images", None) is not None:
            fmt = query.get("fmt", ["webp"])[0]
            resized = h.app.images.resize_for(target, raw_width, fmt=fmt)
            if resized is not None:
                resized_path, mime = resized
                h.serve_static_file(resized_path, cache_control="public, max-age=604800",
                                    content_type=mime)
                return
        if default_content_type:
            h.serve_static_file(target, cache_control="public, max-age=604800",
                                content_type=default_content_type)
        else:
            h.serve_static_file(target, cache_control="public, max-age=604800")

    @staticmethod
    def thumbnail(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        thumb = h.app.thumbnails.cached(path)
        if thumb is not None:
            MediaRoutes._serve_image_variant(h, thumb, query, default_content_type="image/jpeg")
            return

        # Not ready: queue it and answer at once. Blocking here would pin one of
        # the few connections a TV browser has while ffmpeg works.
        if h.app.thumbnails.request(path):
            h.send_json({"status": "generating"}, status=HTTPStatus.ACCEPTED)
        else:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No thumbnail available")

    @staticmethod
    def trickplay(h, query):
        """Where the scrub previews for a video are, building one if needed."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        if not app.trickplay.enabled:
            h.send_json({"status": "off"})
            return

        sheet = app.trickplay.cached(path)
        if sheet is not None:
            payload = sheet.to_dict()
            # The key is in the URL, so a rebuilt sheet is a different address
            # and the old one can be cached hard.
            payload["url"] = ("/media/trickplay?"
                              + urllib.parse.urlencode({"id": video.id, "k": sheet.key}))
            payload["status"] = "ready"
            h.send_json(payload)
            return

        duration = app.tools.probe(path).duration
        queued = app.trickplay.request(path, duration)
        h.send_json({"status": "building" if queued else "unavailable"},
                    status=HTTPStatus.ACCEPTED if queued else HTTPStatus.OK)

    @staticmethod
    def trickplay_sheet(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        requested = query.get("k", [""])[0]
        # Recomputed rather than trusted: the key names a file in the cache.
        if requested != app.trickplay.key_for(path):
            h.send_api_error(HTTPStatus.NOT_FOUND, "No preview sheet")
            return
        target = app.trickplay.sheet_path(requested)
        if target is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No preview sheet")
            return
        h.serve_static_file(target, cache_control="public, max-age=604800",
                            content_type="image/jpeg")

    @staticmethod
    def artwork(h, query):
        """Serve a poster or backdrop found next to the media."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if video is None or path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        kind = query.get("kind", ["poster"])[0]
        source = video.backdrop_path if kind == "backdrop" else video.poster_path
        if not source:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No artwork")
            return

        # The path came from a scan, but a symlinked image could still point
        # outside the library, so check containment rather than trusting it.
        # Downloaded artwork lives in the cache, which is equally trusted.
        target = Path(source)
        roots = [h.app.config.cache_dir]
        media_root = h.app.media_root(video)
        if media_root is not None:
            roots.append(media_root)
        if not any(is_within(root, target) for root in roots) or not target.is_file():
            log.warning("Refusing artwork outside the media and cache folders: %s",
                        source)
            h.send_api_error(HTTPStatus.NOT_FOUND, "No artwork")
            return

        MediaRoutes._serve_image_variant(h, target, query)
