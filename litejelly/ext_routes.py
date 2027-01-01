"""HTTP route handlers for Extensions catalog, per-user library, and media proxy."""

from __future__ import annotations

from http import HTTPStatus
import json
import re
import urllib.parse

from . import ext_proxy
from .ext_crypto import ExtensionDependencyError
from .extensions import ExtensionAccessError, ext_item_key
from .paths import resolve_within
from .provider_parsers import episode_key


def _tokenize_artwork(app, raw_url: str, *, allowed_hosts: tuple[str, ...] = (),
                      headers: dict | None = None, ext_id: str = "") -> str:
    text = str(raw_url or "").strip()
    if not text or not text.startswith(("http://", "https://")):
        return ""
    tok = app.extensions.issue_media_token(
        url=text,
        headers=headers or {},
        allowed_hosts=allowed_hosts,
        kind="art",
        ext_id=ext_id,
    )
    return "/media/ext/art?" + urllib.parse.urlencode({"tok": tok})


def _original_artwork_url(app, raw_url) -> str:
    """Store the upstream image URL, never a short-lived ``/media/ext/art`` token."""
    text = str(raw_url or "").strip()
    if text.startswith(("http://", "https://")):
        return text
    if text.startswith("/media/ext/art?"):
        tok = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query).get("tok", [""])[0]
        entry = app.extensions.get_media_token(tok) if tok else None
        if entry is not None and entry.kind == "art":
            return entry.url
    return ""


def _saved_library_keys(app, profile: int, ext_id: str | None = None) -> set[str]:
    """Return ``ext_item_key`` values saved in this viewer's extension library."""
    keys: set[str] = set()
    for row in app.progress.list_ext_library(profile, ext_id=ext_id):
        keys.add(ext_item_key(row["ext_id"], row["item_id"]))
    return keys


_SEASON_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)\s*(?:[-:–—]\s*)?(?:\bseason\s*(?P<s1>\d{1,2})|\bs(?P<s2>\d{1,2}))\b.*$",
    re.IGNORECASE,
)


def _base_series_title_and_season(title: str) -> tuple[str, int]:
    """Extract base title and season number from titles like 'Black Clover Season 2'."""
    text = str(title or "").strip()
    m = _SEASON_SUFFIX_RE.match(text)
    if not m:
        return text, 1
    base = m.group("base").strip(" -:–—")
    num = int(m.group("s1") or m.group("s2") or 1)
    return (base or text), max(1, num)


