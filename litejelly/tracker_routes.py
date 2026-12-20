"""Watch-progress tracker HTTP handlers (AniList, MyAnimeList, Trakt.tv)."""

from __future__ import annotations

import html as html_mod
import json
import secrets
import time
from http import HTTPStatus
from types import SimpleNamespace

from .library import episode_order
from .qr import qr_svg
from .tracker_sync import (
    applicable_providers,
    classify_media_kind,
    item_key_for_video,
    resolve_tracker_app,
)
from . import tracker_sheet
from .ext_routes import _original_artwork_url, _tokenize_artwork
from .trackers import (
    AniListClient,
    MalClient,
    TRACKER_PROVIDERS,
    TrackerError,
    TraktClient,
)


def _tracker_capabilities(app, profile_id: int = 0) -> dict:
    cfg = app.config
    store = getattr(app, "progress", None)
    ani_cid, ani_csec, ani_custom = resolve_tracker_app(store, cfg, profile_id, "anilist")
    mal_cid, _mal_csec, mal_custom = resolve_tracker_app(store, cfg, profile_id, "mal")
    trakt_cid, trakt_csec, trakt_custom = resolve_tracker_app(store, cfg, profile_id, "trakt")
    return {
        "anilist": {
            "oauth": bool(ani_cid and ani_csec),
            "pin": bool(ani_cid),
            "pin_url": AniListClient.build_implicit_auth_url(ani_cid) if ani_cid else "",
            "manual": True,
            "has_custom_app": ani_custom,
            "custom_client_id": ani_cid if ani_custom else "",
            "has_custom_secret": bool(ani_csec) if ani_custom else False,
            "has_server_default": bool(getattr(cfg, "anilist_client_id", "")),
        },
        "mal": {
            "oauth": bool(mal_cid),
            "has_custom_app": mal_custom,
            "custom_client_id": mal_cid if mal_custom else "",
            "has_server_default": bool(getattr(cfg, "mal_client_id", "")),
        },
        "trakt": {
            "device": bool(trakt_cid and trakt_csec),
            "has_custom_app": trakt_custom,
            "custom_client_id": trakt_cid if trakt_custom else "",
            "has_custom_secret": bool(trakt_csec) if trakt_custom else False,
            "has_server_default": bool(getattr(cfg, "trakt_client_id", "") and getattr(cfg, "trakt_client_secret", "")),
        },
    }


# Cover art comes from the trackers' CDNs; the page CSP only allows same-origin
# images, so covers go through the bounded, cached image proxy.
TRACKER_IMAGE_HOSTS = ("s4.anilist.co", "img.anili.st", "cdn.myanimelist.net", "api-cdn.myanimelist.net")


def _proxied_cover(app, url: str) -> str:
    return _tokenize_artwork(app, url, allowed_hosts=TRACKER_IMAGE_HOSTS) if url else ""


def _proxy_sheet_images(app, payload: dict) -> dict:
    for row in payload.get("rows") or []:
        for part in (row.get("entry"), row.get("link")):
            if part and part.get("poster_url"):
                part["poster_url"] = _proxied_cover(app, part["poster_url"])
    return payload


