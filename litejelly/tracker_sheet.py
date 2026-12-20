"""Aniyomi-style tracker sheet: per-viewer links, live list entries and forward-only sync.

Sync rule (both directions, never backwards on its own): the furthest point any
side has reached wins. Episodes a tracker has seen are marked watched here, and
trackers behind LiteJelly (or behind another linked tracker) are moved up to it.
Lowering progress only happens when the viewer edits it by hand in the sheet,
and then it applies to this title everywhere so it does not bounce back.
"""

from __future__ import annotations

import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor, wait

from .tracker_sync import (
    applicable_providers,
    classify_media_kind,
    resolve_tracker_app,
    season_link_key,
)
from .trackers import AniListClient, LIST_STATUSES, MalClient, TrackerError, TraktClient, clean_date

log = logging.getLogger("litejelly.tracker_sheet")

PROVIDER_NAMES = {"anilist": "AniList", "mal": "MyAnimeList", "trakt": "Trakt"}
# AniList and MyAnimeList count "episodes watched" along the title's own order.
ORDINAL_PROVIDERS = ("anilist", "mal")
AUTO_RECONCILE_SECONDS = 600.0


def _season_num(video, default: int = 1) -> int:
    """Return actual season number (preserving 0 for Specials), defaulting only None."""
    raw = getattr(video, "season", None)
    return default if raw is None else int(raw)


def _order_key(video) -> tuple:
    return (_season_num(video, 0), float(getattr(video, "episode", None) or 0),
            str(getattr(video, "id", "")))


def _episode_num(video, fallback_index: int) -> float:
    """Actual episode number when known, falling back to 1-based position."""
    raw = getattr(video, "episode", None)
    if raw is not None:
        try:
            val = float(raw)
            if math.isfinite(val) and val >= 0:
                return val
        except (TypeError, ValueError):
            pass
    return float(fallback_index)


def _sort_seasons(raw_seasons: set[int]) -> list[int]:
    """Regular seasons (1, 2, ...) first, then Specials (0) last."""
    return sorted(raw_seasons, key=lambda n: (n == 0, n))


