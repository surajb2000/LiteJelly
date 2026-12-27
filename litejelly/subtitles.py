"""Subtitle discovery and conversion to WebVTT.

Browsers only understand WebVTT, so everything found on disk or inside a
container is normalised to it. SubRip is converted in pure Python so subtitles
still work when ffmpeg is unavailable; other text formats go through ffmpeg.
Bitmap subtitles (PGS/VobSub) cannot be converted and are flagged for burn-in.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path

from .ffmpeg import MediaInfo, run_quiet
from .paths import is_within

log = logging.getLogger("litejelly.subtitles")

SUBTITLE_EXTENSIONS = {".srt", ".vtt", ".ass", ".ssa", ".sub", ".sbv", ".smi"}
# Formats converted solely by ffmpeg when served as WebVTT.
FFMPEG_ONLY_EXTENSIONS = {".sub", ".sbv", ".smi"}
FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".woff", ".woff2"}
SUBTITLE_DIR_NAMES = {"subs", "subtitles", "sub"}
# Converted tracks kept on disk before the oldest are dropped.
CACHE_LIMIT = 2000
# Bumped when a past version could have written a bad conversion, so those are
# never read back. v3 normalizes embedded tracks against video_start_time.
CACHE_VERSION = 3

LANGUAGE_NAMES = {
    "en": "English", "eng": "English", "english": "English",
    "es": "Spanish", "spa": "Spanish", "spanish": "Spanish",
    "fr": "French", "fre": "French", "fra": "French", "french": "French",
    "de": "German", "ger": "German", "deu": "German", "german": "German",
    "it": "Italian", "ita": "Italian", "italian": "Italian",
    "pt": "Portuguese", "por": "Portuguese", "portuguese": "Portuguese",
    "nl": "Dutch", "dut": "Dutch", "nld": "Dutch", "dutch": "Dutch",
    "ru": "Russian", "rus": "Russian", "russian": "Russian",
    "ja": "Japanese", "jpn": "Japanese", "japanese": "Japanese",
    "ko": "Korean", "kor": "Korean", "korean": "Korean",
    "zh": "Chinese", "chi": "Chinese", "zho": "Chinese", "chinese": "Chinese",
    "hi": "Hindi", "hin": "Hindi", "hindi": "Hindi",
    "ta": "Tamil", "tam": "Tamil", "tamil": "Tamil",
    "te": "Telugu", "tel": "Telugu", "telugu": "Telugu",
    "bn": "Bengali", "ben": "Bengali", "bengali": "Bengali",
    "mr": "Marathi", "mar": "Marathi", "marathi": "Marathi",
    "ar": "Arabic", "ara": "Arabic", "arabic": "Arabic",
    "tr": "Turkish", "tur": "Turkish", "turkish": "Turkish",
    "pl": "Polish", "pol": "Polish", "polish": "Polish",
    "sv": "Swedish", "swe": "Swedish", "swedish": "Swedish",
    "da": "Danish", "dan": "Danish", "danish": "Danish",
    "no": "Norwegian", "nor": "Norwegian", "norwegian": "Norwegian",
    "fi": "Finnish", "fin": "Finnish", "finnish": "Finnish",
    "cs": "Czech", "cze": "Czech", "czech": "Czech",
    "el": "Greek", "gre": "Greek", "greek": "Greek",
    "he": "Hebrew", "heb": "Hebrew", "hebrew": "Hebrew",
    "th": "Thai", "tha": "Thai", "thai": "Thai",
    "vi": "Vietnamese", "vie": "Vietnamese", "vietnamese": "Vietnamese",
    "id": "Indonesian", "ind": "Indonesian", "indonesian": "Indonesian",
}
_TO_BCP47 = {v: k for k, v in LANGUAGE_NAMES.items() if len(k) == 2}

_SRT_TIME = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_VTT_TIME = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})\.(\d{1,3})")
_CUE_INDEX = re.compile(r"^\d+$")


@dataclass
class SubtitleTrack:
    id: str
    label: str
    language: str          # BCP-47-ish tag for the <track srclang> attribute
    kind: str              # "external" | "embedded"
    codec: str = ""
    forced: bool = False
    default: bool = False
    burn_in_only: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def language_from_token(token: str) -> tuple[str, str]:
    """Map a filename token or ffprobe tag to (srclang, display name)."""
    key = token.strip().lower().replace("_", "-")
    base = key.split("-")[0]
    name = LANGUAGE_NAMES.get(key) or LANGUAGE_NAMES.get(base)
    if not name:
        return "", ""
    return _TO_BCP47.get(name, base[:2]), name


def _sidecar_candidates(video_path: Path) -> list[Path]:
    stem = video_path.stem.lower()
    found: list[Path] = []
    seen: set[str] = set()

    def collect(directory: Path, require_stem: bool) -> None:
        if not is_within(video_path.parent, directory):
            return
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return
        for entry in entries:
            # Name checks first: a film folder can hold thousands of files, and
            # resolving and statting each one cost 2.5 s per playback start.
            if entry.suffix.lower() not in SUBTITLE_EXTENSIONS:
                continue
            if require_stem and not entry.stem.lower().startswith(stem):
                continue
            if not is_within(video_path.parent, entry) or not entry.is_file():
                continue
            try:
                if entry.stat().st_size == 0:
                    continue
            except OSError:
                continue
            key = str(entry).lower()
            if key not in seen:
                seen.add(key)
                found.append(entry)

    parent = video_path.parent
    collect(parent, require_stem=True)

    # Rips often drop subtitles in a Subs/ folder, sometimes one per title.
    try:
        children = sorted(p for p in parent.iterdir()
                          if p.name.lower() in SUBTITLE_DIR_NAMES and p.is_dir())
    except OSError:
        children = []
    for child in children:
        collect(child, require_stem=False)
        nested = child / video_path.stem
        if nested.is_dir():
            collect(nested, require_stem=False)
    return found


def _describe_sidecar(video_path: Path, sub_path: Path, position: int) -> SubtitleTrack:
    stem = video_path.stem.lower()
    name = sub_path.stem
    remainder = name[len(stem):] if name.lower().startswith(stem) else name
    tokens = [t for t in re.split(r"[.\-_ ]+", remainder) if t]

    forced = any(t.lower() == "forced" for t in tokens)
    sdh = any(t.lower() in {"sdh", "cc", "hi"} for t in tokens)
    srclang, language_name = "", ""
    for token in tokens:
        srclang, language_name = language_from_token(token)
        if language_name:
            break

    label = language_name or (" ".join(tokens).strip() or sub_path.stem)
    if forced:
        label += " (Forced)"
    if sdh:
        label += " (SDH)"
    return SubtitleTrack(
        id=f"ext:{position}",
        label=label,
        language=srclang,
        kind="external",
        codec=sub_path.suffix.lstrip("."),
        forced=forced,
    )


def discover(video_path: Path, info: MediaInfo) -> list[SubtitleTrack]:
    """All subtitle tracks available for a video, external first."""
    tracks: list[SubtitleTrack] = []

    for position, sub_path in enumerate(_sidecar_candidates(video_path)):
        tracks.append(_describe_sidecar(video_path, sub_path, position))

    for stream in info.subtitles:
        srclang, language_name = language_from_token(stream.language)
        label = stream.title or language_name or f"Track {stream.index + 1}"
        if stream.forced and "forced" not in label.lower():
            label += " (Forced)"
        if stream.is_bitmap:
            label += " (Image)"
        tracks.append(SubtitleTrack(
            id=f"emb:{stream.index}",
            label=label,
            language=srclang,
            kind="embedded",
            codec=stream.codec,
            forced=stream.forced,
            default=stream.default,
            burn_in_only=stream.is_bitmap,
        ))
    return tracks


def _decode_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# An upload is written out as whatever its text actually is, never as whatever
# the browser called it.
UPLOAD_FORMATS = {"srt": ".srt", "vtt": ".vtt", "ass": ".ass"}
MAX_SUBTITLE_BYTES = 2 * 1024 * 1024

_SRT_CUE = re.compile(r"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->")
_LANGUAGE_TAG = re.compile(r"^[a-z]{2,3}$")


def sniff_format(text: str) -> str | None:
    """Which subtitle format this text really is, or None if it is not one.

    A name proves nothing - anything at all can be called .srt - so the file
    has to look like what it claims before it is written into a media folder.
    """
    head = text.lstrip("\ufeff").lstrip()
    if head[:6].upper() == "WEBVTT":
        return "vtt"
    lowered = head[:4096].lower()
    if any(marker in lowered for marker in
           ("[script info]", "[v4+ styles]", "[v4 styles]")):
        return "ass"
    if _SRT_CUE.search(text):
        return "srt"
    return None


def language_from_name(name: str) -> str:
    """The language tag a file name suggests, or "" when it suggests none."""
    stem = Path(name).stem
    tokens = [t for t in re.split(r"[.\-_ ]+", stem) if t]
    # Language usually trails the title, so the last one that resolves wins.
    for token in reversed(tokens):
        srclang, language_name = language_from_token(token)
        if language_name:
            return srclang
    return ""


def sidecar_target(video_path: Path, language: str, extension: str) -> Path:
    """A free name beside the video that discovery will find and label."""
    tag = (language or "").strip().lower()
    if not _LANGUAGE_TAG.match(tag):
        tag = "und"
    folder = video_path.parent
    candidate = folder / f"{video_path.stem}.{tag}{extension}"
    counter = 2
    while os.path.lexists(candidate):
        if counter > 99:
            raise FileExistsError("There are too many subtitle files for this video")
        candidate = folder / f"{video_path.stem}.{tag}.{counter}{extension}"
        counter += 1
    return candidate


def save_sidecar(video_path: Path, data: bytes, language: str) -> Path:
    """Write an uploaded subtitle beside its video, as UTF-8.

    The caller supplies a path that is already known to be inside a media
    folder, and the name is built from that path rather than from anything the
    client sent, so there is nothing here to traverse with.
    """
    if not data:
        raise ValueError("That file is empty")
    if len(data) > MAX_SUBTITLE_BYTES:
        raise ValueError("Subtitle files are limited to 2 MB")

    # Line endings are normalised here and writing is told not to translate
    # them again. Windows turned the \r\n an .srt already had into \r\r\n, and
    # the stray \r read as a blank line, which ends a cue - so every cue kept
    # its timing and lost its text.
    text = _decode_text(data).replace("\r\n", "\n").replace("\r", "\n")
    kind = sniff_format(text)
    if kind is None:
        raise ValueError("That is not a SubRip, WebVTT or SSA/ASS subtitle")

    handle, name = tempfile.mkstemp(dir=video_path.parent, prefix=".subtitle-", suffix=".part")
    temp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        for _attempt in range(100):
            target = sidecar_target(video_path, language, UPLOAD_FORMATS[kind])
            try:
                handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            reserved = os.fstat(handle)
            os.close(handle)
            try:
                temp.replace(target)
            except OSError:
                current = target.lstat()
                if (current.st_ino, current.st_dev, current.st_size) == (reserved.st_ino, reserved.st_dev, 0):
                    target.unlink()
                raise
            return target
        raise FileExistsError("Subtitle filename is busy; try again")
    finally:
        temp.unlink(missing_ok=True)


def track_id_for(video_path: Path, sub_path: Path) -> str:
    """The id discover() will give a sidecar, or "" if it cannot see it."""
    for position, candidate in enumerate(_sidecar_candidates(video_path)):
        if candidate == sub_path:
            return f"ext:{position}"
    return ""


def srt_to_vtt(text: str) -> str:
    """Convert SubRip to WebVTT without touching ffmpeg."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    lines_out: list[str] = ["WEBVTT", ""]
    previous_blank = True

    for line in text.split("\n"):
        stripped = line.strip()
        if previous_blank and _CUE_INDEX.match(stripped):
            # Drop the numeric counter; WebVTT does not need it.
            previous_blank = False
            continue
        if "-->" in stripped:
            converted = _SRT_TIME.sub(
                lambda m: (
                    f"{int(m.group(1)):02d}:{m.group(2)}:{m.group(3)}.{m.group(4):0<3.3}"
                    f" --> "
                    f"{int(m.group(5)):02d}:{m.group(6)}:{m.group(7)}.{m.group(8):0<3.3}"
                ),
                stripped,
            )
            lines_out.append(converted)
        else:
            lines_out.append(line)
        previous_blank = not stripped
    return "\n".join(lines_out) + "\n"


