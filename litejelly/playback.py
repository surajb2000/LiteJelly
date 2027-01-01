"""Request-local playback selection and presentation, independent of HTTP handling."""

from __future__ import annotations

import math
import re
import urllib.parse
from pathlib import Path

from .chapters import read_chapters, skippable
from .codecs import parse_client_caps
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
    if not math.isfinite(delay):
        return 0.0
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


def caps_from_query(query: dict) -> frozenset[str]:
    """Parse validated client capability flags from query parameters."""
    if query.get("compat", [""])[0] == "1":
        return frozenset()
    return parse_client_caps(query.get("caps", [""])[0])


def _selection(tools: FFmpegTools, config: Config, path: Path, query: dict
               ) -> tuple[MediaInfo, QualityLevel, int | None, str, PlaybackPlan]:
    """Use shared file facts to construct a fresh plan for this request's options."""
    info = tools.probe(path)
    quality = resolve_quality(query.get("quality", [""])[0])
    audio_index = _audio_index(info, query)
    audio_mode = _audio_mode(query)
    compat = query.get("compat", [""])[0] == "1"
    caps = frozenset() if compat else caps_from_query(query)
    if compat and tools.available:
        plan = PlaybackPlan("transcode", "encode", "encode",
                            "Compatibility mode (H.264 + AAC)", False)
    else:
        plan = tools.plan_playback(
            info, config.allow_hevc_direct, quality, audio_index, audio_mode,
            _audio_delay_ms(info, None, query), caps=caps,
            auto_deinterlace=bool(getattr(config, "auto_deinterlace", False)),
        )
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
    if query.get("compat", [""])[0] == "1":
        params["compat"] = "1"
    caps = caps_from_query(query)
    if caps:
        params["caps"] = ",".join(sorted(caps))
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
        mse=query.get("mse", [""])[0] == "1",
        caps=caps_from_query(query),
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
    caps_sig = ",".join(sorted(caps_from_query(query)))
    key = (
        f"{video.id}|{sig}|{quality.id}|{audio_index}|{audio_mode}|"
        f"{delay_ms:.1f}|{burn_index}|{plan.video_action}:{plan.audio_action}|{enc_sig}|{caps_sig}"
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


_EXT_AUDIO_SUFFIX_RE = re.compile(
    r"\s*[-–·]\s*(h-?sub|s-?sub|soft\s*sub|hard\s*sub|sub|a-?dub|dub|raw)\s*$",
    re.IGNORECASE,
)
_EXT_HEIGHT_RE = re.compile(r"(?<!\d)(\d{3,4})p\b", re.IGNORECASE)
_EXT_AUDIO_LABELS = {"sub": "Sub", "dub": "Dub", "raw": "Raw"}


def _slugify_server_id(label: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(label or "").strip().lower()).strip("_")
    return slug or "default"


def _normalize_audio_type(raw_value: str) -> str:
    low = str(raw_value or "").strip().lower().replace(" ", "").replace("-", "")
    if not low:
        return ""
    if low in {"sub", "hsub", "ssub", "softsub", "hardsub"}:
        return "sub"
    if low in {"dub", "adub"}:
        return "dub"
    if low == "raw":
        return "raw"
    return low


def _parse_quality_height(label: str) -> int:
    match = _EXT_HEIGHT_RE.search(str(label or ""))
    if not match:
        return 0
    val = int(match.group(1))
    return val if 144 <= val <= 4320 else 0


def _normalize_ext_source(idx: int, src: dict) -> dict:
    raw_server = str(src.get("server") or "Default").strip() or "Default"
    audio_type = _normalize_audio_type(str(src.get("audio_type") or ""))
    server_label = raw_server
    if not audio_type:
        m = _EXT_AUDIO_SUFFIX_RE.search(raw_server)
        if m:
            audio_type = _normalize_audio_type(m.group(1))
            stripped = raw_server[: m.start()].strip()
            if stripped:
                server_label = stripped
    raw_sid = str(src.get("server_id") or "").strip()
    server_id = _slugify_server_id(raw_sid or server_label)
    quality = str(src.get("quality") or "Auto").strip() or "Auto"
    height = _parse_quality_height(quality)
    return {
        "index": idx,
        "source": src,
        "server_id": server_id,
        "server_label": server_label,
        "audio_type": audio_type,
        "audio_label": _EXT_AUDIO_LABELS.get(audio_type, audio_type.title()) if audio_type else "",
        "quality": quality,
        "height": height,
    }


def _match_quality_candidate(pool: list[dict], wanted: str) -> dict | None:
    target = str(wanted or "").strip().lower()
    if not target or target == "auto":
        return None
    for entry in pool:
        if entry["quality"].lower() == target:
            return entry
    target_h = int(target[:-1]) if target.endswith("p") and target[:-1].isdigit() else (
        int(target) if target.isdigit() else 0
    )
    if target_h:
        for entry in pool:
            if entry["height"] == target_h:
                return entry
    return None


_SKIP_KIND_MAP = {
    "intro": ("intro", "Skip intro"),
    "op": ("intro", "Skip intro"),
    "opening": ("intro", "Skip intro"),
    "recap": ("intro", "Skip recap"),
    "outro": ("credits", "Skip credits"),
    "ed": ("credits", "Skip credits"),
    "ending": ("credits", "Skip credits"),
    "credits": ("credits", "Skip credits"),
}


def _normalize_ext_skip_segments(source: dict, duration: float = 0.0) -> list[dict]:
    """Validate optional skip timestamps returned by an extension source."""
    raw_items: list[dict] = []
    if isinstance(source.get("skip_segments"), list):
        raw_items.extend(x for x in source["skip_segments"] if isinstance(x, dict))
    elif isinstance(source.get("skip"), list):
        raw_items.extend(x for x in source["skip"] if isinstance(x, dict))
    for key in ("intro", "outro", "credits", "recap"):
        val = source.get(key)
        if isinstance(val, dict):
            raw_items.append({**val, "kind": val.get("kind") or key})

    clean: list[dict] = []
    seen: set[tuple[float, float, str]] = set()
    for item in raw_items:
        try:
            start = float(item.get("start"))
            end = float(item.get("end"))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        if start < 0:
            start = 0.0
        if duration > 0:
            if start >= duration:
                continue
            end = min(end, duration)
        if end - start < 2.0:
            continue
        raw_kind = str(item.get("kind") or item.get("type") or "intro").strip().lower()
        kind, default_label = _SKIP_KIND_MAP.get(raw_kind, ("intro", "Skip intro"))
        label = str(item.get("label") or default_label).strip()[:40] or default_label
        sig = (round(start, 2), round(end, 2), kind)
        if sig in seen:
            continue
        seen.add(sig)
        clean.append({
            "start": round(start, 3),
            "end": round(end, 3),
            "label": label,
            "kind": kind,
        })
    clean.sort(key=lambda s: (s["start"], s["end"]))
    return clean[:12]


def _select_ext_source(
    normalized: list[dict],
    saved_prefs: dict,
    query: dict,
) -> tuple[dict, list[dict], list[dict], list[str]]:
    """Select an extension source plus its audio/quality pools and fallback notes."""
    req_server_raw = str(query.get("server", [""])[0] or "").strip()
    req_server = _slugify_server_id(req_server_raw) if req_server_raw else ""
    raw_audio_param = str(query.get("audio_type", [""])[0] or query.get("version", [""])[0] or "").strip()
    req_audio = _normalize_audio_type(raw_audio_param) if raw_audio_param else ""
    raw_q = str(query.get("quality", [""])[0] or "").strip()

    chosen_entry: dict | None = None
    fallback_notes: list[str] = []

    # Legacy numeric source-index selector kept for backwards compatibility.
    if not req_server and not req_audio and raw_q.isdigit():
        idx_num = int(raw_q)
        if 0 <= idx_num < len(normalized):
            chosen_entry = normalized[idx_num]

    if chosen_entry is not None:
        audio_pool = [
            e for e in normalized
            if (not chosen_entry["audio_type"]) or e["audio_type"] == chosen_entry["audio_type"]
        ] or normalized
        quality_pool = [
            e for e in audio_pool if e["server_id"] == chosen_entry["server_id"]
        ] or [chosen_entry]
        return chosen_entry, audio_pool, quality_pool, fallback_notes

    want_audio = req_audio or _normalize_audio_type(saved_prefs.get("audio_type") or "")
    saved_server = str(saved_prefs.get("server_id") or "").strip()
    want_server = req_server or (_slugify_server_id(saved_server) if saved_server else "")
    want_quality = raw_q if raw_q and raw_q.lower() != "auto" else str(saved_prefs.get("quality") or "").strip()

    available_audio_ids = {e["audio_type"] for e in normalized if e["audio_type"]}
    if want_audio and available_audio_ids:
        matched_audio = [e for e in normalized if e["audio_type"] == want_audio]
        if matched_audio:
            audio_pool = matched_audio
        else:
            audio_pool = normalized
            wanted_lbl = _EXT_AUDIO_LABELS.get(want_audio, want_audio.title())
            fallback_notes.append(f"{wanted_lbl} unavailable")
    else:
        audio_pool = normalized

    if want_server:
        matched_server = [e for e in audio_pool if e["server_id"] == want_server]
        if matched_server:
            quality_pool = matched_server
        else:
            first_sid = audio_pool[0]["server_id"]
            quality_pool = [e for e in audio_pool if e["server_id"] == first_sid]
            fallback_notes.append(f"Preferred server unavailable, using {quality_pool[0]['server_label']}")
    else:
        first_sid = audio_pool[0]["server_id"]
        quality_pool = [e for e in audio_pool if e["server_id"] == first_sid]

    if want_quality and want_quality.lower() != "auto":
        matched_q = _match_quality_candidate(quality_pool, want_quality)
        if matched_q is not None:
            chosen_entry = matched_q
        else:
            chosen_entry = quality_pool[0]
            if len(quality_pool) > 1 or chosen_entry["quality"].lower() != "auto":
                fallback_notes.append(f"{want_quality} unavailable, using {chosen_entry['quality']}")
    else:
        chosen_entry = quality_pool[0]

    return chosen_entry, audio_pool, quality_pool, fallback_notes


def build_extension_payload(
    ext_mgr,
    profile_id: int,
    video_id: str,
    query: dict,
    store,
) -> dict:
    """Build a LiteJelly player payload for a remote ``ext:...`` episode."""
    resolved = ext_mgr.resolve_video_sources(profile_id, video_id)
    ep = resolved["episode"]
    sources = resolved["sources"]
    if not sources:
        raise KeyError("No playable video sources returned by extension")

    ext_id = ep["ext_id"]
    normalized = [_normalize_ext_source(idx, src) for idx, src in enumerate(sources)]
    ext_defaults = ext_mgr.get_playback_defaults(ext_id) if hasattr(ext_mgr, "get_playback_defaults") else {
        "server_id": "", "audio_type": "", "quality": "", "direct_play": "auto",
    }
    saved_prefs = store.get_ext_stream_preferences(profile_id, ext_id) if hasattr(store, "get_ext_stream_preferences") else {
        "server_id": "", "audio_type": "", "quality": "", "direct_play": "",
    }
    # Viewer overrides win per field; blank fields fall back to the extension's own defaults.
    effective_prefs = {
        "server_id": str(saved_prefs.get("server_id") or ext_defaults.get("server_id") or "").strip(),
        "audio_type": str(saved_prefs.get("audio_type") or ext_defaults.get("audio_type") or "").strip(),
        "quality": str(saved_prefs.get("quality") or ext_defaults.get("quality") or "").strip(),
        "direct_play": str(saved_prefs.get("direct_play") or ext_defaults.get("direct_play") or "auto").strip().lower(),
    }
    chosen_entry, audio_pool, quality_pool, fallback_notes = _select_ext_source(
        normalized, effective_prefs, query,
    )

    chosen_idx = chosen_entry["index"]
    chosen = chosen_entry["source"]
    fmt = str(chosen.get("format") or "mp4").lower()
    allowed_hosts = tuple(resolved.get("allowed_hosts") or ())
    cdn_headers = dict(chosen.get("headers") or {})
    direct_mode = effective_prefs["direct_play"]
    if direct_mode not in ("auto", "proxy", "direct"):
        direct_mode = "auto"

    badge_parts = [chosen_entry["server_label"]]
    if chosen_entry["audio_label"]:
        badge_parts.append(chosen_entry["audio_label"])
    badge_parts.append(chosen_entry["quality"] or "Auto")
    badge_detail = " · ".join(part for part in badge_parts if part and part != "Default") or (chosen_entry["quality"] or "Auto")

    is_hls = fmt == "hls"
    tok = ext_mgr.issue_media_token(
        url=chosen["url"],
        headers=cdn_headers,
        allowed_hosts=allowed_hosts,
        kind="hls" if is_hls else "stream",
        ext_id=ext_id,
    )
    if is_hls:
        if direct_mode == "direct" and chosen.get("direct_ok") and not cdn_headers:
            stream_url = chosen["url"]
            hls_url = stream_url
            mode = "hls"
            badge = f"Ext Direct HLS · {badge_detail}"
        else:
            if direct_mode == "direct" and (cdn_headers or not chosen.get("direct_ok")):
                fallback_notes.append("Direct play unavailable for this HLS stream; proxied through server")
            stream_url = f"/media/ext/hls?tok={tok}"
            hls_url = stream_url
            mode = "hls"
            badge = f"Ext HLS · {badge_detail}"
        native_seek = False
    else:
        allow_direct = (
            direct_mode != "proxy"
            and not cdn_headers
            and (bool(chosen.get("direct_ok")) or direct_mode == "direct")
        )
        if direct_mode == "direct" and cdn_headers:
            fallback_notes.append("Custom headers required; proxied through server")
        if allow_direct:
            stream_url = chosen["url"]
            badge = f"Ext Direct · {badge_detail}"
        else:
            stream_url = f"/media/ext/stream?tok={tok}"
            badge = f"Extension · {badge_detail}"
        hls_url = ""
        mode = "direct"
        native_seek = True

    subs: list[dict] = []
    for idx, sub in enumerate(chosen.get("subtitles") or ()):
        sub_url = str(sub.get("url") or "").strip()
        if not sub_url:
            continue
        sub_fmt = str(sub.get("format") or "").strip().lower()
        if not sub_fmt:
            low_sub = sub_url.lower().split("?", 1)[0]
            if low_sub.endswith((".ass", ".ssa")):
                sub_fmt = "ass"
            elif low_sub.endswith(".srt"):
                sub_fmt = "srt"
            else:
                sub_fmt = "vtt"
        subs.append({
            "id": f"extsub:{chosen_idx}:{idx}",
            "label": str(sub.get("label") or f"Subtitle {idx + 1}"),
            "language": str(sub.get("language") or "und"),
            "format": sub_fmt,
            "codec": sub_fmt,
            "is_ass": sub_fmt in ("ass", "ssa"),
            "burn_in_only": False,
        })

    servers: list[dict] = []
    seen_servers: set[str] = set()
    for entry in audio_pool:
        if entry["server_id"] not in seen_servers:
            seen_servers.add(entry["server_id"])
            servers.append({"id": entry["server_id"], "label": entry["server_label"]})

    audio_versions: list[dict] = []
    seen_audio: set[str] = set()
    for entry in normalized:
        if entry["audio_type"] and entry["audio_type"] not in seen_audio:
            seen_audio.add(entry["audio_type"])
            audio_versions.append({"id": entry["audio_type"], "label": entry["audio_label"]})

    qualities: list[dict] = []
    seen_qualities: set[str] = set()
    for entry in quality_pool:
        q_key = entry["quality"].lower()
        if q_key not in seen_qualities:
            seen_qualities.add(q_key)
            qualities.append({
                "id": entry["quality"],
                "label": entry["quality"],
                "height": entry["height"],
            })

    siblings = store.list_ext_episode_index_for_item(ext_id, ep["item_id"])
    next_id = ""
    next_title = ""
    prev_id = ""
    for i, row in enumerate(siblings):
        if row["video_id"] == video_id:
            if i > 0:
                prev_id = siblings[i - 1]["video_id"]
            if i + 1 < len(siblings):
                next_id = siblings[i + 1]["video_id"]
                next_title = siblings[i + 1].get("title") or ""
            break

    resume = store.get_ext_progress(profile_id, video_id) or {}
    item_key = ep.get("item_key") or f"ext:{ext_id}:{ep['item_id']}"
    title_label = ep.get("title") or "Episode"
    if ep.get("series_title"):
        title_label = f"{ep['series_title']} · {title_label}"

    reason_lbl = chosen_entry["server_label"]
    if chosen_entry["audio_label"]:
        reason_lbl = f"{reason_lbl} · {chosen_entry['audio_label']}"

    return {
        "id": video_id,
        "title": title_label,
        "series_title": ep.get("series_title") or "",
        "episode_title": ep.get("title") or "",
        "season": int(ep.get("season") or 1),
        "episode": ep.get("episode"),
        "plot": str(ep.get("description") or "").strip(),
        "filename": ep.get("episode_id") or video_id,
        "ext_id": ext_id,
        "item_id": ep["item_id"],
        "item_key": item_key,
        "is_extension": True,
        "mode": mode,
        "badge": badge,
        "reason": f"Extension source ({reason_lbl})",
        "duration": float(ep.get("duration") or 0.0),
        "width": 0,
        "height": 0,
        "output_width": 0,
        "output_height": 0,
        "video_codec": "",
        "audio_codec": "",
        "audio_tracks": [],
        "audio": -1,
        "audio_level": "normal",
        "video_action": "copy",
        "audio_action": "copy",
        "audio_delay_ms": 0.0,
        "reorder_delay_ms": 0.0,
        "start_time": 0.0,
        "video_start_time": 0.0,
        "audio_start_time": 0.0,
        "target_video_codec": "",
        "target_audio_codec": "",
        "server": chosen_entry["server_id"],
        "server_label": chosen_entry["server_label"],
        "servers": servers,
        "audio_type": chosen_entry["audio_type"],
        "audio_versions": audio_versions,
        "quality": chosen_entry["quality"],
        "qualities": qualities,
        "ext_preferences": saved_prefs,
        "fallback_note": " · ".join(fallback_notes),
        "native_seek": native_seek,
        "exact_seek": False,
        "mime": "",
        "url": stream_url,
        "hls_url": hls_url,
        "ext_hls_vod": is_hls,
        "subtitles": subs,
        "resume": resume,
        "next_id": next_id,
        "next_title": next_title,
        "prev_id": prev_id,
        "skip_segments": _normalize_ext_skip_segments(chosen, float(ep.get("duration") or 0.0)),
        "skip_pending": False,
    }