class SheetItem:
    """One title (a series, a film or an extension show) as seen by one viewer."""

    def __init__(self, app, profile: int, item_key: str, videos: list, *, season: int | None = None):
        self.app = app
        self.profile = int(profile)
        self.item_key = item_key
        self.all_videos = sorted(videos, key=_order_key)
        self.kind = classify_media_kind(self.all_videos[0])
        self.is_ext = item_key.startswith("ext:")
        first = self.all_videos[0]
        self.title = str(getattr(first, "series_title", "") or getattr(first, "title", "") or "")

        if self.is_ext or self.kind == "movie":
            self.seasons: list[int] = []
            self.season: int | None = None
            self.season_videos: list = self.all_videos
        else:
            raw = {int(getattr(v, "season", None) or 0) for v in self.all_videos}
            self.seasons = _sort_seasons(raw)
            if season is not None and int(season) in raw:
                self.season = int(season)
            elif len(self.seasons) > 1:
                self.season = self._default_season()
            else:
                self.season = self.seasons[0] if self.seasons else None
            self.season_videos = (
                [v for v in self.all_videos if int(getattr(v, "season", None) or 0) == self.season]
                if len(self.seasons) > 1 and self.season is not None
                else self.all_videos
            )
        self.videos = self.season_videos

    def _default_season(self) -> int:
        finished = self.finished_ids()
        for num in self.seasons:
            if num == 0:
                continue
            eps = [v for v in self.all_videos if int(getattr(v, "season", None) or 0) == num]
            if any(v.id not in finished for v in eps):
                return num
        return self.seasons[0]

    def link_key_for(self, provider: str) -> str:
        return season_link_key(
            self.item_key, provider, self.season,
            media_kind=self.kind, is_ext=self.is_ext,
        )

    def links_for(self, providers: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for provider in providers:
            link = self.app.progress.get_tracker_link(
                self.profile, self.link_key_for(provider), provider,
            )
            if link:
                out[provider] = link
        return out

    def search_query(self) -> str:
        if (self.season is not None and self.season >= 2
                and f"season {self.season}" not in self.title.lower()):
            return f"{self.title} Season {self.season}"
        return self.title

    # -- local watched state -------------------------------------------
    def finished_ids(self) -> set[str]:
        if self.is_ext:
            rows = self.app.progress.list_ext_progress_for_item(self.profile, self.item_key)
            return {vid for vid, row in rows.items() if row.get("finished")}
        rows = self.app.progress.all(self.profile)
        return {v.id for v in self.all_videos if (rows.get(v.id) or {}).get("finished")}

    def local_progress(self, finished: set[str] | None = None, videos: list | None = None) -> int:
        """Highest watched episode number in the active scope, matching how trackers count."""
        done = self.finished_ids() if finished is None else finished
        scope = self.season_videos if videos is None else videos
        best = 0
        for index, video in enumerate(scope, start=1):
            if video.id in done:
                best = max(best, int(_episode_num(video, index)))
        return best

    def max_episode(self, videos: list | None = None) -> int:
        scope = self.season_videos if videos is None else videos
        return max((int(_episode_num(v, i)) for i, v in enumerate(scope, start=1)), default=0)

    def set_watched(self, videos: list, watched: bool) -> int:
        changed = 0
        for video in videos:
            if self.is_ext:
                idx = self.app.progress.get_ext_episode_index(video.id) or {}
                self.app.progress.upsert_ext_progress(
                    self.profile,
                    ext_item_key=self.item_key,
                    episode_id=idx.get("episode_id") or video.id,
                    video_id=video.id,
                    position=0.0,
                    finished=watched,
                    title=idx.get("title") or getattr(video, "title", "") or "",
                    series_title=idx.get("series_title") or self.title,
                    season=_season_num(video, 1),
                    episode=float(getattr(video, "episode", None) or 0),
                )
            else:
                # A row (not a delete) when unmarking, so open pages see the newer state.
                self.app.progress.save(video.id, 0.0, 0.0, watched, profile=self.profile)
            changed += 1
        return changed


def _account(app, profile: int, provider: str) -> tuple[dict | None, str, str]:
    """(account, fresh token, client id) or (None, '', '') when not usable."""
    account = app.progress.get_tracker_account(profile, provider, include_secrets=True)
    if not account or not account.get("enabled") or not account.get("has_token"):
        return None, "", ""
    token = app.trackers._ensure_fresh_token(profile, account)
    cid, _secret, _custom = resolve_tracker_app(app.progress, app.config, profile, provider)
    return account, token, cid


def connected_providers(app, profile: int, kind: str) -> list[str]:
    accounts = {
        acc["provider"]: acc
        for acc in app.progress.list_tracker_accounts(profile, include_secrets=False)
        if acc.get("enabled") and acc.get("has_token")
    }
    return [p for p in applicable_providers(kind) if p in accounts]


def fetch_entry(app, profile: int, provider: str, link: dict, kind: str) -> dict:
    _account_row, token, cid = _account(app, profile, provider)
    if not token:
        raise TrackerError(f"{PROVIDER_NAMES[provider]} is not connected", auth_failed=True)
    ext_id = str(link["external_id"])
    if provider == "anilist":
        return AniListClient.get_entry_full(token, int(ext_id))
    if provider == "mal":
        return MalClient.get_entry_full(token, int(ext_id))
    return TraktClient.get_entry_full(cid, token, media_kind=kind, external_id=ext_id)


def fetch_entries(app, profile: int, links: dict[str, dict], kind: str,
                  *, timeout: float = 15.0) -> dict[str, dict]:
    """Fetch linked entries in parallel with a bounded timeout."""
    out: dict[str, dict] = {}
    if not links:
        return out

    def one(provider: str) -> tuple[str, dict]:
        try:
            return provider, {"entry": fetch_entry(app, profile, provider, links[provider], kind)}
        except TrackerError as exc:
            message = (f"Reconnect {PROVIDER_NAMES[provider]} in User settings"
                       if exc.auth_failed else str(exc))
            return provider, {"error": message}
        except Exception as exc:  # pragma: no cover - defensive boundary per row
            log.warning("Tracker %s entry failed: %s", provider, exc)
            return provider, {"error": "Could not load this entry"}

    providers = list(links)
    pool = ThreadPoolExecutor(max_workers=max(1, len(providers)))
    futures = [(provider, pool.submit(one, provider)) for provider in providers]
    try:
        wait([fut for _p, fut in futures], timeout=timeout)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    for provider, fut in futures:
        if not fut.done() or fut.cancelled():
            out[provider] = {"error": f"{PROVIDER_NAMES[provider]} timed out"}
            continue
        exc = fut.exception()
        if exc is not None:
            log.warning("Tracker %s entry failed: %s", provider, exc)
            out[provider] = {"error": "Could not load this entry"}
        else:
            _p, result = fut.result()
            out[provider] = result
    return out


def _forward_status(entry: dict, progress: int) -> str:
    total = entry.get("total")
    if total and progress >= int(total):
        return "completed"
    current = entry.get("status") or ""
    if current in ("", "planning", "completed"):
        return "watching"
    return current


def push_progress(app, item: SheetItem, provider: str, link: dict, entry: dict, progress: int) -> None:
    """Set an ordinal tracker's progress (and a sensible status) for this title."""
    _acc, token, _cid = _account(app, item.profile, provider)
    client = AniListClient if provider == "anilist" else MalClient
    client.save_entry(token, int(link["external_id"]), progress=progress,
                      status=_forward_status(entry, progress))


def reconcile(app, item: SheetItem, links: dict[str, dict], fetched: dict[str, dict]) -> dict:
    """Bring LiteJelly and every linked tracker up to the furthest point any of them reached."""
    applied = {"marked": 0, "marked_labels": [], "from": [], "pushed": []}
    entries = {p: r["entry"] for p, r in fetched.items() if "entry" in r}
    finished = item.finished_ids()
    local_before = item.local_progress(finished, item.season_videos)

    to_mark: list = []
    sources: set[str] = set()
    if item.kind == "movie":
        if not finished and any(int(e.get("progress") or 0) >= 1 for e in entries.values()):
            to_mark = list(item.all_videos)
            sources = {p for p, e in entries.items() if int(e.get("progress") or 0) >= 1}
    else:
        ordinal = {p: int(e.get("progress") or 0) for p, e in entries.items() if p in ORDINAL_PROVIDERS}
        target = max([local_before] + list(ordinal.values()))
        if target > local_before:
            sources |= {p for p, n in ordinal.items() if n >= target}
        if target > 0:
            for index, video in enumerate(item.season_videos, start=1):
                if _episode_num(video, index) <= target and video.id not in finished:
                    to_mark.append(video)
        trakt = entries.get("trakt")
        if trakt:
            seen = {(int(s), int(e)) for s, e in trakt.get("watched_episodes") or []}
            for video in item.all_videos:
                key = (_season_num(video, 1), int(getattr(video, "episode", None) or 0))
                if key in seen and video.id not in finished and video not in to_mark:
                    to_mark.append(video)
                    sources.add("trakt")

    if to_mark:
        item.set_watched(to_mark, True)
        finished |= {v.id for v in to_mark}
        applied["marked"] = len(to_mark)
        applied["marked_labels"] = [_label(v) for v in to_mark[:1] + to_mark[-1:]] if len(to_mark) > 1 \
            else [_label(to_mark[0])]
        applied["from"] = sorted(PROVIDER_NAMES[p] for p in sources)

    # Push forward: every linked tracker behind the new local point catches up.
    local_season_now = item.local_progress(finished, item.season_videos) if item.kind != "movie" else (1 if finished else 0)
    for provider, entry in entries.items():
        link = links[provider]
        try:
            if provider in ORDINAL_PROVIDERS:
                cap = int(entry["total"]) if entry.get("total") else local_season_now
                goal = min(local_season_now, cap)
                if goal > int(entry.get("progress") or 0):
                    push_progress(app, item, provider, link, entry, goal)
                    entry["progress"] = goal
                    entry["status"] = _forward_status(entry, goal)
                    entry["on_list"] = True
                    applied["pushed"].append(PROVIDER_NAMES[provider])
            elif provider == "trakt":
                _acc, token, cid = _account(app, item.profile, provider)
                if not token:
                    raise TrackerError("Trakt is not connected", auth_failed=True)
                if item.kind == "movie":
                    if finished and int(entry.get("progress") or 0) < 1:
                        TraktClient.add_watched(cid, token, media_kind="movie", external_id=link["external_id"])
                        entry["progress"] = 1
                        applied["pushed"].append("Trakt")
                else:
                    seen = {(int(s), int(e)) for s, e in entry.get("watched_episodes") or []}
                    missing = []
                    for video in item.all_videos:
                        key = (_season_num(video, 1), int(getattr(video, "episode", None) or 0))
                        if video.id in finished and key not in seen and key[1] > 0:
                            missing.append(key)
                    if missing:
                        TraktClient.add_watched(cid, token, media_kind=item.kind,
                                                external_id=link["external_id"], episodes=missing)
                        entry["progress"] = int(entry.get("progress") or 0) + len(missing)
                        entry["watched_episodes"] = sorted(seen | set(missing))
                        applied["pushed"].append("Trakt")
        except TrackerError as exc:
            fetched[provider] = {"entry": entry, "error": f"Sync failed: {exc}"}
    for provider, link in links.items():
        if "error" not in (fetched.get(provider) or {}):
            app.progress.mark_tracker_links_reconciled(item.profile, link["item_key"], provider=provider)
    return applied


def set_progress_everywhere(app, item: SheetItem, links: dict[str, dict], progress: int) -> dict:
    """A hand-edited progress value: applies to this season locally and every linked anime tracker."""
    fetched = fetch_entries(app, item.profile, {p: l for p, l in links.items() if p in ORDINAL_PROVIDERS}, item.kind)
    totals = [int(r["entry"]["total"]) for r in fetched.values() if r.get("entry") and r["entry"].get("total")]
    upper = max([item.max_episode(item.season_videos)] + totals)
    progress = max(0, min(int(progress), upper)) if upper > 0 else max(0, int(progress))
    finished = item.finished_ids()
    mark = [
        v for i, v in enumerate(item.season_videos, start=1)
        if progress > 0 and _episode_num(v, i) <= progress and v.id not in finished
    ]
    unmark = [
        v for i, v in enumerate(item.season_videos, start=1)
        if (progress == 0 or _episode_num(v, i) > progress) and v.id in finished
    ]
    item.set_watched(mark, True)
    item.set_watched(unmark, False)
    for provider, result in fetched.items():
        entry = result.get("entry")
        if entry is None:
            continue
        total = entry.get("total")
        goal = min(progress, int(total)) if total else progress
        if goal != int(entry.get("progress") or 0):
            _acc, token, _cid = _account(app, item.profile, provider)
            client = AniListClient if provider == "anilist" else MalClient
            status = "completed" if total and goal >= int(total) else (
                "watching" if goal and entry.get("status") in ("", "planning", "completed") else None)
            client.save_entry(token, int(links[provider]["external_id"]), progress=goal, status=status)
    trakt_link = links.get("trakt")
    if trakt_link and (mark or unmark):
        _acc, token, cid = _account(app, item.profile, "trakt")
        if not token:
            raise TrackerError("Trakt is not connected", auth_failed=True)
        if mark:
            add_pairs = [(_season_num(v, 1), int(getattr(v, "episode", None) or 0)) for v in mark]
            TraktClient.add_watched(cid, token, media_kind=item.kind, external_id=trakt_link["external_id"],
                                    episodes=[p for p in add_pairs if p[1] > 0])
        if unmark:
            rem_pairs = [(_season_num(v, 1), int(getattr(v, "episode", None) or 0)) for v in unmark]
            TraktClient.remove_watched(cid, token, media_kind=item.kind, external_id=trakt_link["external_id"],
                                       episodes=[p for p in rem_pairs if p[1] > 0])
    return {"marked": len(mark), "unmarked": len(unmark)}


def save_fields(app, item: SheetItem, provider: str, link: dict, body: dict) -> None:
    """Write status / score / dates the viewer edited (progress is handled separately)."""
    _acc, token, cid = _account(app, item.profile, provider)
    if not token:
        raise TrackerError(f"{PROVIDER_NAMES[provider]} is not connected", auth_failed=True)
    status = body.get("status")
    if status is not None and status not in LIST_STATUSES:
        raise TrackerError("Unknown list status")
    score = body.get("score")
    if score not in (None, ""):
        try:
            score = float(score)
        except (TypeError, ValueError) as exc:
            raise TrackerError("Score must be a number") from exc
    elif "score" in body:
        score = 0.0
    started = clean_date(body["started"]) if "started" in body else None
    completed = clean_date(body["completed"]) if "completed" in body else None
    if provider == "trakt":
        if "score" in body:
            TraktClient.save_rating(cid, token, media_kind=item.kind,
                                    external_id=link["external_id"], score=score or None)
        return
    client = AniListClient if provider == "anilist" else MalClient
    client.save_entry(token, int(link["external_id"]), status=status,
                      score=score if "score" in body else None,
                      started=started, completed=completed)


def delete_remote(app, item: SheetItem, provider: str, link: dict) -> bool:
    _acc, token, _cid = _account(app, item.profile, provider)
    if not token or provider == "trakt":
        return False
    client = AniListClient if provider == "anilist" else MalClient
    return client.delete_entry(token, int(link["external_id"]))


def build_rows(app, item: SheetItem, links: dict[str, dict], fetched: dict[str, dict]) -> list[dict]:
    rows = []
    accounts = {
        acc["provider"]: acc for acc in app.progress.list_tracker_accounts(item.profile, include_secrets=False)
    }
    multi_season = len(item.seasons) > 1
    for provider in connected_providers(app, item.profile, item.kind):
        result = fetched.get(provider) or {}
        rows.append({
            "provider": provider,
            "name": PROVIDER_NAMES[provider],
            "account": (accounts.get(provider) or {}).get("external_username") or "",
            "scope": "season" if (multi_season and provider in ORDINAL_PROVIDERS) else "all",
            "link": links.get(provider),
            "entry": result.get("entry"),
            "error": result.get("error", ""),
        })
    return rows


def sheet_payload(app, item: SheetItem, *, auto: bool = False) -> dict:
    connected = connected_providers(app, item.profile, item.kind)
    links = item.links_for(connected)
    if auto:
        fresh = links and all(time.time() - float(l.get("reconciled_at") or 0) < AUTO_RECONCILE_SECONDS
                              for l in links.values())
        if not links or fresh:
            return {"item_key": item.item_key, "applied": None}
    fetched = fetch_entries(app, item.profile, links, item.kind)
    applied = reconcile(app, item, links, fetched)
    payload = {
        "item_key": item.item_key,
        "title": item.title,
        "search_query": item.search_query(),
        "kind": item.kind,
        "seasons": item.seasons if len(item.seasons) > 1 else [],
        "season": item.season,
        "episodes": len(item.season_videos),
        "max_episode": item.max_episode(item.season_videos),
        "total_episodes": len(item.all_videos),
        "local_progress": item.local_progress(videos=item.season_videos),
        "applied": applied,
    }
    if not auto:
        applicable = applicable_providers(item.kind)
        payload["rows"] = build_rows(app, item, links, fetched)
        payload["connectable"] = [
            {"provider": p, "name": PROVIDER_NAMES[p]} for p in applicable if p not in connected
        ]
    return payload


def _label(video) -> str:
    season = getattr(video, "season", None)
    episode = getattr(video, "episode", None)
    if episode is None:
        return str(getattr(video, "title", "") or "")
    ep = int(episode) if float(episode).is_integer() else episode
    return f"S{int(season or 1)}E{ep}" if season else f"Episode {ep}"


def proxy_link_fields(body: dict) -> dict:
    """Optional facts about the chosen search result, stored with the link for display."""
    def _int(value):
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None
    return {
        "title": str(body.get("title") or "")[:300],
        "year": _int(body.get("year")),
        "poster_url": str(body.get("poster_url") or "")[:500] if str(body.get("poster_url") or "").startswith("https://") else "",
        "total_episodes": _int(body.get("episodes")),
    }


__all__ = [
    "SheetItem", "PROVIDER_NAMES", "sheet_payload", "reconcile", "fetch_entries",
    "set_progress_everywhere", "save_fields", "delete_remote", "build_rows", "connected_providers",
    "proxy_link_fields",
]