def _ensure_vtt_header(text: str) -> str:
    # Line endings are flattened here because this is what every path that is
    # not srt_to_vtt goes through. A file that already held \r\n came back out
    # of the cache as \n\n, and a blank line between a timing and its text ends
    # the cue - so the cue kept its timing and lost every word.
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if not text.lstrip().upper().startswith("WEBVTT"):
        return "WEBVTT\n\n" + text
    return text


def _cue_seconds(match: re.Match) -> float:
    hours = int(match.group(1) or 0)
    millis = int(match.group(4).ljust(3, "0"))
    return hours * 3600 + int(match.group(2)) * 60 + int(match.group(3)) + millis / 1000.0


def _format_cue_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{int(hours):02d}:{int(minutes):02d}:{secs:06.3f}"


def shift_vtt(text: str, offset: float) -> str:
    """Re-base cue timings for a stream that was restarted at ``offset`` seconds.

    Cues that end before the offset are dropped entirely.
    """
    if offset <= 0:
        return text
    return shift_vtt_signed(text, -offset)


def shift_vtt_signed(text: str, delta: float) -> str:
    """Shift all WebVTT cue timings by ``delta`` seconds (positive or negative).

    Cues that end at or before ``0`` are dropped.
    """
    if abs(delta) < 1e-4:
        return text

    blocks_out: list[str] = []
    for block in re.split(r"\n\s*\n", text.strip("\n")):
        lines = block.split("\n")
        timing_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            blocks_out.append(block)
            continue

        line = lines[timing_index]
        matches = list(_VTT_TIME.finditer(line))
        if len(matches) < 2:
            blocks_out.append(block)
            continue

        start = _cue_seconds(matches[0]) + delta
        end = _cue_seconds(matches[1]) + delta
        if end <= 0:
            continue

        trailing = line[matches[1].end():]
        lines[timing_index] = f"{_format_cue_time(start)} --> {_format_cue_time(end)}{trailing}"
        blocks_out.append("\n".join(lines))

    return "\n\n".join(blocks_out) + "\n"


