"""Watch-progress tracker clients for AniList, MyAnimeList, and Trakt.tv."""

from __future__ import annotations

import json
import logging
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from .net import open_remote

log = logging.getLogger("litejelly.trackers")

TRACKER_PROVIDERS = ("anilist", "mal", "trakt")
USER_AGENT = "LiteJelly/0.2 (+https://github.com/surajb2000/LiteJelly)"
REQUEST_TIMEOUT = 15
MAX_RESPONSE_BYTES = 2 * 1024 * 1024

ANILIST_GQL_URL = "https://graphql.anilist.co"
ANILIST_AUTH_URL = "https://anilist.co/api/v2/oauth/authorize"
ANILIST_TOKEN_URL = "https://anilist.co/api/v2/oauth/token"
ANILIST_HOSTS = ("graphql.anilist.co", "anilist.co")

MAL_AUTH_URL = "https://myanimelist.net/v1/oauth2/authorize"
MAL_TOKEN_URL = "https://myanimelist.net/v1/oauth2/token"
MAL_API_ROOT = "https://api.myanimelist.net/v2"
MAL_HOSTS = ("api.myanimelist.net", "myanimelist.net")

TRAKT_API_ROOT = "https://api.trakt.tv"
TRAKT_HOSTS = ("api.trakt.tv", "trakt.tv")


class TrackerError(Exception):
    """Typed failure from a remote tracker API or local configuration."""

    def __init__(self, message: str, *, status: int = 0,
                 retryable: bool = False, auth_failed: bool = False):
        super().__init__(message)
        self.status = int(status or 0)
        self.retryable = bool(retryable)
        self.auth_failed = bool(auth_failed)


# Common list status vocabulary used by the tracker sheet across providers.
LIST_STATUSES = ("watching", "completed", "on_hold", "dropped", "planning", "rewatching")
_ANILIST_STATUS = {"CURRENT": "watching", "COMPLETED": "completed", "PAUSED": "on_hold",
                   "DROPPED": "dropped", "PLANNING": "planning", "REPEATING": "rewatching"}
_ANILIST_STATUS_OUT = {v: k for k, v in _ANILIST_STATUS.items()}
_MAL_STATUS = {"watching": "watching", "completed": "completed", "on_hold": "on_hold",
               "dropped": "dropped", "plan_to_watch": "planning"}
_MAL_STATUS_OUT = {"watching": "watching", "completed": "completed", "on_hold": "on_hold",
                   "dropped": "dropped", "planning": "plan_to_watch", "rewatching": "watching"}
# AniList scores come back in the viewer's own scale; the sheet offers that scale.
_ANILIST_SCORE_SCALE = {
    "POINT_100": (100, 1), "POINT_10_DECIMAL": (10, 0.5), "POINT_10": (10, 1),
    "POINT_5": (5, 1), "POINT_3": (3, 1),
}
_AIRING = {
    "FINISHED": "Finished", "RELEASING": "Airing", "NOT_YET_RELEASED": "Not yet aired",
    "CANCELLED": "Cancelled", "HIATUS": "On hiatus",
    "finished_airing": "Finished", "currently_airing": "Airing", "not_yet_aired": "Not yet aired",
    "ended": "Finished", "returning series": "Airing", "in production": "In production",
    "planned": "Planned", "canceled": "Cancelled", "released": "Released",
}


def _fuzzy_to_text(value) -> str:
    """AniList FuzzyDate -> 'YYYY-MM-DD' (or the known prefix)."""
    if not isinstance(value, dict) or not value.get("year"):
        return ""
    parts = [f"{int(value['year']):04d}"]
    if value.get("month"):
        parts.append(f"{int(value['month']):02d}")
        if value.get("day"):
            parts.append(f"{int(value['day']):02d}")
    return "-".join(parts)


def _text_to_fuzzy(text: str) -> dict:
    """'YYYY-MM-DD' -> AniList FuzzyDateInput; blank clears the date."""
    bits = [b for b in str(text or "").strip()[:10].split("-") if b]
    out = {"year": None, "month": None, "day": None}
    for key, bit in zip(("year", "month", "day"), bits):
        if bit.isdigit():
            out[key] = int(bit)
    return out


def clean_date(text) -> str:
    """Accept a real 'YYYY-MM-DD' date (a longer timestamp keeps its date part); else blank."""
    import datetime as _dt
    raw = str(text or "").strip()
    head = raw[:10]
    if len(raw) > 10 and raw[10] not in "T ":
        return ""
    try:
        return _dt.date.fromisoformat(head).isoformat() if len(head) == 10 else ""
    except ValueError:
        return ""


def _plain_text(text: str, limit: int = 1200) -> str:
    """Strip the light HTML AniList uses in descriptions."""
    import html as _html
    import re as _re
    cleaned = _re.sub(r"<br\s*/?>", "\n", str(text or ""), flags=_re.I)
    cleaned = _re.sub(r"<[^>]+>", "", cleaned)
    cleaned = _html.unescape(cleaned).strip()
    return cleaned[:limit]


