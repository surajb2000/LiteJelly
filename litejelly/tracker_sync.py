"""Background tracker scrobble queue worker and media matching helpers."""

from __future__ import annotations

import logging
import threading
import time

from .trackers import AniListClient, MalClient, TRACKER_PROVIDERS, TrackerError, TraktClient

log = logging.getLogger("litejelly.tracker_sync")


def classify_media_kind(video) -> str:
    """Map a Video object to 'anime', 'show', or 'movie'."""
    if getattr(video, "category", "") == "anime":
        return "anime"
    if getattr(video, "series_id", None) or getattr(video, "episode", None) is not None:
        return "show"
    return "movie"


def item_key_for_video(video) -> str:
    """Stable key used in tracker_links (series_id for series, video_id for films)."""
    return getattr(video, "series_id", None) or getattr(video, "id", "")


def season_link_key(item_key: str, provider: str, season: int | None, *,
                    media_kind: str = "", is_ext: bool = False) -> str:
    """Link key for a title/provider pair.

    AniList and MyAnimeList count episodes per season entry on their sites.
    Season 1 keeps the bare ``item_key`` so existing links stay valid when a
    second season is added later; other seasons get ``:s<N>``. Trakt, films,
    and extension titles (already split per season) always use ``item_key``.
    """
    if is_ext or media_kind == "movie" or provider not in ("anilist", "mal"):
        return str(item_key or "")
    if season is None or int(season) == 1:
        return str(item_key or "")
    return f"{item_key}:s{int(season)}"


def applicable_providers(media_kind: str) -> tuple[str, ...]:
    """Default tracker providers for each media category."""
    if media_kind == "anime":
        return ("anilist", "mal")
    return ("trakt",)


def resolve_tracker_app(store, cfg, profile_id: int, provider: str) -> tuple[str, str, bool]:
    """Return (client_id, client_secret, is_custom) for a profile, falling back to Admin cfg."""
    clean_provider = str(provider or "").strip().lower()
    if store is not None and profile_id:
        custom = store.get_tracker_app_config(int(profile_id), clean_provider, include_secrets=True)
        if custom and custom.get("client_id"):
            return str(custom["client_id"]), str(custom.get("client_secret") or ""), True
    if clean_provider == "anilist":
        return str(getattr(cfg, "anilist_client_id", "") or ""), str(getattr(cfg, "anilist_client_secret", "") or ""), False
    if clean_provider == "mal":
        return str(getattr(cfg, "mal_client_id", "") or ""), "", False
    if clean_provider == "trakt":
        return str(getattr(cfg, "trakt_client_id", "") or ""), str(getattr(cfg, "trakt_client_secret", "") or ""), False
    return "", "", False


