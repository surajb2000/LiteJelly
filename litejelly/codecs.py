"""Codec compatibility tables, quality ladder, media models and stream concurrency."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

# Codecs every mainstream browser can decode natively.
DIRECT_VIDEO_CODECS = {"h264", "vp8", "vp9", "av1"}
DIRECT_AUDIO_CODECS = {"aac", "mp3", "opus", "vorbis"}
KNOWN_CLIENT_CAPS = frozenset({"hevc", "hevc10", "h10", "hdr", "ac3", "eac3", "s51"})
# Containers a browser will accept from a plain byte-range stream.
DIRECT_CONTAINERS = {"mp4", "m4v", "webm"}


def parse_client_caps(raw: str) -> frozenset[str]:
    """Parse a comma-separated client capability string against the safe allowlist."""
    if not raw:
        return frozenset()
    return frozenset(tok for tok in (p.strip().lower() for p in str(raw).split(","))
                     if tok in KNOWN_CLIENT_CAPS)

TEXT_SUBTITLE_CODECS = {
    "subrip", "srt", "ass", "ssa", "mov_text", "webvtt",
    "text", "subviewer", "subviewer1", "microdvd",
}
BITMAP_SUBTITLE_CODECS = {
    "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub",
}

FRAGMENT_MICROSECONDS = 2_000_000

# Hardware encoders, each with the rate control it actually understands: none
# of them take -crf, and they disagree about everything else. "auto" is
# resolved by trying them, because a build advertising an encoder says nothing
# about whether the machine can run it - measured on a laptop whose ffmpeg
# lists NVENC, AMF, VAAPI, D3D12 and Vulkan, of which none work.
HWACCELS = {
    "nvenc": ("h264_nvenc", ["-preset", "p4", "-rc", "vbr", "-cq", "{crf}"]),
    "qsv": ("h264_qsv", ["-global_quality", "{crf}"]),
    "amf": ("h264_amf", ["-rc", "cqp", "-qp_i", "{crf}", "-qp_p", "{crf}"]),
    "mediafoundation": ("h264_mf", ["-rate_control", "quality", "-quality", "{mfq}"]),
    "videotoolbox": ("h264_videotoolbox", ["-q:v", "{crf}"]),
    "vaapi": ("h264_vaapi", ["-qp", "{crf}"]),
    "v4l2m2m": ("h264_v4l2m2m", ["-b:v", "{bitrate}"]),
    "mediacodec": ("h264_mediacodec", ["-b:v", "{bitrate}"]),
}
# Tried in this order for "auto"; the software encoder always ends the list.
HWACCEL_ORDER = ("nvenc", "qsv", "amf", "videotoolbox", "vaapi", "v4l2m2m",
                 "mediacodec", "mediafoundation")
HWACCEL_CHOICES = ("none", "auto") + tuple(HWACCELS)

# Evening out a film whose whispers are inaudible and whose explosions are not.
# Measured on a clip alternating loud and 22 dB quieter passages: untouched,
# the gap is 22 dB; boost closes it to 10.5 and night to 5.5, both for no
# measurable CPU. loudnorm is the obvious candidate and was rejected - in one
# pass it made everything quieter still (gap 17.7) and cost six times as much.
# acompressor reached 0 dBFS, which clips.
AUDIO_MODES = {
    "off": "",
    "boost": "dynaudnorm=f=250:g=15",
    "night": "dynaudnorm=f=150:g=31:p=0.95:m=20",
}

# RFC 6381 codec strings for MediaSource.isTypeSupported. ffprobe profile
# names map to profile_idc (h264) or general_profile_idc + compatibility
# flags (hevc).
_H264_PROFILE_IDC = {
    "baseline": 0x42, "constrained baseline": 0x42, "main": 0x4D,
    "extended": 0x58, "high": 0x64, "high 10": 0x6E, "high 4:2:2": 0x7A,
    "high 4:4:4 predictive": 0xF4,
}
_HEVC_PROFILES = {"main": (1, "6"), "main 10": (2, "4"), "main still picture": (3, "C")}
_AAC_PROFILES = {"lc": "mp4a.40.2", "main": "mp4a.40.1", "he-aac": "mp4a.40.5",
                 "he-aacv2": "mp4a.40.29"}
_ENCODER_VIDEO_STRINGS = {"libx264": "avc1.640028", "h264": "avc1.640028",
                          "libx265": "hvc1.1.6.L120.B0", "hevc": "hvc1.1.6.L120.B0"}
_ENCODER_AUDIO_STRINGS = {"aac": "mp4a.40.2", "libfdk_aac": "mp4a.40.2", "libopus": "opus",
                          "opus": "opus", "libmp3lame": "mp4a.6B", "mp3": "mp4a.6B"}


def _video_codec_string(codec: str, profile: str, level: int) -> str:
    codec, profile = codec.lower(), profile.lower().strip()
    if codec == "h264":
        idc = _H264_PROFILE_IDC.get(profile, 0x64)
        constraint = 0x40 if profile.startswith("constrained") else 0x00
        lvl = level if 9 < level < 256 else 40
        return f"avc1.{idc:02X}{constraint:02X}{lvl:02X}"
    if codec == "hevc":
        idc, compat = _HEVC_PROFILES.get(profile, (1, "6"))
        return f"hvc1.{idc}.{compat}.L{level if level > 0 else 120}.B0"
    if codec == "vp9":
        digit = profile[-1] if profile[-1:].isdigit() else "0"
        return f"vp09.0{digit}.10.{'10' if digit in '23' else '08'}"
    if codec == "av1":
        return "av01.0.08M.08"
    return ""


def _audio_codec_string(codec: str, profile: str) -> str:
    codec = codec.lower()
    if codec == "aac":
        return _AAC_PROFILES.get(profile.lower().strip(), "mp4a.40.2")
    return {"mp3": "mp4a.6B", "opus": "opus", "flac": "flac",
            "ac3": "ac-3", "eac3": "ec-3"}.get(codec, "")


def _double_bitrate(rate: str) -> str:
    """'3000k' -> '6000k'; used for the rate-control buffer size."""
    text = str(rate).strip().lower()
    suffix = ""
    if text and text[-1] in "km":
        suffix, text = text[-1], text[:-1]
    try:
        return f"{int(float(text) * 2)}{suffix}"
    except ValueError:
        return "6000k"


def _scale_filter(width: int, height: int) -> str:
    """Fit inside the box without ever upscaling, keeping dimensions even.

    No padding: black bars baked into the stream would waste bitrate, and the
    player letterboxes on its own.
    """
    return (
        f"scale=w='min({width},iw)':h='min({height},ih)'"
        ":force_original_aspect_ratio=decrease"
        ",scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )


def _encoder_for(hwaccel: str, settings) -> tuple[str, list[str]]:
    """Return (encoder, rate-control arguments) for a hardware choice."""
    name = (hwaccel or "none").lower()
    if name in ("none", ""):
        return settings.video_codec, ["-preset", settings.preset,
                                      "-crf", str(settings.crf)]
    entry = HWACCELS.get(name)
    if entry is None:
        return "", []
    crf = int(getattr(settings, "crf", 23))
    values = {
        "crf": str(crf),
        # MediaFoundation wants 0-100 where higher is better, the opposite of
        # a CRF, so the scale is turned around rather than passed through.
        "mfq": str(max(1, min(100, int(round((51 - crf) / 51 * 100))))),
        "bitrate": str(getattr(settings, "max_video_bitrate", "3000k")),
    }
    encoder, template = entry
    return encoder, [part.format(**values) for part in template]


class CapacityLimiter:
    """Limit new streams without forgetting occupied slots when settings change."""

    def __init__(self, limit: int):
        self._limit = max(1, limit)
        self._active = 0
        self._closed = False
        self._condition = threading.Condition()

    def resize(self, limit: int) -> None:
        """Apply a new ceiling; running streams retain their occupied slots."""
        with self._condition:
            self._limit = max(1, limit)
            self._condition.notify_all()

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        """Reserve a slot, returning False when closed, busy or past the timeout."""
        deadline = time.monotonic() + timeout if timeout is not None else None
        with self._condition:
            while self._active >= self._limit and not self._closed:
                if not blocking:
                    return False
                remaining = deadline - time.monotonic() if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    return False
                self._condition.wait(remaining)
            if self._closed:
                return False
            self._active += 1
            return True

    def full(self) -> bool:
        """True when a new stream would have to wait."""
        with self._condition:
            return self._active >= self._limit

    def release(self) -> None:
        """Release one occupied slot and wake a waiting stream."""
        with self._condition:
            if not self._active:
                raise ValueError("No occupied stream slot")
            self._active -= 1
            self._condition.notify_all()

    def close(self) -> None:
        """Wake waiters and reject future acquisitions during server shutdown."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()


