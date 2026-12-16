"""Request-local playback selection and presentation, independent of HTTP handling."""

from __future__ import annotations

import urllib.parse
from pathlib import Path

from .chapters import read_chapters, skippable
from .config import Config
from .ffmpeg import (AUDIO_MODES, QUALITY_LADDER, FFmpegTools, MediaInfo,
                     PlaybackPlan, QualityLevel, resolve_quality, stream_mime)
from .library import Video
from .subtitles import discover as discover_subtitles, language_from_token


def _audio_delay_ms(info, plan, query: dict) -> float:
    """Clamp manual audio trim in milliseconds without adding automatic compensation."""
    try:
        delay = float(query.get("adelay", ["0"])[0])
    except (TypeError, ValueError):
        delay = 0.0
    return max(-5000.0, min(5000.0, delay))


def _audio_mode(query: dict) -> str:
    """Select a known dialogue mode, falling back to unfiltered audio."""
    mode = query.get("level", [""])[0].lower()
    return mode if mode in AUDIO_MODES else "off"


def _audio_index(info: MediaInfo, query: dict) -> int | None:
    """Return a valid requested track index, or None for the file's default."""
    raw = query.get("audio", [""])[0]
    try:
        index = int(raw)
    except (TypeError, ValueError):
        return None
    return index if any(track.index == index for track in info.audios) else None


_CHANNEL_NAMES = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}


def _audio_tracks(info: MediaInfo) -> list[dict]:
    """Describe tracks without storing a viewer's choice on shared probe metadata."""
    tracks = []
    for stream in info.audios:
        _, language = language_from_token(stream.language)
        parts = [stream.title or language or f"Track {stream.index + 1}"]
        if language and stream.title and language.lower() not in stream.title.lower():
            parts.append(language)
        detail = _CHANNEL_NAMES.get(stream.channels, f"{stream.channels}ch"
                                    if stream.channels else "")
        if detail:
            parts.append(detail)
        tracks.append({
            "index": stream.index,
            "label": " \u00b7 ".join(parts),
            "language": language,
            "codec": stream.codec,
            "channels": stream.channels,
            "default": stream.default,
        })
    return tracks


def _selection(tools: FFmpegTools, config: Config, path: Path, query: dict
               ) -> tuple[MediaInfo, QualityLevel, int | None, str, PlaybackPlan]:
    """Use shared file facts to construct a fresh plan for this request's options."""
    info = tools.probe(path)
    quality = resolve_quality(query.get("quality", [""])[0])
    audio_index = _audio_index(info, query)
    audio_mode = _audio_mode(query)
    plan = tools.plan_playback(info, config.allow_hevc_direct, quality, audio_index, audio_mode)
    return info, quality, audio_index, audio_mode, plan


