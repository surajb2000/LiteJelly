"""Viewer auth, profile switching, Quick-Connect, and preferences HTTP handlers."""

from __future__ import annotations

import json
import logging
import secrets
import urllib.parse
from http import HTTPStatus

from . import admin as admin_auth
from . import auth as admin_accounts
from .admin_routes import get_local_ip
from .config import is_trusted_proxy
from .qr import qr_svg
from .store import ALL_USER_CATEGORIES, ProfileError

log = logging.getLogger("litejelly.auth_routes")

_DUMMY_PW_HASH = admin_accounts.hash_password("litejelly-timing-pad")


def public_user(viewer: dict | None) -> dict | None:
    """Public-safe projection of a viewer account dict."""
    if viewer is None:
        return None
    return {
        "id": int(viewer.get("id", 0)),
        "username": viewer.get("username", ""),
        "display_name": viewer.get("display_name") or viewer.get("username", ""),
        "profile_id": int(viewer.get("profile_id", 1)),
        "role": viewer.get("role", "member"),
        "allow_all_dirs": bool(viewer.get("allow_all_dirs", True)),
        "allowed_categories": list(viewer.get("allowed_categories") or ALL_USER_CATEGORIES),
    }


def remembered_accounts(h, *, override_tokens: list[str] | None = None,
                        active_token: str | None = None) -> tuple[list[dict], list[str]]:
    """Return signed-in remembered accounts and valid session tokens from cookies."""
    app = h.app
    active_tok = admin_auth.viewer_session_token(h.headers) if active_token is None else active_token
    if override_tokens is not None:
        candidates = list(override_tokens)
    else:
        candidates = admin_auth.viewer_vault_tokens(h.headers)
        if active_tok and active_tok not in candidates:
            candidates.append(active_tok)
    accounts: list[dict] = []
    valid_tokens: list[str] = []
    seen_users: set[int] = set()
    lifetime = admin_accounts.VIEWER_SESSION_LIFETIME
    for tok in candidates:
        if not tok:
            continue
        info = app.progress.validate_session(admin_accounts.token_hash(tok), lifetime=lifetime)
        if info is None or int(info.get("id", 0)) <= 0:
            continue
        uid = int(info["id"])
        if uid in seen_users:
            continue
        seen_users.add(uid)
        valid_tokens.append(tok)
        prefs = app.progress.get_preferences(int(info["profile_id"]))
        accounts.append({
            "sid": admin_accounts.token_hash(tok)[:12],
            "username": info["username"],
            "display_name": info["display_name"],
            "role": info["role"],
            "active": bool(active_tok and tok == active_tok),
            "theme": prefs.get("theme"),
        })
    return accounts, valid_tokens


def _vault_add_token(h, new_tok: str, new_user_id: int) -> list[str]:
    app = h.app
    existing = admin_auth.viewer_vault_tokens(h.headers)
    active_tok = admin_auth.viewer_session_token(h.headers)
    if active_tok and active_tok not in existing:
        existing.append(active_tok)
    kept: list[str] = []
    lifetime = admin_accounts.VIEWER_SESSION_LIFETIME
    for tok in existing:
        if not tok or tok == new_tok:
            continue
        info = app.progress.validate_session(admin_accounts.token_hash(tok), lifetime=lifetime)
        if info is None or int(info.get("id", 0)) <= 0:
            continue
        if int(info["id"]) == int(new_user_id):
            app.progress.revoke_session(admin_accounts.token_hash(tok))
            continue
        kept.append(tok)
    kept.append(new_tok)
    return kept[-admin_accounts.MAX_VAULT_TOKENS:]


