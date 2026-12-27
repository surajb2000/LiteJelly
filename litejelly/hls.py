"""Bounded-cache segmented fMP4 HLS manager and eviction engine."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .ffmpeg import popen_quiet
from .paths import resolve_within
from .streaming import terminate_process

log = logging.getLogger("litejelly.hls")

HLS_SEGMENT_SECONDS = 4
IDLE_TIMEOUT_SECONDS = 300.0
# When every slot is taken, an encode unread for this long belongs to a player that
# vanished without releasing it. A live player reloads its playlist far more often.
RECLAIM_IDLE_SECONDS = 60.0
MAX_CLIENTS = 256
KEEP_BEHIND_SEGMENTS = 12
REAPER_INTERVAL_SECONDS = 5.0
WAIT_POLL_SECONDS = 0.08
COMPLETE_MARKER = ".complete"
META_FILE = ".meta.json"

class HlsSupersededError(RuntimeError):
    """Raised when an HLS start request was overtaken by a newer request or release."""


_SAFE_RUN_RE = re.compile(r"^[a-f0-9]{16}$")
_SAFE_SEG_RE = re.compile(r"^seg_(\d{5})\.m4s$")
_SAFE_FILE_RE = re.compile(r"^(init\.mp4|seg_\d{5}\.m4s)$")


def _read_u32(data: bytes, off: int) -> int:
    return struct.unpack_from(">I", data, off)[0]


def _read_i32(data: bytes, off: int) -> int:
    return struct.unpack_from(">i", data, off)[0]


def _read_u64(data: bytes, off: int) -> int:
    return struct.unpack_from(">Q", data, off)[0]


def parse_fmp4_start_pts(blob: bytes) -> tuple[float | None, float | None, int | None]:
    """Extract first video and audio presentation timestamps (seconds) from init + seg0."""
    tracks: dict[int, dict[str, int | float | bool | str | None]] = {}
    movie_timescale = 0
    video_start: float | None = None
    audio_start: float | None = None

    def walk(start: int, end: int, visit) -> None:
        pos = start
        while pos + 8 <= end:
            size = _read_u32(blob, pos)
            box_type = blob[pos + 4:pos + 8].decode("latin-1")
            hdr = 8
            if size == 1:
                if pos + 16 > end:
                    break
                size = _read_u64(blob, pos + 8)
                hdr = 16
            elif size == 0:
                size = end - pos
            if size < hdr or pos + size > end:
                break
            visit(box_type, pos + hdr, pos + size)
            pos += size

    def parse_trak(start: int, end: int) -> None:
        track_id: int | None = None
        kind: str | None = None
        timescale = 0
        has_elst = False
        elst_empty_sec = 0.0
        elst_media_time = 0

        def visit_edts(e_type: str, e_start: int, e_end: int) -> None:
            nonlocal has_elst, elst_empty_sec, elst_media_time
            if e_type != "elst" or e_start + 8 > e_end:
                return
            ver = blob[e_start]
            cnt = _read_u32(blob, e_start + 4)
            off = e_start + 8
            for _ in range(min(cnt, 8)):
                if ver == 1:
                    if off + 20 > e_end:
                        break
                    seg_dur = _read_u64(blob, off)
                    media_time = struct.unpack_from(">q", blob, off + 8)[0]
                    off += 20
                else:
                    if off + 12 > e_end:
                        break
                    seg_dur = _read_u32(blob, off)
                    media_time = _read_i32(blob, off + 4)
                    off += 12
                has_elst = True
                if media_time == -1:
                    if movie_timescale > 0:
                        elst_empty_sec += seg_dur / movie_timescale
                else:
                    elst_media_time = media_time
                    break

        def visit_trak(box_type: str, b_start: int, b_end: int) -> None:
            nonlocal track_id, kind, timescale
            if box_type == "tkhd" and b_start + 16 <= b_end:
                ver = blob[b_start]
                off = b_start + (12 if ver == 0 else 20)
                if off + 4 <= b_end:
                    track_id = _read_u32(blob, off)
            elif box_type == "edts":
                walk(b_start, b_end, visit_edts)
            elif box_type == "mdia":
                def visit_mdia(m_type: str, m_start: int, m_end: int) -> None:
                    nonlocal kind, timescale
                    if m_type == "mdhd" and m_start + 16 <= m_end:
                        ver = blob[m_start]
                        off = m_start + (12 if ver == 0 else 20)
                        if off + 4 <= m_end:
                            timescale = _read_u32(blob, off)
                    elif m_type == "hdlr" and m_start + 12 <= m_end:
                        kind = blob[m_start + 8:m_start + 12].decode("latin-1")
                walk(b_start, b_end, visit_mdia)

        walk(start, end, visit_trak)
        if track_id is not None:
            entry = tracks.setdefault(track_id, {
                "kind": None, "timescale": 0, "default_dur": 0,
                "has_elst": False, "elst_empty_sec": 0.0, "elst_media_time": 0,
            })
            if kind:
                entry["kind"] = kind
            if timescale:
                entry["timescale"] = timescale
            if has_elst:
                entry["has_elst"] = True
                entry["elst_empty_sec"] = elst_empty_sec
                entry["elst_media_time"] = elst_media_time

    def parse_moov(start: int, end: int) -> None:
        def visit_moov(box_type: str, b_start: int, b_end: int) -> None:
            nonlocal movie_timescale
            if box_type == "mvhd" and b_start + 16 <= b_end:
                ver = blob[b_start]
                off = b_start + (20 if ver == 1 else 12)
                if off + 4 <= b_end:
                    movie_timescale = _read_u32(blob, off)
            elif box_type == "trak":
                parse_trak(b_start, b_end)
            elif box_type == "mvex":
                def visit_mvex(m_type: str, m_start: int, m_end: int) -> None:
                    if m_type == "trex" and m_start + 16 <= m_end:
                        tid = _read_u32(blob, m_start + 4)
                        def_dur = _read_u32(blob, m_start + 12)
                        entry = tracks.setdefault(tid, {
                            "kind": None, "timescale": 0, "default_dur": 0,
                            "has_elst": False, "elst_empty_sec": 0.0, "elst_media_time": 0,
                        })
                        entry["default_dur"] = def_dur
                walk(b_start, b_end, visit_mvex)
        walk(start, end, visit_moov)

    def parse_traf(start: int, end: int) -> None:
        nonlocal video_start, audio_start
        track_id: int | None = None
        tf_default_dur: int | None = None
        base_decode = 0
        has_tfdt = False
        min_sample_pts: int | None = None

        def visit_traf(box_type: str, b_start: int, b_end: int) -> None:
            nonlocal track_id, tf_default_dur, base_decode, has_tfdt, min_sample_pts
            if box_type == "tfhd" and b_start + 8 <= b_end:
                flags = (blob[b_start + 1] << 16) | (blob[b_start + 2] << 8) | blob[b_start + 3]
                track_id = _read_u32(blob, b_start + 4)
                off = b_start + 8
                if flags & 0x01:
                    off += 8
                if flags & 0x02:
                    off += 4
                if (flags & 0x08) and off + 4 <= b_end:
                    tf_default_dur = _read_u32(blob, off)
            elif box_type == "tfdt" and b_start + 8 <= b_end:
                ver = blob[b_start]
                if ver == 0:
                    base_decode = _read_u32(blob, b_start + 4)
                    has_tfdt = True
                elif b_start + 12 <= b_end:
                    base_decode = _read_u64(blob, b_start + 4)
                    has_tfdt = True
            elif box_type == "trun" and b_start + 8 <= b_end:
                ver = blob[b_start]
                flags = (blob[b_start + 1] << 16) | (blob[b_start + 2] << 8) | blob[b_start + 3]
                count = min(64, _read_u32(blob, b_start + 4))
                off = b_start + 8
                if flags & 0x01:
                    off += 4
                if flags & 0x04:
                    off += 4
                info = tracks.get(track_id) if track_id is not None else None
                dur_fallback = (
                    tf_default_dur if tf_default_dur is not None
                    else int(info["default_dur"]) if info else 0
                )
                cum_dur = 0
                for _ in range(count):
                    d = dur_fallback
                    c = 0
                    if flags & 0x100:
                        if off + 4 > b_end:
                            break
                        d = _read_u32(blob, off)
                        off += 4
                    if flags & 0x200:
                        if off + 4 > b_end:
                            break
                        off += 4
                    if flags & 0x400:
                        if off + 4 > b_end:
                            break
                        off += 4
                    if flags & 0x800:
                        if off + 4 > b_end:
                            break
                        c = _read_u32(blob, off) if ver == 0 else _read_i32(blob, off)
                        off += 4
                    sample_pts = cum_dur + c
                    if min_sample_pts is None or sample_pts < min_sample_pts:
                        min_sample_pts = sample_pts
                    cum_dur += d

        walk(start, end, visit_traf)
        if track_id is None or not has_tfdt:
            return
        info = tracks.get(track_id)
        timescale = int(info["timescale"]) if info else 0
        if timescale <= 0:
            return
        sec = (base_decode + (min_sample_pts or 0)) / timescale
        if info.get("has_elst"):
            # Apply ISO-BMFF edit list (skip priming samples, add leading empty edit).
            sec = max(0.0, sec - (float(info["elst_media_time"]) / timescale) + float(info["elst_empty_sec"]))
        if info["kind"] == "vide" and video_start is None:
            video_start = sec
        elif info["kind"] == "soun" and audio_start is None:
            audio_start = sec

    def visit_top(box_type: str, b_start: int, b_end: int) -> None:
        if box_type == "moov":
            parse_moov(b_start, b_end)
        elif box_type == "moof":
            walk(b_start, b_end, lambda m_type, s, e: parse_traf(s, e) if m_type == "traf" else None)

    walk(0, len(blob), visit_top)
    av_delta_ms = (
        round((video_start - audio_start) * 1000)
        if (video_start is not None and audio_start is not None)
        else None
    )
    return video_start, audio_start, av_delta_ms


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    try:
        for entry in directory.iterdir():
            if entry.is_file():
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _filter_playlist(raw_m3u8: str, output_dir: Path) -> tuple[str, int]:
    """Filter playlist to segments currently present on disk and count available segments."""
    lines = raw_m3u8.splitlines()
    headers: list[str] = []
    pairs: list[tuple[int, str, str]] = []
    ended = False
    pending_inf = ""
    fallback_idx = 0

    for line in lines:
        text = line.strip()
        if not text:
            continue
        if text == "#EXT-X-ENDLIST":
            ended = True
            continue
        if text.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            continue
        if text.startswith("#EXTINF:"):
            pending_inf = text
            continue
        if text.startswith("#"):
            headers.append(text)
            continue

        # Media segment line
        seg_name = text
        match = _SAFE_SEG_RE.match(seg_name)
        idx = int(match.group(1)) if match else fallback_idx
        fallback_idx = idx + 1
        seg_path = output_dir / seg_name
        if seg_path.is_file() and seg_path.stat().st_size > 0:
            pairs.append((idx, pending_inf or "#EXTINF:4.000000,", seg_name))
        pending_inf = ""

    if not pairs:
        return "", 0

    first_seq = pairs[0][0]
    out: list[str] = []
    inserted_seq = False
    for hdr in headers:
        out.append(hdr)
        if hdr == "#EXTM3U" and not inserted_seq:
            out.append(f"#EXT-X-MEDIA-SEQUENCE:{first_seq}")
            inserted_seq = True
    if not inserted_seq:
        out.insert(0, f"#EXT-X-MEDIA-SEQUENCE:{first_seq}")
    for _, inf, name in pairs:
        out.append(inf)
        out.append(name)
    if ended:
        out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", len(pairs)


@dataclass
class HlsSession:
    """Tracks one FFmpeg HLS transcode/remux session on disk."""

    run_id: str
    stream_key: str
    video_id: str
    anchor: float
    output_dir: Path
    created_at: float = field(default_factory=time.time)
    last_access: float = field(default_factory=time.time)
    latest_requested_seg: int = -1
    proc: subprocess.Popen | None = None
    done: bool = False
    complete: bool = False
    failed: bool = False
    stopped_reason: str = ""
    error: str = ""
    video_start_pts: float | None = None
    audio_start_pts: float | None = None
    av_delta_ms: int | None = None
    parsed_pts: bool = False

    def is_active(self) -> bool:
        return self.proc is not None and not self.done


class HlsManager:
    """Manages on-demand fMP4 HLS sessions with idle reaping and strict disk limits."""

    def __init__(
        self,
        cache_dir: Path,
        tools,
        max_cache_bytes: int = 1024 * 1024 * 1024,
        track_stream: Callable[[subprocess.Popen], bool] | None = None,
        forget_stream: Callable[[subprocess.Popen], None] | None = None,
    ):
        self.hls_dir = cache_dir / "hls"
        self.tools = tools
        self.max_cache_bytes = max(64 * 1024 * 1024, int(max_cache_bytes))
        self._track_stream = track_stream or (lambda _proc: True)
        self._forget_stream = forget_stream or (lambda _proc: None)
        self._lock = threading.Lock()
        self._sessions: dict[str, HlsSession] = {}
        # Single-flight gate per run_id so concurrent requests never spawn two encoders.
        self._starting: dict[str, threading.Event] = {}
        # player id -> (latest request number, run it is watching, or "" once released)
        self._clients: dict[str, tuple[int, str]] = {}
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None
        self._load_existing()

    def _load_existing(self) -> None:
        if not self.hls_dir.is_dir():
            return
        for child in list(self.hls_dir.iterdir()):
            if not child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
                continue
            if not _SAFE_RUN_RE.match(child.name):
                shutil.rmtree(child, ignore_errors=True)
                continue
            meta_file = child / META_FILE
            done_file = child / COMPLETE_MARKER
            if not done_file.is_file() or not meta_file.is_file():
                # Incomplete runs from a previous crash/restart are unresumable.
                shutil.rmtree(child, ignore_errors=True)
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                sess = HlsSession(
                    run_id=child.name,
                    stream_key=str(meta.get("stream_key") or ""),
                    video_id=str(meta.get("video_id") or ""),
                    anchor=float(meta.get("anchor") or 0.0),
                    output_dir=child,
                    created_at=float(meta.get("created_at") or child.stat().st_mtime),
                    last_access=float(child.stat().st_mtime),
                    done=True,
                    complete=True,
                )
                self._maybe_parse_pts(sess)
                self._sessions[sess.run_id] = sess
            except (OSError, ValueError, json.JSONDecodeError):
                shutil.rmtree(child, ignore_errors=True)
        self._enforce_quota()

    def _ensure_reaper(self) -> None:
        if self._reaper is not None and self._reaper.is_alive():
            return
        self._reaper = threading.Thread(
            target=self._reaper_loop, name="hls-reaper", daemon=True,
        )
        self._reaper.start()

    def _reaper_loop(self) -> None:
        while not self._stop.wait(REAPER_INTERVAL_SECONDS):
            self._reap_idle()
            self._enforce_quota()

    def _reap_idle(self) -> None:
        now = time.time()
        to_kill: list[HlsSession] = []
        with self._lock:
            for sess in self._sessions.values():
                if sess.is_active() and (now - sess.last_access) > IDLE_TIMEOUT_SECONDS:
                    to_kill.append(sess)
        for sess in to_kill:
            self._stop_session_process(sess, reason="idle timeout")

    def _stop_session_process(self, sess: HlsSession, reason: str = "") -> None:
        with self._lock:
            proc = sess.proc
            running = proc is not None and proc.poll() is None
            if reason and running and not sess.stopped_reason:
                sess.stopped_reason = reason
        if running:
            log.debug("Stopping HLS session %s (%s)", sess.run_id, reason or "stopped")
            terminate_process(proc)

    def _watched(self, run_id: str) -> bool:
        return any(held == run_id for _seq, held in self._clients.values())

    def _stop_if_unwatched(self, run_id: str, reason: str) -> None:
        """Free the slot of an encode that no player is watching any more."""
        with self._lock:
            sess = self._sessions.get(run_id)
            if sess is None or not sess.is_active() or self._watched(run_id):
                return
        self._stop_session_process(sess, reason=reason)

    def _claim(self, client: str, seq: int, run_id: str) -> str | None:
        """Record what a player is watching and return what it watched before.

        None means the request is older than one already seen, or already released.
        """
        with self._lock:
            latest, previous = self._clients.get(client, (-1, ""))
            if seq < latest or (seq == latest and not previous):
                return None
            self._remember(client, seq, run_id)
        return previous

    def _remember(self, client: str, seq: int, run_id: str) -> None:
        """Store a player's state, forgetting the least recently heard from. Needs the lock."""
        self._clients.pop(client, None)
        self._clients[client] = (seq, run_id)
        while len(self._clients) > MAX_CLIENTS:
            self._clients.pop(next(iter(self._clients)))

    def release(self, client: str, seq: int) -> None:
        """A player left every stream it asked for up to request number ``seq``."""
        with self._lock:
            latest, held = self._clients.get(client, (-1, ""))
            if seq < latest:
                return
            self._remember(client, seq, "")
        self._stop_if_unwatched(held, "viewer left")

    def reclaim_if_full(self) -> None:
        """If no transcode slot is free, stop the encode that has gone longest unread."""
        if not self.tools.transcode_sem.full():
            return
        now = time.time()
        with self._lock:
            idle = [s for s in self._sessions.values()
                    if s.is_active() and now - s.last_access > RECLAIM_IDLE_SECONDS]
        if idle:
            self._stop_session_process(min(idle, key=lambda s: s.last_access),
                                       reason="slot needed by another viewer")

    def _maybe_parse_pts(self, sess: HlsSession) -> None:
        if sess.parsed_pts:
            return
        init_path = sess.output_dir / "init.mp4"
        seg0_path = sess.output_dir / "seg_00000.m4s"
        if not (init_path.is_file() and seg0_path.is_file()):
            return
        try:
            init_bytes = init_path.read_bytes()
            # Read only the leading header/moof bytes of seg0.
            with seg0_path.open("rb") as f:
                seg0_bytes = f.read(256 * 1024)
            v0, a0, av = parse_fmp4_start_pts(init_bytes + seg0_bytes)
            sess.video_start_pts = v0
            sess.audio_start_pts = a0
            sess.av_delta_ms = av
            sess.parsed_pts = True
        except OSError:
            pass

    @staticmethod
    def make_run_id(video_id: str, stream_key: str, anchor: float) -> str:
        anchor_ms = max(0, round(float(anchor) * 1000))
        digest = hashlib.sha1(f"{video_id}|{stream_key}|{anchor_ms}".encode("utf-8")).hexdigest()
        return digest[:16]

    def update_quota(self, max_cache_bytes: int) -> None:
        self.max_cache_bytes = max(64 * 1024 * 1024, int(max_cache_bytes))
        self._enforce_quota()

    def ensure_session(
        self,
        video_id: str,
        stream_key: str,
        anchor: float,
        cmd_factory: Callable[[Path], list[str]],
        client: str = "",
        seq: int = 0,
    ) -> HlsSession:
        """Return a reusable session or spawn a new FFmpeg HLS process.

        ``client`` and ``seq`` identify the player and its request, so whatever it
        was watching before can give its transcode slot back.
        """
        if self._stop.is_set() or not self.tools.available:
            raise RuntimeError("FFmpeg is not available for HLS streaming")

        run_id = self.make_run_id(video_id, stream_key, anchor)
        if client:
            previous = self._claim(client, seq, run_id)
            if previous is None:
                raise HlsSupersededError("This playback was already closed")
            if previous != run_id:
                self._stop_if_unwatched(previous, "viewer moved on")
        stale_same_stream: list[HlsSession] = []
        dying: HlsSession | None = None

        while True:
            waiter: threading.Event | None = None
            with self._lock:
                existing = self._sessions.get(run_id)
                if existing is not None and existing.stopped_reason and not existing.complete:
                    dying = self._sessions.pop(run_id)
                elif existing is not None and not existing.failed and (existing.is_active() or existing.complete):
                    has_data = (existing.output_dir / "init.mp4").is_file() or existing.is_active()
                    if has_data:
                        existing.last_access = time.time()
                        return existing
                    self._sessions.pop(run_id, None)
                elif existing is not None:
                    self._sessions.pop(run_id, None)

                waiter = self._starting.get(run_id)
                if waiter is None:
                    my_event = threading.Event()
                    self._starting[run_id] = my_event
                    for other_id, other in list(self._sessions.items()):
                        if (other.stream_key == stream_key and other_id != run_id
                                and other.is_active() and not self._watched(other_id)):
                            stale_same_stream.append(other)
                    break
            # Another request is already starting this exact run_id; wait for it and reuse.
            waiter.wait(timeout=15.0)
            if self._stop.is_set():
                raise RuntimeError("Server is shutting down")

        try:
            if dying is not None:
                # Wait for it to exit, or its last writes land in the new run's folder.
                self._stop_session_process(dying)
            for stale in stale_same_stream:
                self._stop_session_process(stale, reason="replaced by seek")

            self._enforce_quota()
            self._ensure_reaper()

            self.reclaim_if_full()
            if not self.tools.transcode_sem.acquire(timeout=15.0):
                raise RuntimeError("Too many concurrent transcodes")

            run_dir = self.hls_dir / run_id
            acquired = True
            try:
                shutil.rmtree(run_dir, ignore_errors=True)
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / META_FILE).write_text(
                    json.dumps({
                        "video_id": video_id,
                        "stream_key": stream_key,
                        "anchor": float(anchor),
                        "created_at": time.time(),
                    }),
                    encoding="utf-8",
                )
                cmd = cmd_factory(run_dir)
                proc = popen_quiet(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )
                if not self._track_stream(proc):
                    terminate_process(proc)
                    raise RuntimeError("Server is shutting down")

                sess = HlsSession(
                    run_id=run_id,
                    stream_key=stream_key,
                    video_id=video_id,
                    anchor=float(anchor),
                    output_dir=run_dir,
                    proc=proc,
                )
                with self._lock:
                    self._sessions[run_id] = sess

                acquired = False  # Ownership transfers to watcher thread
                threading.Thread(
                    target=self._watch_process,
                    args=(sess, proc),
                    name=f"hls-{run_id}",
                    daemon=True,
                ).start()
                if client:
                    # The player may have left while this request waited for a slot.
                    self._stop_if_unwatched(run_id, "viewer left")
                return sess
            finally:
                if acquired:
                    self.tools.transcode_sem.release()
        finally:
            with self._lock:
                self._starting.pop(run_id, None)
            my_event.set()

    def _watch_process(self, sess: HlsSession, proc: subprocess.Popen) -> None:
        stderr_chunks: list[bytes] = []
        try:
            if proc.stderr is not None:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    if sum(len(c) for c in stderr_chunks) < 16384:
                        stderr_chunks.append(chunk)
            code = proc.wait()
            output_ok = code == 0 and not sess.stopped_reason and sess.output_dir.is_dir()
            with self._lock:
                if code != 0 and not self._stop.is_set():
                    err_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
                    sess.failed = True
                    sess.error = err_text or sess.stopped_reason or f"ffmpeg exited with status {code}"
                    if not sess.stopped_reason:
                        log.warning("HLS ffmpeg exited (%s) for %s: %s", code, sess.run_id, sess.error[:300])
                elif output_ok:
                    sess.complete = True
                    try:
                        (sess.output_dir / COMPLETE_MARKER).write_text("1", encoding="utf-8")
                    except OSError:
                        pass
                self._maybe_parse_pts(sess)
                sess.proc = None
                sess.done = True
        finally:
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            self._forget_stream(proc)
            self.tools.transcode_sem.release()
            self._enforce_quota()

    def get_session(self, run_id: str) -> HlsSession | None:
        if not _SAFE_RUN_RE.match(run_id or ""):
            return None
        with self._lock:
            return self._sessions.get(run_id)

    def wait_playlist(self, run_id: str, timeout: float = 15.0) -> tuple[HlsSession | None, str | None]:
        sess = self.get_session(run_id)
        if sess is None:
            return None, None
        sess.last_access = time.time()
        deadline = time.monotonic() + timeout
        m3u8_path = sess.output_dir / "stream.m3u8"
        init_path = sess.output_dir / "init.mp4"

        while not self._stop.is_set():
            if sess.done and not sess.complete:
                return sess, None
            if m3u8_path.is_file() and init_path.is_file():
                try:
                    raw = m3u8_path.read_text(encoding="utf-8", errors="replace")
                    filtered, count = _filter_playlist(raw, sess.output_dir)
                    if count > 0 or "#EXT-X-ENDLIST" in raw:
                        self._maybe_parse_pts(sess)
                        return sess, filtered
                except OSError:
                    pass
            if sess.done or time.monotonic() >= deadline:
                break
            time.sleep(WAIT_POLL_SECONDS)

        if sess.done and not sess.complete:
            return sess, None
        if m3u8_path.is_file():
            try:
                raw = m3u8_path.read_text(encoding="utf-8", errors="replace")
                filtered, count = _filter_playlist(raw, sess.output_dir)
                if count > 0:
                    self._maybe_parse_pts(sess)
                    return sess, filtered
            except OSError:
                pass
        return sess, None

    def wait_file(self, run_id: str, filename: str, timeout: float = 15.0) -> tuple[HlsSession | None, Path | None]:
        sess = self.get_session(run_id)
        if sess is None or not _SAFE_FILE_RE.match(filename or ""):
            return None, None
        target = resolve_within(sess.output_dir, filename)
        if target is None:
            return sess, None
        sess.last_access = time.time()
        seg_match = _SAFE_SEG_RE.match(filename)
        if seg_match:
            idx = int(seg_match.group(1))
            if idx > sess.latest_requested_seg:
                sess.latest_requested_seg = idx

        deadline = time.monotonic() + timeout
        while not self._stop.is_set():
            if target.is_file():
                try:
                    if target.stat().st_size > 0:
                        if filename == "seg_00000.m4s":
                            self._maybe_parse_pts(sess)
                        return sess, target
                except OSError:
                    pass
            if sess.done or time.monotonic() >= deadline:
                break
            time.sleep(WAIT_POLL_SECONDS)
        if target.is_file() and target.stat().st_size > 0:
            return sess, target
        return sess, None

    def _enforce_quota(self) -> None:
        """Keep .cache/hls/ strictly within max_cache_bytes via LRU + behind-playhead pruning."""
        if not self.hls_dir.is_dir():
            return
        with self._lock:
            sessions = list(self._sessions.values())
            limit = self.max_cache_bytes

        sizes = {s.run_id: _dir_size_bytes(s.output_dir) for s in sessions}
        total = sum(sizes.values())
        if total <= limit:
            return

        # 1. Evict incomplete/abandoned inactive sessions before completed ones, oldest first.
        inactive = sorted(
            (s for s in sessions if not s.is_active()),
            key=lambda s: (bool(s.complete), s.last_access),
        )
        for sess in inactive:
            if total <= limit:
                break
            shutil.rmtree(sess.output_dir, ignore_errors=True)
            total -= sizes.get(sess.run_id, 0)
            with self._lock:
                self._sessions.pop(sess.run_id, None)

        if total <= limit:
            return

        # 2. Trim oldest behind-playhead segments in active sessions if a single
        # long film exceeds a tight budget.
        active = sorted((s for s in sessions if s.is_active()), key=lambda s: s.last_access)
        for sess in active:
            if total <= limit:
                break
            keep_from = max(0, sess.latest_requested_seg - KEEP_BEHIND_SEGMENTS)
            if keep_from <= 0 or not sess.output_dir.is_dir():
                continue
            segs: list[tuple[int, Path]] = []
            for entry in sess.output_dir.iterdir():
                m = _SAFE_SEG_RE.match(entry.name)
                if m and int(m.group(1)) < keep_from:
                    segs.append((int(m.group(1)), entry))
            segs.sort(key=lambda pair: pair[0])
            for _, seg_path in segs:
                if total <= limit:
                    break
                try:
                    sz = seg_path.stat().st_size
                    seg_path.unlink(missing_ok=True)
                    total -= sz
                except OSError:
                    pass

        # 3. If still over budget because an active encode raced far ahead of
        # a paused/slow player, stop the farthest-ahead active writer cleanly.
        if total > limit:
            for sess in active:
                if total <= limit:
                    break
                ahead_limit = max(30, sess.latest_requested_seg + 45)
                if sess.output_dir.is_dir():
                    highest = -1
                    for entry in sess.output_dir.iterdir():
                        m = _SAFE_SEG_RE.match(entry.name)
                        if m:
                            highest = max(highest, int(m.group(1)))
                    if highest >= ahead_limit:
                        self._stop_session_process(sess, reason="hls cache budget reached ahead of playhead")

    def status(self) -> dict:
        total = 0
        active = 0
        count = 0
        with self._lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            if sess.output_dir.is_dir():
                count += 1
                total += _dir_size_bytes(sess.output_dir)
            if sess.is_active():
                active += 1
        return {
            "bytes": total,
            "max_bytes": self.max_cache_bytes,
            "sessions": count,
            "active": active,
        }

    def clear_cache(self) -> dict:
        with self._lock:
            sessions = list(self._sessions.values())
        removed_bytes = 0
        removed_sessions = 0
        for sess in sessions:
            self._stop_session_process(sess, reason="admin cache clear")
        for sess in sessions:
            if sess.proc is not None:
                try:
                    sess.proc.wait(timeout=3.0)
                except (OSError, subprocess.SubprocessError):
                    pass
            removed_bytes += _dir_size_bytes(sess.output_dir)
            shutil.rmtree(sess.output_dir, ignore_errors=True)
            removed_sessions += 1
        with self._lock:
            self._sessions.clear()
        return {"removed_sessions": removed_sessions, "removed_bytes": removed_bytes}

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            self._stop_session_process(sess, reason="server shutdown")
        if self._reaper is not None and self._reaper.is_alive():
            self._reaper.join(timeout=2.0)