def _enrich_extension_details(app, payload: dict) -> bool:
    """Fill missing rating/description/genres/episode synopses from cached providers.

    Never blocks the HTTP handler: uncached lookups are queued via ``app.enricher``.
    Returns ``True`` if a background lookup was just enqueued.
    """
    providers = getattr(app, "metadata", None)
    enrich = getattr(app, "enricher", None)
    if providers is None:
        return False

    anime = payload.get("anime") or {}
    title = str(anime.get("title") or "").strip()
    if not title:
        return False

    base_title, inferred_season = _base_series_title_and_season(title)
    is_anime = str(anime.get("media_type") or "anime").strip().lower() == "anime"
    episodes = payload.get("episodes") or []
    need_show_meta = (
        not str(anime.get("description") or "").strip()
        or anime.get("rating") is None
        or not anime.get("genres")
        or not anime.get("year")
        or not str(anime.get("banner_url") or "").strip()
    )
    need_ep_desc = any(not str(ep.get("description") or "").strip() for ep in episodes)
    if not need_show_meta and not need_ep_desc:
        return False

    pending = False
    info = providers.cached_series(title, anime=is_anime)
    if info is None and not providers.has_looked_up(title, anime=is_anime):
        if enrich is not None and enrich.enqueue_series(title, anime=is_anime, download_artwork=False):
            pending = True

    def _merge_show_meta(src) -> None:
        if src is None:
            return
        if not str(anime.get("description") or "").strip() and src.summary:
            anime["description"] = src.summary
        if anime.get("rating") is None and (src.imdb_rating or src.rating):
            anime["rating"] = src.imdb_rating or src.rating
        if not anime.get("genres") and src.genres:
            anime["genres"] = list(src.genres)
        if not anime.get("year") and src.year:
            anime["year"] = src.year
        if not str(anime.get("banner_url") or "").strip() and src.backdrop_url:
            anime["banner_url"] = src.backdrop_url
        if not anime.get("meta_source") and src.source:
            anime["meta_source"] = src.source
        if src.mal_id and not anime.get("mal_id"):
            anime["mal_id"] = src.mal_id

    _merge_show_meta(info)

    # AniList supplies show-level data (rating/genres/year/banner/mal_id) but no
    # per-episode synopses; only query TVmaze when show info OR episode synopses
    # are actually missing.
    ep_source = info.episodes if (info is not None and info.episodes) else {}
    tv_missing_meta = info is None or (
        anime.get("rating") is None
        or not anime.get("genres")
        or not anime.get("year")
        or not str(anime.get("banner_url") or "").strip()
    )
    if is_anime and ((need_ep_desc and not ep_source) or tv_missing_meta):
        tv_title = base_title or title
        tv_info = providers.cached_series(tv_title, anime=False)
        if tv_info is None and tv_title != title:
            tv_info = providers.cached_series(title, anime=False)
        if tv_info is not None:
            _merge_show_meta(tv_info)
            if tv_info.episodes and not ep_source:
                ep_source = tv_info.episodes
        elif not providers.has_looked_up(tv_title, anime=False) and enrich is not None:
            if enrich.enqueue_series(tv_title, anime=False, download_artwork=False):
                pending = True

    if ep_source:
        for ep in episodes:
            raw_season = int(ep.get("season_number") or 1)
            eff_season = inferred_season if raw_season == 1 and inferred_season > 1 else raw_season
            raw_num = ep.get("episode_number") or 0
            try:
                ep_num = int(raw_num) if float(raw_num).is_integer() else 0
            except (TypeError, ValueError):
                ep_num = 0
            if ep_num <= 0:
                continue
            ep_meta = ep_source.get(episode_key(eff_season, ep_num)) or ep_source.get(episode_key(raw_season, ep_num))
            if not ep_meta:
                continue
            if not str(ep.get("description") or "").strip() and ep_meta.get("summary"):
                ep["description"] = str(ep_meta["summary"]).strip()
            cur_title = str(ep.get("title") or "").strip()
            if (not cur_title or cur_title.lower() == f"episode {ep_num}") and ep_meta.get("title"):
                ep["title"] = str(ep_meta["title"]).strip()
    return pending


def enrich_extension_playback_payload(app, payload: dict) -> None:
    """Populate episode plot/title/season on an ``ext:`` playback plan from cache only."""
    if not payload or not payload.get("is_extension"):
        return
    item_key = str(payload.get("item_key") or "")
    vid = str(payload.get("id") or "")
    cached = app.progress.get_ext_details_cache(item_key) if item_key else None
    anime = (cached.get("anime") if cached else None) or {}
    if cached and cached.get("episodes"):
        ep_row = next((e for e in cached["episodes"] if e.get("video_id") == vid), None)
        if ep_row:
            if not payload.get("plot") and ep_row.get("description"):
                payload["plot"] = str(ep_row["description"]).strip()
            if ep_row.get("season_number") is not None:
                payload["season"] = int(ep_row.get("season_number") or 1)
            if ep_row.get("episode_number") is not None:
                payload["episode"] = ep_row.get("episode_number")
            if ep_row.get("title"):
                payload["episode_title"] = str(ep_row["title"]).strip()

    series_title = str(payload.get("series_title") or anime.get("title") or "").strip()
    providers = getattr(app, "metadata", None)
    if providers is None or not series_title:
        if not payload.get("plot") and anime.get("description"):
            payload["plot"] = str(anime["description"]).strip()
        return

    base_title, inferred_season = _base_series_title_and_season(series_title)
    raw_season = int(payload.get("season") or 1)
    eff_season = inferred_season if raw_season == 1 and inferred_season > 1 else raw_season
    raw_num = payload.get("episode")
    try:
        ep_num = int(raw_num) if raw_num is not None and float(raw_num).is_integer() else 0
    except (TypeError, ValueError):
        ep_num = 0

    tv_info = providers.cached_series(base_title, anime=False) or (
        providers.cached_series(series_title, anime=False) if base_title != series_title else None
    )
    if tv_info and tv_info.episodes and ep_num > 0:
        ep_meta = tv_info.episodes.get(episode_key(eff_season, ep_num)) or tv_info.episodes.get(episode_key(raw_season, ep_num))
        if ep_meta:
            if not payload.get("plot") and ep_meta.get("summary"):
                payload["plot"] = str(ep_meta["summary"]).strip()
            cur_ep_title = str(payload.get("episode_title") or "").strip()
            if (not cur_ep_title or cur_ep_title.lower() == f"episode {ep_num}") and ep_meta.get("title"):
                payload["episode_title"] = str(ep_meta["title"]).strip()
        if eff_season > 1 and raw_season == 1:
            payload["season"] = eff_season

    if not payload.get("plot"):
        ani_info = providers.cached_series(series_title, anime=True)
        fallback = (anime.get("description") or (ani_info.summary if ani_info else "") or (tv_info.summary if tv_info else ""))
        if fallback:
            payload["plot"] = str(fallback).strip()


