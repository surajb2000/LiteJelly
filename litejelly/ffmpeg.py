"""ffmpeg/ffprobe discovery, media probing and playback planning."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future

import json
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .codecs import (
    AUDIO_MODES, BITMAP_SUBTITLE_CODECS, DIRECT_AUDIO_CODECS,
    DIRECT_CONTAINERS, DIRECT_VIDEO_CODECS, FRAGMENT_MICROSECONDS,
    HWACCEL_CHOICES, HWACCEL_ORDER, HWACCELS, QUALITY_BY_ID, QUALITY_LADDER,
    TEXT_SUBTITLE_CODECS, AudioStream, CapacityLimiter, MediaInfo,
    PlaybackPlan, QualityLevel, SubtitleStream, _audio_codec_string,
    _double_bitrate, _encoder_for, _scale_filter, _video_codec_string,
    fit_within, resolve_quality, stream_mime,
)

log = logging.getLogger("litejelly.ffmpeg")

KEYFRAME_CACHE_LIMIT = 500
AUDIO_SAMPLE_RATE = 48000
MIN_AUDIO_DELAY_MS = 0.5

# The player reads MediaSource start times from tfdt, so each track's real start has to
# be written there; an edit list's leading gap stalls MediaSource altogether.
MSE_MOVFLAGS = ("frag_keyframe+empty_moov+default_base_moof"
                "+frag_discont+negative_cts_offsets")
# Chrome's progressive demuxer reads negative composition offsets about 70 ms off, so
# <video src> gets edit lists instead.
PROGRESSIVE_MOVFLAGS = "frag_keyframe+delay_moov+default_base_moof"


# Keep ffmpeg from flashing a console window on Windows.
_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_BELOW_NORMAL_FLAGS = (
    _CREATION_FLAGS | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    if os.name == "nt" else 0
)


def is_termux() -> bool:
    """True when running inside Android Termux."""
    return bool(os.environ.get("TERMUX_VERSION") or Path("/data/data/com.termux").is_dir())


def _lower_child_priority(pid: int) -> None:
    """Best-effort niceness bump for background media workers on POSIX."""
    if os.name == "nt" or pid <= 0:
        return
    try:
        os.setpriority(os.PRIO_PROCESS, pid, 10)
    except (OSError, AttributeError):
        pass


def _binary_name(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def find_binary(name: str, app_dir: Path, override: str | None = None) -> str | None:
    """Explicit path, then a copy next to the app, then PATH."""
    if override:
        candidate = Path(os.path.expandvars(os.path.expanduser(str(override))))
        if candidate.is_dir():
            candidate = candidate / _binary_name(name)
        if candidate.is_file():
            return str(candidate)
        log.warning("Configured %s path is not usable: %s", name, override)

    local = app_dir / _binary_name(name)
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    bin_dir = app_dir / "bin" / _binary_name(name)
    if bin_dir.is_file() and os.access(bin_dir, os.X_OK):
        return str(bin_dir)
    return shutil.which(name)


def _parse_times(stdout: bytes) -> list[float]:
    """Seconds from ffprobe ``csv=p=0`` output, skipping N/A and side-data noise."""
    times = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            times.append(float(line.strip().rstrip(",")))
        except ValueError:
            continue
    return times


def run_quiet(cmd: list[str], timeout: float | None = None,
              cancel_event: threading.Event | None = None) -> subprocess.CompletedProcess:
    """Capture a child process, killing and reaping it on timeout or cancellation."""
    low_priority = threading.current_thread().name.startswith(("thumbnail-", "trickplay"))
    flags = _BELOW_NORMAL_FLAGS if low_priority else _CREATION_FLAGS
    if cancel_event is None and not low_priority:
        return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=timeout, creationflags=flags)
    if cancel_event is not None and cancel_event.is_set():
        raise subprocess.SubprocessError("Media job cancelled")
    deadline = time.monotonic() + timeout if timeout is not None else None
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, creationflags=flags) as process:
        if low_priority:
            _lower_child_priority(process.pid)
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise subprocess.SubprocessError("Media job cancelled")
                remaining = deadline - time.monotonic() if deadline is not None else 0.2
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=min(0.2, remaining))
                    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            process.kill()
            process.communicate()
            raise


class _TestSettings:
    """Stand-in settings for the encoder self-test."""
    video_codec = "libx264"
    preset = "veryfast"
    crf = 23
    max_video_bitrate = "3000k"


_TEST_SETTINGS = _TestSettings()


def _last_error(stderr: bytes) -> str:
    lines = [line.strip() for line in
             stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    return lines[-1][:200] if lines else "Failed for no stated reason"


def popen_quiet(
    cmd: list[str], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
) -> subprocess.Popen:
    # stdin must not be inherited: ffmpeg puts the controlling terminal into
    # no-echo mode to read its interactive keys, and killing the server before
    # ffmpeg restores it leaves the shell with invisible input.
    return subprocess.Popen(
        cmd,
        stdout=stdout,
        stderr=stderr,
        stdin=subprocess.DEVNULL,
        creationflags=_CREATION_FLAGS,
    )


class FFmpegTools:
    """Locates the binaries and caches probe results per (path, mtime, size)."""

    def __init__(self, app_dir: Path, transcode_slots: int = 2, thumbnail_slots: int = 2,
                 ffmpeg_path: str | None = None, ffprobe_path: str | None = None):
        self.ffmpeg = find_binary("ffmpeg", app_dir, ffmpeg_path)
        self.ffprobe = find_binary("ffprobe", app_dir, ffprobe_path)
        # The two ship together, so fall back to ffmpeg's own directory.
        if self.ffmpeg and not self.ffprobe:
            sibling = Path(self.ffmpeg).parent / _binary_name("ffprobe")
            if sibling.is_file():
                self.ffprobe = str(sibling)
        self.transcode_sem = CapacityLimiter(transcode_slots)
        self.thumbnail_sem = threading.BoundedSemaphore(max(1, thumbnail_slots))
        self._probe_cache: OrderedDict[tuple, MediaInfo] = OrderedDict()
        self._probe_lock = threading.Lock()
        self._pending_probes: dict[tuple, Future[MediaInfo]] = {}
        self._keyframe_cache: dict[tuple, float] = {}
        self._encoders: set[str] | None = None
        self._filters: set[str] | None = None
        self._auto_choice: str | None = None
        self._auto_thread: threading.Thread | None = None
        self._stop = threading.Event()

    def close(self) -> None:
        """Cancel this generation's probes and encoder tests, leaving streams alone."""
        self._stop.set()
        with self._probe_lock:
            for pending in self._pending_probes.values():
                pending.set_result(MediaInfo())
            self._pending_probes.clear()
        if self._auto_thread is not None:
            self._auto_thread.join(timeout=3)

    def chapter_probe(self, command: list[str]) -> str:
        """Run chapter extraction under this service generation's cancellation event."""
        result = run_quiet(command, timeout=20, cancel_event=self._stop)
        return result.stdout.decode("utf-8", "replace")

    @property
    def available(self) -> bool:
        return self.ffmpeg is not None

    @property
    def can_probe(self) -> bool:
        return self.ffprobe is not None

    def describe(self, which: str = "ffmpeg") -> str:
        """Human-readable '<version> (<path>)', for the startup banner."""
        binary = self.ffmpeg if which == "ffmpeg" else self.ffprobe
        if not binary:
            return "NOT FOUND"
        try:
            result = run_quiet([binary, "-version"], timeout=10, cancel_event=self._stop)
            first = result.stdout.decode("utf-8", "replace").splitlines()[0]
            version = first.split(" version ")[-1].split(" ")[0]
        except (subprocess.SubprocessError, OSError, IndexError):
            version = "unknown version"
        return f"{version}  ({binary})"

    # -- encoders ---------------------------------------------------------
    def listed_encoders(self) -> set[str]:
        """What the build advertises. Says nothing about what runs here."""
        with self._probe_lock:
            if self._encoders is not None:
                return self._encoders
        found: set[str] = set()
        if self.ffmpeg:
            try:
                result = run_quiet([self.ffmpeg, "-hide_banner", "-encoders"], timeout=20,
                                   cancel_event=self._stop)
                for line in result.stdout.decode("utf-8", "replace").splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[0][:1] == "V":
                        found.add(parts[1])
            except (subprocess.SubprocessError, OSError) as exc:
                log.debug("Could not list encoders: %s", exc)
        with self._probe_lock:
            self._encoders = found
        return found

    def test_encoder(self, hwaccel: str, seconds: int = 10) -> dict:
        """Encode some test pattern and report what happened.

        The only honest answer to "can this machine use NVENC" is to try it.
        Ten seconds rather than two: starting a hardware encoder costs enough
        that a short test makes it look slower than it is - measured at 0.49x
        over two seconds and 5.39x over twenty on the same machine.
        """
        if not self.available:
            return {"ok": False, "encoder": "", "detail": "ffmpeg was not found"}
        encoder, rate_args = _encoder_for(hwaccel, _TEST_SETTINGS)
        if not encoder:
            return {"ok": False, "encoder": "", "detail": f"Unknown option '{hwaccel}'"}
        if encoder not in self.listed_encoders():
            return {"ok": False, "encoder": encoder,
                    "detail": "This ffmpeg build has no such encoder"}

        vaapi_dev = "/dev/dri/renderD128"
        if encoder == "h264_vaapi" and not os.path.exists(vaapi_dev):
            return {"ok": False, "encoder": encoder,
                    "detail": f"VAAPI render device {vaapi_dev} not found"}

        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-y"]
        if encoder == "h264_vaapi":
            cmd += ["-vaapi_device", vaapi_dev]
        cmd += [
            "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=30:duration={seconds}",
        ]
        if encoder == "h264_vaapi":
            cmd += ["-vf", "format=nv12,hwupload"]
        cmd += ["-c:v", encoder, *rate_args]
        if hwaccel in ("none", ""):
            cmd += ["-pix_fmt", "yuv420p"]
        cmd += ["-f", "mp4", os.devnull]

        started = time.monotonic()
        try:
            result = run_quiet(cmd, timeout=90, cancel_event=self._stop)
        except subprocess.TimeoutExpired:
            return {"ok": False, "encoder": encoder, "detail": "Timed out"}
        except (subprocess.SubprocessError, OSError) as exc:
            return {"ok": False, "encoder": encoder, "detail": str(exc)}

        elapsed = max(0.001, time.monotonic() - started)
        if result.returncode != 0:
            return {"ok": False, "encoder": encoder,
                    "detail": _last_error(result.stderr)}
        return {
            "ok": True,
            "encoder": encoder,
            # Against real time, which is what decides whether playback keeps up.
            "speed": round(seconds / elapsed, 2),
            "detail": "",
        }

    def video_encoder(self, settings) -> tuple[str, list[str]]:
        """The encoder to use and its rate-control arguments."""
        choice = str(getattr(settings, "hwaccel", "none") or "none").lower()
        if choice == "auto":
            choice = self._auto_hwaccel()
        encoder, args = _encoder_for(choice, settings)
        if not encoder or (choice != "none" and encoder not in self.listed_encoders()):
            return settings.video_codec, ["-preset", settings.preset,
                                          "-crf", str(settings.crf)]
        return encoder, args

    def _auto_hwaccel(self) -> str:
        """The fastest encoder that really runs, measured once in the background.

        Hardware is not automatically quicker: on one laptop libx264 at
        veryfast beat Quick Sync, 7.2x against 5.4x. Until the answer is in,
        software is used, because stalling the first play by ten seconds to
        find out would be a worse trade than a few minutes of software
        encoding.
        """
        with self._probe_lock:
            if self._stop.is_set():
                return "none"
            if self._auto_choice is not None:
                return self._auto_choice
            if self._auto_thread is None:
                self._auto_thread = threading.Thread(
                    target=self._resolve_auto, name="encoder-probe", daemon=True)
                self._auto_thread.start()
        return "none"

    def _resolve_auto(self) -> None:
        listed = self.listed_encoders()
        best, best_speed = "none", 0.0
        software = self.test_encoder("none", seconds=5)
        if software.get("ok"):
            best_speed = software["speed"]
        for name in HWACCEL_ORDER:
            if self._stop.is_set():
                return
            if HWACCELS[name][0] not in listed:
                continue
            result = self.test_encoder(name, seconds=5)
            if result.get("ok") and result["speed"] > best_speed:
                best, best_speed = name, result["speed"]
        log.info("Hardware encoding: %s (%.1fx real time)", best, best_speed)
        with self._probe_lock:
            self._auto_choice = best

    def probe(self, path: Path) -> MediaInfo:
        """Share concurrent probes and memoise by (path, mtime, size)."""
        try:
            stat = path.stat()
            key = (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return MediaInfo()

        with self._probe_lock:
            if self._stop.is_set():
                return MediaInfo()
            cached = self._probe_cache.get(key)
            if cached is not None:
                self._probe_cache.move_to_end(key)
                return cached
            pending = self._pending_probes.get(key)
            owner = pending is None
            if pending is None:
                pending = Future()
                self._pending_probes[key] = pending
        if not owner:
            return pending.result()
        try:
            info = self._probe_uncached(path)
        except BaseException as error:
            with self._probe_lock:
                self._pending_probes.pop(key, None)
                if not pending.done():
                    pending.set_exception(error)
            raise
        with self._probe_lock:
            self._pending_probes.pop(key, None)
            if not self._stop.is_set():
                if len(self._probe_cache) >= 2000:
                    for _ in range(500):
                        if not self._probe_cache:
                            break
                        self._probe_cache.popitem(last=False)
                self._probe_cache[key] = info
                self._probe_cache.move_to_end(key)
            if not pending.done():
                pending.set_result(info)
        return pending.result()

    def _probe_uncached(self, path: Path) -> MediaInfo:
        if not self.ffprobe:
            return MediaInfo(container=path.suffix.lstrip(".").lower())

        cmd = [
            self.ffprobe, "-v", "quiet",
            "-print_format", "json",
            "-show_format", "-show_streams",
            str(path),
        ]
        try:
            result = run_quiet(cmd, timeout=25, cancel_event=self._stop)
            if result.returncode != 0:
                log.warning("ffprobe failed for %s", path.name)
                return MediaInfo(container=path.suffix.lstrip(".").lower())
            payload = json.loads(result.stdout.decode("utf-8", "replace"))
        except (subprocess.SubprocessError, json.JSONDecodeError, OSError) as exc:
            log.warning("ffprobe error for %s: %s", path.name, exc)
            return MediaInfo(container=path.suffix.lstrip(".").lower())

        return _parse_probe_payload(path, payload)

    def plan_playback(self, info: MediaInfo, allow_hevc_direct: bool = False,
                      quality: QualityLevel | None = None,
                      audio_index: int | None = None,
                      audio_mode: str = "off",
                      audio_delay_ms: float = 0.0,
                      caps: frozenset[str] = frozenset(),
                      auto_deinterlace: bool = False) -> PlaybackPlan:
        """Pick the cheapest playback path the browser will accept."""
        plan = self._natural_plan(
            info, allow_hevc_direct, audio_index,
            caps=caps, auto_deinterlace=auto_deinterlace,
        )

        # Levelling and manual delay are filters, and a filter needs the audio rebuilt.
        levelling = bool(AUDIO_MODES.get(audio_mode or "off"))
        delayed = abs(audio_delay_ms) > MIN_AUDIO_DELAY_MS
        if (self.available and (levelling or delayed)
                and info.audio_codec and plan.audio_action == "copy"):
            detail = plan.reason
            if plan.mode == "direct":
                detail = "Levelling dialogue" if levelling else "Adjusting audio delay"
            plan = PlaybackPlan("remux" if plan.video_action == "copy" else plan.mode,
                                plan.video_action, "encode", detail, False)

        # Picking a numbered rung always re-encodes, even at the source size:
        # it is the escape hatch when a stream copy misbehaves on a client.
        if (self.available and quality is not None and quality.height
                and plan.video_action == "copy"):
            downscaling = bool(info.height) and info.height > quality.height
            reason = (f"Downscaled to {quality.label} on request" if downscaling
                      else f"Re-encoded at {quality.label} on request")
            return PlaybackPlan("transcode", "encode", "encode", reason, False)
        return plan

    def available_filters(self) -> set[str]:
        """Return ffmpeg filter names compiled into this binary, cached once."""
        if self._filters is not None:
            return self._filters
        if not self.ffmpeg:
            self._filters = set()
            return self._filters
        found: set[str] = set()
        try:
            res = run_quiet([self.ffmpeg, "-hide_banner", "-filters"], timeout=10, cancel_event=self._stop)
            if res.returncode == 0:
                for line in res.stdout.decode("utf-8", "replace").splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and "->" in line:
                        found.add(parts[1])
        except (subprocess.SubprocessError, OSError):
            found = set()
        self._filters = found
        return found

    def _video_prep_filters(self, info: MediaInfo | None,
                            caps: frozenset[str] = frozenset(),
                            output_8bit: bool = True) -> tuple[list[str], list[str]]:
        """Return (pre_scale_filters, extra_output_tags) for interlaced/HDR sources."""
        if info is None:
            return [], []
        filters: list[str] = []
        tags: list[str] = []
        avail = self.available_filters() if (info.is_interlaced or info.is_hdr) else set()
        if info.is_interlaced:
            if "bwdif" in avail:
                filters.append("bwdif")
            elif "yadif" in avail:
                filters.append("yadif")
        if info.is_hdr:
            # Never emit PQ/BT.2020 HDR tags on 8-bit yuv420p H.264 output (XC1).
            if not output_8bit and "hdr" in caps:
                if info.color_primaries:
                    tags += ["-color_primaries", info.color_primaries]
                if info.color_transfer:
                    tags += ["-color_trc", info.color_transfer]
                if info.color_space:
                    tags += ["-colorspace", info.color_space]
            elif "zscale" in avail and "tonemap" in avail:
                filters.append(
                    "zscale=t=linear:npl=100,format=gbrpf32le,"
                    "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                    "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
                )
                tags += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
            else:
                log.debug("HDR tone mapping skipped: zscale/tonemap unavailable in this FFmpeg build")
        return filters, tags

    def _natural_plan(self, info: MediaInfo, allow_hevc_direct: bool,
                      audio_index: int | None = None,
                      caps: frozenset[str] = frozenset(),
                      auto_deinterlace: bool = False) -> PlaybackPlan:
        if not self.available:
            return PlaybackPlan("direct", "copy", "copy", "ffmpeg unavailable", True)

        if not info.probed:
            if info.container in DIRECT_CONTAINERS:
                return PlaybackPlan("direct", "copy", "copy", "Container is browser-native", True)
            return PlaybackPlan("transcode", "encode", "encode", "Unknown format", False)

        video_ok = info.video_codec in DIRECT_VIDEO_CODECS and (
            not info.is_10bit_h264 or "h10" in caps
        )
        if not video_ok and info.video_codec == "hevc":
            if info.is_10bit_hevc:
                video_ok = allow_hevc_direct or "hevc10" in caps
            else:
                video_ok = allow_hevc_direct or "hevc" in caps or "hevc10" in caps
        # Don't direct-play/remux HDR video to an SDR client when we can tone-map it (XC2).
        hdr_needs_tonemap = False
        if video_ok and info.is_hdr and "hdr" not in caps:
            avail = self.available_filters()
            if "zscale" in avail and "tonemap" in avail:
                video_ok = False
                hdr_needs_tonemap = True
        # Opt-in auto-deinterlace forces transcode so bwdif/yadif runs (XC3).
        deint_needs_encode = False
        if video_ok and auto_deinterlace and info.is_interlaced:
            avail = self.available_filters()
            if "bwdif" in avail or "yadif" in avail:
                video_ok = False
                deint_needs_encode = True
        track = info.audio(audio_index)
        audio_codec = track.codec if track is not None else info.audio_codec
        audio_ok = (
            audio_codec in DIRECT_AUDIO_CODECS
            or (audio_codec in ("ac3", "eac3") and audio_codec in caps)
            or not audio_codec
        )
        container_ok = info.container in DIRECT_CONTAINERS
        # A file plays directly only as ffmpeg would mux it; any other track
        # has to be selected, which means going through the pipe.
        default_track = audio_index is None or (track is not None and track is info.audio())

        if container_ok and video_ok and audio_ok and default_track:
            return PlaybackPlan("direct", "copy", "copy", "Direct play", True)

        if video_ok:
            audio_action = "copy" if audio_ok else "encode"
            detail = "Remuxed" if audio_ok else f"Remuxed, {audio_codec or 'audio'} to aac"
            return PlaybackPlan("remux", "copy", audio_action, detail, False)

        return PlaybackPlan(
            "transcode", "encode", "encode",
            "Tone-mapped HDR to SDR" if hdr_needs_tonemap
            else ("Deinterlaced video" if deint_needs_encode
                  else ("Transcoded from 10-bit h264" if info.is_10bit_h264
                        else ("Transcoded from 10-bit hevc" if info.is_10bit_hevc
                              else f"Transcoded from {info.video_codec or 'unknown'}"))),
            False,
        )

    def _keyframe_key(self, path: Path):
        try:
            stat = path.stat()
        except OSError:
            return None
        return (str(path), stat.st_mtime_ns)

    def seek_landing(self, path: Path, target: float, forward: bool = False,
                     _window: float = 30.0, _tolerance: float = 2.0) -> float:
        """Where a seek to ``target`` will actually start.

        ffprobe performs the same seek as ffmpeg, so this matches the stream the
        client receives. A keyframe index cannot be used instead: open-GOP
        encodes (x265's default) mark CRA frames as keyframes even though they
        are not valid entry points, and passing one as -ss makes ffmpeg rewind
        a whole GOP.

        ``forward`` picks the first valid entry point at or after ``target``
        instead, so a skip never lands well inside the segment being skipped.
        A landing just short of the target is kept: on the measured 10 s GOP,
        skipping to 40.0 would otherwise drop 10 s of content to avoid 0.13 s
        of intro tail.
        """
        if not self.ffprobe or target <= 0:
            return 0.0

        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = 0
        cache_key = (str(path), mtime, round(target, 1), forward)
        with self._probe_lock:
            cached = self._keyframe_cache.get(cache_key)
        if cached is not None:
            return cached

        resolved = self._probe_landing(path, target)
        if forward and resolved < target - _tolerance:
            for candidate in self._keyframes_after(path, target, _window):
                # Round up so the -ss string cannot fall a hair before the frame.
                entry = math.ceil(candidate * 1000) / 1000
                # A CRA frame seeks back a whole GOP; a real entry point lands on itself.
                if self._probe_landing(path, entry) >= candidate - 0.05:
                    resolved = entry
                    break

        with self._probe_lock:
            # Half, not all: the endpoint is unauthenticated, so clearing the
            # lot would let anyone throw away the answers real playback needs.
            if len(self._keyframe_cache) > KEYFRAME_CACHE_LIMIT:
                for key in list(self._keyframe_cache)[:KEYFRAME_CACHE_LIMIT // 2]:
                    del self._keyframe_cache[key]
            self._keyframe_cache[cache_key] = resolved
        return resolved

    def _probe_landing(self, path: Path, target: float) -> float:
        cmd = [
            self.ffprobe, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "frame=pts_time",
            "-read_intervals", f"{target:.3f}%+#1",
            "-of", "csv=p=0", str(path),
        ]
        try:
            result = run_quiet(cmd, timeout=20, cancel_event=self._stop)
        except (subprocess.SubprocessError, OSError) as exc:
            log.debug("Seek probe failed for %s: %s", path.name, exc)
            return target
        times = _parse_times(result.stdout)
        return times[0] if times else target

    def _keyframes_after(self, path: Path, target: float, window: float) -> list[float]:
        """Keyframe times at or after ``target``, widening once for long GOPs."""
        for span in (window, window * 3):
            cmd = [
                self.ffprobe, "-v", "error",
                "-skip_frame", "nokey",
                "-select_streams", "v:0",
                "-show_entries", "frame=pts_time",
                "-read_intervals", f"{target:.3f}%+{span:.0f}",
                "-of", "csv=p=0", str(path),
            ]
            try:
                result = run_quiet(cmd, timeout=30, cancel_event=self._stop)
            except (subprocess.SubprocessError, OSError) as exc:
                log.debug("Keyframe probe failed for %s: %s", path.name, exc)
                return []
            times = sorted(t for t in _parse_times(result.stdout) if t >= target - 0.01)
            if times:
                return times
        return []

    def output_size(self, info: MediaInfo, plan: PlaybackPlan, settings,
                    quality: QualityLevel | None = None) -> tuple[int, int]:
        """Resolution the client will actually receive."""
        if plan.video_action == "copy":
            return info.width, info.height
        if quality is not None and quality.id == "original":
            return info.width, info.height
        if quality is not None and quality.height:
            return fit_within(info.width, info.height, quality.width, quality.height)
        return fit_within(info.width, info.height, *settings.size)

    def _stream_prefix(
        self,
        path: Path,
        plan: PlaybackPlan,
        settings,
        start: float = 0.0,
        burn_subtitle_index: int | None = None,
        quality: QualityLevel | None = None,
        audio_delay_ms: float = 0.0,
        info: MediaInfo | None = None,
        audio_index: int | None = None,
        audio_mode: str = "off",
        negative_ts: str = "make_zero",
        caps: frozenset[str] = frozenset(),
    ) -> list[str]:
        """Build the shared input, mapping, codec, and audio filter args for FFmpeg streams."""
        keep_source = quality is not None and quality.id == "original"
        if quality is not None and quality.height:
            width, height, max_rate = quality.width, quality.height, quality.bitrate
        else:
            width, height = settings.size
            max_rate = settings.max_video_bitrate

        burning = burn_subtitle_index is not None
        scale = _scale_filter(width, height)
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-fflags", "+genpts"]
        if plan.video_action != "copy" or burning:
            enc, _ = self.video_encoder(settings)
            if enc == "h264_vaapi" and os.path.exists("/dev/dri/renderD128"):
                cmd += ["-vaapi_device", "/dev/dri/renderD128"]
        if start > 0:
            # Accurate seek trims the audio to the exact timestamp, but copied
            # video can only begin at a keyframe, which splits them by up to a
            # whole GOP. Re-encoded video is trimmed too, so it stays accurate.
            if plan.video_action == "copy":
                cmd += ["-noaccurate_seek"]
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", str(path)]

        # Map the track the plan was made for: the file's default is not always the first.
        track = info.audio(audio_index) if info is not None else None
        will_encode_v = plan.video_action != "copy" or burning
        prep_filters, color_tags = (
            self._video_prep_filters(info, caps=caps, output_8bit=True) if will_encode_v else ([], [])
        )
        cmd += _stream_mapping_args(
            burn_subtitle_index, keep_source, scale,
            track.index if track is not None else audio_index,
            prep_filters=prep_filters,
        )
        cmd += self._stream_video_args(
            plan, settings, info, burning, keep_source, max_rate, scale,
            prep_filters=prep_filters, color_tags=color_tags,
        )
        preserve_channels = (
            "s51" in caps
            and (audio_mode or "off") == "off"
            and track is not None
            and track.channels > 2
        )
        cmd += _stream_audio_args(
            plan, settings, burning, audio_delay_ms, audio_mode,
            preserve_channels=preserve_channels,
            source_channels=track.channels if track is not None else 0,
        )
        cmd += ["-avoid_negative_ts", negative_ts, "-max_muxing_queue_size", "1024"]
        return cmd

    def build_stream_command(
        self,
        path: Path,
        plan: PlaybackPlan,
        settings,
        start: float = 0.0,
        burn_subtitle_index: int | None = None,
        quality: QualityLevel | None = None,
        audio_delay_ms: float = 0.0,
        info: MediaInfo | None = None,
        audio_index: int | None = None,
        audio_mode: str = "off",
        mse: bool = False,
        caps: frozenset[str] = frozenset(),
    ) -> list[str]:
        """Build an ffmpeg command producing a fragmented MP4 on stdout.

        ``mse`` selects the layout for MediaSource rather than ``<video src>``.
        """
        cmd = self._stream_prefix(
            path, plan, settings, start=start,
            burn_subtitle_index=burn_subtitle_index, quality=quality,
            audio_delay_ms=audio_delay_ms, info=info,
            audio_index=audio_index, audio_mode=audio_mode,
            negative_ts="make_non_negative" if mse else "make_zero",
            caps=caps,
        )
        cmd += [
            # Measured: frag_keyframe alone gave one fragment per GOP (10 s on
            # the reference clip); MSE cannot play a fragment until it is whole.
            "-frag_duration", str(FRAGMENT_MICROSECONDS),
            "-movflags", MSE_MOVFLAGS if mse else PROGRESSIVE_MOVFLAGS,
            "-f", "mp4",
            "pipe:1",
        ]
        return cmd

    def build_hls_command(
        self,
        path: Path,
        plan: PlaybackPlan,
        settings,
        output_dir: Path,
        start: float = 0.0,
        burn_subtitle_index: int | None = None,
        quality: QualityLevel | None = None,
        audio_delay_ms: float = 0.0,
        info: MediaInfo | None = None,
        audio_index: int | None = None,
        audio_mode: str = "off",
        segment_seconds: int = 4,
        caps: frozenset[str] = frozenset(),
    ) -> list[str]:
        """Build an ffmpeg command producing segmented fMP4 HLS in ``output_dir``."""
        cmd = self._stream_prefix(
            path, plan, settings, start=start,
            burn_subtitle_index=burn_subtitle_index, quality=quality,
            audio_delay_ms=audio_delay_ms, info=info,
            audio_index=audio_index, audio_mode=audio_mode,
            caps=caps,
        )
        seg = max(2, int(segment_seconds))
        if plan.video_action != "copy" or burn_subtitle_index is not None:
            cmd += ["-force_key_frames", f"expr:gte(t,n_forced*{seg})"]
        cmd += [
            "-f", "hls",
            "-hls_time", str(seg),
            "-hls_list_size", "0",
            "-hls_playlist_type", "event",
            "-hls_segment_type", "fmp4",
            "-hls_fmp4_init_filename", "init.mp4",
            # FFmpeg's fMP4 HLS muxer overwrites Sample 0's trun CTS offset at
            # open-GOP segment boundaries when writing per-segment sidx boxes,
            # causing out-of-order frame flashes. HLS playlists do not use sidx.
            "-hls_segment_options", "movflags=+skip_sidx",
            "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", str(output_dir / "seg_%05d.m4s"),
            str(output_dir / "stream.m3u8"),
        ]
        return cmd

    def _stream_video_args(self, plan: PlaybackPlan, settings, info: MediaInfo | None,
                           burning: bool, keep_source: bool, max_rate: str,
                           scale: str, prep_filters: list[str] | None = None,
                           color_tags: list[str] | None = None) -> list[str]:
        if plan.video_action == "copy" and not burning:
            args = ["-c:v", "copy"]
            if info is not None and info.video_codec == "hevc":
                # Browsers refuse the default hev1 sample entry.
                args += ["-tag:v", "hvc1"]
            return args

        encoder, rate_args = self.video_encoder(settings)
        args = ["-c:v", encoder] + rate_args
        if encoder == settings.video_codec:
            args += ["-pix_fmt", "yuv420p"]
        if not keep_source:
            args += ["-maxrate", max_rate, "-bufsize", _double_bitrate(max_rate)]
        if color_tags:
            args += list(color_tags)
        if not burning:
            vf_parts: list[str] = list(prep_filters or ())
            if not keep_source:
                vf_parts.append(scale)
            if encoder == "h264_vaapi":
                vf_parts.append("format=nv12,hwupload")
            if vf_parts:
                args += ["-vf", ",".join(vf_parts)]
        return args


def _safe_float(value, default: float = 0.0) -> float:
    """Return a finite float or ``default``."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _parse_probe_payload(path: Path, payload: dict) -> MediaInfo:
    """Convert raw ffprobe JSON into a MediaInfo DTO."""
    info = MediaInfo(probed=True)
    fmt = payload.get("format") or {}
    info.duration = max(0.0, _safe_float(fmt.get("duration"), 0.0))
    info.start_time = _safe_float(fmt.get("start_time"), 0.0)
    info.video_start_time = info.start_time

    names = str(fmt.get("format_name") or "").split(",")
    info.container = path.suffix.lstrip(".").lower() or (names[0] if names else "")

    for stream in payload.get("streams") or []:
        kind = stream.get("codec_type")
        codec = str(stream.get("codec_name") or "").lower()
        if kind == "video" and not info.video_codec:
            _apply_video_stream(info, stream, codec)
        elif kind == "audio":
            tags = stream.get("tags") or {}
            disp = stream.get("disposition") or {}
            info.audios.append(AudioStream(
                index=len(info.audios),
                codec=codec,
                profile=str(stream.get("profile") or ""),
                language=str(tags.get("language") or "").lower(),
                title=str(tags.get("title") or ""),
                channels=int(stream.get("channels") or 0),
                default=bool(disp.get("default")),
                start_time=_safe_float(stream.get("start_time"), info.start_time),
            ))
        elif kind == "subtitle":
            tags = stream.get("tags") or {}
            disp = stream.get("disposition") or {}
            info.subtitles.append(SubtitleStream(
                index=len(info.subtitles),
                codec=codec,
                language=str(tags.get("language") or "").lower(),
                title=str(tags.get("title") or ""),
                forced=bool(disp.get("forced")),
                default=bool(disp.get("default")),
                start_time=_safe_float(stream.get("start_time"), info.start_time),
            ))

    chosen = info.audio()
    if chosen is not None:
        info.audio_codec = chosen.codec
        info.audio_profile = chosen.profile
        info.audio_start_time = chosen.start_time
    else:
        info.audio_start_time = info.start_time
    return info


def _apply_video_stream(info: MediaInfo, stream: dict, codec: str) -> None:
    if stream.get("disposition", {}).get("attached_pic"):
        return
    info.video_codec = codec
    info.width = int(stream.get("width") or 0)
    info.height = int(stream.get("height") or 0)
    info.has_b_frames = int(stream.get("has_b_frames") or 0)
    info.video_start_time = _safe_float(stream.get("start_time"), info.start_time)
    info.profile = str(stream.get("profile") or "")
    info.pix_fmt = str(stream.get("pix_fmt") or "")
    info.field_order = str(stream.get("field_order") or "").lower()
    info.color_transfer = str(stream.get("color_transfer") or "").lower()
    info.color_primaries = str(stream.get("color_primaries") or "").lower()
    info.color_space = str(stream.get("color_space") or "").lower()
    try:
        info.level = int(stream.get("level") or 0)
    except (TypeError, ValueError):
        info.level = 0
    rate = str(stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "")
    numerator, _, denominator = rate.partition("/")
    try:
        if denominator and float(denominator):
            info.fps = float(numerator) / float(denominator)
    except ValueError:
        info.fps = 0.0


def _stream_mapping_args(burn_subtitle_index: int | None, keep_source: bool,
                         scale: str, audio_index: int | None,
                         prep_filters: list[str] | None = None) -> list[str]:
    audio_map = f"0:a:{audio_index or 0}?"
    if burn_subtitle_index is None:
        return ["-map", "0:v:0", "-map", audio_map]
    # Composite bitmap subtitles at native size, then scale the result;
    # scaling first would misplace the overlay.
    prep = ",".join(prep_filters or ())
    if prep:
        src_pad = "[vp]"
        prefix = f"[0:v]{prep}{src_pad};"
    else:
        src_pad = "[0:v]"
        prefix = ""
    if keep_source:
        graph = f"{prefix}{src_pad}[0:s:{burn_subtitle_index}]overlay[v]"
    else:
        graph = f"{prefix}{src_pad}[0:s:{burn_subtitle_index}]overlay[ov];[ov]{scale}[v]"
    return ["-filter_complex", graph, "-map", "[v]", "-map", audio_map]


def _stream_audio_args(plan: PlaybackPlan, settings, burning: bool,
                       audio_delay_ms: float, audio_mode: str,
                       preserve_channels: bool = False,
                       source_channels: int = 0) -> list[str]:
    if plan.audio_action == "copy":
        return ["-c:a", "copy"]
    bitrate = "384k" if preserve_channels else settings.audio_bitrate
    args = [
        "-c:a", settings.audio_codec,
        "-b:a", bitrate,
    ]
    if not preserve_channels:
        args += ["-ac", "2"]
    elif source_channels > 6:
        # capabilities.js probes 6-channel (5.1) support only; clamp 7.1+ (A2).
        args += ["-ac", "6"]
    args += ["-ar", str(AUDIO_SAMPLE_RATE)]
    # Copied video keeps source timestamps while the audio is rebuilt,
    # so pad/trim the audio to stay locked to the video clock.
    filters = []
    if preserve_channels and source_channels >= 6:
        # Without an explicit layout, ffmpeg tags 6-channel AAC as channel_layout=unknown
        # in fMP4 init segments, which can trigger MSE/HLS bufferAppendingError.
        filters.append("aformat=channel_layouts=5.1")
    if audio_delay_ms > MIN_AUDIO_DELAY_MS:
        if not burning:
            filters.append("aresample=async=1")
        filters.append(f"adelay={audio_delay_ms:.0f}:all=1")
    elif audio_delay_ms < -MIN_AUDIO_DELAY_MS:
        # Drop the first samples but keep the track's own start time: trimming by
        # timestamp does nothing, or far too much, when audio does not start at zero.
        samples = round(-audio_delay_ms * AUDIO_SAMPLE_RATE / 1000)
        resampler = (f"aresample={AUDIO_SAMPLE_RATE}:async=1"
                     if not burning else f"aresample={AUDIO_SAMPLE_RATE}")
        filters += [resampler, f"atrim=start_sample={samples}",
                    f"asetpts=PTS-{samples}/SR/TB"]
    elif not burning:
        filters.append("aresample=async=1")
    leveller = AUDIO_MODES.get(audio_mode or "off", "")
    if leveller:
        filters.append(leveller)
    if filters:
        args += ["-af", ",".join(filters)]
    return args