def build_payload(tools: FFmpegTools, config: Config, video: Video, path: Path,
                  query: dict) -> dict:
    """Build media details and URLs; progress, navigation and skip data are added by the caller."""
    info, quality, audio_index, audio_mode, plan = _selection(tools, config, path, query)
    tracks = discover_subtitles(path, info)
    requested_sub = query.get("sub", [""])[0]
    burn_track = next((track for track in tracks
                       if track.id == requested_sub and track.burn_in_only), None)
    params = {"id": video.id}
    if quality.id != "auto":
        params["quality"] = quality.id
    if audio_index is not None:
        params["audio"] = audio_index
    if audio_mode != "off":
        params["level"] = audio_mode
    manual_offset = query.get("adelay", ["0"])[0]
    try:
        if float(manual_offset):
            params["adelay"] = manual_offset
    except (TypeError, ValueError):
        pass
    if burn_track is not None:
        mode, badge = "transcode", f"Burning in {burn_track.label}"
        params["sub"] = burn_track.id
        url = "/media/transcode?" + urllib.parse.urlencode(params)
    elif plan.mode == "direct":
        mode, badge = "direct", "Direct Play"
        url = "/media/stream?" + urllib.parse.urlencode(params)
    else:
        mode = plan.mode
        badge = "Remuxed" if plan.mode == "remux" else "Transcoded"
        url = "/media/transcode?" + urllib.parse.urlencode(params)
    hls_url = ""
    if mode != "direct" and getattr(config, "hls_enabled", True) and tools.available:
        hls_url = "/media/hls/session?" + urllib.parse.urlencode(params)
    out_width, out_height = tools.output_size(info, plan, config.transcode, quality)
    chosen = info.audio(audio_index)
    return {
        "id": video.id,
        "title": video.name,
        "filename": video.filename,
        "mode": mode,
        "badge": badge,
        "reason": plan.reason,
        "duration": info.duration,
        "width": info.width,
        "height": info.height,
        "output_width": out_width,
        "output_height": out_height,
        "video_codec": info.video_codec,
        "audio_codec": chosen.codec if chosen else info.audio_codec,
        "audio_tracks": _audio_tracks(info),
        "audio": chosen.index if chosen else -1,
        "audio_level": audio_mode,
        "video_action": plan.video_action,
        "audio_action": plan.audio_action,
        "audio_delay_ms": round(_audio_delay_ms(info, plan, query), 1),
        "reorder_delay_ms": round(info.reorder_delay * 1000.0, 1),
        "start_time": round(info.start_time, 4),
        "video_start_time": round(info.video_start_time, 4),
        "audio_start_time": round(chosen.start_time if chosen else info.audio_start_time, 4),
        "target_video_codec": config.transcode.video_codec,
        "target_audio_codec": config.transcode.audio_codec,
        "quality": quality.id,
        "qualities": [
            {"id": level.id, "label": level.label, "height": level.height}
            for level in QUALITY_LADDER
            if level.height == 0 or not info.height or level.height <= info.height
        ],
        "native_seek": mode == "direct",
        "exact_seek": plan.video_action == "encode",
        "mime": stream_mime(info, plan, config.transcode, burn_track is not None, audio_index),
        "url": url,
        "hls_url": hls_url,
        "subtitles": [track.to_dict() for track in tracks],
    }


def seek_payload(tools: FFmpegTools, config: Config, path: Path, query: dict,
                 target: float) -> dict:
    """Find a restart point for an already-validated target in media seconds."""
    info, _quality, _audio_index_value, _audio_mode_value, plan = _selection(tools, config, path, query)
    forward = query.get("dir", [""])[0] == "forward"
    start = target
    if plan.video_action == "copy" and target > 0:
        # ffprobe reports container PTS; subtract video_start_time so landing
        # stays aligned with the 0-based media timeline and subtitle cues.
        container_target = target + max(0.0, info.video_start_time)
        landed = tools.seek_landing(path, container_target, forward=forward)
        start = max(0.0, landed - max(0.0, info.video_start_time))
    return {
        "requested": target,
        "start": start,
        "exact": plan.video_action != "copy",
        "direction": "forward" if forward else "backward",
        "video_start_time": round(info.video_start_time, 4),
    }


def build_stream(tools: FFmpegTools, config: Config, video: Video, path: Path,
                 query: dict, start: float) -> tuple[list[str], str]:
    """Build one viewer's command from a resolved path and validated seek offset."""
    info, quality, audio_index, audio_mode, plan = _selection(tools, config, path, query)
    burn_index = None
    requested_sub = query.get("sub", [""])[0]
    if requested_sub.startswith("emb:"):
        tracks = discover_subtitles(path, info)
        track = next((track for track in tracks if track.id == requested_sub), None)
        if track is not None and track.burn_in_only:
            burn_index = int(requested_sub.split(":")[1])
    command = tools.build_stream_command(
        path, plan, config.transcode, start=start,
        burn_subtitle_index=burn_index, quality=quality,
        audio_delay_ms=_audio_delay_ms(info, plan, query), info=info,
        audio_index=audio_index, audio_mode=audio_mode,
    )
    return command, f"{video.name} @ {start:.0f}s ({plan.mode}/{quality.id})"