@dataclass
class AudioStream:
    index: int          # index within audio streams only (usable as 0:a:N)
    codec: str
    profile: str = ""
    language: str = ""
    title: str = ""
    channels: int = 0
    default: bool = False
    start_time: float = 0.0


@dataclass
class SubtitleStream:
    index: int          # index within subtitle streams only (usable as 0:s:N)
    codec: str
    language: str = ""
    title: str = ""
    forced: bool = False
    default: bool = False
    start_time: float = 0.0

    @property
    def is_text(self) -> bool:
        return self.codec in TEXT_SUBTITLE_CODECS

    @property
    def is_bitmap(self) -> bool:
        return self.codec in BITMAP_SUBTITLE_CODECS


@dataclass
class MediaInfo:
    duration: float = 0.0
    start_time: float = 0.0
    video_start_time: float = 0.0
    audio_start_time: float = 0.0
    container: str = ""
    video_codec: str = ""
    audio_codec: str = ""
    width: int = 0
    height: int = 0
    has_b_frames: int = 0
    fps: float = 0.0
    profile: str = ""          # ffprobe wording, e.g. "High", "Main 10"
    level: int = 0             # h264: 40 = 4.0; hevc: 120 = 4.0
    pix_fmt: str = ""          # e.g. "yuv420p", "yuv420p10le"
    field_order: str = ""      # e.g. "progressive", "tt", "bb", "tb", "bt"
    color_transfer: str = ""   # e.g. "bt709", "smpte2084", "arib-std-b67"
    color_primaries: str = ""  # e.g. "bt709", "bt2020"
    color_space: str = ""      # e.g. "bt709", "bt2020nc"
    audio_profile: str = ""    # aac only: "LC", "HE-AAC", "HE-AACv2"
    audios: list[AudioStream] = field(default_factory=list)
    subtitles: list[SubtitleStream] = field(default_factory=list)
    probed: bool = False

    @property
    def is_hdr(self) -> bool:
        return self.color_transfer.lower() in ("smpte2084", "arib-std-b67")

    @property
    def is_interlaced(self) -> bool:
        return self.field_order.lower() in ("tt", "bb", "tb", "bt")

    @property
    def is_10bit_h264(self) -> bool:
        if self.video_codec != "h264":
            return False
        low_prof = self.profile.lower()
        low_pix = self.pix_fmt.lower()
        return "high 10" in low_prof or "high 4:2:2" in low_prof or "10" in low_pix or "12" in low_pix

    @property
    def is_10bit_hevc(self) -> bool:
        if self.video_codec != "hevc":
            return False
        low_prof = self.profile.lower()
        low_pix = self.pix_fmt.lower()
        return "main 10" in low_prof or "10" in low_pix or "12" in low_pix

    def audio(self, index: int | None = None) -> AudioStream | None:
        """The requested track, or the one ffmpeg would pick on its own."""
        if index is not None:
            for track in self.audios:
                if track.index == index:
                    return track
        for track in self.audios:
            if track.default:
                return track
        return self.audios[0] if self.audios else None

    @property
    def reorder_delay(self) -> float:
        """Seconds the muxer pushes copied video later to keep DTS <= PTS.

        Matroska stores no DTS, so muxing a B-frame stream into MP4 shifts the
        video by the reorder depth while the audio stays put.
        """
        if self.has_b_frames > 0 and self.fps > 0:
            return self.has_b_frames / self.fps
        return 0.0