def _rewrite_anime_images(app, item: dict, *, allowed_hosts: tuple[str, ...] = (),
                          headers: dict | None = None, ext_id: str = "") -> dict:
    out = dict(item)
    if out.get("poster_url", "").startswith(("http://", "https://")):
        proxied = _tokenize_artwork(
            app, out["poster_url"], allowed_hosts=allowed_hosts, headers=headers, ext_id=ext_id,
        )
        if proxied:
            out["poster_url"] = proxied
    if out.get("banner_url", "").startswith(("http://", "https://")):
        proxied_banner = _tokenize_artwork(
            app, out["banner_url"], allowed_hosts=allowed_hosts, headers=headers, ext_id=ext_id,
        )
        if proxied_banner:
            out["banner_url"] = proxied_banner
    return out


def _check_media_token_access(h, viewer, entry) -> bool:
    """Re-verify viewer permission on tokens tied to an extension (revocation-safe)."""
    if not getattr(entry, "ext_id", ""):
        return True
    profile = h.resolve_profile("", viewer=viewer)
    if profile is None:
        return False
    try:
        h.app.extensions.require_profile_access(profile, entry.ext_id)
    except Exception as exc:
        _handle_ext_error(h, exc)
        return False
    return True


def _handle_ext_error(h, exc: Exception) -> None:
    if isinstance(exc, ExtensionAccessError):
        h.send_api_error(HTTPStatus.FORBIDDEN, str(exc))
        return
    if isinstance(exc, ExtensionDependencyError):
        h.send_api_error(
            HTTPStatus.FAILED_DEPENDENCY,
            str(exc),
            extra={"package": exc.package, "install_hint": exc.install_hint},
        )
        return
    if isinstance(exc, KeyError):
        h.send_api_error(HTTPStatus.NOT_FOUND, str(exc).strip("'"))
        return
    h.send_api_error(HTTPStatus.BAD_GATEWAY, str(exc))


