"""HTTP route handlers for the Music library, album covers, and audio streaming."""

from __future__ import annotations

from http import HTTPStatus
import math
from pathlib import Path

from .ffmpeg import popen_quiet
from .music import build_music_payload, extract_embedded_lyrics, find_lyrics_path, parse_lrc
from .paths import resolve_within
from .streaming import CHUNK_SIZE, serve_file_range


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
        transcode = str(query.get("transcode", [""])[0] or "").strip().lower()
        if not transcode:
            download = str(query.get("download", [""])[0] or "").strip() in ("1", "true")
            extra = None
            if download:
                safe_name = target.name.replace('"', "").replace("\r", "").replace("\n", "")
                extra = {"Content-Disposition": f'attachment; filename="{safe_name}"'}
            serve_file_range(h, target, content_type=track.mime, extra_headers=extra)
            return
        if transcode not in ("flac", "mp3"):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "transcode must be 'flac' or 'mp3'")
            return
        ffmpeg_bin = getattr(h.app.tools, "ffmpeg", None)
        if not ffmpeg_bin:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "FFmpeg is required for audio transcoding")
            return
        raw_ss = str(query.get("ss", [""])[0] or "").strip()
        start_sec = 0.0
        if raw_ss:
            try:
                parsed_ss = float(raw_ss)
                if math.isfinite(parsed_ss) and parsed_ss > 0:
                    start_sec = parsed_ss
            except ValueError:
                start_sec = 0.0
        ss_args = ["-ss", f"{start_sec:.2f}"] if start_sec > 0 else []
        if transcode == "flac":
            cmd = [ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error",
                   *ss_args, "-i", str(target), "-vn", "-c:a", "flac", "-f", "flac", "pipe:1"]
            out_mime = "audio/flac"
        else:
            cmd = [ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error",
                   *ss_args, "-i", str(target), "-vn", "-c:a", "libmp3lame", "-b:a", "320k", "-f", "mp3", "pipe:1"]
            out_mime = "audio/mpeg"
        if getattr(h, "_head_only", False):
            h.send_bytes(b"", out_mime)
            return
        proc = popen_quiet(cmd)
        if not h.app.track_stream(proc):
            proc.terminate()
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "Server is shutting down")
            return
        try:
            h.close_connection = True
            h.begin_response(HTTPStatus.OK, {
                "Content-Type": out_mime,
                "Cache-Control": "no-store",
                "Connection": "close",
                "Accept-Ranges": "none",
            })
            while True:
                chunk = proc.stdout.read(CHUNK_SIZE)
                if not chunk or not h.write_body(chunk):
                    break
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (OSError, Exception):
                pass
            h.app.forget_stream(proc)

    @staticmethod
    def lyrics(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        track_id = str(query.get("id", [""])[0] or "").strip()
        track = h.app.music.get(track_id)
        if track is None or not _viewer_allows_track(viewer, track):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Track not found")
            return
        lrc_path = find_lyrics_path(track.path)
        if lrc_path:
            try:
                text = Path(lrc_path).read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                text = ""
            if text.strip():
                parsed = parse_lrc(text)
                h.send_json({"found": True, "source": "sidecar", **parsed})
                return
        embedded = extract_embedded_lyrics(track.path)
        if embedded.strip():
            parsed = parse_lrc(embedded)
            h.send_json({"found": True, "source": "embedded", **parsed})
            return
        h.send_json({"found": False, "synced": False, "lines": []})

    @staticmethod
    def playlists_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        allowed_ids = {t.id for t in h.app.music.tracks if _viewer_allows_track(viewer, t)}
        playlists = []
        for pl in h.app.progress.list_music_playlists(profile):
            pl["track_ids"] = [tid for tid in pl["track_ids"] if tid in allowed_ids]
            playlists.append(pl)
        h.send_json({"playlists": playlists})

    @staticmethod
    def playlists_post(h, query):
        del query
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = h.resolve_profile(body.get("profile"), viewer=viewer)
        if profile is None:
            return
        action = str(body.get("action") or "create").strip().lower()
        if action == "create":
            try:
                pl = h.app.progress.create_music_playlist(profile, body.get("name") or "")
            except ValueError as exc:
                h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            h.send_json({"ok": True, "playlist": pl})
            return
        try:
            playlist_id = int(body.get("id"))
        except (TypeError, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Valid playlist id is required")
            return
        if action == "rename":
            try:
                pl = h.app.progress.rename_music_playlist(profile, playlist_id, body.get("name") or "")
            except ValueError as exc:
                h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            if pl is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Playlist not found")
                return
            h.send_json({"ok": True, "playlist": pl})
            return
        if action == "delete":
            removed = h.app.progress.delete_music_playlist(profile, playlist_id)
            if not removed:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Playlist not found")
                return
            h.send_json({"ok": True, "removed": True})
            return
        h.send_api_error(HTTPStatus.BAD_REQUEST, "Unsupported playlist action")

    @staticmethod
    def playlist_items_post(h, query):
        del query
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = h.resolve_profile(body.get("profile"), viewer=viewer)
        if profile is None:
            return
        try:
            playlist_id = int(body.get("playlist_id"))
        except (TypeError, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Valid playlist_id is required")
            return
        track_id = str(body.get("track_id") or "").strip()
        action = str(body.get("action") or "add").strip().lower()
        if action == "add":
            track = h.app.music.get(track_id)
            if track is None or not _viewer_allows_track(viewer, track):
                h.send_api_error(HTTPStatus.NOT_FOUND, "Track not found")
                return
            pl = h.app.progress.add_music_playlist_track(profile, playlist_id, track_id)
        elif action == "remove":
            pl = h.app.progress.remove_music_playlist_track(profile, playlist_id, track_id)
        else:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Action must be 'add' or 'remove'")
            return
        if pl is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Playlist not found")
            return
        h.send_json({"ok": True, "playlist": pl})

    @staticmethod
    def state_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        state = h.app.progress.get_music_state(profile)
        if state.get("last_track_id"):
            track = h.app.music.get(state["last_track_id"])
            if track is None or not _viewer_allows_track(viewer, track):
                state["last_track_id"] = ""
                state["position"] = 0.0
        h.send_json({"state": state})

    @staticmethod
    def state_post(h, query):
        del query
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = h.resolve_profile(body.get("profile"), viewer=viewer)
        if profile is None:
            return
        current = h.app.progress.get_music_state(profile)
        last_id = str(body.get("last_track_id", current["last_track_id"]) or "").strip()
        if last_id:
            track = h.app.music.get(last_id)
            if track is None or not _viewer_allows_track(viewer, track):
                last_id = ""
        try:
            position = float(body.get("position", current["position"]))
        except (TypeError, ValueError):
            position = current["position"]
        try:
            volume = float(body.get("volume", current["volume"]))
        except (TypeError, ValueError):
            volume = current["volume"]
        shuffle = bool(body.get("shuffle", current["shuffle"]))
        repeat_mode = str(body.get("repeat_mode", current["repeat_mode"]) or "off").strip().lower()
        saved = h.app.progress.save_music_state(
            profile,
            last_track_id=last_id,
            position=position,
            volume=volume,
            shuffle=shuffle,
            repeat_mode=repeat_mode,
        )
        h.send_json({"ok": True, "state": saved})