@dataclass
class PlaybackPlan:
    mode: str                 # "direct" | "remux" | "transcode"
    video_action: str         # "copy" | "encode"
    audio_action: str         # "copy" | "encode"
    reason: str
    seekable: bool            # can the client seek without restarting the stream?


@dataclass
class QualityLevel:
    id: str
    label: str
    width: int = 0            # 0 means "keep the source resolution"
    height: int = 0
    bitrate: str = ""


# "auto" follows config.json; "original" never downscales.
QUALITY_LADDER = [
    QualityLevel("auto", "Auto"),
    QualityLevel("original", "Original"),
    QualityLevel("1080p", "1080p", 1920, 1080, "8000k"),
    QualityLevel("720p", "720p", 1280, 720, "3000k"),
    QualityLevel("480p", "480p", 854, 480, "1500k"),
    QualityLevel("360p", "360p", 640, 360, "800k"),
]
QUALITY_BY_ID = {level.id: level for level in QUALITY_LADDER}


def resolve_quality(quality_id: str | None) -> QualityLevel:
    """Resolve a requested quality preset ID, defaulting to 'auto'."""
    return QUALITY_BY_ID.get((quality_id or "auto").lower(), QUALITY_BY_ID["auto"])


def fit_within(width: int, height: int, max_width: int, max_height: int) -> tuple[int, int]:
    """Scale down to fit the box, preserving aspect ratio. Never upscales."""
    if not width or not height or not max_width or not max_height:
        return width, height
    if width <= max_width and height <= max_height:
        return width, height
    ratio = min(max_width / width, max_height / height)
    return max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)


def stream_mime(info: MediaInfo, plan: PlaybackPlan, settings, burning: bool = False,
                audio_index: int | None = None) -> str:
    """MIME type of the piped stream, or "" when it cannot be stated safely.

    An empty result tells the client to use a plain <video src> rather than
    MediaSource, so an unknown codec never breaks playback.
    """
    if plan.video_action == "copy" and not burning:
        video = _video_codec_string(info.video_codec, info.profile, info.level)
    else:
        video = _ENCODER_VIDEO_STRINGS.get(str(settings.video_codec).lower(), "")
    if not video:
        return ""
    track = info.audio(audio_index)
    source_codec = track.codec if track is not None else info.audio_codec
    source_profile = track.profile if track is not None else info.audio_profile
    parts = [video]
    if source_codec:
        if plan.audio_action == "copy":
            audio = _audio_codec_string(source_codec, source_profile)
        else:
            audio = _ENCODER_AUDIO_STRINGS.get(str(settings.audio_codec).lower(), "")
        if not audio:
            return ""
        parts.append(audio)
    return f'video/mp4; codecs="{", ".join(parts)}"'