class TrackerSyncWorker:
    """Non-blocking durable scrobble queue drained on a background thread."""

    def __init__(self, store, config_getter, on_event=None, *, auto_start: bool = True):
        self.store = store
        self._config_getter = config_getter
        self._on_event = on_event
        self._auto_start = bool(auto_start)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _config(self):
        return self._config_getter()

    def ensure_started(self) -> None:
        if not self._auto_start:
            return
        with self._lock:
            if self._stop.is_set() or (self._thread and self._thread.is_alive()):
                return
            self._thread = threading.Thread(
                target=self._loop, name="tracker-sync", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3.0)

    def trigger(self) -> None:
        self.ensure_started()
        self._wake.set()

    def build_video_payload(self, video, *, force: bool = False) -> dict:
        meta = getattr(video, "meta", None) or {}
        kind = classify_media_kind(video)
        title = getattr(video, "series_title", None) or getattr(video, "title", "")
        return {
            "item_key": item_key_for_video(video),
            "media_kind": kind,
            "title": str(title or ""),
            "year": getattr(video, "year", None),
            "season": getattr(video, "season", None),
            "episode": getattr(video, "episode", None),
            "mal_id": getattr(video, "mal_id", None),
            "imdb_id": str(meta.get("imdb_id") or ""),
            "force": bool(force),
        }

    def record_progress(
        self,
        profile_id: int,
        video,
        position: float,
        duration: float,
        *,
        finished: bool = False,
        manual: bool = False,
        providers: tuple[str, ...] | None = None,
    ) -> list[str]:
        """Queue tracker updates if progress crosses threshold and account is connected."""
        cfg = self._config()
        threshold = min(1.0, max(0.5, float(getattr(cfg, "tracker_scrobble_percent", 85)) / 100.0))
        crossed = manual or finished or (duration > 0 and (position / duration) >= threshold)
        if not crossed:
            return []

        media_kind = classify_media_kind(video)
        candidates = providers or applicable_providers(media_kind)
        accounts = {
            acc["provider"]: acc
            for acc in self.store.list_tracker_accounts(profile_id, include_secrets=False)
            if acc.get("enabled") and acc.get("has_token")
        }
        if not accounts:
            return []

        target_progress = int(getattr(video, "episode", None) or 1)
        payload = self.build_video_payload(video, force=manual)
        queued: list[str] = []
        for provider in candidates:
            if provider not in accounts or provider not in TRACKER_PROVIDERS:
                continue
            if not manual:
                prev = self.store.get_tracker_synced(profile_id, provider, video.id)
                if prev and int(prev["synced_progress"]) >= target_progress:
                    continue
            action = "watched" if (manual or finished or media_kind == "movie") else "scrobble"
            self.store.enqueue_tracker_job(profile_id, provider, video.id, action, payload)
            queued.append(provider)

        if queued:
            self.trigger()
        return queued

    def process_due_once(self) -> int:
        """Process currently due jobs synchronously (returns count handled)."""
        with self._run_lock:
            jobs = self.store.due_tracker_jobs(limit=10)
            handled = 0
            for job in jobs:
                if self._stop.is_set():
                    break
                self._run_job(job)
                handled += 1
            return handled

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                handled = self.process_due_once()
            except Exception as exc:  # pragma: no cover - defensive loop boundary
                log.warning("Tracker sync cycle failed: %s", exc)
                handled = 0
            if self._stop.is_set():
                return
            if handled == 0:
                self._wake.wait(timeout=15.0)

    def _ensure_fresh_token(self, profile_id: int, account: dict) -> str:
        provider = account["provider"]
        token = account.get("access_token") or ""
        expires_at = float(account.get("expires_at") or 0.0)
        if token and (expires_at <= 0 or expires_at - time.time() > 120):
            return token

        refresh = account.get("refresh_token") or ""
        if not refresh:
            if token:
                return token
            raise TrackerError(f"{provider} access token missing", auth_failed=True)

        cfg = self._config()
        cid, csec, _is_custom = resolve_tracker_app(self.store, cfg, profile_id, provider)
        if provider == "mal":
            refreshed = MalClient.refresh_token(cid, refresh)
        elif provider == "trakt":
            refreshed = TraktClient.refresh_token(cid, csec, refresh)
        else:
            return token

        self.store.upsert_tracker_account(
            profile_id,
            provider,
            external_user_id=account.get("external_user_id") or "",
            external_username=account.get("external_username") or "",
            access_token=refreshed["access_token"],
            refresh_token=refreshed.get("refresh_token") or refresh,
            expires_at=refreshed.get("expires_at") or 0.0,
            meta=account.get("meta") or {},
            enabled=account.get("enabled", True),
        )
        return refreshed["access_token"]

    def _resolve_external_id(self, profile_id: int, provider: str, token: str, payload: dict) -> str:
        item_key = str(payload.get("item_key") or "")
        media_kind = str(payload.get("media_kind") or "movie")
        season = payload.get("season")
        season_int = int(season) if season is not None and str(season).lstrip("-").isdigit() else None
        is_ext = item_key.startswith("ext:")
        link_key = season_link_key(
            item_key, provider, season_int, media_kind=media_kind, is_ext=is_ext,
        )
        cached = self.store.get_tracker_link(profile_id, link_key, provider)
        if cached and cached.get("external_id"):
            return str(cached["external_id"])

        cfg = self._config()
        cid, _csec, _is_custom = resolve_tracker_app(self.store, cfg, profile_id, provider)
        title = str(payload.get("title") or "").strip()
        year = payload.get("year")
        mal_id = payload.get("mal_id")
        imdb_id = str(payload.get("imdb_id") or "").strip()

        # Do not auto-match Season 0 specials blindly on AniList/MAL.
        if provider in ("anilist", "mal") and media_kind != "movie" and not is_ext and season_int == 0:
            raise TrackerError(f"Link specials manually for {provider}", retryable=False)

        # For sequel seasons on local anime, ignore the show-level mal_id (usually S1)
        # and include the season number in the search query.
        is_sequel = (
            provider in ("anilist", "mal") and media_kind != "movie"
            and not is_ext and season_int is not None and season_int >= 2
        )
        if is_sequel:
            mal_id = None
            year = None
            if title and f"season {season_int}" not in title.lower():
                title = f"{title} Season {season_int}"

        ext_id = ""
        matched_title = title
        matched_year = year

        if provider == "mal":
            if mal_id:
                ext_id = str(mal_id)
            elif title:
                hits = MalClient.search(
                    title, access_token=token, client_id=cid, limit=5
                )
                hit = _best_match(hits, year)
                if hit:
                    ext_id = str(hit["external_id"])
                    matched_title = hit.get("title") or title
                    matched_year = hit.get("year") or year
        elif provider == "anilist":
            if mal_id:
                info = AniListClient.resolve_from_mal(int(mal_id))
                if info and info.get("external_id"):
                    ext_id = str(info["external_id"])
                    matched_title = info.get("title") or title
                    matched_year = info.get("year") or year
            if not ext_id and title:
                hits = AniListClient.search(title, limit=5)
                hit = _best_match(hits, year)
                if hit:
                    ext_id = str(hit["external_id"])
                    matched_title = hit.get("title") or title
                    matched_year = hit.get("year") or year
        elif provider == "trakt":
            if not cid:
                raise TrackerError("Trakt client_id is not configured")
            hits = TraktClient.search(cid, title, kind=media_kind, imdb_id=imdb_id, limit=5)
            hit = _best_match(hits, year)
            if hit:
                ext_id = str(hit["external_id"])
                matched_title = hit.get("title") or title
                matched_year = hit.get("year") or year

        if not ext_id:
            raise TrackerError(f"No {provider} match found for '{title}'", retryable=False)

        self.store.set_tracker_link(
            profile_id, link_key, provider, ext_id, media_type=media_kind,
            title=matched_title, year=matched_year,
        )
        return ext_id

    def _run_job(self, job: dict) -> None:
        job_id = job["id"]
        profile_id = job["profile_id"]
        provider = job["provider"]
        video_id = job["video_id"]
        payload = job["payload"]

        account = self.store.get_tracker_account(profile_id, provider, include_secrets=True)
        if not account or not account.get("enabled") or not account.get("has_token"):
            self.store.complete_tracker_job(job_id)
            return

        cfg = self._config()
        cid, _csec, _is_custom = resolve_tracker_app(self.store, cfg, profile_id, provider)
        try:
            token = self._ensure_fresh_token(profile_id, account)
            ext_id = self._resolve_external_id(profile_id, provider, token, payload)
            episode = payload.get("episode")
            season = payload.get("season")
            media_kind = str(payload.get("media_kind") or "movie")
            force = bool(payload.get("force"))

            if provider == "anilist":
                result = AniListClient.sync_progress(
                    token, int(ext_id), episode=episode,
                    completed=(media_kind == "movie" or episode is None), force=force,
                )
            elif provider == "mal":
                result = MalClient.sync_progress(
                    token, int(ext_id), episode=episode,
                    completed=(media_kind == "movie" or episode is None), force=force,
                )
            elif provider == "trakt":
                result = TraktClient.sync_watched(
                    cid,
                    token,
                    media_kind=media_kind,
                    external_id=ext_id,
                    season=season,
                    episode=episode,
                )
            else:
                self.store.complete_tracker_job(job_id)
                return

            progress_val = int(result.get("progress") or episode or 1)
            self.store.mark_tracker_synced(profile_id, provider, video_id, progress=progress_val)
            self.store.complete_tracker_job(job_id)
            if self._on_event:
                self._on_event({
                    "profile_id": profile_id,
                    "provider": provider,
                    "video_id": video_id,
                    "progress": progress_val,
                })
        except TrackerError as exc:
            if exc.auth_failed:
                # Disable broken auth rather than retrying indefinitely, keep username for UI notice.
                log.warning("Tracker %s auth failed for profile %d: %s", provider, profile_id, exc)
                meta = dict(account.get("meta") or {})
                meta["last_error"] = str(exc)
                self.store.upsert_tracker_account(
                    profile_id,
                    provider,
                    external_user_id=account.get("external_user_id") or "",
                    external_username=account.get("external_username") or "",
                    access_token="",
                    refresh_token="",
                    expires_at=0.0,
                    meta=meta,
                    enabled=False,
                )
                self.store.complete_tracker_job(job_id)
            elif exc.retryable:
                requeued = self.store.fail_tracker_job(job_id, str(exc))
                if not requeued:
                    log.warning("Tracker %s job dropped after max retries: %s", provider, exc)
            else:
                log.info("Tracker %s job skipped (%s): %s", provider, video_id, exc)
                self.store.complete_tracker_job(job_id)


def _best_match(hits: list[dict], target_year) -> dict | None:
    if not hits:
        return None
    if target_year:
        for hit in hits:
            if hit.get("year") == target_year:
                return hit
    return hits[0]