_ASS_TIME = re.compile(r"(\d+):(\d{2}):(\d{2})[.](\d{1,3})")
_ASS_TAG_BLOCK = re.compile(r"\{([^}]*)\}")
_ASS_POS = re.compile(r"\\pos\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)")
_ASS_AN = re.compile(r"\\an([1-9])\b")
_ASS_A = re.compile(r"\\a(\d{1,2})\b")
_ASS_COLOR = re.compile(r"\\(?:1?c)(?:&H([0-9a-fA-F]{1,8})&?)")
_ASS_LEGACY_ALIGN = {
    1: 1, 2: 2, 3: 3, 5: 7, 6: 8, 7: 9, 9: 4, 10: 5, 11: 6,
}


def _ass_seconds(token: str) -> float | None:
    match = _ASS_TIME.match((token or "").strip())
    if not match:
        return None
    frac = match.group(4)
    millis = int(frac.ljust(3, "0")[:3])
    return (
        int(match.group(1)) * 3600
        + int(match.group(2)) * 60
        + int(match.group(3))
        + millis / 1000.0
    )


def _format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    total_cs = int(round(seconds * 100.0))
    hours, rem_cs = divmod(total_cs, 360000)
    minutes, rem_cs = divmod(rem_cs, 6000)
    secs, cs = divmod(rem_cs, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def shift_ass(text: str, delta: float) -> str:
    """Shift ASS/SSA Dialogue timestamps by ``delta`` seconds while preserving styles and tags."""
    if abs(delta) < 1e-4:
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    in_events = False
    start_idx: int | None = None
    end_idx: int | None = None
    out: list[str] = []

    for raw_line in text.split("\n"):
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_events = stripped[1:-1].strip().lower() == "events"
            out.append(raw_line)
            continue
        if in_events and stripped.lower().startswith("format:"):
            fields = [f.strip().lower() for f in stripped.split(":", 1)[1].split(",")]
            start_idx = fields.index("start") if "start" in fields else None
            end_idx = fields.index("end") if "end" in fields else None
            out.append(raw_line)
            continue
        if (
            in_events
            and start_idx is not None
            and end_idx is not None
            and stripped.lower().startswith("dialogue:")
        ):
            prefix, _, body = raw_line.partition(":")
            leading_ws = body[: len(body) - len(body.lstrip())]
            parts = body.lstrip().split(",", max(start_idx, end_idx) + 1)
            if len(parts) > max(start_idx, end_idx):
                start = _ass_seconds(parts[start_idx])
                end = _ass_seconds(parts[end_idx])
                if start is not None and end is not None:
                    new_start = start + delta
                    new_end = end + delta
                    if new_end <= 0 or new_end <= new_start:
                        continue
                    parts[start_idx] = _format_ass_time(max(0.0, new_start))
                    parts[end_idx] = _format_ass_time(new_end)
                    out.append(f"{prefix}:{leading_ws}{','.join(parts)}")
                    continue
        out.append(raw_line)
    return "\n".join(out)


def _ass_color_to_css(raw: str) -> str:
    """Convert ASS &HAABBGGRR / &HBBGGRR hex to #RRGGBB."""
    cleaned = re.sub(r"[^0-9a-fA-F]", "", raw or "")
    if not cleaned:
        return ""
    cleaned = cleaned.zfill(6)
    if len(cleaned) >= 8:
        cleaned = cleaned[-6:]
    bb, gg, rr = cleaned[0:2], cleaned[2:4], cleaned[4:6]
    return f"#{rr}{gg}{bb}".lower()


def _parse_ass_spans(raw_text: str, style: dict) -> tuple[list[dict], int, list[float] | None, bool]:
    """Parse inline ASS override tags into styled spans, alignment, position and drawing flag."""
    align = style.get("alignment", 2)
    pos = None
    drawing = False
    state = {
        "i": bool(style.get("italic", False)),
        "b": bool(style.get("bold", False)),
        "u": bool(style.get("underline", False)),
        "s": bool(style.get("strike", False)),
        "color": style.get("color", ""),
    }
    spans: list[dict] = []

    def push_text(chunk: str) -> None:
        if not chunk or drawing:
            return
        clean = chunk.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", "\u00a0")
        if not clean:
            return
        spans.append({
            "text": clean,
            "i": state["i"],
            "b": state["b"],
            "u": state["u"],
            "s": state["s"],
            "color": state["color"],
        })

    cursor = 0
    for match in _ASS_TAG_BLOCK.finditer(raw_text):
        push_text(raw_text[cursor:match.start()])
        cursor = match.end()
        tags = match.group(1)

        if "\\p0" in tags:
            drawing = False
        elif re.search(r"\\p[1-9]", tags):
            drawing = True

        pos_m = _ASS_POS.search(tags)
        if pos_m:
            pos = [float(pos_m.group(1)), float(pos_m.group(2))]

        an_m = _ASS_AN.search(tags)
        if an_m:
            align = int(an_m.group(1))
        else:
            a_m = _ASS_A.search(tags)
            if a_m:
                align = _ASS_LEGACY_ALIGN.get(int(a_m.group(1)), align)

        if "\\r" in tags:
            state["i"] = bool(style.get("italic", False))
            state["b"] = bool(style.get("bold", False))
            state["u"] = bool(style.get("underline", False))
            state["s"] = bool(style.get("strike", False))
            state["color"] = style.get("color", "")

        if "\\i1" in tags:
            state["i"] = True
        elif "\\i0" in tags:
            state["i"] = False
        if "\\b1" in tags:
            state["b"] = True
        elif "\\b0" in tags:
            state["b"] = False
        if "\\u1" in tags:
            state["u"] = True
        elif "\\u0" in tags:
            state["u"] = False
        if "\\s1" in tags:
            state["s"] = True
        elif "\\s0" in tags:
            state["s"] = False

        color_m = _ASS_COLOR.search(tags)
        if color_m:
            parsed_color = _ass_color_to_css(color_m.group(1))
            if parsed_color:
                state["color"] = parsed_color

    push_text(raw_text[cursor:])
    return spans, align, pos, drawing


def parse_ass_cues(text: str, shift_seconds: float = 0.0) -> dict:
    """Parse SSA/ASS text into normalized JSON cue data without external tools."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    section = ""
    play_res_x = 384
    play_res_y = 288
    style_fields: list[str] = []
    event_fields: list[str] = []
    styles: dict[str, dict] = {}
    cues: list[dict] = []

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue

        if section == "script info":
            key, _, val = line.partition(":")
            k = key.strip().lower()
            v = val.strip()
            if k == "playresx" and v.isdigit() and int(v) > 0:
                play_res_x = int(v)
            elif k == "playresy" and v.isdigit() and int(v) > 0:
                play_res_y = int(v)
        elif section in ("v4+ styles", "v4 styles"):
            if line.lower().startswith("format:"):
                style_fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
            elif line.lower().startswith("style:") and style_fields:
                vals = [v.strip() for v in line.split(":", 1)[1].split(",", len(style_fields) - 1)]
                row = dict(zip(style_fields, vals))
                name = row.get("name", "Default")
                align_val = 2
                try:
                    raw_align = int(row.get("alignment", "2"))
                    align_val = _ASS_LEGACY_ALIGN.get(raw_align, raw_align) if section == "v4 styles" else raw_align
                except ValueError:
                    align_val = 2
                if not 1 <= align_val <= 9:
                    align_val = 2
                styles[name] = {
                    "color": _ass_color_to_css(row.get("primarycolour", "")),
                    "bold": row.get("bold", "0") not in ("0", "", "false"),
                    "italic": row.get("italic", "0") not in ("0", "", "false"),
                    "underline": row.get("underline", "0") not in ("0", "", "false"),
                    "strike": row.get("strikeout", "0") not in ("0", "", "false"),
                    "alignment": align_val,
                }
        elif section == "events":
            if line.lower().startswith("format:"):
                event_fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
            elif line.lower().startswith("dialogue:") and event_fields:
                vals = line.split(":", 1)[1].lstrip().split(",", len(event_fields) - 1)
                row = dict(zip(event_fields, vals))
                start = _ass_seconds(row.get("start", ""))
                end = _ass_seconds(row.get("end", ""))
                if start is None or end is None:
                    continue
                start += shift_seconds
                end += shift_seconds
                if end <= 0 or end <= start:
                    continue
                start = max(0.0, start)
                style = styles.get(row.get("style", "").strip(), {})
                raw_text = row.get("text", "")
                spans, align, pos, drawing = _parse_ass_spans(raw_text, style)
                if drawing or not spans:
                    continue
                pos_pct = None
                if pos is not None:
                    pos_pct = [
                        round(max(0.0, min(100.0, (pos[0] / play_res_x) * 100.0)), 2),
                        round(max(0.0, min(100.0, (pos[1] / play_res_y) * 100.0)), 2),
                    ]
                try:
                    layer = int(row.get("layer", "0") or 0)
                except ValueError:
                    layer = 0
                cues.append({
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "layer": layer,
                    "align": align,
                    "pos": pos_pct,
                    "spans": spans,
                    "text": "".join(s["text"] for s in spans),
                })

    cues.sort(key=lambda item: (item["start"], item["layer"], item["end"]))
    return {
        "format": "ass-cues",
        "playResX": play_res_x,
        "playResY": play_res_y,
        "cues": cues,
    }


def ass_to_vtt(text: str, shift_seconds: float = 0.0) -> str:
    """Convert SSA/ASS text to WebVTT in pure Python as a fallback."""
    parsed = parse_ass_cues(text, shift_seconds=shift_seconds)
    lines_out: list[str] = ["WEBVTT", ""]
    for cue in parsed["cues"]:
        body = cue["text"].strip()
        if not body:
            continue
        lines_out.append(f"{_format_cue_time(cue['start'])} --> {_format_cue_time(cue['end'])}")
        lines_out.append(body)
        lines_out.append("")
    return "\n".join(lines_out)


class SubtitleService:
    """Resolves track ids to WebVTT or structured ASS cue payloads, with an on-disk cache."""

    def __init__(self, tools, cache_dir: Path):
        self.tools = tools
        self.cache_dir = cache_dir / "subtitles"

    def _cache_path(self, video_path: Path, track_id: str, ext: str = ".vtt",
                    video_start_time: float = 0.0) -> Path | None:
        try:
            stat = video_path.stat()
        except OSError:
            return None
        key = f"v{CACHE_VERSION}|{video_path}|{stat.st_mtime_ns}|{track_id}"
        if track_id.startswith("emb:") and abs(video_start_time) > 0.005:
            key += f"|vst={video_start_time:.3f}"
        # "ext:0" only means "the first sidecar", and which file that is
        # changes the moment one is added or replaced. The video's own mtime
        # does not move when that happens, so the sidecar has to be named in
        # the key or the previous conversion is served in its place.
        if track_id.startswith("ext:"):
            key += f"|{self._sidecar_fingerprint(video_path, track_id)}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}{ext}"

    @staticmethod
    def _sidecar_fingerprint(video_path: Path, track_id: str) -> str:
        _, _, raw_index = track_id.partition(":")
        if not raw_index.isdigit():
            return "?"
        candidates = _sidecar_candidates(video_path)
        index = int(raw_index)
        if index >= len(candidates):
            return "?"
        sub_path = candidates[index]
        try:
            stat = sub_path.stat()
            return f"{sub_path.resolve()}|{stat.st_mtime_ns}|{stat.st_size}"
        except OSError:
            return sub_path.name

    def get_vtt(self, video_path: Path, track_id: str, offset: float = 0.0,
                video_start_time: float = 0.0) -> str | None:
        base = self._get_base_vtt(video_path, track_id, video_start_time=video_start_time)
        if base is None:
            return None
        return shift_vtt(base, offset)

    @staticmethod
    def _write_cache_text(cache_path: Path, text: str) -> None:
        """Atomically persist converted subtitle text so concurrent readers never see partial files."""
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".sub-", suffix=cache_path.suffix, dir=cache_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            os.replace(tmp_name, cache_path)
        except BaseException:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def get_ass_json(self, video_path: Path, track_id: str,
                     video_start_time: float = 0.0) -> str | None:
        """Return serialized structured cue JSON for ASS/SSA tracks, or None."""
        cache_path = self._cache_path(video_path, track_id, ext=".json",
                                      video_start_time=video_start_time)
        if cache_path and cache_path.is_file():
            try:
                return cache_path.read_text(encoding="utf-8")
            except OSError:
                pass

        raw_ass = self._load_raw_ass(video_path, track_id)
        if raw_ass is None:
            return None
        shift = -video_start_time if (track_id.startswith("emb:") and abs(video_start_time) > 0.005) else 0.0
        payload = json.dumps(parse_ass_cues(raw_ass, shift_seconds=shift), ensure_ascii=False)
        if cache_path:
            try:
                self._write_cache_text(cache_path, payload)
                self._prune_cache()
            except OSError as exc:
                log.debug("Could not cache subtitle JSON: %s", exc)
        return payload

    def get_ass(self, video_path: Path, track_id: str,
                video_start_time: float = 0.0) -> str | None:
        """Return raw ASS/SSA subtitle text (timestamp-shifted if needed), or None."""
        cache_path = self._cache_path(video_path, track_id, ext=".ass",
                                      video_start_time=video_start_time)
        if cache_path and cache_path.is_file():
            try:
                return cache_path.read_text(encoding="utf-8")
            except OSError:
                pass

        raw_ass = self._load_raw_ass(video_path, track_id)
        if raw_ass is None:
            return None
        shift = -video_start_time if (track_id.startswith("emb:") and abs(video_start_time) > 0.005) else 0.0
        text = shift_ass(raw_ass, shift) if abs(shift) > 1e-4 else raw_ass
        if cache_path:
            try:
                self._write_cache_text(cache_path, text)
                self._prune_cache()
            except OSError as exc:
                log.debug("Could not cache ASS subtitle: %s", exc)
        return text

    def list_fonts(self, video_path: Path) -> dict[str, Path]:
        """Collect sidecar and embedded container fonts for full ASS rendering."""
        fonts: dict[str, Path] = {}
        parent = video_path.parent
        for folder_name in ("fonts", "Fonts"):
            font_dir = parent / folder_name
            if not is_within(parent, font_dir) or not font_dir.is_dir():
                continue
            try:
                entries = sorted(font_dir.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.suffix.lower() not in FONT_EXTENSIONS:
                    continue
                if is_within(parent, entry) and entry.is_file():
                    fonts[entry.name] = entry

        for name, path in self._extract_embedded_fonts(video_path).items():
            fonts.setdefault(name, path)
        return fonts

    def _font_cache_dir(self, video_path: Path) -> Path | None:
        try:
            stat = video_path.stat()
        except OSError:
            return None
        key = f"v1|{video_path}|{stat.st_mtime_ns}|{stat.st_size}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return self.cache_dir / "fonts" / digest

    def _extract_embedded_fonts(self, video_path: Path) -> dict[str, Path]:
        out_dir = self._font_cache_dir(video_path)
        if out_dir is None:
            return {}
        done_marker = out_dir / ".done"
        if done_marker.is_file():
            return self._read_cached_fonts(out_dir)

        if not self.tools or not self.tools.can_probe or not self.tools.available:
            return {}

        probe_cmd = [
            self.tools.ffprobe, "-v", "quiet", "-print_format", "json",
            "-show_streams", "-select_streams", "t", str(video_path),
        ]
        try:
            probe_res = run_quiet(
                probe_cmd, timeout=30, cancel_event=getattr(self.tools, "_stop", None)
            )
        except (subprocess.SubprocessError, OSError):
            return {}
        if probe_res.returncode != 0 or not probe_res.stdout:
            return {}
        try:
            streams = json.loads(probe_res.stdout.decode("utf-8", "replace")).get("streams") or []
        except ValueError:
            return {}

        jobs: list[tuple[int, str]] = []
        used_names: set[str] = set()
        for t_idx, stream in enumerate(streams):
            tags = stream.get("tags") or {}
            raw_name = str(tags.get("filename") or "").strip()
            mimetype = str(tags.get("mimetype") or "").lower()
            safe_name = Path(raw_name.replace("\\", "/")).name if raw_name else ""
            if not safe_name or safe_name in (".", ".."):
                if "font" in mimetype or "truetype" in mimetype or "opentype" in mimetype:
                    ext = ".otf" if "opentype" in mimetype else ".ttf"
                    safe_name = f"font_{t_idx}{ext}"
                else:
                    continue
            ext = Path(safe_name).suffix.lower()
            is_font = ext in FONT_EXTENSIONS or any(
                tok in mimetype for tok in ("font", "truetype", "opentype")
            )
            if not is_font:
                continue
            if ext not in FONT_EXTENSIONS:
                safe_name = f"{safe_name}.ttf"
            while safe_name in used_names:
                stem = Path(safe_name).stem
                safe_name = f"{stem}_{t_idx}{Path(safe_name).suffix}"
            used_names.add(safe_name)
            jobs.append((t_idx, safe_name))
            if len(jobs) >= 80:
                break

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return {}

        if jobs:
            dump_cmd = [self.tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]
            for t_idx, safe_name in jobs:
                dump_cmd.extend([f"-dump_attachment:t:{t_idx}", str(out_dir / safe_name)])
            dump_cmd.extend(["-i", str(video_path)])
            try:
                run_quiet(dump_cmd, timeout=60, cancel_event=getattr(self.tools, "_stop", None))
            except (subprocess.SubprocessError, OSError):
                pass

        try:
            done_marker.write_text("ok", encoding="utf-8")
        except OSError:
            pass
        return self._read_cached_fonts(out_dir)

    @staticmethod
    def _read_cached_fonts(out_dir: Path) -> dict[str, Path]:
        result: dict[str, Path] = {}
        try:
            entries = sorted(out_dir.iterdir())
        except OSError:
            return result
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_file():
                continue
            if entry.suffix.lower() not in FONT_EXTENSIONS:
                continue
            try:
                if entry.stat().st_size > 0:
                    result[entry.name] = entry
            except OSError:
                continue
        return result

    def _load_raw_ass(self, video_path: Path, track_id: str) -> str | None:
        kind, _, raw_index = track_id.partition(":")
        if not raw_index.isdigit():
            return None
        index = int(raw_index)
        if kind == "ext":
            candidates = _sidecar_candidates(video_path)
            if index >= len(candidates):
                return None
            sub_path = candidates[index]
            if sub_path.suffix.lower() not in (".ass", ".ssa"):
                return None
            try:
                return _decode_text(sub_path.read_bytes())
            except OSError:
                return None
        if kind == "emb":
            if not self.tools or not self.tools.available:
                return None
            cmd = [self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-i", str(video_path), "-map", f"0:s:{index}", "-f", "ass", "pipe:1"]
            try:
                result = run_quiet(cmd, timeout=60, cancel_event=getattr(self.tools, "_stop", None))
            except (subprocess.SubprocessError, OSError):
                return None
            if result.returncode != 0 or not result.stdout:
                return None
            return _decode_text(result.stdout)
        return None

    def _get_base_vtt(self, video_path: Path, track_id: str,
                      video_start_time: float = 0.0) -> str | None:
        cache_path = self._cache_path(video_path, track_id, ext=".vtt",
                                      video_start_time=video_start_time)
        if cache_path and cache_path.is_file():
            try:
                return cache_path.read_text(encoding="utf-8")
            except OSError:
                pass

        vtt = self._build_vtt(video_path, track_id, video_start_time=video_start_time)
        if vtt and cache_path:
            try:
                # newline="" inside _write_cache_text keeps LF on Windows.
                self._write_cache_text(cache_path, vtt)
                self._prune_cache()
            except OSError as exc:
                log.debug("Could not cache subtitle: %s", exc)
        return vtt

    def _prune_cache(self) -> None:
        """Keep the newest conversions only.

        Every track of every file gets its own copy, and the name includes the
        video's mtime, so re-encoding a library would otherwise leave the old
        conversions behind for ever.
        """
        try:
            files = [p for p in self.cache_dir.iterdir()
                     if p.suffix.lower() in (".vtt", ".json", ".ass")]
        except OSError:
            return
        if len(files) <= CACHE_LIMIT:
            return
        try:
            files.sort(key=lambda path: path.stat().st_mtime)
        except OSError:
            return
        for path in files[:len(files) - CACHE_LIMIT]:
            try:
                path.unlink()
            except OSError:
                pass

    def _build_vtt(self, video_path: Path, track_id: str,
                   video_start_time: float = 0.0) -> str | None:
        kind, _, raw_index = track_id.partition(":")
        if not raw_index.isdigit():
            return None
        index = int(raw_index)

        if kind == "ext":
            candidates = _sidecar_candidates(video_path)
            if index >= len(candidates):
                return None
            return self._convert_file(candidates[index])
        if kind == "emb":
            return self._extract_embedded(video_path, index, video_start_time=video_start_time)
        return None

    def _convert_file(self, sub_path: Path) -> str | None:
        suffix = sub_path.suffix.lower()
        if suffix in FFMPEG_ONLY_EXTENSIONS:
            return self._ffmpeg_to_vtt(["-i", str(sub_path)])
        try:
            text = _decode_text(sub_path.read_bytes())
        except OSError as exc:
            log.warning("Could not read %s: %s", sub_path.name, exc)
            return None
        if suffix in (".ass", ".ssa"):
            return ass_to_vtt(text)
        if suffix == ".vtt":
            return _ensure_vtt_header(text)
        return srt_to_vtt(text)

    def _extract_embedded(self, video_path: Path, index: int,
                          video_start_time: float = 0.0) -> str | None:
        if not self.tools or not self.tools.available:
            return None
        vtt = self._ffmpeg_to_vtt(["-i", str(video_path), "-map", f"0:s:{index}"])
        if vtt and abs(video_start_time) > 0.005:
            return shift_vtt_signed(vtt, -video_start_time)
        return vtt

    def _ffmpeg_to_vtt(self, middle: list[str]) -> str | None:
        if not self.tools.available:
            return None
        cmd = [self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               *middle, "-f", "webvtt", "pipe:1"]
        try:
            result = run_quiet(cmd, timeout=60, cancel_event=getattr(self.tools, "_stop", None))
        except (subprocess.SubprocessError, OSError) as exc:
            log.warning("Subtitle extraction failed: %s", exc)
            return None
        if result.returncode != 0 or not result.stdout:
            log.warning("Subtitle extraction produced no output")
            return None
        return _ensure_vtt_header(result.stdout.decode("utf-8", "replace"))