def _request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    form_body: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = (),
    timeout: float = REQUEST_TIMEOUT,
) -> tuple[int, dict | list]:
    """Perform a bounded HTTPS JSON request through LiteJelly's pinned transport."""
    hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")

    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with open_remote(req, timeout=timeout, allowed_hosts=allowed_hosts) as resp:
            status = getattr(resp, "status", 200) or 200
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        body_bytes = b""
        try:
            body_bytes = exc.read(64 * 1024)
        except OSError:
            pass
        detail = body_bytes.decode("utf-8", "replace")[:200]
        retryable = exc.code == 429 or 500 <= exc.code < 600
        auth_failed = exc.code == 401
        raise TrackerError(
            f"Tracker HTTP {exc.code}: {detail or exc.reason}",
            status=exc.code, retryable=retryable, auth_failed=auth_failed,
        ) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise TrackerError(f"Tracker network error: {exc}", retryable=True) from exc

    if len(raw) > MAX_RESPONSE_BYTES:
        raise TrackerError("Tracker response too large", retryable=False)
    if not raw.strip():
        return int(status), {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TrackerError("Tracker returned invalid JSON", retryable=True) from exc
    return int(status), parsed


# ---------------------------------------------------------------------------
# AniList (Anime — GraphQL v2 + Manual token or OAuth2)
# ---------------------------------------------------------------------------
class AniListClient:
    """AniList GraphQL client supporting manual tokens and OAuth2 auth-code."""

    @staticmethod
    def build_auth_url(client_id: str, redirect_uri: str, state: str) -> str:
        query = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
        })
        return f"{ANILIST_AUTH_URL}?{query}"

    @staticmethod
    def build_implicit_auth_url(client_id: str) -> str:
        """One-click PIN / token URL that needs no client_secret or LAN redirect URI."""
        query = urllib.parse.urlencode({
            "client_id": client_id,
            "response_type": "token",
        })
        return f"{ANILIST_AUTH_URL}?{query}"

    @staticmethod
    def exchange_code(client_id: str, client_secret: str, code: str, redirect_uri: str) -> dict:
        if not client_id or not client_secret:
            raise TrackerError("AniList client_id and client_secret are required for OAuth")
        _, data = _request_json(
            ANILIST_TOKEN_URL,
            method="POST",
            json_body={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "code": code,
            },
            allowed_hosts=ANILIST_HOSTS,
        )
        if not isinstance(data, dict) or not data.get("access_token"):
            raise TrackerError("AniList OAuth token exchange failed", auth_failed=True)
        expires_in = float(data.get("expires_in") or 0)
        return {
            "access_token": str(data["access_token"]),
            "refresh_token": str(data.get("refresh_token") or ""),
            "expires_at": (time.time() + expires_in) if expires_in > 0 else 0.0,
        }

    @classmethod
    def _graphql(cls, query: str, variables: dict | None = None, access_token: str = "") -> dict:
        headers = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        _, data = _request_json(
            ANILIST_GQL_URL,
            method="POST",
            headers=headers,
            json_body={"query": query, "variables": variables or {}},
            allowed_hosts=ANILIST_HOSTS,
        )
        if not isinstance(data, dict):
            raise TrackerError("Unexpected AniList GraphQL response")
        if data.get("errors"):
            first = data["errors"][0] if isinstance(data["errors"], list) else data["errors"]
            msg = first.get("message") if isinstance(first, dict) else str(first)
            status = int(first.get("status", 0)) if isinstance(first, dict) else 0
            raise TrackerError(
                f"AniList error: {msg}",
                status=status,
                retryable=status == 429 or status >= 500,
                auth_failed=status == 401 or "invalid token" in str(msg).lower(),
            )
        return data.get("data") or {}

    @classmethod
    def verify_token(cls, access_token: str) -> dict:
        data = cls._graphql("query { Viewer { id name } }", access_token=access_token)
        viewer = data.get("Viewer")
        if not isinstance(viewer, dict) or not viewer.get("id"):
            raise TrackerError("Invalid AniList token", auth_failed=True)
        return {
            "external_user_id": str(viewer["id"]),
            "external_username": str(viewer.get("name") or viewer["id"]),
        }

    @classmethod
    def search(cls, query: str, *, limit: int = 8) -> list[dict]:
        gql = """
        query ($search: String, $perPage: Int) {
          Page(perPage: $perPage) {
            media(search: $search, type: ANIME, sort: SEARCH_MATCH) {
              id
              idMal
              title { romaji english }
              format
              status
              episodes
              startDate { year month day }
              endDate { year month day }
              averageScore
              description(asHtml: false)
              coverImage { large medium }
              siteUrl
            }
          }
        }
        """
        data = cls._graphql(gql, {"search": query, "perPage": max(1, min(limit, 15))})
        items = ((data.get("Page") or {}).get("media") or [])
        out = []
        for media in items:
            if not isinstance(media, dict) or not media.get("id"):
                continue
            titles = media.get("title") or {}
            title = str(titles.get("english") or titles.get("romaji") or "")
            cover = media.get("coverImage") or {}
            score = media.get("averageScore")
            out.append({
                "provider": "anilist",
                "external_id": str(media["id"]),
                "mal_id": media.get("idMal"),
                "title": title,
                "year": (media.get("startDate") or {}).get("year"),
                "episodes": media.get("episodes"),
                "poster_url": cover.get("large") or cover.get("medium") or "",
                "format": str(media.get("format") or "").replace("_", " "),
                "airing": _AIRING.get(str(media.get("status") or ""), ""),
                "start_date": _fuzzy_to_text(media.get("startDate")),
                "end_date": _fuzzy_to_text(media.get("endDate")),
                "score": round(score / 10.0, 1) if isinstance(score, (int, float)) else None,
                "description": _plain_text(media.get("description") or ""),
                "url": str(media.get("siteUrl") or ""),
            })
        return out

    @classmethod
    def resolve_from_mal(cls, mal_id: int) -> dict | None:
        gql = """
        query ($idMal: Int) {
          Media(idMal: $idMal, type: ANIME) {
            id
            episodes
            title { romaji english }
            startDate { year }
          }
        }
        """
        data = cls._graphql(gql, {"idMal": int(mal_id)})
        media = data.get("Media")
        if not isinstance(media, dict) or not media.get("id"):
            return None
        titles = media.get("title") or {}
        return {
            "external_id": str(media["id"]),
            "title": str(titles.get("english") or titles.get("romaji") or ""),
            "year": (media.get("startDate") or {}).get("year"),
            "episodes": media.get("episodes"),
        }

    @classmethod
    def get_entry(cls, access_token: str, media_id: int) -> tuple[int | None, int | None, str]:
        gql = """
        query ($id: Int) {
          Media(id: $id, type: ANIME) {
            episodes
            mediaListEntry {
              status
              progress
            }
          }
        }
        """
        data = cls._graphql(gql, {"id": int(media_id)}, access_token=access_token)
        media = data.get("Media")
        if not isinstance(media, dict):
            raise TrackerError(f"AniList media {media_id} not found", status=404)
        entry = media.get("mediaListEntry") or {}
        return media.get("episodes"), entry.get("progress"), str(entry.get("status") or "")

    @classmethod
    def sync_progress(
        cls,
        access_token: str,
        media_id: int,
        *,
        episode: int | None = None,
        completed: bool = False,
        force: bool = False,
    ) -> dict:
        total_eps, current_ep, current_status = cls.get_entry(access_token, media_id)
        if completed and episode is None:
            target_ep = int(total_eps or 1)
            target_status = "COMPLETED"
        else:
            target_ep = max(1, int(episode or 1))
            if total_eps and target_ep >= int(total_eps):
                target_status = "COMPLETED"
            elif current_status == "COMPLETED" and force:
                target_status = "REPEATING"
            else:
                target_status = "CURRENT"

        if (not force and current_ep is not None and int(current_ep) >= target_ep
                and current_status in ("CURRENT", "COMPLETED", "REPEATING")):
            return {"synced": False, "reason": "already_at_or_ahead", "progress": int(current_ep)}

        gql = """
        mutation ($mediaId: Int, $status: MediaListStatus, $progress: Int) {
          SaveMediaListEntry(mediaId: $mediaId, status: $status, progress: $progress) {
            id
            status
            progress
          }
        }
        """
        data = cls._graphql(
            gql,
            {"mediaId": int(media_id), "status": target_status, "progress": target_ep},
            access_token=access_token,
        )
        saved = data.get("SaveMediaListEntry") or {}
        return {
            "synced": True,
            "progress": int(saved.get("progress") or target_ep),
            "status": str(saved.get("status") or target_status),
        }


    @classmethod
    def get_entry_full(cls, access_token: str, media_id: int) -> dict:
        """The viewer's list entry plus the media facts the tracker sheet shows."""
        gql = """
        query ($id: Int) {
          Media(id: $id, type: ANIME) {
            id
            title { romaji english }
            format
            status
            episodes
            coverImage { large }
            siteUrl
            mediaListEntry {
              id
              status
              progress
              score
              startedAt { year month day }
              completedAt { year month day }
            }
          }
          Viewer { mediaListOptions { scoreFormat } }
        }
        """
        data = cls._graphql(gql, {"id": int(media_id)}, access_token=access_token)
        media = data.get("Media")
        if not isinstance(media, dict):
            raise TrackerError(f"AniList media {media_id} not found", status=404)
        fmt = str(((data.get("Viewer") or {}).get("mediaListOptions") or {}).get("scoreFormat") or "POINT_10")
        score_max, score_step = _ANILIST_SCORE_SCALE.get(fmt, (10, 1))
        entry = media.get("mediaListEntry") or {}
        titles = media.get("title") or {}
        return {
            "provider": "anilist",
            "external_id": str(media.get("id") or media_id),
            "title": str(titles.get("english") or titles.get("romaji") or ""),
            "poster_url": str((media.get("coverImage") or {}).get("large") or ""),
            "format": str(media.get("format") or "").replace("_", " "),
            "airing": _AIRING.get(str(media.get("status") or ""), ""),
            "total": media.get("episodes"),
            "url": str(media.get("siteUrl") or ""),
            "on_list": bool(entry),
            "entry_id": entry.get("id"),
            "status": _ANILIST_STATUS.get(str(entry.get("status") or ""), ""),
            "progress": int(entry.get("progress") or 0),
            "score": float(entry["score"]) if entry.get("score") else None,
            "score_max": score_max,
            "score_step": score_step,
            "started": _fuzzy_to_text(entry.get("startedAt")),
            "completed": _fuzzy_to_text(entry.get("completedAt")),
            "editable": ["status", "progress", "score", "started", "completed"],
        }

    @classmethod
    def save_entry(cls, access_token: str, media_id: int, *, status: str | None = None,
                   progress: int | None = None, score: float | None = None,
                   started: str | None = None, completed: str | None = None) -> None:
        """Create or update the viewer's entry; only the given fields change."""
        decl = ["$mediaId: Int"]
        args = ["mediaId: $mediaId"]
        variables: dict = {"mediaId": int(media_id)}
        if status is not None:
            if status not in _ANILIST_STATUS_OUT:
                raise TrackerError(f"Unknown list status '{status}'")
            decl.append("$status: MediaListStatus")
            args.append("status: $status")
            variables["status"] = _ANILIST_STATUS_OUT[status]
        if progress is not None:
            decl.append("$progress: Int")
            args.append("progress: $progress")
            variables["progress"] = max(0, int(progress))
        if score is not None:
            decl.append("$score: Float")
            args.append("score: $score")
            variables["score"] = max(0.0, float(score))
        if started is not None:
            decl.append("$startedAt: FuzzyDateInput")
            args.append("startedAt: $startedAt")
            variables["startedAt"] = _text_to_fuzzy(started)
        if completed is not None:
            decl.append("$completedAt: FuzzyDateInput")
            args.append("completedAt: $completedAt")
            variables["completedAt"] = _text_to_fuzzy(completed)
        gql = ("mutation (" + ", ".join(decl) + ") { SaveMediaListEntry("
               + ", ".join(args) + ") { id status progress } }")
        cls._graphql(gql, variables, access_token=access_token)

    @classmethod
    def delete_entry(cls, access_token: str, media_id: int) -> bool:
        entry = cls.get_entry_full(access_token, media_id)
        if not entry.get("entry_id"):
            return False
        cls._graphql(
            "mutation ($id: Int) { DeleteMediaListEntry(id: $id) { deleted } }",
            {"id": int(entry["entry_id"])}, access_token=access_token,
        )
        return True


