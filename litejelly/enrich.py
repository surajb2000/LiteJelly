"""Background metadata enrichment.

Lookups happen here and nowhere else. Scanning and playback read only what is
already cached on disk, so a slow or unreachable third-party service can delay
artwork appearing but can never delay the library loading or a video starting.

The worker fills the cache and then asks for a rescan, which re-reads it.
"""

from __future__ import annotations

import logging
import queue
import threading
import time

log = logging.getLogger("litejelly.enrich")

# An anime series can run to hundreds of episodes; fetch skip times for a
# sensible prefix rather than issuing a request for every one.
MAX_SKIP_PREFETCH = 60


class Enricher:
    def __init__(self, providers, on_updated=None, workers: int = 1):
        self.providers = providers
        self.on_updated = on_updated
        self._queue: queue.Queue = queue.Queue()
        self._seen: set[str] = set()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._worker_count = max(1, workers)
        self._stop = threading.Event()
        self._pending_updates = False

    # -- public API -------------------------------------------------------
    def enqueue_series(self, title: str, anime: bool, *, download_artwork: bool = True) -> bool:
        return self._enqueue(("series", title, anime, download_artwork))

    def enqueue_movie(self, title: str, year) -> bool:
        return self._enqueue(("movie", title, year))

    def enqueue_skip(self, mal_id: int, episode: int) -> bool:
        if not mal_id or not episode:
            return False
        return self._enqueue(("skip", int(mal_id), int(episode)))

    def enqueue_intro(self, imdb_id: str, season=None, episode=None,
                      duration: float = 0.0) -> bool:
        if not imdb_id:
            return False
        return self._enqueue(("intro", str(imdb_id), season, episode,
                              round(duration)))

    def stop(self) -> None:
        """Reject queued work and detach callbacks before waiting for current lookups."""
        with self._lock:
            self._stop.set()
            self.on_updated = None
            threads = list(self._threads)
            self._threads = []
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                break
        deadline = time.monotonic() + 3
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))

    def pending(self) -> int:
        return self._queue.qsize()

    # -- internals --------------------------------------------------------
    def _enqueue(self, job) -> bool:
        key = repr(job)
        with self._lock:
            if self._stop.is_set() or key in self._seen:
                return False
            self._seen.add(key)
        self._ensure_workers()
        with self._lock:
            if self._stop.is_set():
                return False
            self._queue.put_nowait(job)
        return True

    def _ensure_workers(self) -> None:
        with self._lock:
            if self._threads or self._stop.is_set():
                return
            for index in range(self._worker_count):
                thread = threading.Thread(target=self._loop, daemon=True,
                                          name=f"enrich-{index}")
                self._threads.append(thread)
                thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if job is None:
                self._queue.task_done()
                return
            try:
                if not self._stop.is_set():
                    self._run(job)
            except Exception:
                log.exception("Metadata lookup failed for %r", job)
            finally:
                self._queue.task_done()

            # Tell the library once the burst is done, not once per lookup.
            with self._lock:
                notify = self._queue.empty() and self._pending_updates
                if notify:
                    self._pending_updates = False
                callback = self.on_updated if notify else None
            if callback:
                try:
                    callback()
                except Exception:
                    log.exception("Rescan after enrichment failed")

    def _mark_updated(self) -> None:
        with self._lock:
            self._pending_updates = True

    def _download_artwork(self, urls: list[str]) -> bool:
        for url in urls:
            if self._stop.is_set():
                return False
            if url:
                self.providers.artwork(url)
        return True

    def _run_series(self, title: str, anime: bool, download_artwork: bool = True) -> None:
        info = self.providers.series(title, anime)
        if info is None:
            log.debug("No online match for %r", title)
            return
        log.info("Found %s on %s", info.title or title, info.source)
        if not download_artwork:
            return
        urls = [info.poster_url, info.backdrop_url]
        urls.extend(member.get("image") or "" for member in info.cast)
        if self._download_artwork(urls):
            self._mark_updated()

    def _run_movie(self, title: str, year) -> None:
        info = self.providers.movie(title, year)
        if info is None:
            log.debug("No online match for film %r", title)
            return
        log.info("Found %s on %s", info.title or title, info.source)
        urls = [info.poster_url, info.backdrop_url]
        urls.extend(member.get("image") or "" for member in info.cast)
        if self._download_artwork(urls):
            self._mark_updated()

    def _run_skip(self, mal_id: int, episode: int) -> None:
        if self.providers.skip_times(mal_id, episode):
            self._mark_updated()

    def _run_intro(self, imdb_id: str, season, episode, duration: float) -> None:
        found = self.providers.intro_times(imdb_id, season, episode, duration)
        log.debug("TheIntroDB: %d segment(s) for %s s%se%s",
                  len(found), imdb_id, season, episode)

    def _run(self, job) -> None:
        handlers = {
            "series": self._run_series,
            "movie": self._run_movie,
            "skip": self._run_skip,
            "intro": self._run_intro,
        }
        handler = handlers.get(job[0])
        if handler is not None:
            handler(*job[1:])
