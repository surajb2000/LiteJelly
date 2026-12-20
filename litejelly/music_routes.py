"""HTTP route handlers for the Music library, album covers, and audio streaming."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path

from .music import build_music_payload
from .paths import resolve_within
from .streaming import serve_file_range


def _viewer_allows_track(viewer: dict | None, track) -> bool:
    if viewer is None or track is None:
        return True
    if viewer.get("allow_all_dirs", True):
        return True
    allowed = viewer.get("allowed_roots") or []
    return bool(allowed) and track.root_path in allowed


class MusicRoutes:
    """Handlers for /music, /api/music/*, and /media/music."""

    @staticmethod
    def music_page(h, query):
        del query
        target = resolve_within(h.app.static_dir, "music.html")
        if target is None or not target.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "Music UI missing")
            return
        h.serve_static_file(target)

    @staticmethod
    def library(h, query):
        del query
        ok, viewer = h.require_viewer()
        if not ok:
            return
        tracks = [t for t in h.app.music.tracks if _viewer_allows_track(viewer, t)]
        payload = build_music_payload(tracks)
        payload["has_music_dirs"] = h.app.music.has_dirs
        h.send_json(payload)

    @staticmethod
    def cover(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        track_id = str(query.get("id", [""])[0] or "").strip()
        track = h.app.music.get(track_id)
        if track is None or not _viewer_allows_track(viewer, track) or not track.cover_path:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Cover not found")
            return
        target = Path(track.cover_path)
        if not target.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "Cover not found")
            return
        raw_width = query.get("w", [""])[0]
        if raw_width and getattr(h.app, "images", None) is not None:
            fmt = query.get("fmt", ["webp"])[0]
            resized = h.app.images.resize_for(target, raw_width, fmt=fmt)
            if resized is not None:
                resized_path, mime = resized
                h.serve_static_file(resized_path, cache_control="public, max-age=604800", content_type=mime)
                return
        h.serve_static_file(target, cache_control="public, max-age=604800")

    @staticmethod
    def stream(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        track_id = str(query.get("id", [""])[0] or "").strip()
        track = h.app.music.get(track_id)
        if track is None or not _viewer_allows_track(viewer, track):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Track not found")
            return
        target = Path(track.path)
        if not target.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "Track file missing")
            return
        serve_file_range(h, target, content_type=track.mime)