def hls_stream_key(tools: FFmpegTools, config: Config, video: Video, path: Path,
                   query: dict) -> tuple[str, MediaInfo, QualityLevel, int | None, str, PlaybackPlan, int | None, float]:
    """Return deterministic HLS cache key plus resolved selection tuple."""
    info, quality, audio_index, audio_mode, plan = _selection(tools, config, path, query)
    burn_index = None
    requested_sub = query.get("sub", [""])[0]
    if requested_sub.startswith("emb:"):
        tracks = discover_subtitles(path, info)
        track = next((track for track in tracks if track.id == requested_sub), None)
        if track is not None and track.burn_in_only:
            burn_index = int(requested_sub.split(":")[1])
    delay_ms = _audio_delay_ms(info, plan, query)
    try:
        stat = path.stat()
        sig = f"{stat.st_mtime_ns}:{stat.st_size}"
    except OSError:
        sig = "0:0"
    enc_sig = (
        f"{config.transcode.video_codec}:{config.transcode.audio_codec}:"
        f"{config.transcode.crf}:{config.transcode.max_video_bitrate}"
    )
    key = (
        f"{video.id}|{sig}|{quality.id}|{audio_index}|{audio_mode}|"
        f"{delay_ms:.1f}|{burn_index}|{plan.video_action}:{plan.audio_action}|{enc_sig}"
    )
    return key, info, quality, audio_index, audio_mode, plan, burn_index, delay_ms


def skip_episode(video: Video) -> tuple[int | None, int | None]:
    """A film is looked up by id alone; an episode needs its place in the run."""
    if not video.episode:
        return None, None
    return (video.season if video.season is not None else 1), video.episode


def skip_payload(segments: list[dict], pending: bool) -> dict:
    """Serialize skip-segment results and whether a background lookup is pending."""
    return {"skip_segments": segments, "skip_pending": bool(pending)}


def cached_skip(metadata, video: Video, duration: float) -> tuple[list[dict], bool]:
    """Return cached skip segments on disk and whether a lookup should be queued.

    AniSkip is tried first for anime because it is scoped to exactly that;
    TheIntroDB covers everything else, and backs AniSkip up when it has nothing.
    """
    imdb_id = (video.meta or {}).get("imdb_id") or ""
    season, episode = skip_episode(video)
    pending = False

    if video.mal_id and video.episode:
        cached = metadata.cached_skip_times(video.mal_id, video.episode, duration)
        if cached:
            return cached, False
        pending = not metadata.has_looked_up_skip(video.mal_id, video.episode)

    if imdb_id:
        cached = metadata.cached_intro_times(imdb_id, season, episode, duration)
        if cached:
            return cached, False
        pending = pending or not metadata.has_looked_up_intro(imdb_id, season, episode)

    return [], pending


def enqueue_skip(enricher, video: Video, duration: float) -> None:
    """Queue non-blocking background lookups for missing skip intervals."""
    if video.mal_id and video.episode:
        enricher.enqueue_skip(video.mal_id, video.episode)
    imdb_id = (video.meta or {}).get("imdb_id") or ""
    if imdb_id:
        season, episode = skip_episode(video)
        enricher.enqueue_intro(imdb_id, season, episode, duration)


def skip_segments(tools: FFmpegTools, metadata, enricher, video: Video,
                  path: Path, duration: float) -> tuple[list[dict], bool]:
    """Chapters first; an online answer only when the file has none.

    Chapters belong to this exact file. A shared database describes somebody
    else's copy, which may be cut differently.

    Returns the segments and whether a lookup was queued, so the client knows
    to ask again rather than concluding this episode simply has no intro.
    """
    segments = skippable(read_chapters(tools.ffprobe, path, runner=tools.chapter_probe), duration)
    if segments or metadata is None:
        return segments, False

    cached, pending = cached_skip(metadata, video, duration)
    if pending and enricher is not None:
        enqueue_skip(enricher, video, duration)
    return cached, pending