class ExtRoutes:
    """Viewer catalog, library favorites, search, and proxy streaming handlers."""

    @staticmethod
    def extensions_page(h, query):
        target = resolve_within(h.app.static_dir, "extensions.html")
        if target is None or not target.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "Extensions UI missing")
            return
        h.serve_static_file(target)

    @staticmethod
    def sources_list(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        app = h.app
        sources = app.extensions.list_sources_for_profile(profile)
        h.send_json({
            "extensions_enabled": bool(getattr(app.config, "extensions_enabled", True)),
            "sources": sources,
            "dependencies": app.extensions.dependency_status(),
        })

    @staticmethod
    def browse(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        ext_id = str(query.get("ext", [""])[0] or "").strip()
        if not ext_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Missing 'ext' parameter")
            return
        mode = str(query.get("mode", ["popular"])[0] or "popular").strip().lower()
        q = str(query.get("q", [""])[0] or "")
        try:
            page = max(1, int(query.get("page", ["1"])[0] or 1))
        except ValueError:
            page = 1
        filters_raw = str(query.get("filters", ["{}"])[0] or "{}").strip()
        try:
            filters = json.loads(filters_raw) if filters_raw else {}
            if not isinstance(filters, dict):
                filters = {}
        except json.JSONDecodeError:
            filters = {}

        app = h.app
        try:
            rec = app.extensions.require_profile_access(profile, ext_id)
            result = app.extensions.browse(profile, ext_id, mode=mode, query=q, page=page, filters=filters)
        except Exception as exc:
            _handle_ext_error(h, exc)
            return

        hosts, img_headers = app.extensions.artwork_policy(rec)
        item_keys = [item.get("item_key", "") for item in result["items"]]
        ep_counts = app.progress.list_ext_episode_counts(item_keys)
        watched_counts = app.progress.list_ext_watched_counts(profile, item_keys)
        saved_keys = _saved_library_keys(app, profile, ext_id=ext_id)
        rewritten = []
        for item in result["items"]:
            entry = _rewrite_anime_images(app, item, allowed_hosts=hosts, headers=img_headers, ext_id=ext_id)
            ikey = entry.get("item_key", "")
            total = ep_counts.get(ikey, 0)
            watched = watched_counts.get(ikey, 0)
            entry["total_episodes"] = total
            entry["watched_count"] = min(watched, total) if total > 0 else watched
            entry["in_library"] = ikey in saved_keys
            rewritten.append(entry)
        result["items"] = rewritten
        h.send_json(result)

    @staticmethod
    def details(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        ext_id = str(query.get("ext", [""])[0] or "").strip()
        item_id = str(query.get("item", [""])[0] or "").strip()
        refresh = str(query.get("refresh", [""])[0] or "").strip().lower() in ("1", "true", "yes")
        meta_only = str(query.get("meta_only", [""])[0] or "").strip().lower() in ("1", "true", "yes")
        if not ext_id or not item_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Missing 'ext' or 'item' parameter")
            return

        app = h.app
        try:
            rec = app.extensions.require_profile_access(profile, ext_id)
            payload = app.extensions.details(profile, ext_id, item_id, refresh=refresh)
        except Exception as exc:
            _handle_ext_error(h, exc)
            return

        payload["meta_pending"] = _enrich_extension_details(app, payload)
        payload["online_metadata"] = getattr(app, "metadata", None) is not None
        hosts, img_headers = app.extensions.artwork_policy(rec)
        payload["anime"] = _rewrite_anime_images(
            app, payload["anime"], allowed_hosts=hosts, headers=img_headers, ext_id=ext_id,
        )
        if meta_only:
            anime = payload["anime"]
            h.send_json({
                "meta_only": True,
                "meta_pending": bool(payload.get("meta_pending")),
                "online_metadata": bool(payload.get("online_metadata")),
                "cached_at": payload.get("cached_at") or 0,
                "refreshing": bool(payload.get("refreshing")),
                "episodes_enriched": any(bool(ep.get("description")) for ep in payload.get("episodes") or []),
                "anime": {
                    k: anime.get(k)
                    for k in ("rating", "year", "status", "genres", "description", "banner_url", "meta_source", "mal_id")
                    if anime.get(k) not in (None, "", [])
                },
            })
            return
        for ep in payload["episodes"]:
            if ep.get("thumbnail_url", "").startswith(("http://", "https://")):
                ep["thumbnail_url"] = _tokenize_artwork(
                    app, ep["thumbnail_url"], allowed_hosts=hosts, headers=img_headers, ext_id=ext_id,
                )
        h.send_json(payload)

    @staticmethod
    def global_search(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        q = str(query.get("q", [""])[0] or "").strip()
        if not q:
            h.send_json({"results": []})
            return
        app = h.app
        groups = app.extensions.global_search(profile, q)
        saved_keys = _saved_library_keys(app, profile)
        for grp in groups:
            rec = app.progress.get_installed_extension(grp["ext_id"]) or {}
            hosts, img_headers = app.extensions.artwork_policy(rec)
            item_keys = [item.get("item_key", "") for item in grp["items"]]
            ep_counts = app.progress.list_ext_episode_counts(item_keys)
            watched_counts = app.progress.list_ext_watched_counts(profile, item_keys)
            rewritten = []
            for item in grp["items"]:
                entry = _rewrite_anime_images(app, item, allowed_hosts=hosts, headers=img_headers, ext_id=grp["ext_id"])
                ikey = entry.get("item_key", "")
                total = ep_counts.get(ikey, 0)
                watched = watched_counts.get(ikey, 0)
                entry["total_episodes"] = total
                entry["watched_count"] = min(watched, total) if total > 0 else watched
                entry["in_library"] = ikey in saved_keys
                rewritten.append(entry)
            grp["items"] = rewritten
        h.send_json({"results": groups})

    @staticmethod
    def library_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        ext_id = str(query.get("ext", [""])[0] or "").strip() or None
        app = h.app
        if not getattr(app.config, "extensions_enabled", True):
            h.send_json({"items": [], "recent": []})
            return
        allowed = app.progress.list_profile_extension_ids(profile)
        records: dict[str, dict] = {}
        policies: dict[str, tuple] = {}

        def record_for(eid: str) -> dict | None:
            if eid not in records:
                rec = app.progress.get_installed_extension(eid)
                records[eid] = rec if rec and rec.get("enabled") and eid in allowed else None
            return records[eid]

        def art(eid: str, raw_url: str) -> str:
            if not str(raw_url or "").startswith(("http://", "https://")):
                return ""
            if eid not in policies:
                policies[eid] = app.extensions.artwork_policy(record_for(eid))
            hosts, img_headers = policies[eid]
            return _tokenize_artwork(app, raw_url, allowed_hosts=hosts, headers=img_headers, ext_id=eid)

        raw_rows = []
        item_keys: list[str] = []
        posters_by_key: dict[str, str] = {}
        for row in app.progress.list_ext_library(profile, ext_id=ext_id):
            rec = record_for(row["ext_id"])
            if rec is None:
                continue
            poster = row.get("poster_url", "")
            if not poster.startswith(("http://", "https://")):
                # Older saves kept an expired proxy token; reuse the poster indexed with episodes.
                indexed = app.progress.list_ext_episode_index_for_item(row["ext_id"], row["item_id"])
                poster = next((ep["poster_url"] for ep in indexed if ep.get("poster_url")), "")
            ikey = ext_item_key(row["ext_id"], row["item_id"])
            row["poster_url"] = art(row["ext_id"], poster)
            row["ext_name"] = rec.get("name") or row["ext_id"]
            row["item_key"] = ikey
            raw_rows.append(row)
            item_keys.append(ikey)
            if poster:
                posters_by_key[ikey] = poster

        # One resume entry per show, newest first; when the latest episode is finished,
        # advance to the next unwatched episode so the show stays in Continue watching.
        # Deduplicate by canonical item_id (not just raw ext_item_key) and video_id so
        # legacy progress rows written under an older key (e.g. "path#id") never duplicate.
        recent_raw = []
        seen_items: set[str] = set()
        seen_videos: set[str] = set()
        for r in app.progress.list_recent_ext_progress(profile, limit=60):
            key = r["ext_item_key"]
            parts = key.split(":", 2)
            if len(parts) < 3 or record_for(parts[1]) is None:
                continue
            eid = parts[1]
            idx = app.progress.get_ext_episode_index(r["video_id"]) or {}
            item_id = idx.get("item_id", "")
            canon_key = ext_item_key(eid, item_id) if item_id else key
            if key in seen_items or canon_key in seen_items:
                continue
            seen_items.add(key)
            seen_items.add(canon_key)
            if r["finished"]:
                episodes = app.progress.list_ext_episodes_by_item_key(canon_key)
                if not episodes and item_id:
                    episodes = app.progress.list_ext_episode_index_for_item(eid, item_id)
                cur_pos = next((i for i, ep in enumerate(episodes) if ep["video_id"] == r["video_id"]), -1)
                if cur_pos < 0 or cur_pos + 1 >= len(episodes):
                    continue
                prog_map = dict(app.progress.list_ext_progress_for_item(profile, key))
                if canon_key != key:
                    prog_map.update(app.progress.list_ext_progress_for_item(profile, canon_key))
                next_ep = next(
                    (
                        ep for ep in episodes[cur_pos + 1:]
                        if not (prog_map.get(ep["video_id"]) or {}).get("finished")
                    ),
                    None,
                )
                if next_ep is None or next_ep["video_id"] in seen_videos:
                    continue
                next_prog = prog_map.get(next_ep["video_id"]) or {}
                raw_poster = posters_by_key.get(canon_key) or posters_by_key.get(key) or next_ep.get("poster_url", "") or idx.get("poster_url", "")
                entry = {
                    "profile_id": r["profile_id"],
                    "ext_item_key": canon_key,
                    "episode_id": next_ep["episode_id"],
                    "video_id": next_ep["video_id"],
                    "title": next_ep["title"] or (f"Episode {next_ep['episode']}" if next_ep.get("episode") else "Episode"),
                    "series_title": next_ep["series_title"] or r["series_title"],
                    "season": next_ep["season"],
                    "episode": next_ep["episode"],
                    "position": float(next_prog.get("position") or 0.0),
                    "duration": float(next_prog.get("duration") or next_ep.get("duration") or 0.0),
                    "finished": False,
                    "is_next_up": True,
                    "updated_at": r["updated_at"],
                    "ext_id": eid,
                    "item_id": next_ep.get("item_id", item_id),
                    "poster_url": art(eid, raw_poster),
                }
            else:
                if r["video_id"] in seen_videos:
                    continue
                raw_poster = posters_by_key.get(canon_key) or posters_by_key.get(key) or idx.get("poster_url", "")
                entry = dict(r)
                entry["ext_item_key"] = canon_key
                entry["is_next_up"] = False
                entry["ext_id"] = eid
                entry["item_id"] = item_id
                entry["poster_url"] = art(eid, raw_poster)
            seen_videos.add(entry["video_id"])
            recent_raw.append(entry)
            item_keys.append(canon_key)
            if len(recent_raw) >= 12:
                break

        ep_counts = app.progress.list_ext_episode_counts(item_keys)
        watched_counts = app.progress.list_ext_watched_counts(profile, item_keys)
        for row in raw_rows:
            ikey = row["item_key"]
            total = ep_counts.get(ikey, 0)
            watched = watched_counts.get(ikey, 0)
            row["total_episodes"] = total
            row["watched_count"] = min(watched, total) if total > 0 else watched
        for entry in recent_raw:
            ikey = entry["ext_item_key"]
            total = ep_counts.get(ikey, 0)
            watched = watched_counts.get(ikey, 0)
            entry["total_episodes"] = total
            entry["watched_count"] = min(watched, total) if total > 0 else watched
        h.send_json({"items": raw_rows, "recent": recent_raw})

    @staticmethod
    def library_post(h, query):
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
        ext_id = str(body.get("ext_id") or "").strip()
        item_id = str(body.get("item_id") or "").strip()
        if not ext_id or not item_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "ext_id and item_id are required")
            return
        action = str(body.get("action") or "add").strip().lower()
        if action == "remove":
            removed = h.app.progress.remove_ext_library(profile, ext_id, item_id)
            h.send_json({"ok": True, "in_library": False, "removed": removed})
            return

        try:
            h.app.extensions.require_profile_access(profile, ext_id)
        except Exception as exc:
            _handle_ext_error(h, exc)
            return

        title_saved = str(body.get("title") or item_id)
        media_type_saved = str(body.get("media_type") or "anime")
        saved = h.app.progress.upsert_ext_library(
            profile,
            ext_id,
            item_id,
            title=title_saved,
            poster_url=_original_artwork_url(h.app, body.get("poster_url")),
            media_type=media_type_saved,
            status=str(body.get("status") or "watching"),
            category=str(body.get("category") or ""),
        )
        # Warm AniList/TVmaze cache right when adding so the first detail open feels instant.
        enricher = getattr(h.app, "enricher", None)
        providers = getattr(h.app, "metadata", None)
        if enricher is not None and providers is not None and title_saved.strip():
            is_anime = media_type_saved.strip().lower() == "anime"
            if not providers.has_looked_up(title_saved, anime=is_anime):
                enricher.enqueue_series(title_saved, anime=is_anime, download_artwork=False)
        h.send_json({"ok": True, "in_library": True, "item": saved})

    @staticmethod
    def migrate(h, query):
        """Aniyomi-style migration from one extension item/source to another."""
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
        old_ext_id = str(body.get("old_ext_id") or "").strip()
        old_item_id = str(body.get("old_item_id") or "").strip()
        new_ext_id = str(body.get("new_ext_id") or "").strip()
        new_item_id = str(body.get("new_item_id") or "").strip()
        if not old_ext_id or not old_item_id or not new_ext_id or not new_item_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "old_ext_id, old_item_id, new_ext_id, and new_item_id are required")
            return
        if old_ext_id == new_ext_id and old_item_id == new_item_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Source and destination entries are identical")
            return

        app = h.app
        try:
            app.extensions.require_profile_access(profile, new_ext_id)
            target = app.extensions.details(profile, new_ext_id, new_item_id, refresh=True)
        except Exception as exc:
            _handle_ext_error(h, exc)
            return

        anime = target.get("anime") or {}
        result = app.progress.migrate_ext_item(
            profile,
            old_ext_id=old_ext_id,
            old_item_id=old_item_id,
            old_item_key=ext_item_key(old_ext_id, old_item_id),
            new_ext_id=new_ext_id,
            new_item_id=new_item_id,
            new_item_key=target["item_key"],
            new_title=str(anime.get("title") or new_item_id),
            new_poster_url=_original_artwork_url(app, anime.get("poster_url")),
            new_media_type=str(anime.get("media_type") or "anime"),
            new_episodes=target.get("episodes") or [],
        )
        h.send_json(result)

    @staticmethod
    def stream_preferences_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        ext_id = str(query.get("ext", [""])[0] or "").strip()
        if not ext_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Missing 'ext' parameter")
            return
        try:
            h.app.extensions.require_profile_access(profile, ext_id)
        except Exception as exc:
            _handle_ext_error(h, exc)
            return
        prefs = h.app.progress.get_ext_stream_preferences(profile, ext_id)
        defaults = h.app.extensions.get_playback_defaults(ext_id) if hasattr(h.app.extensions, "get_playback_defaults") else {
            "server_id": "", "audio_type": "", "quality": "", "direct_play": "auto",
        }
        has_saved = any(bool(prefs.get(k)) for k in ("server_id", "audio_type", "quality", "direct_play"))
        h.send_json({
            "ext_id": ext_id,
            "preferences": prefs,
            "defaults": defaults,
            "has_saved_prefs": has_saved,
        })

    @staticmethod
    def stream_preferences_post(h, query):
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
        ext_id = str(body.get("ext_id") or "").strip()
        if not ext_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "ext_id is required")
            return
        try:
            h.app.extensions.require_profile_access(profile, ext_id)
        except Exception as exc:
            _handle_ext_error(h, exc)
            return
        if body.get("reset"):
            if hasattr(h.app.progress, "delete_ext_stream_preferences"):
                h.app.progress.delete_ext_stream_preferences(profile, ext_id)
            defaults = h.app.extensions.get_playback_defaults(ext_id) if hasattr(h.app.extensions, "get_playback_defaults") else {
                "server_id": "", "audio_type": "", "quality": "", "direct_play": "auto",
            }
            h.send_json({
                "ok": True,
                "preferences": {"server_id": "", "audio_type": "", "quality": "", "direct_play": ""},
                "defaults": defaults,
                "has_saved_prefs": False,
            })
            return
        current = h.app.progress.get_ext_stream_preferences(profile, ext_id)
        values = {}
        for key in ("server_id", "audio_type", "quality", "direct_play"):
            if key in body:
                raw = body.get(key)
                value = str(raw if raw is not None else "").strip()
            else:
                value = str(current.get(key) or "")
            if len(value) > 160:
                h.send_api_error(HTTPStatus.BAD_REQUEST, f"{key} is too long")
                return
            if key == "audio_type":
                value = value.lower()
                if value not in ("", "sub", "dub", "raw"):
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "audio_type must be sub, dub, raw, or blank")
                    return
            if key == "direct_play":
                value = value.lower()
                if value not in ("", "auto", "proxy", "direct"):
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "direct_play must be auto, proxy, direct, or blank")
                    return
            values[key] = value
        saved = h.app.progress.set_ext_stream_preferences(profile, ext_id, **values)
        defaults = h.app.extensions.get_playback_defaults(ext_id) if hasattr(h.app.extensions, "get_playback_defaults") else {
            "server_id": "", "audio_type": "", "quality": "", "direct_play": "auto",
        }
        h.send_json({
            "ok": True,
            "preferences": saved,
            "defaults": defaults,
            "has_saved_prefs": any(bool(saved.get(k)) for k in ("server_id", "audio_type", "quality", "direct_play")),
        })

    @staticmethod
    def proxy_stream(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        tok = str(query.get("tok", [""])[0] or "").strip()
        entry = h.app.extensions.get_media_token(tok)
        if entry is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Expired or invalid stream token")
            return
        if not _check_media_token_access(h, viewer, entry):
            return
        ext_proxy.proxy_stream(
            h,
            h.headers,
            entry.url,
            entry.headers,
            entry.allowed_hosts,
            opener=h.app.extensions._remote_opener,
        )

    @staticmethod
    def proxy_hls(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        tok = str(query.get("tok", [""])[0] or "").strip()
        entry = h.app.extensions.get_media_token(tok)
        if entry is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Expired or invalid HLS token")
            return
        if not _check_media_token_access(h, viewer, entry):
            return
        ext_proxy.proxy_hls_playlist(
            h,
            h.app.extensions,
            entry.url,
            entry.headers,
            entry.allowed_hosts,
            ext_id=entry.ext_id,
            opener=h.app.extensions._remote_opener,
        )

    @staticmethod
    def proxy_hls_asset(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        tok = str(query.get("tok", [""])[0] or "").strip()
        entry = h.app.extensions.get_media_token(tok)
        if entry is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Expired or invalid segment token")
            return
        if not _check_media_token_access(h, viewer, entry):
            return
        ext_proxy.proxy_hls_asset(
            h,
            entry.url,
            entry.headers,
            entry.allowed_hosts,
            opener=h.app.extensions._remote_opener,
        )

    @staticmethod
    def proxy_sub(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        tok = str(query.get("tok", [""])[0] or "").strip()
        entry = h.app.extensions.get_media_token(tok)
        if entry is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Expired or invalid subtitle token")
            return
        if not _check_media_token_access(h, viewer, entry):
            return
        fmt = str(query.get("format", ["vtt"])[0] or "vtt").strip().lower()
        try:
            offset = float(query.get("offset", ["0"])[0] or 0.0)
        except ValueError:
            offset = 0.0
        ext_proxy.proxy_subtitle(
            h,
            entry.url,
            entry.headers,
            entry.allowed_hosts,
            fmt=fmt,
            offset=offset,
            opener=h.app.extensions._remote_opener,
        )

    @staticmethod
    def proxy_art(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        tok = str(query.get("tok", [""])[0] or "").strip()
        entry = h.app.extensions.get_media_token(tok)
        if entry is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Expired or invalid artwork token")
            return
        if not _check_media_token_access(h, viewer, entry):
            return
        ext_proxy.proxy_artwork(
            h,
            h.app.config.cache_dir,
            entry.url,
            entry.headers,
            entry.allowed_hosts,
            opener=h.app.extensions._remote_opener,
        )