# ---------------------------------------------------------------------------
# MyAnimeList (Anime — REST v2 + OAuth2 PKCE plain)
# ---------------------------------------------------------------------------
class MalClient:
    """MyAnimeList v2 OAuth2 PKCE + list-status client."""

    @staticmethod
    def create_pkce_verifier() -> str:
        # MAL uses PKCE 'plain' challenge with 43-128 URL-safe characters.
        return secrets.token_urlsafe(48)[:64]

    @staticmethod
    def build_auth_url(client_id: str, redirect_uri: str, code_challenge: str, state: str) -> str:
        query = urllib.parse.urlencode({
            "response_type": "code",
            "client_id": client_id,
            "code_challenge": code_challenge,
            "code_challenge_method": "plain",
            "redirect_uri": redirect_uri,
            "state": state,
        })
        return f"{MAL_AUTH_URL}?{query}"

    @staticmethod
    def _token_request(form_body: dict[str, str]) -> dict:
        _, data = _request_json(
            MAL_TOKEN_URL, method="POST", form_body=form_body, allowed_hosts=MAL_HOSTS
        )
        if not isinstance(data, dict) or not data.get("access_token"):
            raise TrackerError("MyAnimeList OAuth token failed", auth_failed=True)
        expires_in = float(data.get("expires_in") or 0)
        return {
            "access_token": str(data["access_token"]),
            "refresh_token": str(data.get("refresh_token") or ""),
            "expires_at": (time.time() + expires_in) if expires_in > 0 else 0.0,
        }

    @classmethod
    def exchange_code(cls, client_id: str, code: str, code_verifier: str, redirect_uri: str) -> dict:
        if not client_id:
            raise TrackerError("MAL client_id is not configured")
        return cls._token_request({
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
        })

    @classmethod
    def refresh_token(cls, client_id: str, refresh_token: str) -> dict:
        if not client_id or not refresh_token:
            raise TrackerError("Cannot refresh MAL token", auth_failed=True)
        return cls._token_request({
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        })

    @staticmethod
    def verify_token(access_token: str) -> dict:
        _, data = _request_json(
            f"{MAL_API_ROOT}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"},
            allowed_hosts=MAL_HOSTS,
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise TrackerError("Invalid MyAnimeList token", auth_failed=True)
        return {
            "external_user_id": str(data["id"]),
            "external_username": str(data.get("name") or data["id"]),
        }

    @staticmethod
    def search(query: str, *, access_token: str = "", client_id: str = "", limit: int = 8) -> list[dict]:
        headers: dict[str, str] = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        elif client_id:
            headers["X-MAL-CLIENT-ID"] = client_id
        else:
            raise TrackerError("MyAnimeList credentials or client ID missing")
        params = urllib.parse.urlencode({
            "q": query,
            "limit": max(1, min(limit, 15)),
            "fields": "id,title,num_episodes,start_date,end_date,main_picture,mean,media_type,status,synopsis",
        })
        _, data = _request_json(
            f"{MAL_API_ROOT}/anime?{params}", headers=headers, allowed_hosts=MAL_HOSTS
        )
        rows = (data.get("data") or []) if isinstance(data, dict) else []
        out = []
        for row in rows:
            node = row.get("node") if isinstance(row, dict) else None
            if not isinstance(node, dict) or not node.get("id"):
                continue
            start_date = str(node.get("start_date") or "")
            year = int(start_date[:4]) if len(start_date) >= 4 and start_date[:4].isdigit() else None
            picture = node.get("main_picture") or {}
            out.append({
                "provider": "mal",
                "external_id": str(node["id"]),
                "mal_id": int(node["id"]),
                "title": str(node.get("title") or ""),
                "year": year,
                "episodes": node.get("num_episodes") or None,
                "poster_url": picture.get("large") or picture.get("medium") or "",
                "format": str(node.get("media_type") or "").replace("_", " ").upper(),
                "airing": _AIRING.get(str(node.get("status") or ""), ""),
                "start_date": start_date,
                "end_date": str(node.get("end_date") or ""),
                "score": node.get("mean"),
                "description": _plain_text(node.get("synopsis") or ""),
                "url": f"https://myanimelist.net/anime/{int(node['id'])}",
            })
        return out

    @staticmethod
    def get_entry(access_token: str, mal_id: int) -> tuple[int | None, int | None, str]:
        _, data = _request_json(
            f"{MAL_API_ROOT}/anime/{int(mal_id)}?fields=num_episodes,my_list_status",
            headers={"Authorization": f"Bearer {access_token}"},
            allowed_hosts=MAL_HOSTS,
        )
        if not isinstance(data, dict):
            raise TrackerError(f"MAL media {mal_id} not found", status=404)
        entry = data.get("my_list_status") or {}
        num_eps = data.get("num_episodes") or None
        watched = entry.get("num_episodes_watched")
        return num_eps, watched, str(entry.get("status") or "")

    @classmethod
    def sync_progress(
        cls,
        access_token: str,
        mal_id: int,
        *,
        episode: int | None = None,
        completed: bool = False,
        force: bool = False,
    ) -> dict:
        total_eps, current_ep, current_status = cls.get_entry(access_token, mal_id)
        if completed and episode is None:
            target_ep = int(total_eps or 1)
            target_status = "completed"
        else:
            target_ep = max(1, int(episode or 1))
            target_status = "completed" if (total_eps and target_ep >= int(total_eps)) else "watching"

        if (not force and current_ep is not None and int(current_ep) >= target_ep
                and current_status in ("watching", "completed")):
            return {"synced": False, "reason": "already_at_or_ahead", "progress": int(current_ep)}

        _, saved = _request_json(
            f"{MAL_API_ROOT}/anime/{int(mal_id)}/my_list_status",
            method="PATCH",
            headers={"Authorization": f"Bearer {access_token}"},
            form_body={
                "status": target_status,
                "num_watched_episodes": str(target_ep),
            },
            allowed_hosts=MAL_HOSTS,
        )
        saved = saved if isinstance(saved, dict) else {}
        return {
            "synced": True,
            "progress": int(saved.get("num_episodes_watched") or target_ep),
            "status": str(saved.get("status") or target_status),
        }


    @staticmethod
    def get_entry_full(access_token: str, mal_id: int) -> dict:
        _, data = _request_json(
            f"{MAL_API_ROOT}/anime/{int(mal_id)}?fields=id,title,main_picture,num_episodes,"
            "media_type,status,my_list_status",
            headers={"Authorization": f"Bearer {access_token}"},
            allowed_hosts=MAL_HOSTS,
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise TrackerError(f"MAL media {mal_id} not found", status=404)
        entry = data.get("my_list_status") or {}
        status = _MAL_STATUS.get(str(entry.get("status") or ""), "")
        if entry.get("is_rewatching"):
            status = "rewatching"
        return {
            "provider": "mal",
            "external_id": str(data["id"]),
            "title": str(data.get("title") or ""),
            "poster_url": str((data.get("main_picture") or {}).get("large")
                              or (data.get("main_picture") or {}).get("medium") or ""),
            "format": str(data.get("media_type") or "").replace("_", " ").upper(),
            "airing": _AIRING.get(str(data.get("status") or ""), ""),
            "total": data.get("num_episodes") or None,
            "url": f"https://myanimelist.net/anime/{int(data['id'])}",
            "on_list": bool(entry),
            "status": status,
            "progress": int(entry.get("num_episodes_watched") or 0),
            "score": float(entry["score"]) if entry.get("score") else None,
            "score_max": 10,
            "score_step": 1,
            "started": clean_date(entry.get("start_date")),
            "completed": clean_date(entry.get("finish_date")),
            "editable": ["status", "progress", "score", "started", "completed"],
        }

    @staticmethod
    def save_entry(access_token: str, mal_id: int, *, status: str | None = None,
                   progress: int | None = None, score: float | None = None,
                   started: str | None = None, completed: str | None = None) -> None:
        form: dict[str, str] = {}
        if status is not None:
            if status not in _MAL_STATUS_OUT:
                raise TrackerError(f"Unknown list status '{status}'")
            form["status"] = _MAL_STATUS_OUT[status]
            form["is_rewatching"] = "true" if status == "rewatching" else "false"
        if progress is not None:
            form["num_watched_episodes"] = str(max(0, int(progress)))
        if score is not None:
            form["score"] = str(max(0, min(10, int(round(float(score))))))
        if started is not None:
            form["start_date"] = clean_date(started)
        if completed is not None:
            form["finish_date"] = clean_date(completed)
        if not form:
            return
        _request_json(
            f"{MAL_API_ROOT}/anime/{int(mal_id)}/my_list_status",
            method="PATCH",
            headers={"Authorization": f"Bearer {access_token}"},
            form_body=form,
            allowed_hosts=MAL_HOSTS,
        )

    @staticmethod
    def delete_entry(access_token: str, mal_id: int) -> bool:
        try:
            _request_json(
                f"{MAL_API_ROOT}/anime/{int(mal_id)}/my_list_status",
                method="DELETE",
                headers={"Authorization": f"Bearer {access_token}"},
                allowed_hosts=MAL_HOSTS,
            )
        except TrackerError as exc:
            if exc.status == 404:
                return False
            raise
        return True


# ---------------------------------------------------------------------------
# Trakt.tv (Films & Shows — Device Code OAuth2 + History Scrobble)
# ---------------------------------------------------------------------------
class TraktClient:
    """Trakt.tv v2 OAuth Device Code + History Sync client."""

    @staticmethod
    def _headers(client_id: str, access_token: str = "") -> dict[str, str]:
        hdrs = {
            "trakt-api-version": "2",
            "trakt-api-key": client_id,
        }
        if access_token:
            hdrs["Authorization"] = f"Bearer {access_token}"
        return hdrs

    @staticmethod
    def start_device_code(client_id: str) -> dict:
        if not client_id:
            raise TrackerError("Trakt client_id is not configured in Admin Settings")
        _, data = _request_json(
            f"{TRAKT_API_ROOT}/oauth/device/code",
            method="POST",
            headers={"trakt-api-version": "2", "trakt-api-key": client_id},
            json_body={"client_id": client_id},
            allowed_hosts=TRAKT_HOSTS,
        )
        if not isinstance(data, dict) or not data.get("device_code"):
            raise TrackerError("Failed to obtain Trakt device code")
        return {
            "device_code": str(data["device_code"]),
            "user_code": str(data.get("user_code") or ""),
            "verification_url": str(data.get("verification_url") or "https://trakt.tv/activate"),
            "expires_in": int(data.get("expires_in") or 600),
            "interval": max(1, int(data.get("interval") or 5)),
        }

    @staticmethod
    def poll_device_token(client_id: str, client_secret: str, device_code: str) -> dict:
        if not client_id or not client_secret:
            raise TrackerError("Trakt client_id and client_secret are not configured")
        try:
            _, data = _request_json(
                f"{TRAKT_API_ROOT}/oauth/device/token",
                method="POST",
                headers={"trakt-api-version": "2", "trakt-api-key": client_id},
                json_body={
                    "code": device_code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
                allowed_hosts=TRAKT_HOSTS,
            )
        except TrackerError as exc:
            if exc.status == 400:
                return {"status": "pending"}
            if exc.status == 429:
                return {"status": "slow_down"}
            if exc.status in (404, 409, 410, 418):
                return {"status": "expired"}
            raise
        if not isinstance(data, dict) or not data.get("access_token"):
            return {"status": "pending"}
        expires_in = float(data.get("expires_in") or 0)
        return {
            "status": "authorized",
            "access_token": str(data["access_token"]),
            "refresh_token": str(data.get("refresh_token") or ""),
            "expires_at": (time.time() + expires_in) if expires_in > 0 else 0.0,
        }

    @staticmethod
    def refresh_token(client_id: str, client_secret: str, refresh_token: str) -> dict:
        if not client_id or not client_secret or not refresh_token:
            raise TrackerError("Cannot refresh Trakt token", auth_failed=True)
        _, data = _request_json(
            f"{TRAKT_API_ROOT}/oauth/token",
            method="POST",
            headers={"trakt-api-version": "2", "trakt-api-key": client_id},
            json_body={
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                "grant_type": "refresh_token",
            },
            allowed_hosts=TRAKT_HOSTS,
        )
        if not isinstance(data, dict) or not data.get("access_token"):
            raise TrackerError("Trakt token refresh failed", auth_failed=True)
        expires_in = float(data.get("expires_in") or 0)
        return {
            "access_token": str(data["access_token"]),
            "refresh_token": str(data.get("refresh_token") or refresh_token),
            "expires_at": (time.time() + expires_in) if expires_in > 0 else 0.0,
        }

    @classmethod
    def verify_token(cls, client_id: str, access_token: str) -> dict:
        _, data = _request_json(
            f"{TRAKT_API_ROOT}/users/settings",
            headers=cls._headers(client_id, access_token),
            allowed_hosts=TRAKT_HOSTS,
        )
        user = (data.get("user") or {}) if isinstance(data, dict) else {}
        slug = str((user.get("ids") or {}).get("slug") or user.get("username") or "")
        if not slug:
            raise TrackerError("Invalid Trakt token", auth_failed=True)
        return {
            "external_user_id": slug,
            "external_username": str(user.get("username") or slug),
        }

    @classmethod
    def search(cls, client_id: str, query: str, *, kind: str = "movie",
               imdb_id: str = "", limit: int = 8) -> list[dict]:
        if not client_id:
            raise TrackerError("Trakt client_id is not configured")
        if imdb_id:
            clean_imdb = urllib.parse.quote(imdb_id.strip(), safe="")
            path = f"{TRAKT_API_ROOT}/search/imdb/{clean_imdb}"
        else:
            trakt_type = "show" if kind in ("show", "series", "anime") else "movie"
            params = urllib.parse.urlencode({"query": query, "limit": max(1, min(limit, 15)), "extended": "full"})
            path = f"{TRAKT_API_ROOT}/search/{trakt_type}?{params}"
        _, data = _request_json(path, headers=cls._headers(client_id), allowed_hosts=TRAKT_HOSTS)
        if not isinstance(data, list):
            return []
        out = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            item_type = entry.get("type") or ("show" if kind in ("show", "series", "anime") else "movie")
            obj = entry.get(item_type) or entry.get("movie") or entry.get("show")
            if not isinstance(obj, dict):
                continue
            ids = obj.get("ids") or {}
            trakt_id = ids.get("trakt") or ids.get("imdb") or ids.get("slug")
            if not trakt_id:
                continue
            out.append({
                "provider": "trakt",
                "external_id": str(trakt_id),
                "imdb_id": str(ids.get("imdb") or ""),
                "tmdb_id": ids.get("tmdb"),
                "media_type": item_type,
                "title": str(obj.get("title") or ""),
                "year": obj.get("year"),
                "episodes": obj.get("aired_episodes"),
                "poster_url": "",
                "format": "Show" if item_type == "show" else "Movie",
                "airing": _AIRING.get(str(obj.get("status") or "").lower(), ""),
                "start_date": clean_date(obj.get("first_aired") or obj.get("released")),
                "end_date": "",
                "score": round(float(obj["rating"]), 1) if obj.get("rating") else None,
                "description": _plain_text(obj.get("overview") or ""),
                "url": f"https://trakt.tv/{item_type}s/{ids.get('slug') or trakt_id}",
            })
        return out

    @classmethod
    def sync_watched(
        cls,
        client_id: str,
        access_token: str,
        *,
        media_kind: str,
        external_id: str,
        season: int | None = None,
        episode: int | None = None,
    ) -> dict:
        ext = str(external_id or "").strip()
        if ext.startswith("tt"):
            ids: dict = {"imdb": ext}
        elif ext.isdigit():
            ids = {"trakt": int(ext)}
        else:
            ids = {"slug": ext}

        if media_kind in ("show", "series", "anime") and episode is not None:
            body: dict = {
                "shows": [{
                    "ids": ids,
                    "seasons": [{
                        "number": max(0, int(season if season is not None else 1)),
                        "episodes": [{"number": max(1, int(episode))}],
                    }],
                }]
            }
            progress = max(1, int(episode))
        else:
            body = {"movies": [{"ids": ids}]}
            progress = 1

        _, result = _request_json(
            f"{TRAKT_API_ROOT}/sync/history",
            method="POST",
            headers=cls._headers(client_id, access_token),
            json_body=body,
            allowed_hosts=TRAKT_HOSTS,
        )
        added = (result.get("added") or {}) if isinstance(result, dict) else {}
        return {
            "synced": True,
            "progress": progress,
            "added": added,
        }

    @staticmethod
    def _ids(external_id: str) -> dict:
        ext = str(external_id or "").strip()
        if ext.startswith("tt"):
            return {"imdb": ext}
        if ext.isdigit():
            return {"trakt": int(ext)}
        return {"slug": ext}

    @classmethod
    def get_entry_full(cls, client_id: str, access_token: str, *, media_kind: str,
                       external_id: str) -> dict:
        """Watched progress (per episode for shows) and the viewer's rating."""
        is_show = media_kind in ("show", "series", "anime")
        kind = "shows" if is_show else "movies"
        ext = urllib.parse.quote(str(external_id).strip(), safe="")
        headers = cls._headers(client_id, access_token)
        _, info = _request_json(f"{TRAKT_API_ROOT}/{kind}/{ext}?extended=full",
                                headers=headers, allowed_hosts=TRAKT_HOSTS)
        info = info if isinstance(info, dict) else {}
        trakt_id = (info.get("ids") or {}).get("trakt")
        watched: list[list[int]] = []
        total = None
        if is_show:
            _, prog = _request_json(f"{TRAKT_API_ROOT}/shows/{ext}/progress/watched",
                                    headers=headers, allowed_hosts=TRAKT_HOSTS)
            prog = prog if isinstance(prog, dict) else {}
            total = prog.get("aired") or info.get("aired_episodes")
            for season in prog.get("seasons") or []:
                for ep in season.get("episodes") or []:
                    if ep.get("completed"):
                        watched.append([int(season.get("number") or 0), int(ep.get("number") or 0)])
            progress = int(prog.get("completed") or len(watched))
        else:
            _, hist = _request_json(f"{TRAKT_API_ROOT}/sync/history/movies/{ext}?limit=1",
                                    headers=headers, allowed_hosts=TRAKT_HOSTS)
            progress = 1 if isinstance(hist, list) and hist else 0
            total = 1
        _, ratings = _request_json(f"{TRAKT_API_ROOT}/sync/ratings/{kind}",
                                   headers=headers, allowed_hosts=TRAKT_HOSTS)
        score = None
        for row in ratings if isinstance(ratings, list) else []:
            obj = row.get("show" if is_show else "movie") or {}
            if trakt_id and (obj.get("ids") or {}).get("trakt") == trakt_id:
                score = float(row.get("rating") or 0) or None
                break
        status = "completed" if total and progress >= int(total) else ("watching" if progress else "")
        slug = (info.get("ids") or {}).get("slug") or external_id
        return {
            "provider": "trakt",
            "external_id": str(trakt_id or external_id),
            "title": str(info.get("title") or ""),
            "poster_url": "",
            "format": "Show" if is_show else "Movie",
            "airing": _AIRING.get(str(info.get("status") or "").lower(), ""),
            "total": total,
            "url": f"https://trakt.tv/{kind}/{slug}",
            "on_list": bool(progress or score),
            "status": status,
            "progress": progress,
            "watched_episodes": watched,
            "score": score,
            "score_max": 10,
            "score_step": 1,
            "started": "",
            "completed": "",
            "editable": ["score"],
        }

    @classmethod
    def save_rating(cls, client_id: str, access_token: str, *, media_kind: str,
                    external_id: str, score: float | None) -> None:
        kind = "shows" if media_kind in ("show", "series", "anime") else "movies"
        item: dict = {"ids": cls._ids(external_id)}
        if score:
            item["rating"] = max(1, min(10, int(round(float(score)))))
            path = "/sync/ratings"
        else:
            path = "/sync/ratings/remove"
        _request_json(f"{TRAKT_API_ROOT}{path}", method="POST",
                      headers=cls._headers(client_id, access_token),
                      json_body={kind: [item]}, allowed_hosts=TRAKT_HOSTS)

    @classmethod
    def _history_body(cls, *, media_kind: str, external_id: str,
                      episodes: list[tuple[int, int]] | None = None) -> dict | None:
        ids = cls._ids(external_id)
        if media_kind in ("show", "series", "anime"):
            seasons: dict[int, list[dict]] = {}
            for season, episode in episodes or []:
                seasons.setdefault(int(season), []).append({"number": int(episode)})
            if not seasons:
                return None
            return {"shows": [{"ids": ids, "seasons": [
                {"number": number, "episodes": eps} for number, eps in sorted(seasons.items())
            ]}]}
        return {"movies": [{"ids": ids}]}

    @classmethod
    def add_watched(cls, client_id: str, access_token: str, *, media_kind: str,
                    external_id: str, episodes: list[tuple[int, int]] | None = None) -> None:
        """Add watched history: specific (season, episode) pairs for shows, or the film."""
        body = cls._history_body(media_kind=media_kind, external_id=external_id, episodes=episodes)
        if body is None:
            return
        _request_json(f"{TRAKT_API_ROOT}/sync/history", method="POST",
                      headers=cls._headers(client_id, access_token),
                      json_body=body, allowed_hosts=TRAKT_HOSTS)

    @classmethod
    def remove_watched(cls, client_id: str, access_token: str, *, media_kind: str,
                       external_id: str, episodes: list[tuple[int, int]] | None = None) -> None:
        """Remove watched history: specific (season, episode) pairs for shows, or the film."""
        body = cls._history_body(media_kind=media_kind, external_id=external_id, episodes=episodes)
        if body is None:
            return
        _request_json(f"{TRAKT_API_ROOT}/sync/history/remove", method="POST",
                      headers=cls._headers(client_id, access_token),
                      json_body=body, allowed_hosts=TRAKT_HOSTS)