def _request_origin(h) -> str:
    host = (h.headers.get("Host") or "").strip()
    if not host:
        host = f"127.0.0.1:{getattr(h.app.config, 'port', 8000)}"
    proto = (h.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "http"
    return f"{proto}://{host}"


def _resolve_item_videos(app, viewer, item_id: str) -> tuple[str, list]:
    vid = app.library.get(item_id)
    if vid is not None:
        if not app.user_allows_video(viewer, vid):
            return "", []
        return item_key_for_video(vid), [vid]
    eps = [v for v in app.library.videos if v.series_id == item_id and app.user_allows_video(viewer, v)]
    if eps:
        eps.sort(key=episode_order)
        return item_id, eps
    if item_id.startswith("ext:") and hasattr(app, "extensions"):
        if not getattr(app.config, "extensions_enabled", True):
            return "", []
        profile_id = int(viewer["profile_id"]) if viewer else app.progress.default_profile()
        rows = app.progress.list_ext_episodes_by_item_key(item_id)
        if not rows:
            single = app.progress.get_ext_episode_index(item_id)
            if single:
                rows = app.progress.list_ext_episode_index_for_item(single["ext_id"], single["item_id"])
        if rows:
            ext_id = rows[0]["ext_id"]
            if not app.progress.user_can_access_extension(profile_id, ext_id):
                return "", []
            proxy_list = [
                SimpleNamespace(
                    id=row["video_id"],
                    series_id=row.get("item_key") or item_id,
                    series_title=row.get("series_title") or "",
                    title=row.get("title") or row.get("series_title") or "Episode",
                    category="anime",
                    season=row.get("season") or 1,
                    episode=row.get("episode") or 1,
                    mal_id=None,
                    year=None,
                    meta={},
                )
                for row in rows
            ]
            return proxy_list[0].series_id, proxy_list
    return "", []


def _send_popup_result(h, success: bool, title: str, message: str, provider_name: str = "") -> None:
    safe_title = html_mod.escape(title)
    safe_msg = html_mod.escape(message)
    payload_attr = html_mod.escape(
        json.dumps({
            "type": "litejelly-tracker-auth",
            "ok": success,
            "provider": provider_name,
            "message": message,
        }),
        quote=True,
    )
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{safe_title}</title>"
        "<style>body{font-family:system-ui,sans-serif;background:#07090e;color:#f8fafc;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;text-align:center}"
        ".box{max-width:420px;padding:28px;border-radius:16px;background:#111827;border:1px solid #1e293b}</style>"
        f"</head><body><div id='tracker-auth-result' class='box' data-payload='{payload_attr}'>"
        f"<h2>{safe_title}</h2><p>{safe_msg}</p>"
        "</div><script src='/static/tracker-popup.js'></script></body></html>"
    ).encode("utf-8")
    h.send_bytes(doc, "text/html; charset=utf-8")