class AuthRoutes:
    """Viewer auth, account switch, Quick-Connect, and preferences routes."""

    @staticmethod
    def user_page(h, query):
        h.serve_static_file(h.app.static_dir / "user.html")

    @staticmethod
    def auth_session(h, query):
        app = h.app
        viewer = h.current_viewer()
        if viewer is not None and int(viewer.get("id", 0)) <= 0:
            viewer = None
        prefs = app.progress.get_preferences(int(viewer["profile_id"])) if viewer is not None else {}
        accounts, _tokens = remembered_accounts(h)
        h.send_json({
            "authenticated": viewer is not None,
            "auth_required": app.viewer_auth_required(),
            "has_users": app.progress.has_users(),
            "has_admin": app.credentials is not None,
            "user": public_user(viewer),
            "preferences": prefs,
            "accounts": accounts,
        })

    @staticmethod
    def auth_login(h, query):
        if h.cross_site_write():
            return
        app = h.app
        client = h.client_address[0] if h.client_address else ""
        locked = app.viewer_throttle.locked_for(client)
        if locked > 0:
            h.send_json(
                {"ok": False, "errors": [f"Too many attempts. Try again in {int(locked // 60) + 1} minutes."]},
                status=HTTPStatus.TOO_MANY_REQUESTS,
            )
            return

        body = h.read_json_body()
        if body is None:
            return
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        device_label = str(body.get("device") or h.headers.get("User-Agent") or "")[:80]

        user_record = app.progress.get_user_by_username(username)
        matched_user = None
        if user_record is not None and not user_record.get("disabled"):
            if admin_accounts.verify_password(password, user_record.get("password_hash", "")):
                matched_user = user_record
        else:
            # Spend the same verification cost even when unknown or master admin.
            admin_accounts.verify_password(password, _DUMMY_PW_HASH)

        if matched_user is None:
            app.viewer_throttle.record_failure(client)
            remaining = app.viewer_throttle.remaining_attempts(client)
            log.warning("Failed viewer sign-in from %s (%d attempts left)", client, remaining)
            h.send_json(
                {"ok": False, "errors": ["Incorrect username or password."],
                 "remaining_attempts": remaining},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return

        app.viewer_throttle.record_success(client)
        raw_token = secrets.token_urlsafe(32)
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        app.progress.create_session(
            admin_accounts.token_hash(raw_token),
            user_id=int(matched_user["id"]),
            profile_id=int(matched_user["profile_id"]),
            username=matched_user["username"],
            display_name=matched_user["display_name"],
            role=matched_user["role"],
            lifetime=lifetime,
            device_label=device_label,
        )
        vault_tokens = _vault_add_token(h, raw_token, int(matched_user["id"]))
        sec = h.is_https()
        cookies = [
            admin_auth.build_viewer_cookie(raw_token, lifetime, secure=sec),
            admin_auth.build_vault_cookie(vault_tokens, lifetime, secure=sec),
        ]
        prefs = app.progress.get_preferences(int(matched_user["profile_id"]))
        accounts, _ = remembered_accounts(h, override_tokens=vault_tokens, active_token=raw_token)
        h.send_json(
            {
                "ok": True,
                "user": public_user(matched_user),
                "preferences": prefs,
                "accounts": accounts,
            },
            extra_headers={"Set-Cookie": cookies},
        )

    @staticmethod
    def auth_switch(h, query):
        if h.cross_site_write():
            return
        body = h.read_json_body()
        if body is None:
            return
        sid = str(body.get("sid") or "").strip()
        if not sid:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Account sid is required")
            return
        _, valid_tokens = remembered_accounts(h)
        target_tok = next(
            (tok for tok in valid_tokens if admin_accounts.token_hash(tok)[:12] == sid),
            None,
        )
        if target_tok is None:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Session expired. Please sign in again.")
            return
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        target_viewer = h.app.progress.validate_session(
            admin_accounts.token_hash(target_tok),
            lifetime=lifetime,
        )
        if target_viewer is None:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Session expired. Please sign in again.")
            return
        sec = h.is_https()
        cookies = [
            admin_auth.build_viewer_cookie(target_tok, lifetime, secure=sec),
            admin_auth.build_vault_cookie(valid_tokens, lifetime, secure=sec),
        ]
        prefs = h.app.progress.get_preferences(int(target_viewer["profile_id"]))
        accounts, _ = remembered_accounts(h, override_tokens=valid_tokens, active_token=target_tok)
        h.send_json(
            {
                "ok": True,
                "user": public_user(target_viewer),
                "preferences": prefs,
                "accounts": accounts,
            },
            extra_headers={"Set-Cookie": cookies},
        )

    @staticmethod
    def auth_logout(h, query):
        if h.cross_site_write():
            return
        try:
            length = int(h.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = h.read_json_body() if length > 0 else {}
        if body is None:
            return

        app = h.app
        active_tok = admin_auth.viewer_session_token(h.headers)
        vault_toks = admin_auth.viewer_vault_tokens(h.headers)
        if active_tok and active_tok not in vault_toks:
            vault_toks.append(active_tok)

        logout_all = bool(body.get("all"))
        target_sid = str(body.get("sid") or "").strip()
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        cookies: list[str] = []

        sec = h.is_https()
        if logout_all:
            for tok in vault_toks:
                app.progress.revoke_session(admin_accounts.token_hash(tok))
            cookies = [admin_auth.clear_viewer_cookie(secure=sec), admin_auth.clear_vault_cookie(secure=sec)]
            h.send_json({"ok": True, "accounts": []}, extra_headers={"Set-Cookie": cookies})
            return

        if target_sid:
            remaining_toks = []
            removed_active = False
            for tok in vault_toks:
                if admin_accounts.token_hash(tok)[:12] == target_sid:
                    app.progress.revoke_session(admin_accounts.token_hash(tok))
                    if tok == active_tok:
                        removed_active = True
                else:
                    remaining_toks.append(tok)
            if removed_active:
                cookies.append(admin_auth.clear_viewer_cookie(secure=sec))
                next_active = ""
            else:
                next_active = active_tok
            cookies.append(admin_auth.build_vault_cookie(remaining_toks, lifetime, secure=sec))
            accounts, _ = remembered_accounts(
                h, override_tokens=remaining_toks, active_token=next_active)
            h.send_json(
                {"ok": True, "accounts": accounts, "signed_out_active": removed_active},
                extra_headers={"Set-Cookie": cookies},
            )
            return

        if active_tok:
            app.progress.revoke_session(admin_accounts.token_hash(active_tok))
        remaining_toks = [t for t in vault_toks if t != active_tok]
        cookies = [
            admin_auth.clear_viewer_cookie(secure=sec),
            admin_auth.build_vault_cookie(remaining_toks, lifetime, secure=sec),
        ]
        accounts, _ = remembered_accounts(h, override_tokens=remaining_toks, active_token="")
        h.send_json({"ok": True, "accounts": accounts}, extra_headers={"Set-Cookie": cookies})

    @staticmethod
    def quick_connect_start(h, query):
        if h.cross_site_write():
            return
        code, secret, expires_at = h.app.quick_connect.create()
        raw_host = (h.headers.get("Host") or "").strip()
        if not raw_host:
            raw_host = f"{get_local_ip()}:{h.app.config.port}"
        scheme = "https" if h.is_https() else "http"
        pair_url = f"{scheme}://{raw_host}/?pair={urllib.parse.quote(code)}"
        h.send_json({
            "ok": True,
            "code": code,
            "secret": secret,
            "expires_at": expires_at,
            "pair_url": pair_url,
            "qr_svg": qr_svg(pair_url),
        })

    @staticmethod
    def quick_connect_status(h, query):
        code = (query.get("code", [""])[0] or "").strip().upper()
        secret = (query.get("secret", [""])[0] or "").strip()
        state, approval = h.app.quick_connect.claim(code, secret)
        if state == "invalid":
            h.send_api_error(HTTPStatus.NOT_FOUND, "Quick-Connect code expired or invalid")
            return
        if state == "pending" or approval is None:
            h.send_json({"status": "pending"})
            return

        app = h.app
        raw_token = secrets.token_urlsafe(32)
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        app.progress.create_session(
            admin_accounts.token_hash(raw_token),
            user_id=int(approval["user_id"]),
            profile_id=int(approval["profile_id"]),
            username=str(approval["username"]),
            display_name=str(approval["display_name"]),
            role=str(approval["role"]),
            lifetime=lifetime,
            device_label="TV Quick-Connect",
        )
        vault_tokens = _vault_add_token(h, raw_token, int(approval["user_id"]))
        sec = h.is_https()
        cookies = [
            admin_auth.build_viewer_cookie(raw_token, lifetime, secure=sec),
            admin_auth.build_vault_cookie(vault_tokens, lifetime, secure=sec),
        ]
        user_obj = (
            app.progress.get_user(int(approval["user_id"]))
            if int(approval["user_id"]) > 0
            else {
                "id": 0,
                "username": approval["username"],
                "display_name": approval["display_name"],
                "profile_id": approval["profile_id"],
                "role": "admin",
                "allow_all_dirs": True,
                "allowed_categories": list(ALL_USER_CATEGORIES),
            }
        )
        prefs = app.progress.get_preferences(int(approval["profile_id"]))
        accounts, _ = remembered_accounts(h, override_tokens=vault_tokens, active_token=raw_token)
        h.send_json(
            {
                "status": "approved",
                "authenticated": True,
                "user": public_user(user_obj),
                "preferences": prefs,
                "accounts": accounts,
            },
            extra_headers={"Set-Cookie": cookies},
        )

    @staticmethod
    def quick_connect_approve(h, query):
        if h.cross_site_write():
            return
        app = h.app
        viewer = h.current_viewer()
        if viewer is None or int(viewer.get("id", 0)) <= 0:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Sign in with a viewer account before linking a TV.")
            return
        body = h.read_json_body()
        if body is None:
            return
        code = str(body.get("code") or "").strip().upper()
        if not code:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Quick-Connect code is required.")
            return
        approval = {
            "user_id": int(viewer["id"]),
            "profile_id": int(viewer["profile_id"]),
            "username": viewer["username"],
            "display_name": viewer["display_name"],
            "role": viewer["role"],
        }
        if not app.quick_connect.approve(code, approval):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Quick-Connect code expired or invalid.")
            return
        h.send_json({"ok": True})

    @staticmethod
    def preferences_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = h.resolve_profile(query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        h.send_json({"ok": True, "preferences": h.app.progress.get_preferences(profile)})


    @staticmethod
    def preferences_post(h, query):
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
        updates = body.get("preferences") if isinstance(body.get("preferences"), dict) else body
        for key, value in list(updates.items())[:20]:
            if key == "profile":
                continue
            try:
                encoded = json.dumps(value)
            except (TypeError, ValueError):
                continue
            if len(encoded) <= 4096:
                h.app.progress.set_preference(profile, str(key), value)
        h.send_json({"ok": True, "preferences": h.app.progress.get_preferences(profile)})

    @staticmethod
    def auth_profile_update(h, query):
        if h.cross_site_write():
            return
        viewer = h.current_viewer()
        if viewer is None or int(viewer.get("id", 0)) <= 0:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Sign in with a viewer account first.")
            return
        body = h.read_json_body()
        if body is None:
            return
        display_name = str(body.get("display_name") or "").strip()
        if not display_name:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Display name is required.")
            return
        try:
            updated = h.app.progress.update_user(int(viewer["id"]), display_name=display_name)
        except ProfileError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        accounts, _ = remembered_accounts(h)
        h.send_json({"ok": True, "user": public_user(updated), "accounts": accounts})

    @staticmethod
    def auth_password(h, query):
        if h.cross_site_write():
            return
        viewer = h.current_viewer()
        if viewer is None or int(viewer.get("id", 0)) <= 0:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Sign in with a viewer account first.")
            return
        body = h.read_json_body()
        if body is None:
            return
        current = str(body.get("current_password") or "")
        new_pw = str(body.get("new_password") or "")
        user_record = h.app.progress.get_user_by_username(viewer["username"])
        if user_record is None or not admin_accounts.verify_password(
            current, user_record.get("password_hash", "")
        ):
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Current password is incorrect.")
            return
        problems = admin_accounts.check_password_strength(new_pw)
        if problems:
            h.send_api_error(HTTPStatus.BAD_REQUEST, " ".join(problems))
            return
        new_hash = admin_accounts.hash_password(new_pw)
        updated = h.app.progress.update_user(int(viewer["id"]), password_hash=new_hash)
        # update_user invalidates prior sessions; issue a fresh session for this browser.
        raw_token = secrets.token_urlsafe(32)
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        device_label = str(h.headers.get("User-Agent") or "")[:80]
        h.app.progress.create_session(
            admin_accounts.token_hash(raw_token),
            user_id=int(updated["id"]),
            profile_id=int(updated["profile_id"]),
            username=updated["username"],
            display_name=updated["display_name"],
            role=updated["role"],
            lifetime=lifetime,
            device_label=device_label,
        )
        vault_tokens = _vault_add_token(h, raw_token, int(updated["id"]))
        sec = h.is_https()
        cookies = [
            admin_auth.build_viewer_cookie(raw_token, lifetime, secure=sec),
            admin_auth.build_vault_cookie(vault_tokens, lifetime, secure=sec),
        ]
        accounts, _ = remembered_accounts(h, override_tokens=vault_tokens, active_token=raw_token)
        h.send_json(
            {"ok": True, "user": public_user(updated), "accounts": accounts},
            extra_headers={"Set-Cookie": cookies},
        )