class TrackerRoutes:
    """Tracker connection, search, matching, and manual sync endpoints."""

    @staticmethod
    def trackers_list(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        h.send_json({
            "accounts": h.app.progress.list_tracker_accounts(profile, include_secrets=False),
            "app_configs": h.app.progress.list_tracker_app_configs(profile, include_secrets=False),
            "capabilities": _tracker_capabilities(h.app, profile),
            "scrobble_percent": int(getattr(h.app.config, "tracker_scrobble_percent", 85)),
            "queue_count": h.app.progress.count_tracker_queue(profile),
        })

    @staticmethod
    def trackers_connect(h, query):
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
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        action = str(body.get("action") or "token").strip().lower()
        cfg = h.app.config

        if action == "toggle":
            existing = h.app.progress.get_tracker_account(profile, provider, include_secrets=True)
            if not existing or not existing.get("access_token"):
                h.send_api_error(HTTPStatus.BAD_REQUEST, "Tracker account is not connected")
                return
            saved = h.app.progress.upsert_tracker_account(
                profile,
                provider,
                external_user_id=existing["external_user_id"],
                external_username=existing["external_username"],
                access_token=existing["access_token"],
                refresh_token=existing["refresh_token"],
                expires_at=existing["expires_at"],
                meta=existing.get("meta") or {},
                enabled=bool(body.get("enabled", True)),
            )
            h.send_json({"ok": True, "account": saved})
            return

        if action == "save_app":
            if bool(body.get("clear")):
                removed = h.app.progress.delete_tracker_app_config(profile, provider)
                h.send_json({
                    "ok": True,
                    "removed": removed,
                    "app_config": None,
                    "capabilities": _tracker_capabilities(h.app, profile),
                })
                return
            cid = str(body.get("client_id") or "").strip()
            csec = str(body.get("client_secret") or "").strip()
            if cid and len(cid) > 256 or len(csec) > 512:
                h.send_api_error(HTTPStatus.BAD_REQUEST, "Client credential is too long")
                return
            saved_app = h.app.progress.upsert_tracker_app_config(
                profile, provider, client_id=cid, client_secret=csec,
                keep_existing_secret=not bool(body.get("clear_secret")),
            )
            h.send_json({
                "ok": True,
                "app_config": saved_app,
                "capabilities": _tracker_capabilities(h.app, profile),
            })
            return

        try:
            if action == "token":
                if provider != "anilist":
                    h.send_api_error(HTTPStatus.BAD_REQUEST, f"{provider} requires OAuth sign-in")
                    return
                token = str(body.get("token") or "").strip()
                if not token:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Access token is required")
                    return
                info = AniListClient.verify_token(token)
                saved = h.app.progress.upsert_tracker_account(
                    profile,
                    "anilist",
                    external_user_id=info["external_user_id"],
                    external_username=info["external_username"],
                    access_token=token,
                    enabled=True,
                )
                h.send_json({"ok": True, "account": saved})
                return

            if action == "oauth":
                redirect_uri = f"{_request_origin(h)}/api/trackers/callback?provider={provider}"
                oauth_state = secrets.token_urlsafe(24)
                verifier = ""
                cid, csec, _is_custom = resolve_tracker_app(h.app.progress, cfg, profile, provider)
                if provider == "anilist":
                    if not cid or not csec:
                        h.send_api_error(HTTPStatus.BAD_REQUEST, "AniList Client ID & Secret are not configured for this user or in Admin")
                        return
                    auth_url = AniListClient.build_auth_url(cid, redirect_uri, oauth_state)
                elif provider == "mal":
                    if not cid:
                        h.send_api_error(HTTPStatus.BAD_REQUEST, "MyAnimeList Client ID is not configured for this user or in Admin")
                        return
                    verifier = MalClient.create_pkce_verifier()
                    auth_url = MalClient.build_auth_url(cid, redirect_uri, verifier, oauth_state)
                else:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Use device flow for Trakt")
                    return

                now = time.time()
                with h.app._tracker_lock:
                    h.app._tracker_oauth = {
                        k: v for k, v in h.app._tracker_oauth.items() if v["expires_at"] > now
                    }
                    h.app._tracker_oauth[oauth_state] = {
                        "provider": provider,
                        "profile_id": profile,
                        "client_id": cid,
                        "client_secret": csec,
                        "verifier": verifier,
                        "redirect_uri": redirect_uri,
                        "expires_at": now + 900,
                    }
                h.send_json({"ok": True, "auth_url": auth_url, "redirect_uri": redirect_uri})
                return

            if action == "start_device":
                if provider != "trakt":
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Device code flow is for Trakt")
                    return
                trakt_cid, trakt_csec, _is_custom = resolve_tracker_app(h.app.progress, cfg, profile, "trakt")
                if not trakt_cid or not trakt_csec:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Trakt Client ID & Secret are not configured for this user or in Admin")
                    return
                started = TraktClient.start_device_code(trakt_cid)
                code = started["device_code"]
                now = time.time()
                with h.app._tracker_lock:
                    h.app._tracker_devices = {
                        k: v for k, v in h.app._tracker_devices.items() if v["expires_at"] > now
                    }
                    h.app._tracker_devices[code] = {
                        "profile_id": profile,
                        "client_id": trakt_cid,
                        "client_secret": trakt_csec,
                        "expires_at": now + started["expires_in"],
                    }
                h.send_json({
                    "ok": True,
                    "device_code": code,
                    "user_code": started["user_code"],
                    "verification_url": started["verification_url"],
                    "expires_in": started["expires_in"],
                    "interval": started["interval"],
                    "qr_svg": qr_svg(started["verification_url"]),
                })
                return
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))
            return

        h.send_api_error(HTTPStatus.BAD_REQUEST, "Unsupported tracker action")

    @staticmethod
    def trackers_poll(h, query):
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
        provider = str(body.get("provider") or "trakt").strip().lower()
        device_code = str(body.get("device_code") or "").strip()
        if provider != "trakt" or not device_code:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Trakt device_code is required")
            return
        now = time.time()
        with h.app._tracker_lock:
            pending = h.app._tracker_devices.get(device_code)
            if not pending or pending["expires_at"] <= now or pending["profile_id"] != profile:
                h.app._tracker_devices.pop(device_code, None)
                h.send_json({"ok": True, "status": "expired"})
                return
        cfg = h.app.config
        trakt_cid = pending.get("client_id") or ""
        trakt_csec = pending.get("client_secret") or ""
        if not trakt_cid or not trakt_csec:
            trakt_cid, trakt_csec, _ = resolve_tracker_app(h.app.progress, cfg, profile, "trakt")
        try:
            res = TraktClient.poll_device_token(
                trakt_cid,
                trakt_csec,
                device_code,
            )
            if res["status"] != "authorized":
                if res["status"] == "expired":
                    with h.app._tracker_lock:
                        h.app._tracker_devices.pop(device_code, None)
                h.send_json({"ok": True, "status": res["status"]})
                return
            user_info = TraktClient.verify_token(trakt_cid, res["access_token"])
            saved = h.app.progress.upsert_tracker_account(
                profile,
                "trakt",
                external_user_id=user_info["external_user_id"],
                external_username=user_info["external_username"],
                access_token=res["access_token"],
                refresh_token=res.get("refresh_token") or "",
                expires_at=res.get("expires_at") or 0.0,
                enabled=True,
            )
            with h.app._tracker_lock:
                h.app._tracker_devices.pop(device_code, None)
            h.send_json({"ok": True, "status": "authorized", "account": saved})
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))

    @staticmethod
    def trackers_callback(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        state_val = query.get("state", [""])[0]
        code_val = query.get("code", [""])[0]
        err_val = query.get("error", [""])[0]
        now = time.time()
        with h.app._tracker_lock:
            pending = h.app._tracker_oauth.pop(state_val, None) if state_val else None

        if err_val:
            _send_popup_result(h, False, "Authorization declined", err_val)
            return
        if not pending or pending["expires_at"] <= now or not code_val:
            _send_popup_result(h, False, "Authorization expired", "Session state expired or code missing. Please retry.")
            return
        if viewer is not None and int(viewer["profile_id"]) != int(pending["profile_id"]):
            _send_popup_result(h, False, "Account mismatch", "Signed-in account does not match the authorization request.")
            return

        provider = pending["provider"]
        cfg = h.app.config
        cid = pending.get("client_id") or ""
        csec = pending.get("client_secret") or ""
        if not cid:
            cid, csec, _ = resolve_tracker_app(h.app.progress, cfg, pending["profile_id"], provider)
        try:
            if provider == "anilist":
                tok = AniListClient.exchange_code(
                    cid,
                    csec,
                    code_val,
                    pending["redirect_uri"],
                )
                user = AniListClient.verify_token(tok["access_token"])
            elif provider == "mal":
                tok = MalClient.exchange_code(
                    cid,
                    code_val,
                    pending["verifier"],
                    pending["redirect_uri"],
                )
                user = MalClient.verify_token(tok["access_token"])
            else:
                _send_popup_result(h, False, "Unsupported provider", provider)
                return
            h.app.progress.upsert_tracker_account(
                pending["profile_id"],
                provider,
                external_user_id=user["external_user_id"],
                external_username=user["external_username"],
                access_token=tok["access_token"],
                refresh_token=tok.get("refresh_token") or "",
                expires_at=tok.get("expires_at") or 0.0,
                enabled=True,
            )
            _send_popup_result(h, True, "Connected", f"Signed in as {user['external_username']}.", provider)
        except TrackerError as exc:
            _send_popup_result(h, False, "Connection failed", str(exc), provider)

    @staticmethod
    def trackers_disconnect(h, query):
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
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        removed = h.app.progress.delete_tracker_account(profile, provider)
        h.send_json({"ok": True, "removed": removed})

    @staticmethod
    def trackers_search(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        provider = str(query.get("provider", [""])[0] or "").strip().lower()
        search_q = str(query.get("q", [""])[0] or "").strip()
        kind = str(query.get("kind", ["movie"])[0] or "movie").strip().lower()
        imdb_id = str(query.get("imdb_id", [""])[0] or "").strip()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        if not search_q and not imdb_id:
            h.send_json({"results": []})
            return
        cfg = h.app.config
        account = h.app.progress.get_tracker_account(profile, provider, include_secrets=True) or {}
        cid, _csec, _ = resolve_tracker_app(h.app.progress, cfg, profile, provider)
        try:
            if provider == "anilist":
                results = AniListClient.search(search_q)
            elif provider == "mal":
                results = MalClient.search(
                    search_q,
                    access_token=account.get("access_token") or "",
                    client_id=cid,
                )
            else:
                results = TraktClient.search(
                    cid,
                    search_q,
                    kind=kind,
                    imdb_id=imdb_id,
                )
            for result in results:
                result["poster_url"] = _proxied_cover(h.app, result.get("poster_url") or "")
            h.send_json({"results": results})
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))

    @staticmethod
    def trackers_item(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        item_id = str(query.get("id", [""])[0] or "").strip()
        item_key, vids = _resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        first = vids[0]
        kind = classify_media_kind(first)
        mappings = h.app.progress.list_tracker_links(profile, item_key)
        synced = h.app.progress.list_tracker_synced_for_videos(profile, [v.id for v in vids])
        h.send_json({
            "item_key": item_key,
            "media_kind": kind,
            "providers": list(applicable_providers(kind)),
            "mappings": mappings,
            "synced": synced,
        })

    @staticmethod
    def trackers_match(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        item_id = str(body.get("id") or "").strip()
        item_key, vids = _resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        profile = h.resolve_profile(body.get("profile"), viewer=viewer)
        if profile is None:
            return
        ext_id = str(body.get("external_id") or "").strip()
        if not ext_id:
            removed = h.app.progress.delete_tracker_link(profile, item_key, provider)
            h.send_json({"ok": True, "removed": removed})
            return
        year_val = body.get("year")
        try:
            year = int(year_val) if year_val not in (None, "") else None
        except (TypeError, ValueError):
            year = None
        saved = h.app.progress.set_tracker_link(
            profile,
            item_key,
            provider,
            ext_id,
            media_type=classify_media_kind(vids[0]),
            title=str(body.get("title") or ""),
            year=year,
        )
        h.send_json({"ok": True, "mapping": saved})

    @staticmethod
    def trackers_sync(h, query):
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
        item_id = str(body.get("id") or "").strip()
        _item_key, vids = _resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider and provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        providers = (provider,) if provider else None
        target_video = vids[-1] if len(vids) > 1 and body.get("episode_id") is None else vids[0]
        ep_id = str(body.get("episode_id") or "").strip()
        if ep_id:
            match = next((v for v in vids if v.id == ep_id), None)
            if match is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Episode not found")
                return
            target_video = match
        elif len(vids) > 1:
            prog = h.app.progress.all(profile)
            watched = [v for v in vids if (prog.get(v.id) or {}).get("finished")]
            target_video = watched[-1] if watched else vids[0]

        queued = h.app.trackers.record_progress(
            profile, target_video, 1, 1, finished=True, manual=True, providers=providers,
        )
        h.send_json({
            "ok": True,
            "queued": queued,
            "queue_count": h.app.progress.count_tracker_queue(profile),
        })

    # --- Tracker sheet (per viewer, Aniyomi-style) --------------------------
    @staticmethod
    def _parse_season(raw) -> int | None:
        if raw in (None, "", "all"):
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None

    @staticmethod
    def _sheet_item(h, item_id: str, viewer, profile: int, season: int | None = None):
        item_key, vids = _resolve_item_videos(h.app, viewer, str(item_id or "").strip())
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return None
        return tracker_sheet.SheetItem(h.app, profile, item_key, vids, season=season)

    @staticmethod
    def _sheet_error(h, exc: TrackerError) -> None:
        status = HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST
        if exc.auth_failed:
            status = HTTPStatus.UNAUTHORIZED
        h.send_api_error(status, str(exc))

    @staticmethod
    def trackers_sheet(h, query):
        """Connected trackers for a title with live entries; reconciles forward-only."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        season = TrackerRoutes._parse_season(query.get("season", [""])[0])
        item = TrackerRoutes._sheet_item(h, query.get("id", [""])[0], viewer, profile, season=season)
        if item is None:
            return
        auto = query.get("auto", [""])[0] in ("1", "true")
        h.send_json(_proxy_sheet_images(h.app, tracker_sheet.sheet_payload(h.app, item, auto=auto)))

    @staticmethod
    def _write_target(h):
        """Common checks for sheet writes: returns (item, provider, body) or Nones."""
        if h.cross_site_write():
            return None, "", None
        ok, viewer = h.require_viewer()
        if not ok:
            return None, "", None
        body = h.read_json_body()
        if body is None:
            return None, "", None
        profile = h.resolve_profile(body.get("profile"), viewer=viewer)
        if profile is None:
            return None, "", None
        season = TrackerRoutes._parse_season(body.get("season"))
        item = TrackerRoutes._sheet_item(h, body.get("id"), viewer, profile, season=season)
        if item is None:
            return None, "", None
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in tracker_sheet.connected_providers(h.app, profile, item.kind):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Connect this tracker in User settings first")
            return None, "", None
        return item, provider, body

    @staticmethod
    def trackers_bind(h, query):
        item, provider, body = TrackerRoutes._write_target(h)
        if item is None:
            return
        ext_id = str(body.get("external_id") or "").strip()
        if not ext_id or len(ext_id) > 64:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Choose a title to track")
            return
        fields = tracker_sheet.proxy_link_fields(
            dict(body, poster_url=_original_artwork_url(h.app, body.get("poster_url"))))
        h.app.progress.set_tracker_link(
            item.profile, item.link_key_for(provider), provider, ext_id,
            media_type=item.kind, **fields,
        )
        h.send_json(_proxy_sheet_images(h.app, tracker_sheet.sheet_payload(h.app, item)))

    @staticmethod
    def trackers_entry(h, query):
        """Edit the viewer's entry: status, score, dates, or progress (applied everywhere)."""
        item, provider, body = TrackerRoutes._write_target(h)
        if item is None:
            return
        connected = tracker_sheet.connected_providers(h.app, item.profile, item.kind)
        links = item.links_for(connected)
        link = links.get(provider)
        if link is None:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Link this title first")
            return
        try:
            if any(k in body for k in ("status", "score", "started", "completed")):
                tracker_sheet.save_fields(h.app, item, provider, link, body)
            if body.get("progress") not in (None, ""):
                try:
                    progress = int(body["progress"])
                except (TypeError, ValueError):
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Progress must be a whole number")
                    return
                tracker_sheet.set_progress_everywhere(h.app, item, links, progress)
        except TrackerError as exc:
            TrackerRoutes._sheet_error(h, exc)
            return
        h.send_json(_proxy_sheet_images(h.app, tracker_sheet.sheet_payload(h.app, item)))

    @staticmethod
    def trackers_unbind(h, query):
        item, provider, body = TrackerRoutes._write_target(h)
        if item is None:
            return
        link_key = item.link_key_for(provider)
        link = h.app.progress.get_tracker_link(item.profile, link_key, provider)
        removed_remote = False
        if link and body.get("delete_remote"):
            try:
                removed_remote = tracker_sheet.delete_remote(h.app, item, provider, link)
            except TrackerError as exc:
                TrackerRoutes._sheet_error(h, exc)
                return
        h.app.progress.delete_tracker_link(item.profile, link_key, provider)
        payload = _proxy_sheet_images(h.app, tracker_sheet.sheet_payload(h.app, item))
        payload["removed_remote"] = removed_remote
        h.send_json(payload)
