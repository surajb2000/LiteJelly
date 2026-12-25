"""SQLite-backed playback progress, kept per viewer profile and shared across devices."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger("litejelly.store")

# Below this, treat playback as "not started"; above, as "finished".
MIN_RESUME_SECONDS = 15.0
FINISHED_FRACTION = 0.96
# Longer than any real recording; anything past it is a broken client.
MAX_SECONDS = 366 * 24 * 3600.0

DEFAULT_PROFILE_NAME = "Home"
MAX_PROFILES = 12
MAX_PROFILE_NAME = 24
ALL_USER_CATEGORIES = ("movies", "shows", "anime", "unrecognized")


class ProfileError(ValueError):
    """A profile change the store refuses; the message is safe to show."""


class UnknownProfile(LookupError):
    pass


def asdict_for_cache(video) -> dict:
    if dataclasses.is_dataclass(video):
        return dataclasses.asdict(video)
    return dict(vars(video))


def clean_profile_name(value) -> str:
    name = " ".join(str(value or "").split())
    if not name:
        raise ProfileError("A profile needs a name")
    if len(name) > MAX_PROFILE_NAME:
        raise ProfileError(f"Profile names are at most {MAX_PROFILE_NAME} characters")
    if any(not ch.isprintable() for ch in name):
        raise ProfileError("Profile names cannot contain control characters")
    return name


def _seconds(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return max(0.0, min(MAX_SECONDS, number))


def migrate_database(destination: Path, legacy: Path | None) -> None:
    """Copy legacy progress, including its WAL, atomically without deleting the source."""
    if destination.exists() or legacy is None or not legacy.is_file():
        return
    lock = destination.with_suffix(".migration-lock")
    descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    temporary = None
    try:
        if destination.exists():
            return
        descriptor, name = tempfile.mkstemp(dir=destination.parent, suffix=".db.tmp")
        os.close(descriptor)
        temporary = Path(name)
        source = sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True)
        target = sqlite3.connect(temporary)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        lock.unlink(missing_ok=True)


def restrict_to_owner(db_path: Path) -> None:
    """Tracker tokens and password hashes live here; keep other local users out."""
    if os.name == "nt":
        return
    targets = [(db_path.parent, 0o700)] + [
        (db_path.with_name(db_path.name + suffix), 0o600) for suffix in ("", "-wal", "-shm")
    ]
    for target, mode in targets:
        try:
            if target.exists():
                os.chmod(target, mode)
        except OSError as exc:
            log.debug("Could not restrict permissions on %s: %s", target, exc)


class ProgressStore:
    def __init__(self, db_path: Path, legacy_path: Path | None = None):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        migrate_database(db_path, legacy_path)
        self._lock = threading.Lock()
        self._progress_version = 1
        self._conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        restrict_to_owner(db_path)
        try:
            self._prepare_profiles()
        except BaseException:
            self._conn.close()
            raise
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS media_identity (
                root TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                video_id TEXT NOT NULL UNIQUE,
                PRIMARY KEY (root, relative_path)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS library_cache (
                video_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id                      INTEGER PRIMARY KEY,
                username                TEXT NOT NULL UNIQUE COLLATE NOCASE,
                display_name            TEXT NOT NULL,
                profile_id              INTEGER NOT NULL UNIQUE,
                role                    TEXT NOT NULL DEFAULT 'member',
                password_hash           TEXT NOT NULL,
                allow_all_dirs          INTEGER NOT NULL DEFAULT 1,
                allowed_roots_json      TEXT NOT NULL DEFAULT '[]',
                allowed_categories_json TEXT NOT NULL DEFAULT '["movies","shows","anime","unrecognized"]',
                can_download_subtitles  INTEGER NOT NULL DEFAULT 1,
                disabled                INTEGER NOT NULL DEFAULT 0,
                created_at              REAL NOT NULL,
                updated_at              REAL NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS user_sessions (
                token_hash    TEXT PRIMARY KEY,
                user_id       INTEGER NOT NULL,
                profile_id    INTEGER NOT NULL,
                username      TEXT NOT NULL,
                display_name  TEXT NOT NULL,
                role          TEXT NOT NULL,
                device_label  TEXT NOT NULL DEFAULT '',
                created_at    REAL NOT NULL,
                expires_at    REAL NOT NULL,
                last_seen_at  REAL NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS user_preferences (
                profile_id  INTEGER NOT NULL,
                pref_key    TEXT NOT NULL,
                pref_value  TEXT NOT NULL,
                updated_at  REAL NOT NULL,
                PRIMARY KEY (profile_id, pref_key)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS tracker_accounts (
                id                INTEGER PRIMARY KEY,
                profile_id        INTEGER NOT NULL,
                provider          TEXT NOT NULL,
                external_user_id  TEXT NOT NULL DEFAULT '',
                external_username TEXT NOT NULL DEFAULT '',
                access_token      TEXT NOT NULL DEFAULT '',
                refresh_token     TEXT NOT NULL DEFAULT '',
                expires_at        REAL NOT NULL DEFAULT 0,
                meta_json         TEXT NOT NULL DEFAULT '{}',
                enabled           INTEGER NOT NULL DEFAULT 1,
                updated_at        REAL NOT NULL,
                UNIQUE(profile_id, provider)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS tracker_app_configs (
                profile_id    INTEGER NOT NULL,
                provider      TEXT NOT NULL,
                client_id     TEXT NOT NULL DEFAULT '',
                client_secret TEXT NOT NULL DEFAULT '',
                updated_at    REAL NOT NULL,
                PRIMARY KEY (profile_id, provider)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS tracker_links (
                profile_id     INTEGER NOT NULL,
                item_key       TEXT NOT NULL,
                provider       TEXT NOT NULL,
                external_id    TEXT NOT NULL,
                media_type     TEXT NOT NULL DEFAULT '',
                title          TEXT NOT NULL DEFAULT '',
                year           INTEGER,
                poster_url     TEXT NOT NULL DEFAULT '',
                total_episodes INTEGER,
                reconciled_at  REAL NOT NULL DEFAULT 0,
                updated_at     REAL NOT NULL,
                PRIMARY KEY (profile_id, item_key, provider)
            )
        """)
        # Links used to be shared by every viewer; each viewer now links titles on
        # their own account, so the shared table is retired rather than guessed at.
        self._conn.execute("DROP TABLE IF EXISTS tracker_mappings")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS tracker_queue (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id    INTEGER NOT NULL,
                provider      TEXT NOT NULL,
                video_id      TEXT NOT NULL,
                action        TEXT NOT NULL,
                payload_json  TEXT NOT NULL,
                attempts      INTEGER NOT NULL DEFAULT 0,
                next_retry_at REAL NOT NULL DEFAULT 0,
                last_error    TEXT NOT NULL DEFAULT '',
                created_at    REAL NOT NULL,
                UNIQUE(profile_id, provider, video_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS tracker_state (
                profile_id      INTEGER NOT NULL,
                provider        TEXT NOT NULL,
                video_id        TEXT NOT NULL,
                synced_progress INTEGER NOT NULL DEFAULT 0,
                synced_at       REAL NOT NULL,
                PRIMARY KEY (profile_id, provider, video_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_repos (
                id             TEXT PRIMARY KEY,
                name           TEXT NOT NULL,
                url            TEXT NOT NULL UNIQUE,
                enabled        INTEGER NOT NULL DEFAULT 1,
                last_synced_at REAL NOT NULL DEFAULT 0,
                last_error     TEXT NOT NULL DEFAULT '',
                manifest_json  TEXT NOT NULL DEFAULT '{}'
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_installed (
                id                     TEXT PRIMARY KEY,
                repo_id                TEXT NOT NULL DEFAULT '',
                name                   TEXT NOT NULL,
                pkg                    TEXT NOT NULL DEFAULT '',
                version                TEXT NOT NULL DEFAULT '1.0.0',
                sdk_version            INTEGER NOT NULL DEFAULT 1,
                lang                   TEXT NOT NULL DEFAULT 'en',
                nsfw                   INTEGER NOT NULL DEFAULT 0,
                enabled                INTEGER NOT NULL DEFAULT 1,
                pinned                 INTEGER NOT NULL DEFAULT 0,
                source_dir             TEXT NOT NULL,
                entry                  TEXT NOT NULL DEFAULT 'source.py',
                class_name             TEXT NOT NULL DEFAULT '',
                icon                   TEXT NOT NULL DEFAULT '',
                description            TEXT NOT NULL DEFAULT '',
                allowed_hosts_json     TEXT NOT NULL DEFAULT '[]',
                required_packages_json TEXT NOT NULL DEFAULT '[]',
                settings_json          TEXT NOT NULL DEFAULT '{}',
                installed_at           REAL NOT NULL,
                updated_at             REAL NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_user_access (
                ext_id     TEXT NOT NULL,
                profile_id INTEGER NOT NULL,
                allowed    INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (ext_id, profile_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_library (
                profile_id INTEGER NOT NULL,
                ext_id     TEXT NOT NULL,
                item_id    TEXT NOT NULL,
                title      TEXT NOT NULL DEFAULT '',
                poster_url TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT 'anime',
                status     TEXT NOT NULL DEFAULT 'watching',
                category   TEXT NOT NULL DEFAULT '',
                meta_json  TEXT NOT NULL DEFAULT '{}',
                added_at   REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (profile_id, ext_id, item_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_episode_index (
                video_id     TEXT PRIMARY KEY,
                ext_id       TEXT NOT NULL,
                item_id      TEXT NOT NULL,
                item_key     TEXT NOT NULL DEFAULT '',
                episode_id   TEXT NOT NULL,
                title        TEXT NOT NULL DEFAULT '',
                series_title TEXT NOT NULL DEFAULT '',
                poster_url   TEXT NOT NULL DEFAULT '',
                season       INTEGER NOT NULL DEFAULT 1,
                episode      REAL NOT NULL DEFAULT 0,
                duration     REAL NOT NULL DEFAULT 0,
                updated_at   REAL NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_details_cache (
                ext_item_key  TEXT PRIMARY KEY,
                ext_id        TEXT NOT NULL,
                item_id       TEXT NOT NULL,
                anime_json    TEXT NOT NULL,
                episodes_json TEXT NOT NULL,
                episode_count INTEGER NOT NULL DEFAULT 0,
                updated_at    REAL NOT NULL
            )
        """)
        user_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(users)")}
        if "can_download_subtitles" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN can_download_subtitles INTEGER NOT NULL DEFAULT 1")
        ext_inst_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(ext_installed)")}
        if "strict_hosts" not in ext_inst_cols:
            self._conn.execute("ALTER TABLE ext_installed ADD COLUMN strict_hosts INTEGER NOT NULL DEFAULT 0")
        ext_ep_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(ext_episode_index)")}
        if "item_key" not in ext_ep_cols:
            self._conn.execute("ALTER TABLE ext_episode_index ADD COLUMN item_key TEXT NOT NULL DEFAULT ''")
        if "media_type" not in ext_ep_cols:
            self._conn.execute("ALTER TABLE ext_episode_index ADD COLUMN media_type TEXT NOT NULL DEFAULT ''")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_progress (
                profile_id   INTEGER NOT NULL,
                ext_item_key TEXT NOT NULL,
                episode_id   TEXT NOT NULL,
                video_id     TEXT NOT NULL,
                title        TEXT NOT NULL DEFAULT '',
                series_title TEXT NOT NULL DEFAULT '',
                season       INTEGER NOT NULL DEFAULT 1,
                episode      REAL NOT NULL DEFAULT 0,
                position     REAL NOT NULL DEFAULT 0,
                duration     REAL NOT NULL DEFAULT 0,
                finished     INTEGER NOT NULL DEFAULT 0,
                updated_at   REAL NOT NULL,
                PRIMARY KEY (profile_id, video_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS ext_stream_preferences (
                profile_id INTEGER NOT NULL,
                ext_id     TEXT NOT NULL,
                server_id  TEXT NOT NULL DEFAULT '',
                audio_type TEXT NOT NULL DEFAULT '',
                quality    TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                PRIMARY KEY (profile_id, ext_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS identify_suggestions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id      INTEGER NOT NULL,
                submitted_by    TEXT NOT NULL DEFAULT '',
                video_id        TEXT NOT NULL DEFAULT '',
                dir_index       INTEGER,
                folder          TEXT NOT NULL DEFAULT '',
                scope           TEXT NOT NULL,
                current_title   TEXT NOT NULL DEFAULT '',
                current_kind    TEXT NOT NULL DEFAULT '',
                current_year    INTEGER,
                suggested_title TEXT NOT NULL,
                suggested_kind  TEXT NOT NULL,
                suggested_year  INTEGER,
                poster_url      TEXT NOT NULL DEFAULT '',
                backdrop_url    TEXT NOT NULL DEFAULT '',
                note            TEXT NOT NULL DEFAULT '',
                status          TEXT NOT NULL DEFAULT 'pending',
                review_note     TEXT NOT NULL DEFAULT '',
                created_at      REAL NOT NULL,
                reviewed_at     REAL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS music_playlists (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL,
                name       TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS music_playlist_items (
                playlist_id INTEGER NOT NULL,
                track_id    TEXT NOT NULL,
                position    INTEGER NOT NULL,
                PRIMARY KEY (playlist_id, track_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS music_state (
                profile_id    INTEGER PRIMARY KEY,
                last_track_id TEXT NOT NULL DEFAULT '',
                position      REAL NOT NULL DEFAULT 0,
                volume        REAL NOT NULL DEFAULT 1,
                shuffle       INTEGER NOT NULL DEFAULT 0,
                repeat_mode   TEXT NOT NULL DEFAULT 'off',
                updated_at    REAL NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS book_progress (
                profile_id   INTEGER NOT NULL,
                book_id      TEXT NOT NULL,
                page_number  INTEGER NOT NULL DEFAULT 1,
                total_pages  INTEGER NOT NULL DEFAULT 0,
                percent      REAL NOT NULL DEFAULT 0,
                reading_mode TEXT NOT NULL DEFAULT 'single',
                direction    TEXT NOT NULL DEFAULT 'ltr',
                finished     INTEGER NOT NULL DEFAULT 0,
                updated_at   REAL NOT NULL,
                PRIMARY KEY (profile_id, book_id)
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS book_bookmarks (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id  INTEGER NOT NULL,
                book_id     TEXT NOT NULL,
                page_number INTEGER NOT NULL DEFAULT 1,
                label       TEXT NOT NULL DEFAULT '',
                created_at  REAL NOT NULL
            )
        """)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_book_bookmarks_lookup ON book_bookmarks(profile_id, book_id, page_number)"
        )
        self._conn.commit()

    def _prepare_profiles(self) -> None:
        """Create the profile tables, moving single-viewer progress to the first profile."""
        conn = self._conn
        # Explicit, because sqlite3 would otherwise run the DDL outside the transaction.
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS profiles (
                    id         INTEGER PRIMARY KEY,
                    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    created_at REAL NOT NULL
                )
            """)
            if conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] == 0:
                conn.execute("INSERT INTO profiles (name, created_at) VALUES (?, ?)",
                             (DEFAULT_PROFILE_NAME, time.time()))
            default = conn.execute("SELECT MIN(id) FROM profiles").fetchone()[0]
            columns = [row[1] for row in conn.execute("PRAGMA table_info(progress)")]
            if columns and "profile_id" not in columns:
                conn.execute("ALTER TABLE progress RENAME TO progress_single")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS progress (
                    profile_id INTEGER NOT NULL,
                    video_id   TEXT NOT NULL,
                    position   REAL NOT NULL,
                    duration   REAL NOT NULL DEFAULT 0,
                    finished   INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (profile_id, video_id)
                )
            """)
            if columns and "profile_id" not in columns:
                conn.execute("""
                    INSERT INTO progress
                    SELECT ?, video_id, position, duration, finished, updated_at
                    FROM progress_single
                """, (default,))
                conn.execute("DROP TABLE progress_single")
                log.info("Watch history moved to the %s profile", DEFAULT_PROFILE_NAME)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    # --- profiles --------------------------------------------------------
    def list_profiles(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT id, name FROM profiles ORDER BY id").fetchall()
        return [{"id": row["id"], "name": row["name"]} for row in rows]

    def default_profile(self) -> int:
        with self._lock:
            return self._default_profile()

    def _default_profile(self) -> int:
        return self._conn.execute("SELECT MIN(id) FROM profiles").fetchone()[0]

    def resolve_profile(self, value) -> int | None:
        """The profile a request means: blank is the default, anything unknown is None."""
        text = str(value if value is not None else "").strip()
        with self._lock:
            if not text:
                return self._default_profile()
            if not text.isdigit() or len(text) > 12:
                return None
            row = self._conn.execute("SELECT id FROM profiles WHERE id = ?",
                                     (int(text),)).fetchone()
        return row["id"] if row else None

    def _name_taken(self, name: str, ignore: int | None = None) -> bool:
        folded = name.casefold()
        return any(row["name"].casefold() == folded and row["id"] != ignore
                   for row in self._conn.execute("SELECT id, name FROM profiles"))

    def create_profile(self, name) -> dict:
        name = clean_profile_name(name)
        with self._lock, self._conn:
            count = self._conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
            if count >= MAX_PROFILES:
                raise ProfileError(f"At most {MAX_PROFILES} profiles")
            if self._name_taken(name):
                raise ProfileError("A profile with that name already exists")
            cursor = self._conn.execute(
                "INSERT INTO profiles (name, created_at) VALUES (?, ?)", (name, time.time()))
        return {"id": cursor.lastrowid, "name": name}

    def rename_profile(self, profile_id: int, name) -> dict:
        name = clean_profile_name(name)
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM profiles WHERE id = ?",
                                  (profile_id,)).fetchone() is None:
                raise UnknownProfile(profile_id)
            if self._name_taken(name, ignore=profile_id):
                raise ProfileError("A profile with that name already exists")
            self._conn.execute("UPDATE profiles SET name = ? WHERE id = ?", (name, profile_id))
        return {"id": profile_id, "name": name}

    def delete_profile(self, profile_id: int) -> int:
        """Remove a profile and its watch history; returns how many entries went with it."""
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM profiles WHERE id = ?",
                                  (profile_id,)).fetchone() is None:
                raise UnknownProfile(profile_id)
            owner = self._conn.execute(
                "SELECT username FROM users WHERE profile_id = ? LIMIT 1",
                (profile_id,),
            ).fetchone()
            if owner is not None:
                raise ProfileError(
                    f"Profile belongs to user '{owner['username']}'. Delete the user instead"
                )
            if self._conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] <= 1:
                raise ProfileError("The last profile cannot be deleted")
            removed = self._conn.execute("DELETE FROM progress WHERE profile_id = ?",
                                         (profile_id,)).rowcount
            self._conn.execute(
                "DELETE FROM music_playlist_items WHERE playlist_id IN "
                "(SELECT id FROM music_playlists WHERE profile_id = ?)",
                (profile_id,),
            )
            for table in (
                "tracker_accounts", "tracker_app_configs", "tracker_queue",
                "tracker_state", "tracker_links", "user_preferences",
                "ext_user_access", "ext_library", "ext_progress",
                "ext_stream_preferences", "identify_suggestions",
                "music_playlists", "music_state", "book_progress", "book_bookmarks",
            ):
                self._conn.execute(f"DELETE FROM {table} WHERE profile_id = ?", (profile_id,))
            self._conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
            self._progress_version += 1
        return removed

    def _profile_or_default(self, profile: int | None) -> int:
        if profile is None:
            return self._default_profile()
        if self._conn.execute("SELECT 1 FROM profiles WHERE id = ?",
                              (profile,)).fetchone() is None:
            raise UnknownProfile(profile)
        return profile

    def identify_media(self, videos) -> None:
        """Assign durable IDs per root/path, preserving legacy IDs on the first catalog."""
        if not videos:
            return
        with self._lock, self._conn:
            rows = self._conn.execute("SELECT root, relative_path, video_id FROM media_identity").fetchall()
            known = {(row["root"], row["relative_path"]): row["video_id"] for row in rows}
            used = set(known.values())
            first_catalog = not rows
            pending = []
            for video in videos:
                key = (video.root_path, video.path)
                identifier = known.get(key)
                if identifier is None:
                    identifier = video.legacy_id if first_catalog and video.legacy_id not in used else video.id
                    if identifier in used:
                        raise ValueError("Media identity collision")
                    known[key] = identifier
                    used.add(identifier)
                    pending.append((*key, identifier))
                video.id = identifier
            self._conn.executemany("INSERT INTO media_identity VALUES (?, ?, ?)", pending)

    def save(self, video_id: str, position: float, duration: float = 0.0,
             finished: bool | None = None, profile: int | None = None) -> dict:
        # An infinity stored here comes back out of every later response, and
        # json.dumps writes it as a bare Infinity that no browser will parse.
        position = _seconds(position)
        duration = _seconds(duration)
        if finished is None:
            finished = duration > 0 and position >= duration * FINISHED_FRACTION
        if finished:
            position = 0.0

        with self._lock:
            # Checked under the same lock as delete_profile, so no row outlives its profile.
            profile = self._profile_or_default(profile)
            self._conn.execute(
                """
                INSERT INTO progress (profile_id, video_id, position, duration, finished, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, video_id) DO UPDATE SET
                    position=excluded.position,
                    duration=MAX(excluded.duration, progress.duration),
                    finished=excluded.finished,
                    updated_at=excluded.updated_at
                """,
                (profile, video_id, position, duration, int(finished), time.time()),
            )
            self._conn.commit()
            self._progress_version += 1
        return {"position": position, "duration": duration, "finished": bool(finished)}

    def get(self, video_id: str, profile: int | None = None) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM progress WHERE profile_id = ? AND video_id = ?",
                (self._profile_or_default(profile), video_id),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def all(self, profile: int | None = None) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM progress WHERE profile_id = ?",
                                      (self._profile_or_default(profile),)).fetchall()
        return {row["video_id"]: self._row_to_dict(row) for row in rows}

    def clear(self, video_id: str, profile: int | None = None) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM progress WHERE profile_id = ? AND video_id = ?",
                               (self._profile_or_default(profile), video_id))
            self._conn.commit()
            self._progress_version += 1

    @property
    def progress_version(self) -> int:
        with self._lock:
            return self._progress_version

    def load_catalog(self) -> list[dict]:
        """Return persisted video rows for instant server startup before background rescan."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM library_cache"
            ).fetchall()
        out: list[dict] = []
        for row in rows:
            try:
                item = json.loads(row["payload_json"])
                if isinstance(item, dict) and item.get("id"):
                    out.append(item)
            except (TypeError, ValueError):
                continue
        return out

    def save_catalog(self, videos) -> None:
        """Atomically persist scanned Video snapshots in SQLite."""
        now = time.time()
        rows = []
        for video in videos:
            try:
                rows.append((video.id, json.dumps(asdict_for_cache(video), ensure_ascii=False), now))
            except (TypeError, ValueError):
                continue
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM library_cache")
            if rows:
                self._conn.executemany(
                    "INSERT INTO library_cache (video_id, payload_json, updated_at) VALUES (?, ?, ?)",
                    rows,
                )

    def backup_bytes(self) -> bytes:
        """Return a consistent snapshot of the SQLite database (including WAL)."""
        fd, name = tempfile.mkstemp(suffix=".db.bak")
        os.close(fd)
        tmp = Path(name)
        try:
            with self._lock:
                self._conn.commit()
                dst = sqlite3.connect(str(tmp))
                try:
                    self._conn.backup(dst)
                finally:
                    dst.close()
            return tmp.read_bytes()
        finally:
            tmp.unlink(missing_ok=True)

    def restore_from_bytes(self, payload: bytes, backup_dir: Path | None = None) -> None:
        """Validate a SQLite backup and restore it into the live connection atomically."""
        if not payload or len(payload) < 100 or not payload.startswith(b"SQLite format 3\x00"):
            raise ValueError("File is not a valid SQLite database backup")
        fd, name = tempfile.mkstemp(suffix=".db.restore")
        os.close(fd)
        tmp = Path(name)
        try:
            tmp.write_bytes(payload)
            src = sqlite3.connect(tmp.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                check = src.execute("PRAGMA integrity_check").fetchone()
                if not check or str(check[0]).lower() != "ok":
                    raise ValueError("Backup database failed integrity check")
                tables = {
                    row[0] for row in src.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if not {"progress", "profiles"}.issubset(tables):
                    raise ValueError("Backup database is missing required LiteJelly tables")
                with self._lock:
                    if backup_dir is not None:
                        try:
                            backup_dir.mkdir(parents=True, exist_ok=True)
                            safety = backup_dir / "litejelly.pre-restore.db"
                            saf_conn = sqlite3.connect(str(safety))
                            try:
                                self._conn.backup(saf_conn)
                            finally:
                                saf_conn.close()
                            restrict_to_owner(safety)
                        except OSError as exc:
                            log.warning("Could not write pre-restore safety backup: %s", exc)
                    src.backup(self._conn)
                    self._conn.commit()
                    self._progress_version += 1
            finally:
                src.close()
        finally:
            tmp.unlink(missing_ok=True)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- users & persistent sessions ------------------------------------
    @staticmethod
    def _clean_categories(categories) -> list[str]:
        if not isinstance(categories, (list, tuple, set)):
            return list(ALL_USER_CATEGORIES)
        valid = [str(c).strip().lower() for c in categories
                 if str(c).strip().lower() in ALL_USER_CATEGORIES]
        seen: list[str] = []
        for item in valid:
            if item not in seen:
                seen.append(item)
        return seen or list(ALL_USER_CATEGORIES)

    @staticmethod
    def _clean_roots(roots) -> list[str]:
        if not isinstance(roots, (list, tuple, set)):
            return []
        out: list[str] = []
        for item in roots:
            norm = os.path.normcase(str(item or "").strip())
            if norm and norm not in out:
                out.append(norm)
        return out

    @staticmethod
    def _user_row_to_dict(row: sqlite3.Row, include_secret: bool = False) -> dict:
        try:
            roots = json.loads(row["allowed_roots_json"] or "[]")
        except (TypeError, ValueError):
            roots = []
        try:
            cats = json.loads(row["allowed_categories_json"] or "[]")
        except (TypeError, ValueError):
            cats = list(ALL_USER_CATEGORIES)
        out = {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "profile_id": row["profile_id"],
            "role": row["role"],
            "allow_all_dirs": bool(row["allow_all_dirs"]),
            "allowed_roots": roots if isinstance(roots, list) else [],
            "allowed_categories": cats if isinstance(cats, list) else list(ALL_USER_CATEGORIES),
            "can_download_subtitles": bool(row["can_download_subtitles"]) if "can_download_subtitles" in row.keys() else True,
            "disabled": bool(row["disabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_secret:
            out["password_hash"] = row["password_hash"]
        return out

    def has_users(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM users WHERE disabled = 0 LIMIT 1"
            ).fetchone()
        return row is not None

    def list_users(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        return [self._user_row_to_dict(r) for r in rows]

    def get_user(self, user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._user_row_to_dict(row) if row else None

    def get_user_by_username(self, username: str) -> dict | None:
        text = (username or "").strip()
        if not text:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (text,)
            ).fetchone()
        return self._user_row_to_dict(row, include_secret=True) if row else None

    def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        display_name: str = "",
        role: str = "member",
        allow_all_dirs: bool = True,
        allowed_roots=(),
        allowed_categories=ALL_USER_CATEGORIES,
        can_download_subtitles: bool = True,
    ) -> dict:
        uname = " ".join(str(username or "").split())
        if not uname or len(uname) < 2 or len(uname) > 32 or any(c.isspace() for c in uname):
            raise ProfileError("Username must be 2–32 characters with no spaces")
        if not password_hash:
            raise ProfileError("Password is required")
        clean_display = clean_profile_name(display_name or uname)
        clean_role = role if role in ("admin", "member") else "member"
        roots = self._clean_roots(allowed_roots)
        cats = self._clean_categories(allowed_categories)
        now = time.time()

        with self._lock, self._conn:
            if self._conn.execute(
                "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (uname,)
            ).fetchone():
                raise ProfileError("A user with that username already exists")

            # Ensure a dedicated profile exists for this user's watch progress.
            profile_name = clean_display
            if self._name_taken(profile_name):
                profile_name = clean_profile_name(f"{clean_display[:18]} ({uname[:4]})")
                if self._name_taken(profile_name):
                    raise ProfileError("A profile with that name already exists")
            count = self._conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
            if count >= MAX_PROFILES:
                raise ProfileError(f"At most {MAX_PROFILES} profiles")
            prof_cur = self._conn.execute(
                "INSERT INTO profiles (name, created_at) VALUES (?, ?)",
                (profile_name, now),
            )
            profile_id = prof_cur.lastrowid
            cur = self._conn.execute(
                """
                INSERT INTO users (
                    username, display_name, profile_id, role, password_hash,
                    allow_all_dirs, allowed_roots_json, allowed_categories_json,
                    can_download_subtitles, disabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    uname, clean_display, profile_id, clean_role, password_hash,
                    1 if allow_all_dirs else 0, json.dumps(roots), json.dumps(cats),
                    1 if can_download_subtitles else 0, now, now,
                ),
            )
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._user_row_to_dict(row)

    def update_user(
        self,
        user_id: int,
        *,
        display_name: str | None = None,
        role: str | None = None,
        password_hash: str | None = None,
        allow_all_dirs: bool | None = None,
        allowed_roots=None,
        allowed_categories=None,
        can_download_subtitles: bool | None = None,
        disabled: bool | None = None,
    ) -> dict:
        now = time.time()
        with self._lock, self._conn:
            existing = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if existing is None:
                raise UnknownProfile(user_id)
            next_display = existing["display_name"]
            if display_name is not None:
                next_display = clean_profile_name(display_name)
                if not self._name_taken(next_display, ignore=existing["profile_id"]):
                    self._conn.execute("UPDATE profiles SET name = ? WHERE id = ?",
                                       (next_display, existing["profile_id"]))
            next_role = existing["role"] if role is None else (role if role in ("admin", "member") else "member")
            next_hash = password_hash if password_hash else existing["password_hash"]
            next_all = existing["allow_all_dirs"] if allow_all_dirs is None else (1 if allow_all_dirs else 0)
            next_roots = existing["allowed_roots_json"] if allowed_roots is None else json.dumps(self._clean_roots(allowed_roots))
            next_cats = existing["allowed_categories_json"] if allowed_categories is None else json.dumps(self._clean_categories(allowed_categories))
            next_subs = existing["can_download_subtitles"] if can_download_subtitles is None else (1 if can_download_subtitles else 0)
            next_disabled = existing["disabled"] if disabled is None else (1 if disabled else 0)

            self._conn.execute(
                """
                UPDATE users SET
                    display_name = ?, role = ?, password_hash = ?,
                    allow_all_dirs = ?, allowed_roots_json = ?,
                    allowed_categories_json = ?, can_download_subtitles = ?,
                    disabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_display, next_role, next_hash, next_all, next_roots,
                 next_cats, next_subs, next_disabled, now, user_id),
            )
            if password_hash or next_disabled:
                self._conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            else:
                self._conn.execute(
                    "UPDATE user_sessions SET display_name = ?, role = ? WHERE user_id = ?",
                    (next_display, next_role, user_id),
                )
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._user_row_to_dict(row)

    def delete_user(self, user_id: int) -> None:
        with self._lock, self._conn:
            existing = self._conn.execute("SELECT profile_id FROM users WHERE id = ?", (user_id,)).fetchone()
            if existing is None:
                raise UnknownProfile(user_id)
            profile_id = existing["profile_id"]
            self._conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            self._conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            if self._conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] > 1:
                self._conn.execute("DELETE FROM progress WHERE profile_id = ?", (profile_id,))
                for table in (
                "tracker_accounts", "tracker_app_configs", "tracker_queue",
                "tracker_state", "tracker_links", "user_preferences",
                "ext_user_access", "ext_library", "ext_progress",
                "ext_stream_preferences", "identify_suggestions",
            ):
                    self._conn.execute(f"DELETE FROM {table} WHERE profile_id = ?", (profile_id,))
                self._conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
                self._progress_version += 1

    def create_session(
        self,
        token_hash_val: str,
        *,
        user_id: int,
        profile_id: int,
        username: str,
        display_name: str,
        role: str,
        lifetime: float,
        device_label: str = "",
    ) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM user_sessions WHERE expires_at < ?", (now,))
            self._conn.execute(
                """
                INSERT INTO user_sessions (
                    token_hash, user_id, profile_id, username, display_name,
                    role, device_label, created_at, expires_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash_val, int(user_id), int(profile_id), username,
                    display_name, role, (device_label or "")[:80],
                    now, now + lifetime, now,
                ),
            )

    def validate_session(self, token_hash_val: str, *, lifetime: float) -> dict | None:
        if not token_hash_val:
            return None
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_sessions WHERE token_hash = ?", (token_hash_val,)
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] < now:
                with self._conn:
                    self._conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (token_hash_val,))
                return None

            user_id = row["user_id"]
            if user_id > 0:
                user_row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                if user_row is None or user_row["disabled"]:
                    with self._conn:
                        self._conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (token_hash_val,))
                    return None
                user_info = self._user_row_to_dict(user_row)
            else:
                default_pid = self._default_profile()
                user_info = {
                    "id": 0,
                    "username": row["username"],
                    "display_name": row["display_name"],
                    "profile_id": default_pid,
                    "role": "admin",
                    "allow_all_dirs": True,
                    "allowed_roots": [],
                    "allowed_categories": list(ALL_USER_CATEGORIES),
                    "can_download_subtitles": True,
                    "disabled": False,
                }

            if now - row["last_seen_at"] > 60:
                with self._conn:
                    self._conn.execute(
                        "UPDATE user_sessions SET expires_at = ?, last_seen_at = ? WHERE token_hash = ?",
                        (now + lifetime, now, token_hash_val),
                    )
            return user_info

    def revoke_session(self, token_hash_val: str) -> None:
        if not token_hash_val:
            return
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (token_hash_val,))

    def revoke_all_sessions(self, user_id: int | None = None) -> int:
        with self._lock, self._conn:
            if user_id is None:
                return self._conn.execute("DELETE FROM user_sessions").rowcount
            return self._conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,)).rowcount

    def list_sessions(self) -> list[dict]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT substr(token_hash, 1, 12) AS sid, user_id, username,
                       display_name, role, device_label, created_at, expires_at, last_seen_at
                FROM user_sessions
                WHERE expires_at >= ?
                ORDER BY last_seen_at DESC
                """,
                (now,),
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_session_prefix(self, sid_prefix: str) -> int:
        prefix = str(sid_prefix or "").strip()
        if len(prefix) < 8:
            return 0
        with self._lock, self._conn:
            return self._conn.execute(
                "DELETE FROM user_sessions WHERE substr(token_hash, 1, 12) = ?",
                (prefix,),
            ).rowcount

    def get_preferences(self, profile_id: int) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT pref_key, pref_value FROM user_preferences WHERE profile_id = ?",
                (profile_id,),
            ).fetchall()
        out: dict = {}
        for row in rows:
            try:
                out[row["pref_key"]] = json.loads(row["pref_value"])
            except (TypeError, ValueError):
                out[row["pref_key"]] = row["pref_value"]
        return out

    def set_preference(self, profile_id: int, key: str, value) -> None:
        clean_key = str(key or "").strip()[:64]
        if not clean_key:
            return
        encoded = json.dumps(value, ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO user_preferences (profile_id, pref_key, pref_value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(profile_id, pref_key) DO UPDATE SET
                    pref_value=excluded.pref_value,
                    updated_at=excluded.updated_at
                """,
                (profile_id, clean_key, encoded, time.time()),
            )

    # --- tracker accounts, mappings, queue & synced state ---------------
    @staticmethod
    def _tracker_account_dict(row: sqlite3.Row, include_secrets: bool = False) -> dict:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        out = {
            "id": row["id"],
            "profile_id": row["profile_id"],
            "provider": row["provider"],
            "external_user_id": row["external_user_id"],
            "external_username": row["external_username"],
            "has_token": bool(row["access_token"]),
            "has_refresh_token": bool(row["refresh_token"]),
            "expires_at": row["expires_at"],
            "meta": meta,
            "enabled": bool(row["enabled"]),
            "updated_at": row["updated_at"],
        }
        if include_secrets:
            out["access_token"] = row["access_token"]
            out["refresh_token"] = row["refresh_token"]
        return out

    def list_tracker_accounts(self, profile_id: int, include_secrets: bool = False) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tracker_accounts WHERE profile_id = ? ORDER BY provider",
                (profile_id,),
            ).fetchall()
        return [self._tracker_account_dict(r, include_secrets=include_secrets) for r in rows]

    def get_tracker_account(self, profile_id: int, provider: str,
                            include_secrets: bool = False) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tracker_accounts WHERE profile_id = ? AND provider = ?",
                (profile_id, str(provider or "").strip().lower()),
            ).fetchone()
        return self._tracker_account_dict(row, include_secrets=include_secrets) if row else None

    def upsert_tracker_account(
        self,
        profile_id: int,
        provider: str,
        *,
        external_user_id: str = "",
        external_username: str = "",
        access_token: str = "",
        refresh_token: str = "",
        expires_at: float = 0.0,
        meta: dict | None = None,
        enabled: bool = True,
    ) -> dict:
        clean_provider = str(provider or "").strip().lower()
        now = time.time()
        encoded_meta = json.dumps(meta if isinstance(meta, dict) else {}, ensure_ascii=False)
        with self._lock, self._conn:
            profile_id = self._profile_or_default(profile_id)
            self._conn.execute(
                """
                INSERT INTO tracker_accounts (
                    profile_id, provider, external_user_id, external_username,
                    access_token, refresh_token, expires_at, meta_json, enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, provider) DO UPDATE SET
                    external_user_id=excluded.external_user_id,
                    external_username=excluded.external_username,
                    access_token=excluded.access_token,
                    refresh_token=CASE WHEN excluded.refresh_token != ''
                                       THEN excluded.refresh_token
                                       ELSE tracker_accounts.refresh_token END,
                    expires_at=excluded.expires_at,
                    meta_json=excluded.meta_json,
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at
                """,
                (
                    profile_id, clean_provider, str(external_user_id or ""),
                    str(external_username or ""), str(access_token or ""),
                    str(refresh_token or ""), float(expires_at or 0.0),
                    encoded_meta, 1 if enabled else 0, now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM tracker_accounts WHERE profile_id = ? AND provider = ?",
                (profile_id, clean_provider),
            ).fetchone()
        return self._tracker_account_dict(row, include_secrets=False)

    def delete_tracker_account(self, profile_id: int, provider: str) -> bool:
        clean_provider = str(provider or "").strip().lower()
        with self._lock, self._conn:
            removed = self._conn.execute(
                "DELETE FROM tracker_accounts WHERE profile_id = ? AND provider = ?",
                (profile_id, clean_provider),
            ).rowcount
            self._conn.execute(
                "DELETE FROM tracker_queue WHERE profile_id = ? AND provider = ?",
                (profile_id, clean_provider),
            )
            self._conn.execute(
                "DELETE FROM tracker_state WHERE profile_id = ? AND provider = ?",
                (profile_id, clean_provider),
            )
        return removed > 0

    @staticmethod
    def _tracker_app_dict(row: sqlite3.Row, include_secrets: bool = False) -> dict:
        out = {
            "profile_id": row["profile_id"],
            "provider": row["provider"],
            "client_id": row["client_id"],
            "has_secret": bool(row["client_secret"]),
            "updated_at": row["updated_at"],
        }
        if include_secrets:
            out["client_secret"] = row["client_secret"]
        return out

    def list_tracker_app_configs(self, profile_id: int, include_secrets: bool = False) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tracker_app_configs WHERE profile_id = ? ORDER BY provider",
                (profile_id,),
            ).fetchall()
        return {
            row["provider"]: self._tracker_app_dict(row, include_secrets=include_secrets)
            for row in rows
        }

    def get_tracker_app_config(self, profile_id: int, provider: str,
                               include_secrets: bool = False) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                (profile_id, str(provider or "").strip().lower()),
            ).fetchone()
        return self._tracker_app_dict(row, include_secrets=include_secrets) if row else None

    def upsert_tracker_app_config(
        self,
        profile_id: int,
        provider: str,
        *,
        client_id: str = "",
        client_secret: str = "",
        keep_existing_secret: bool = True,
    ) -> dict | None:
        clean_provider = str(provider or "").strip().lower()
        clean_id = str(client_id or "").strip()
        clean_secret = str(client_secret or "").strip()
        with self._lock, self._conn:
            profile_id = self._profile_or_default(profile_id)
            if not clean_id:
                self._conn.execute(
                    "DELETE FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                    (profile_id, clean_provider),
                )
                return None
            if not clean_secret and keep_existing_secret:
                prev = self._conn.execute(
                    "SELECT client_secret FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                    (profile_id, clean_provider),
                ).fetchone()
                if prev is not None:
                    clean_secret = str(prev["client_secret"] or "")
            now = time.time()
            self._conn.execute(
                """
                INSERT INTO tracker_app_configs (profile_id, provider, client_id, client_secret, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, provider) DO UPDATE SET
                    client_id=excluded.client_id,
                    client_secret=excluded.client_secret,
                    updated_at=excluded.updated_at
                """,
                (profile_id, clean_provider, clean_id, clean_secret, now),
            )
            row = self._conn.execute(
                "SELECT * FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                (profile_id, clean_provider),
            ).fetchone()
        return self._tracker_app_dict(row, include_secrets=False) if row else None

    def delete_tracker_app_config(self, profile_id: int, provider: str) -> bool:
        with self._lock, self._conn:
            removed = self._conn.execute(
                "DELETE FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                (profile_id, str(provider or "").strip().lower()),
            ).rowcount
        return removed > 0

    def get_tracker_link(self, profile_id: int, item_key: str, provider: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tracker_links WHERE profile_id = ? AND item_key = ? AND provider = ?",
                (int(profile_id), str(item_key or ""), str(provider or "").strip().lower()),
            ).fetchone()
        return dict(row) if row else None

    def set_tracker_link(self, profile_id: int, item_key: str, provider: str, external_id: str, *,
                         media_type: str = "", title: str = "", year: int | None = None,
                         poster_url: str = "", total_episodes: int | None = None) -> dict:
        clean_provider = str(provider or "").strip().lower()
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO tracker_links (
                    profile_id, item_key, provider, external_id, media_type, title, year,
                    poster_url, total_episodes, reconciled_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(profile_id, item_key, provider) DO UPDATE SET
                    external_id=excluded.external_id,
                    media_type=excluded.media_type,
                    title=excluded.title,
                    year=excluded.year,
                    poster_url=excluded.poster_url,
                    total_episodes=excluded.total_episodes,
                    reconciled_at=0,
                    updated_at=excluded.updated_at
                """,
                (int(profile_id), str(item_key), clean_provider, str(external_id or "").strip(),
                 str(media_type or ""), str(title or ""), year, str(poster_url or ""),
                 total_episodes, now),
            )
            row = self._conn.execute(
                "SELECT * FROM tracker_links WHERE profile_id = ? AND item_key = ? AND provider = ?",
                (int(profile_id), str(item_key), clean_provider),
            ).fetchone()
        return dict(row)

    def delete_tracker_link(self, profile_id: int, item_key: str, provider: str) -> bool:
        with self._lock, self._conn:
            removed = self._conn.execute(
                "DELETE FROM tracker_links WHERE profile_id = ? AND item_key = ? AND provider = ?",
                (int(profile_id), str(item_key or ""), str(provider or "").strip().lower()),
            ).rowcount
        return removed > 0

    def mark_tracker_links_reconciled(self, profile_id: int, item_key: str,
                                      provider: str | None = None) -> None:
        with self._lock, self._conn:
            if provider is not None:
                self._conn.execute(
                    "UPDATE tracker_links SET reconciled_at = ? "
                    "WHERE profile_id = ? AND item_key = ? AND provider = ?",
                    (time.time(), int(profile_id), str(item_key or ""), str(provider).strip().lower()),
                )
            else:
                self._conn.execute(
                    "UPDATE tracker_links SET reconciled_at = ? WHERE profile_id = ? AND item_key = ?",
                    (time.time(), int(profile_id), str(item_key or "")),
                )

    @staticmethod
    def _tracker_app_dict(row: sqlite3.Row, include_secrets: bool = False) -> dict:
        out = {
            "profile_id": row["profile_id"],
            "provider": row["provider"],
            "client_id": row["client_id"],
            "has_secret": bool(row["client_secret"]),
            "updated_at": row["updated_at"],
        }
        if include_secrets:
            out["client_secret"] = row["client_secret"]
        return out

    def list_tracker_app_configs(self, profile_id: int, include_secrets: bool = False) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tracker_app_configs WHERE profile_id = ? ORDER BY provider",
                (profile_id,),
            ).fetchall()
        return {
            row["provider"]: self._tracker_app_dict(row, include_secrets=include_secrets)
            for row in rows
        }

    def get_tracker_app_config(self, profile_id: int, provider: str,
                               include_secrets: bool = False) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                (profile_id, str(provider or "").strip().lower()),
            ).fetchone()
        return self._tracker_app_dict(row, include_secrets=include_secrets) if row else None

    def upsert_tracker_app_config(
        self,
        profile_id: int,
        provider: str,
        *,
        client_id: str = "",
        client_secret: str = "",
        keep_existing_secret: bool = True,
    ) -> dict | None:
        clean_provider = str(provider or "").strip().lower()
        clean_id = str(client_id or "").strip()
        clean_secret = str(client_secret or "").strip()
        with self._lock, self._conn:
            profile_id = self._profile_or_default(profile_id)
            if not clean_id:
                self._conn.execute(
                    "DELETE FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                    (profile_id, clean_provider),
                )
                return None
            if not clean_secret and keep_existing_secret:
                prev = self._conn.execute(
                    "SELECT client_secret FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                    (profile_id, clean_provider),
                ).fetchone()
                if prev is not None:
                    clean_secret = str(prev["client_secret"] or "")
            now = time.time()
            self._conn.execute(
                """
                INSERT INTO tracker_app_configs (profile_id, provider, client_id, client_secret, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, provider) DO UPDATE SET
                    client_id=excluded.client_id,
                    client_secret=excluded.client_secret,
                    updated_at=excluded.updated_at
                """,
                (profile_id, clean_provider, clean_id, clean_secret, now),
            )
            row = self._conn.execute(
                "SELECT * FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                (profile_id, clean_provider),
            ).fetchone()
        return self._tracker_app_dict(row, include_secrets=False) if row else None

    def delete_tracker_app_config(self, profile_id: int, provider: str) -> bool:
        with self._lock, self._conn:
            removed = self._conn.execute(
                "DELETE FROM tracker_app_configs WHERE profile_id = ? AND provider = ?",
                (profile_id, str(provider or "").strip().lower()),
            ).rowcount
        return removed > 0

    def enqueue_tracker_job(self, profile_id: int, provider: str, video_id: str,
                          action: str, payload: dict) -> int:
        now = time.time()
        clean_provider = str(provider or "").strip().lower()
        encoded = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO tracker_queue (
                    profile_id, provider, video_id, action, payload_json,
                    attempts, next_retry_at, last_error, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, '', ?)
                ON CONFLICT(profile_id, provider, video_id) DO UPDATE SET
                    action=excluded.action,
                    payload_json=excluded.payload_json,
                    attempts=0,
                    next_retry_at=0,
                    last_error=''
                """,
                (profile_id, clean_provider, str(video_id), str(action), encoded, now),
            )
            row = self._conn.execute(
                "SELECT id FROM tracker_queue WHERE profile_id = ? AND provider = ? AND video_id = ?",
                (profile_id, clean_provider, str(video_id)),
            ).fetchone()
        return int(row["id"])

    def due_tracker_jobs(self, now: float | None = None, limit: int = 10) -> list[dict]:
        cutoff = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM tracker_queue
                WHERE next_retry_at <= ?
                ORDER BY next_retry_at, created_at
                LIMIT ?
                """,
                (cutoff, max(1, int(limit))),
            ).fetchall()
        jobs = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            jobs.append({
                "id": r["id"],
                "profile_id": r["profile_id"],
                "provider": r["provider"],
                "video_id": r["video_id"],
                "action": r["action"],
                "payload": payload if isinstance(payload, dict) else {},
                "attempts": r["attempts"],
                "next_retry_at": r["next_retry_at"],
                "last_error": r["last_error"],
                "created_at": r["created_at"],
            })
        return jobs

    def complete_tracker_job(self, job_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM tracker_queue WHERE id = ?", (job_id,))

    def fail_tracker_job(self, job_id: int, error: str, backoff_sec: float | None = None,
                         max_attempts: int = 6) -> bool:
        """Record failure with retry backoff; returns True if re-queued or False if dropped."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT attempts FROM tracker_queue WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return False
            attempts = int(row["attempts"]) + 1
            if attempts >= max_attempts:
                self._conn.execute("DELETE FROM tracker_queue WHERE id = ?", (job_id,))
                return False
            delay = (30.0 * (2 ** (attempts - 1))) if backoff_sec is None else max(1.0, float(backoff_sec))
            self._conn.execute(
                """
                UPDATE tracker_queue
                SET attempts = ?, next_retry_at = ?, last_error = ?
                WHERE id = ?
                """,
                (attempts, time.time() + min(delay, 3600.0), str(error or "")[:240], job_id),
            )
            return True

    def count_tracker_queue(self, profile_id: int | None = None) -> int:
        with self._lock:
            if profile_id is None:
                return int(self._conn.execute("SELECT COUNT(*) FROM tracker_queue").fetchone()[0])
            return int(self._conn.execute(
                "SELECT COUNT(*) FROM tracker_queue WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()[0])

    def mark_tracker_synced(self, profile_id: int, provider: str, video_id: str,
                            progress: int = 1) -> None:
        now = time.time()
        clean_provider = str(provider or "").strip().lower()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO tracker_state (profile_id, provider, video_id, synced_progress, synced_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, provider, video_id) DO UPDATE SET
                    synced_progress=MAX(tracker_state.synced_progress, excluded.synced_progress),
                    synced_at=excluded.synced_at
                """,
                (profile_id, clean_provider, str(video_id), int(progress), now),
            )

    def get_tracker_synced(self, profile_id: int, provider: str, video_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tracker_state WHERE profile_id = ? AND provider = ? AND video_id = ?",
                (profile_id, str(provider or "").strip().lower(), str(video_id)),
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict:
        return {
            "video_id": row["video_id"],
            "position": row["position"],
            "duration": row["duration"],
            "finished": bool(row["finished"]),
            "updated_at": row["updated_at"],
        }

    # --- Extensions (repos, installed sources, per-user access, library, progress) ---
    @staticmethod
    def _ext_repo_dict(row: sqlite3.Row) -> dict:
        try:
            manifest = json.loads(row["manifest_json"] or "{}")
        except json.JSONDecodeError:
            manifest = {}
        return {
            "id": row["id"],
            "name": row["name"],
            "url": row["url"],
            "enabled": bool(row["enabled"]),
            "last_synced_at": row["last_synced_at"],
            "last_error": row["last_error"],
            "manifest": manifest if isinstance(manifest, dict) else {},
        }

    def list_ext_repos(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ext_repos ORDER BY name, id").fetchall()
        return [self._ext_repo_dict(row) for row in rows]

    def get_ext_repo(self, repo_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ext_repos WHERE id = ?",
                (str(repo_id or "").strip(),),
            ).fetchone()
        return self._ext_repo_dict(row) if row else None

    def upsert_ext_repo(
        self,
        repo_id: str,
        name: str,
        url: str,
        *,
        enabled: bool = True,
        last_synced_at: float = 0.0,
        last_error: str = "",
        manifest: dict | None = None,
    ) -> dict:
        encoded = json.dumps(manifest if isinstance(manifest, dict) else {}, ensure_ascii=False)
        clean_id = str(repo_id or "").strip()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO ext_repos (id, name, url, enabled, last_synced_at, last_error, manifest_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    url=excluded.url,
                    enabled=excluded.enabled,
                    last_synced_at=excluded.last_synced_at,
                    last_error=excluded.last_error,
                    manifest_json=excluded.manifest_json
                """,
                (
                    clean_id,
                    str(name or clean_id).strip(),
                    str(url or "").strip(),
                    1 if enabled else 0,
                    float(last_synced_at or 0.0),
                    str(last_error or "")[:400],
                    encoded,
                ),
            )
            row = self._conn.execute("SELECT * FROM ext_repos WHERE id = ?", (clean_id,)).fetchone()
        return self._ext_repo_dict(row)

    def delete_ext_repo(self, repo_id: str) -> bool:
        with self._lock, self._conn:
            count = self._conn.execute(
                "DELETE FROM ext_repos WHERE id = ?",
                (str(repo_id or "").strip(),),
            ).rowcount
        return count > 0

    @staticmethod
    def _ext_installed_dict(row: sqlite3.Row) -> dict:
        def _load_json(raw: str, default):
            try:
                val = json.loads(raw or "")
                return val if isinstance(val, type(default)) else default
            except json.JSONDecodeError:
                return default

        return {
            "id": row["id"],
            "repo_id": row["repo_id"],
            "name": row["name"],
            "pkg": row["pkg"],
            "version": row["version"],
            "sdk_version": row["sdk_version"],
            "lang": row["lang"],
            "nsfw": bool(row["nsfw"]),
            "enabled": bool(row["enabled"]),
            "pinned": bool(row["pinned"]),
            "source_dir": row["source_dir"],
            "entry": row["entry"],
            "class_name": row["class_name"],
            "icon": row["icon"],
            "description": row["description"],
            "allowed_hosts": _load_json(row["allowed_hosts_json"], []),
            "strict_hosts": bool(row["strict_hosts"]),
            "required_packages": _load_json(row["required_packages_json"], []),
            "settings": _load_json(row["settings_json"], {}),
            "installed_at": row["installed_at"],
            "updated_at": row["updated_at"],
        }

    def list_installed_extensions(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ext_installed ORDER BY pinned DESC, name, id"
            ).fetchall()
        return [self._ext_installed_dict(row) for row in rows]

    def get_installed_extension(self, ext_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ext_installed WHERE id = ?",
                (str(ext_id or "").strip(),),
            ).fetchone()
        return self._ext_installed_dict(row) if row else None

    def upsert_installed_extension(
        self,
        *,
        ext_id: str,
        repo_id: str = "",
        name: str,
        pkg: str = "",
        version: str = "1.0.0",
        sdk_version: int = 1,
        lang: str = "en",
        nsfw: bool = False,
        enabled: bool = True,
        pinned: bool = False,
        source_dir: str,
        entry: str = "source.py",
        class_name: str = "",
        icon: str = "",
        description: str = "",
        allowed_hosts: list[str] | tuple[str, ...] = (),
        strict_hosts: bool = False,
        required_packages: list[str] | tuple[str, ...] = (),
        settings: dict | None = None,
        allowed_profile_ids: list[int] | None = None,
    ) -> dict:
        clean_id = str(ext_id or "").strip()
        now = time.time()
        hosts_json = json.dumps(list(allowed_hosts), ensure_ascii=False)
        pkgs_json = json.dumps(list(required_packages), ensure_ascii=False)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT settings_json, installed_at, enabled, pinned FROM ext_installed WHERE id = ?",
                (clean_id,),
            ).fetchone()
            is_new = existing is None
            if settings is not None:
                settings_json = json.dumps(settings, ensure_ascii=False)
            elif existing is not None:
                settings_json = existing["settings_json"]
            else:
                settings_json = "{}"
            eff_installed_at = now if existing is None else existing["installed_at"]
            eff_enabled = enabled if existing is None else bool(existing["enabled"])
            eff_pinned = pinned if existing is None else bool(existing["pinned"])

            self._conn.execute(
                """
                INSERT INTO ext_installed (
                    id, repo_id, name, pkg, version, sdk_version, lang, nsfw,
                    enabled, pinned, source_dir, entry, class_name, icon, description,
                    allowed_hosts_json, required_packages_json, settings_json,
                    installed_at, updated_at, strict_hosts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    repo_id=excluded.repo_id,
                    name=excluded.name,
                    pkg=excluded.pkg,
                    version=excluded.version,
                    sdk_version=excluded.sdk_version,
                    lang=excluded.lang,
                    nsfw=excluded.nsfw,
                    source_dir=excluded.source_dir,
                    entry=excluded.entry,
                    class_name=excluded.class_name,
                    icon=excluded.icon,
                    description=excluded.description,
                    allowed_hosts_json=excluded.allowed_hosts_json,
                    strict_hosts=excluded.strict_hosts,
                    required_packages_json=excluded.required_packages_json,
                    settings_json=excluded.settings_json,
                    updated_at=excluded.updated_at
                """,
                (
                    clean_id, str(repo_id or ""), str(name or clean_id), str(pkg or ""),
                    str(version or "1.0.0"), int(sdk_version or 1), str(lang or "en"),
                    1 if nsfw else 0, 1 if eff_enabled else 0, 1 if eff_pinned else 0,
                    str(source_dir), str(entry or "source.py"), str(class_name or ""),
                    str(icon or ""), str(description or ""),
                    hosts_json, pkgs_json, settings_json,
                    eff_installed_at, now, 1 if strict_hosts else 0,
                ),
            )

            # New extensions enable access for existing profiles by default (unless explicit
            # allowed_profile_ids was passed during install). Profiles created later get no row -> False.
            if allowed_profile_ids is not None:
                allowed_set = {int(pid) for pid in allowed_profile_ids}
                profile_rows = self._conn.execute("SELECT id FROM profiles").fetchall()
                for prow in profile_rows:
                    pid = int(prow["id"])
                    self._conn.execute(
                        """
                        INSERT INTO ext_user_access (ext_id, profile_id, allowed, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(ext_id, profile_id) DO UPDATE SET
                            allowed=excluded.allowed,
                            updated_at=excluded.updated_at
                        """,
                        (clean_id, pid, 1 if pid in allowed_set else 0, now),
                    )
            elif is_new:
                profile_rows = self._conn.execute("SELECT id FROM profiles").fetchall()
                for prow in profile_rows:
                    pid = int(prow["id"])
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO ext_user_access (ext_id, profile_id, allowed, updated_at)
                        VALUES (?, ?, 1, ?)
                        """,
                        (clean_id, pid, now),
                    )

            row = self._conn.execute("SELECT * FROM ext_installed WHERE id = ?", (clean_id,)).fetchone()
        return self._ext_installed_dict(row)

    def update_extension_flags(
        self,
        ext_id: str,
        *,
        enabled: bool | None = None,
        pinned: bool | None = None,
        settings: dict | None = None,
    ) -> dict | None:
        clean_id = str(ext_id or "").strip()
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM ext_installed WHERE id = ?", (clean_id,)).fetchone()
            if row is None:
                return None
            next_enabled = row["enabled"] if enabled is None else (1 if enabled else 0)
            next_pinned = row["pinned"] if pinned is None else (1 if pinned else 0)
            next_settings = row["settings_json"] if settings is None else json.dumps(settings, ensure_ascii=False)
            self._conn.execute(
                "UPDATE ext_installed SET enabled = ?, pinned = ?, settings_json = ?, updated_at = ? WHERE id = ?",
                (next_enabled, next_pinned, next_settings, now, clean_id),
            )
            updated = self._conn.execute("SELECT * FROM ext_installed WHERE id = ?", (clean_id,)).fetchone()
        return self._ext_installed_dict(updated) if updated else None

    def delete_installed_extension(self, ext_id: str) -> bool:
        clean_id = str(ext_id or "").strip()
        with self._lock, self._conn:
            removed = self._conn.execute("DELETE FROM ext_installed WHERE id = ?", (clean_id,)).rowcount
            self._conn.execute("DELETE FROM ext_user_access WHERE ext_id = ?", (clean_id,))
            self._conn.execute("DELETE FROM ext_library WHERE ext_id = ?", (clean_id,))
            self._conn.execute("DELETE FROM ext_episode_index WHERE ext_id = ?", (clean_id,))
            self._conn.execute("DELETE FROM ext_details_cache WHERE ext_id = ?", (clean_id,))
            self._conn.execute("DELETE FROM ext_progress WHERE ext_item_key LIKE ?", (f"ext:{clean_id}:%",))
            self._conn.execute("DELETE FROM ext_stream_preferences WHERE ext_id = ?", (clean_id,))
        return removed > 0

    def list_extension_access(self, ext_id: str) -> dict[int, bool]:
        clean_id = str(ext_id or "").strip()
        with self._lock:
            rows = self._conn.execute(
                "SELECT profile_id, allowed FROM ext_user_access WHERE ext_id = ?",
                (clean_id,),
            ).fetchall()
        return {int(row["profile_id"]): bool(row["allowed"]) for row in rows}

    def set_extension_access(self, ext_id: str, allowed_profile_ids: list[int]) -> dict[int, bool]:
        clean_id = str(ext_id or "").strip()
        allowed_set = {int(pid) for pid in allowed_profile_ids}
        now = time.time()
        with self._lock, self._conn:
            profile_rows = self._conn.execute("SELECT id FROM profiles").fetchall()
            for prow in profile_rows:
                pid = int(prow["id"])
                self._conn.execute(
                    """
                    INSERT INTO ext_user_access (ext_id, profile_id, allowed, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(ext_id, profile_id) DO UPDATE SET
                        allowed=excluded.allowed,
                        updated_at=excluded.updated_at
                    """,
                    (clean_id, pid, 1 if pid in allowed_set else 0, now),
                )
        return self.list_extension_access(clean_id)

    def set_profile_extension_access(self, profile_id: int, ext_id: str, allowed: bool) -> None:
        now = time.time()
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            self._conn.execute(
                """
                INSERT INTO ext_user_access (ext_id, profile_id, allowed, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(ext_id, profile_id) DO UPDATE SET
                    allowed=excluded.allowed,
                    updated_at=excluded.updated_at
                """,
                (str(ext_id or "").strip(), pid, 1 if allowed else 0, now),
            )

    def user_can_access_extension(self, profile_id: int, ext_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT allowed FROM ext_user_access WHERE ext_id = ? AND profile_id = ?",
                (str(ext_id or "").strip(), profile_id),
            ).fetchone()
        return bool(row and row["allowed"])

    def list_profile_extension_ids(self, profile_id: int) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ext_id FROM ext_user_access WHERE profile_id = ? AND allowed = 1",
                (profile_id,),
            ).fetchall()
        return {str(row["ext_id"]) for row in rows}

    # --- Extension library & episode progress --------------------------
    @staticmethod
    def _ext_library_dict(row: sqlite3.Row) -> dict:
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return {
            "profile_id": row["profile_id"],
            "ext_id": row["ext_id"],
            "item_id": row["item_id"],
            "title": row["title"],
            "poster_url": row["poster_url"],
            "media_type": row["media_type"],
            "status": row["status"],
            "category": row["category"],
            "meta": meta if isinstance(meta, dict) else {},
            "added_at": row["added_at"],
            "updated_at": row["updated_at"],
        }

    def list_ext_library(self, profile_id: int, ext_id: str | None = None) -> list[dict]:
        with self._lock:
            if ext_id:
                rows = self._conn.execute(
                    "SELECT * FROM ext_library WHERE profile_id = ? AND ext_id = ? ORDER BY updated_at DESC",
                    (profile_id, ext_id.strip()),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM ext_library WHERE profile_id = ? ORDER BY updated_at DESC",
                    (profile_id,),
                ).fetchall()
        return [self._ext_library_dict(row) for row in rows]

    def get_ext_library_item(self, profile_id: int, ext_id: str, item_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ext_library WHERE profile_id = ? AND ext_id = ? AND item_id = ?",
                (profile_id, ext_id.strip(), item_id),
            ).fetchone()
        return self._ext_library_dict(row) if row else None

    def upsert_ext_library(
        self,
        profile_id: int,
        ext_id: str,
        item_id: str,
        *,
        title: str,
        poster_url: str = "",
        media_type: str = "anime",
        status: str = "watching",
        category: str = "",
        meta: dict | None = None,
    ) -> dict:
        now = time.time()
        clean_ext = ext_id.strip()
        meta_json = json.dumps(meta if isinstance(meta, dict) else {}, ensure_ascii=False)
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            self._conn.execute(
                """
                INSERT INTO ext_library (
                    profile_id, ext_id, item_id, title, poster_url, media_type,
                    status, category, meta_json, added_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, ext_id, item_id) DO UPDATE SET
                    title=excluded.title,
                    poster_url=excluded.poster_url,
                    media_type=excluded.media_type,
                    status=excluded.status,
                    category=excluded.category,
                    meta_json=excluded.meta_json,
                    updated_at=excluded.updated_at
                """,
                (
                    pid, clean_ext, item_id, title, poster_url, media_type,
                    status, category, meta_json, now, now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM ext_library WHERE profile_id = ? AND ext_id = ? AND item_id = ?",
                (pid, clean_ext, item_id),
            ).fetchone()
        return self._ext_library_dict(row)

    def remove_ext_library(self, profile_id: int, ext_id: str, item_id: str) -> bool:
        with self._lock, self._conn:
            count = self._conn.execute(
                "DELETE FROM ext_library WHERE profile_id = ? AND ext_id = ? AND item_id = ?",
                (profile_id, ext_id.strip(), item_id),
            ).rowcount
        return count > 0

    def upsert_ext_episode_index(
        self,
        *,
        video_id: str,
        ext_id: str,
        item_id: str,
        item_key: str = "",
        episode_id: str,
        title: str = "",
        series_title: str = "",
        poster_url: str = "",
        season: int = 1,
        episode: float = 0.0,
        duration: float = 0.0,
        media_type: str = "",
    ) -> None:
        now = time.time()
        clean_type = str(media_type or "").strip().lower()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO ext_episode_index (
                    video_id, ext_id, item_id, item_key, episode_id, title, series_title,
                    poster_url, season, episode, duration, media_type, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    ext_id=excluded.ext_id,
                    item_id=excluded.item_id,
                    item_key=CASE WHEN excluded.item_key != '' THEN excluded.item_key ELSE ext_episode_index.item_key END,
                    episode_id=excluded.episode_id,
                    title=excluded.title,
                    series_title=excluded.series_title,
                    poster_url=excluded.poster_url,
                    season=excluded.season,
                    episode=excluded.episode,
                    duration=CASE WHEN excluded.duration > 0 THEN excluded.duration ELSE ext_episode_index.duration END,
                    media_type=CASE WHEN excluded.media_type != '' THEN excluded.media_type ELSE ext_episode_index.media_type END,
                    updated_at=excluded.updated_at
                """,
                (
                    video_id, ext_id.strip(), item_id, item_key, episode_id,
                    title, series_title, poster_url, int(season or 1),
                    float(episode or 0.0), float(duration or 0.0), clean_type, now,
                ),
            )

    def get_ext_episode_index(self, video_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ext_episode_index WHERE video_id = ?",
                (video_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_ext_episode_index_for_item(self, ext_id: str, item_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ext_episode_index WHERE ext_id = ? AND item_id = ? ORDER BY season, episode, rowid",
                (ext_id.strip(), item_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_ext_episodes_by_item_key(self, item_key: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ext_episode_index WHERE item_key = ? ORDER BY season, episode, rowid",
                (item_key,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_ext_details_cache(self, ext_item_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ext_details_cache WHERE ext_item_key = ?",
                (ext_item_key,),
            ).fetchone()
        if row is None:
            return None
        try:
            anime = json.loads(row["anime_json"] or "{}")
            episodes = json.loads(row["episodes_json"] or "[]")
        except json.JSONDecodeError:
            return None
        if not isinstance(anime, dict) or not isinstance(episodes, list):
            return None
        return {
            "ext_item_key": row["ext_item_key"],
            "ext_id": row["ext_id"],
            "item_id": row["item_id"],
            "anime": anime,
            "episodes": episodes,
            "episode_count": int(row["episode_count"] or len(episodes)),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def set_ext_details_cache(
        self,
        ext_item_key: str,
        *,
        ext_id: str,
        item_id: str,
        anime: dict,
        episodes: list[dict],
    ) -> float:
        now = time.time()
        anime_json = json.dumps(anime, ensure_ascii=False)
        episodes_json = json.dumps(episodes, ensure_ascii=False)
        ep_count = len(episodes)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO ext_details_cache (
                    ext_item_key, ext_id, item_id, anime_json, episodes_json,
                    episode_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ext_item_key) DO UPDATE SET
                    ext_id=excluded.ext_id,
                    item_id=excluded.item_id,
                    anime_json=excluded.anime_json,
                    episodes_json=excluded.episodes_json,
                    episode_count=excluded.episode_count,
                    updated_at=excluded.updated_at
                """,
                (ext_item_key, ext_id.strip(), item_id, anime_json, episodes_json, ep_count, now),
            )
        return now

    def list_ext_episode_counts(self, item_keys: list[str]) -> dict[str, int]:
        """Return known total episode counts per ``ext_item_key`` (cache preferred, index fallback)."""
        clean_keys = [k for k in dict.fromkeys(item_keys) if k]
        if not clean_keys:
            return {}
        placeholders = ",".join("?" for _ in clean_keys)
        counts: dict[str, int] = {}
        with self._lock:
            for row in self._conn.execute(
                f"SELECT item_key, COUNT(*) AS cnt FROM ext_episode_index "
                f"WHERE item_key IN ({placeholders}) GROUP BY item_key",
                tuple(clean_keys),
            ).fetchall():
                counts[row["item_key"]] = int(row["cnt"] or 0)
            for row in self._conn.execute(
                f"SELECT ext_item_key, episode_count FROM ext_details_cache "
                f"WHERE ext_item_key IN ({placeholders})",
                tuple(clean_keys),
            ).fetchall():
                counts[row["ext_item_key"]] = int(row["episode_count"] or 0)
        return counts

    def list_ext_watched_counts(self, profile_id: int, item_keys: list[str]) -> dict[str, int]:
        """Return finished episode counts per ``ext_item_key`` for one profile."""
        clean_keys = [k for k in dict.fromkeys(item_keys) if k]
        if not clean_keys:
            return {}
        placeholders = ",".join("?" for _ in clean_keys)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT ext_item_key, COUNT(*) AS cnt FROM ext_progress "
                f"WHERE profile_id = ? AND finished = 1 AND ext_item_key IN ({placeholders}) "
                f"GROUP BY ext_item_key",
                (profile_id, *clean_keys),
            ).fetchall()
        return {row["ext_item_key"]: int(row["cnt"] or 0) for row in rows}

    @staticmethod
    def _ext_progress_dict(row: sqlite3.Row) -> dict:
        return {
            "profile_id": row["profile_id"],
            "ext_item_key": row["ext_item_key"],
            "episode_id": row["episode_id"],
            "video_id": row["video_id"],
            "title": row["title"],
            "series_title": row["series_title"],
            "season": row["season"],
            "episode": row["episode"],
            "position": row["position"],
            "duration": row["duration"],
            "finished": bool(row["finished"]),
            "updated_at": row["updated_at"],
        }

    def upsert_ext_progress(
        self,
        profile_id: int,
        *,
        ext_item_key: str,
        episode_id: str,
        video_id: str,
        position: float,
        duration: float = 0.0,
        finished: bool = False,
        title: str = "",
        series_title: str = "",
        season: int = 1,
        episode: float = 0.0,
    ) -> dict:
        now = time.time()
        clean_pos = max(0.0, float(position or 0.0))
        clean_dur = max(0.0, float(duration or 0.0))
        is_finished = bool(finished) or (clean_dur > 0 and clean_pos >= clean_dur - 15)
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            self._conn.execute(
                """
                INSERT INTO ext_progress (
                    profile_id, ext_item_key, episode_id, video_id, title, series_title,
                    season, episode, position, duration, finished, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, video_id) DO UPDATE SET
                    ext_item_key=excluded.ext_item_key,
                    episode_id=excluded.episode_id,
                    title=CASE WHEN excluded.title != '' THEN excluded.title ELSE ext_progress.title END,
                    series_title=CASE WHEN excluded.series_title != '' THEN excluded.series_title ELSE ext_progress.series_title END,
                    season=excluded.season,
                    episode=excluded.episode,
                    position=excluded.position,
                    duration=CASE WHEN excluded.duration > 0 THEN excluded.duration ELSE ext_progress.duration END,
                    finished=excluded.finished,
                    updated_at=excluded.updated_at
                """,
                (
                    pid, ext_item_key, episode_id, video_id, title, series_title,
                    int(season or 1), float(episode or 0.0), clean_pos, clean_dur,
                    1 if is_finished else 0, now,
                ),
            )
            self._progress_version += 1
            row = self._conn.execute(
                "SELECT * FROM ext_progress WHERE profile_id = ? AND video_id = ?",
                (pid, video_id),
            ).fetchone()
        return self._ext_progress_dict(row)

    def get_ext_progress(self, profile_id: int, video_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ext_progress WHERE profile_id = ? AND video_id = ?",
                (profile_id, video_id),
            ).fetchone()
        return self._ext_progress_dict(row) if row else None

    def list_ext_progress_for_item(self, profile_id: int, ext_item_key: str) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ext_progress WHERE profile_id = ? AND ext_item_key = ?",
                (profile_id, ext_item_key),
            ).fetchall()
        out: dict[str, dict] = {}
        for row in rows:
            item = self._ext_progress_dict(row)
            out[row["video_id"]] = item
        return out

    def list_recent_ext_progress(self, profile_id: int, limit: int = 12) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ext_progress WHERE profile_id = ? ORDER BY updated_at DESC LIMIT ?",
                (profile_id, max(1, int(limit))),
            ).fetchall()
        return [self._ext_progress_dict(row) for row in rows]

    def migrate_ext_item(
        self,
        profile_id: int,
        *,
        old_ext_id: str,
        old_item_id: str,
        old_item_key: str,
        new_ext_id: str,
        new_item_id: str,
        new_item_key: str,
        new_title: str,
        new_poster_url: str = "",
        new_media_type: str = "anime",
        new_episodes: list[dict],
    ) -> dict:
        """Atomically migrate a library title, watch progress, and tracker links.

        Matches old watched/in-progress episodes onto ``new_episodes`` by
        ``(season, episode)`` (falling back to ``episode`` number when unambiguous),
        preserves the furthest watch state on conflicts, and deletes old duplicate
        library/progress rows so only one entry remains.
        """
        now = time.time()
        clean_old_ext = old_ext_id.strip()
        clean_new_ext = new_ext_id.strip()

        by_season_ep: dict[tuple[int, float], dict] = {}
        by_ep: dict[float, dict] = {}
        for ep in new_episodes:
            s = int(ep.get("season_number") or ep.get("season") or 1)
            e = float(ep.get("episode_number") if ep.get("episode_number") is not None else (ep.get("episode") or 0.0))
            by_season_ep[(s, e)] = ep
            if e not in by_ep:
                by_ep[e] = ep

        migrated_eps = 0
        dropped_eps = 0
        tracker_moved = 0
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            old_lib = self._conn.execute(
                "SELECT * FROM ext_library WHERE profile_id = ? AND ext_id = ? AND item_id = ?",
                (pid, clean_old_ext, old_item_id),
            ).fetchone()

            # Gather all progress rows tied to the old item key (and any indexed rows under old_item_id).
            old_prog_rows = self._conn.execute(
                "SELECT * FROM ext_progress WHERE profile_id = ? AND ("
                "ext_item_key = ? OR video_id IN ("
                "SELECT video_id FROM ext_episode_index WHERE ext_id = ? AND item_id = ?))",
                (pid, old_item_key, clean_old_ext, old_item_id),
            ).fetchall()

            for row in old_prog_rows:
                old_vid = row["video_id"]
                s = int(row["season"] or 1)
                e = float(row["episode"] or 0.0)
                target = by_season_ep.get((s, e)) or (by_ep.get(e) if e > 0 else None)
                if target is None or not target.get("video_id"):
                    dropped_eps += 1
                    continue
                new_vid = target["video_id"]
                new_ep_id = str(target.get("id") or target.get("episode_id") or new_vid)
                new_ep_title = str(target.get("title") or row["title"] or "")
                new_s = int(target.get("season_number") or target.get("season") or s)
                new_e = float(target.get("episode_number") if target.get("episode_number") is not None else e)
                new_dur = float(target.get("duration") or row["duration"] or 0.0)

                existing_new = self._conn.execute(
                    "SELECT position, duration, finished, updated_at FROM ext_progress "
                    "WHERE profile_id = ? AND video_id = ?",
                    (pid, new_vid),
                ).fetchone()
                old_pos = float(row["position"] or 0.0)
                old_fin = bool(row["finished"])
                old_upd = float(row["updated_at"] or now)
                if existing_new is not None:
                    merged_fin = old_fin or bool(existing_new["finished"])
                    merged_pos = max(old_pos, float(existing_new["position"] or 0.0))
                    merged_dur = max(new_dur, float(existing_new["duration"] or 0.0))
                    merged_upd = max(old_upd, float(existing_new["updated_at"] or 0.0))
                else:
                    merged_fin = old_fin
                    merged_pos = old_pos
                    merged_dur = new_dur
                    merged_upd = old_upd

                self._conn.execute(
                    """
                    INSERT INTO ext_progress (
                        profile_id, ext_item_key, episode_id, video_id, title, series_title,
                        season, episode, position, duration, finished, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id, video_id) DO UPDATE SET
                        ext_item_key=excluded.ext_item_key,
                        episode_id=excluded.episode_id,
                        title=CASE WHEN excluded.title != '' THEN excluded.title ELSE ext_progress.title END,
                        series_title=excluded.series_title,
                        season=excluded.season,
                        episode=excluded.episode,
                        position=excluded.position,
                        duration=excluded.duration,
                        finished=excluded.finished,
                        updated_at=excluded.updated_at
                    """,
                    (
                        pid, new_item_key, new_ep_id, new_vid, new_ep_title,
                        new_title, new_s, new_e, merged_pos, merged_dur,
                        1 if merged_fin else 0, merged_upd,
                    ),
                )
                if old_vid != new_vid:
                    self._conn.execute(
                        "DELETE FROM ext_progress WHERE profile_id = ? AND video_id = ?",
                        (pid, old_vid),
                    )
                migrated_eps += 1

            # Remove any remaining unmatched old rows when migrating to a different key.
            if old_item_key != new_item_key:
                self._conn.execute(
                    "DELETE FROM ext_progress WHERE profile_id = ? AND ext_item_key = ?",
                    (pid, old_item_key),
                )

            # Move library row while preserving status, category, and original added_at.
            if old_lib is not None or (clean_old_ext == clean_new_ext and old_item_id == new_item_id):
                status = old_lib["status"] if old_lib is not None else "watching"
                category = old_lib["category"] if old_lib is not None else ""
                added_at = float(old_lib["added_at"]) if old_lib is not None else now
                meta_json = old_lib["meta_json"] if old_lib is not None else "{}"
                self._conn.execute(
                    """
                    INSERT INTO ext_library (
                        profile_id, ext_id, item_id, title, poster_url, media_type,
                        status, category, meta_json, added_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id, ext_id, item_id) DO UPDATE SET
                        title=excluded.title,
                        poster_url=CASE WHEN excluded.poster_url != '' THEN excluded.poster_url ELSE ext_library.poster_url END,
                        media_type=excluded.media_type,
                        status=excluded.status,
                        category=excluded.category,
                        updated_at=excluded.updated_at
                    """,
                    (
                        pid, clean_new_ext, new_item_id, new_title, new_poster_url,
                        new_media_type, status, category, meta_json, added_at, now,
                    ),
                )
                if (clean_old_ext, old_item_id) != (clean_new_ext, new_item_id):
                    self._conn.execute(
                        "DELETE FROM ext_library WHERE profile_id = ? AND ext_id = ? AND item_id = ?",
                        (pid, clean_old_ext, old_item_id),
                    )

            # Move tracker links from old_item_key -> new_item_key.
            if old_item_key != new_item_key:
                old_links = self._conn.execute(
                    "SELECT * FROM tracker_links WHERE profile_id = ? AND item_key = ?",
                    (pid, old_item_key),
                ).fetchall()
                for link in old_links:
                    conflict = self._conn.execute(
                        "SELECT 1 FROM tracker_links WHERE profile_id = ? AND item_key = ? AND provider = ?",
                        (pid, new_item_key, link["provider"]),
                    ).fetchone()
                    if conflict is None:
                        self._conn.execute(
                            "UPDATE tracker_links SET item_key = ?, updated_at = ? "
                            "WHERE profile_id = ? AND item_key = ? AND provider = ?",
                            (new_item_key, now, pid, old_item_key, link["provider"]),
                        )
                        tracker_moved += 1
                    else:
                        self._conn.execute(
                            "DELETE FROM tracker_links WHERE profile_id = ? AND item_key = ? AND provider = ?",
                            (pid, old_item_key, link["provider"]),
                        )

            self._progress_version += 1

        return {
            "ok": True,
            "old_key": old_item_key,
            "new_key": new_item_key,
            "new_ext_id": clean_new_ext,
            "new_item_id": new_item_id,
            "new_title": new_title,
            "migrated_episodes": migrated_eps,
            "dropped_episodes": dropped_eps,
            "tracker_links_moved": tracker_moved,
        }

    def get_ext_stream_preferences(self, profile_id: int, ext_id: str) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT server_id, audio_type, quality FROM ext_stream_preferences "
                "WHERE profile_id = ? AND ext_id = ?",
                (profile_id, ext_id.strip()),
            ).fetchone()
        return dict(row) if row else {"server_id": "", "audio_type": "", "quality": ""}

    def set_ext_stream_preferences(
        self,
        profile_id: int,
        ext_id: str,
        *,
        server_id: str,
        audio_type: str,
        quality: str,
    ) -> dict:
        now = time.time()
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            self._conn.execute(
                """
                INSERT INTO ext_stream_preferences (
                    profile_id, ext_id, server_id, audio_type, quality, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, ext_id) DO UPDATE SET
                    server_id=excluded.server_id,
                    audio_type=excluded.audio_type,
                    quality=excluded.quality,
                    updated_at=excluded.updated_at
                """,
                (pid, ext_id.strip(), server_id, audio_type, quality, now),
            )
        return {
            "server_id": server_id,
            "audio_type": audio_type,
            "quality": quality,
        }

    # --- Metadata Edit Suggestions (Admin Approval Queue) --------------
    def create_identify_suggestion(
        self,
        profile_id: int,
        *,
        submitted_by: str,
        video_id: str,
        dir_index: int | None,
        folder: str,
        scope: str,
        current_title: str,
        current_kind: str,
        current_year: int | None,
        suggested_title: str,
        suggested_kind: str,
        suggested_year: int | None,
        poster_url: str = "",
        backdrop_url: str = "",
        note: str = "",
    ) -> dict:
        now = time.time()
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            cur = self._conn.execute(
                """
                INSERT INTO identify_suggestions (
                    profile_id, submitted_by, video_id, dir_index, folder, scope,
                    current_title, current_kind, current_year,
                    suggested_title, suggested_kind, suggested_year,
                    poster_url, backdrop_url, note, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    pid,
                    str(submitted_by or "")[:80],
                    str(video_id or ""),
                    int(dir_index) if dir_index is not None else None,
                    str(folder or "")[:500],
                    str(scope or "folder"),
                    str(current_title or "")[:300],
                    str(current_kind or "")[:32],
                    int(current_year) if current_year is not None else None,
                    str(suggested_title or "")[:300],
                    str(suggested_kind or "")[:32],
                    int(suggested_year) if suggested_year is not None else None,
                    str(poster_url or "")[:1000],
                    str(backdrop_url or "")[:1000],
                    str(note or "")[:500],
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM identify_suggestions WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        return dict(row)

    def get_identify_suggestion(self, suggestion_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM identify_suggestions WHERE id = ?",
                (int(suggestion_id),),
            ).fetchone()
        return dict(row) if row else None

    def list_identify_suggestions(self, status: str = "pending", limit: int = 100) -> list[dict]:
        clean_status = str(status or "pending").strip().lower()
        eff_limit = max(1, min(int(limit), 200))
        with self._lock:
            if clean_status == "all":
                rows = self._conn.execute(
                    "SELECT * FROM identify_suggestions ORDER BY created_at DESC LIMIT ?",
                    (eff_limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM identify_suggestions WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (clean_status, eff_limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def count_pending_identify_suggestions(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM identify_suggestions WHERE status = 'pending'"
            ).fetchone()
        return int(row[0]) if row else 0

    def resolve_identify_suggestion(
        self,
        suggestion_id: int,
        status: str,
        review_note: str = "",
    ) -> dict | None:
        if status not in ("approved", "rejected"):
            raise ValueError("Invalid suggestion status")
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE identify_suggestions
                SET status = ?, review_note = ?, reviewed_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (status, str(review_note or "")[:500], now, int(suggestion_id)),
            )
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM identify_suggestions WHERE id = ?",
                (int(suggestion_id),),
            ).fetchone()
        return dict(row) if row else None

    # --- Music Playlists & Per-Viewer Playback State -------------------
    def list_music_playlists(self, profile_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, profile_id, name, created_at, updated_at "
                "FROM music_playlists WHERE profile_id = ? ORDER BY name COLLATE NOCASE, id",
                (int(profile_id),),
            ).fetchall()
            out: list[dict] = []
            for row in rows:
                items = self._conn.execute(
                    "SELECT track_id FROM music_playlist_items "
                    "WHERE playlist_id = ? ORDER BY position, track_id",
                    (row["id"],),
                ).fetchall()
                item = dict(row)
                item["track_ids"] = [r["track_id"] for r in items]
                out.append(item)
        return out

    def _get_music_playlist_locked(self, profile_id: int, playlist_id: int) -> dict | None:
        row = self._conn.execute(
            "SELECT id, profile_id, name, created_at, updated_at "
            "FROM music_playlists WHERE id = ? AND profile_id = ?",
            (int(playlist_id), int(profile_id)),
        ).fetchone()
        if row is None:
            return None
        items = self._conn.execute(
            "SELECT track_id FROM music_playlist_items "
            "WHERE playlist_id = ? ORDER BY position, track_id",
            (row["id"],),
        ).fetchall()
        data = dict(row)
        data["track_ids"] = [r["track_id"] for r in items]
        return data

    def create_music_playlist(self, profile_id: int, name: str) -> dict:
        clean = str(name or "").strip()[:120]
        if not clean:
            raise ValueError("Playlist name is required")
        now = time.time()
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            cur = self._conn.execute(
                "INSERT INTO music_playlists (profile_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (pid, clean, now, now),
            )
            return self._get_music_playlist_locked(pid, cur.lastrowid)

    def rename_music_playlist(self, profile_id: int, playlist_id: int, name: str) -> dict | None:
        clean = str(name or "").strip()[:120]
        if not clean:
            raise ValueError("Playlist name is required")
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE music_playlists SET name = ?, updated_at = ? WHERE id = ? AND profile_id = ?",
                (clean, now, int(playlist_id), int(profile_id)),
            )
            if cur.rowcount == 0:
                return None
            return self._get_music_playlist_locked(profile_id, playlist_id)

    def delete_music_playlist(self, profile_id: int, playlist_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM music_playlists WHERE id = ? AND profile_id = ?",
                (int(playlist_id), int(profile_id)),
            )
            if cur.rowcount == 0:
                return False
            self._conn.execute("DELETE FROM music_playlist_items WHERE playlist_id = ?", (int(playlist_id),))
            return True

    def add_music_playlist_track(self, profile_id: int, playlist_id: int, track_id: str) -> dict | None:
        clean_track = str(track_id or "").strip()
        if not clean_track:
            return None
        now = time.time()
        with self._lock, self._conn:
            owned = self._conn.execute(
                "SELECT 1 FROM music_playlists WHERE id = ? AND profile_id = ?",
                (int(playlist_id), int(profile_id)),
            ).fetchone()
            if owned is None:
                return None
            max_pos = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) FROM music_playlist_items WHERE playlist_id = ?",
                (int(playlist_id),),
            ).fetchone()[0]
            self._conn.execute(
                "INSERT OR IGNORE INTO music_playlist_items (playlist_id, track_id, position) VALUES (?, ?, ?)",
                (int(playlist_id), clean_track, int(max_pos) + 1),
            )
            self._conn.execute(
                "UPDATE music_playlists SET updated_at = ? WHERE id = ?",
                (now, int(playlist_id)),
            )
            return self._get_music_playlist_locked(profile_id, playlist_id)

    def remove_music_playlist_track(self, profile_id: int, playlist_id: int, track_id: str) -> dict | None:
        now = time.time()
        with self._lock, self._conn:
            owned = self._conn.execute(
                "SELECT 1 FROM music_playlists WHERE id = ? AND profile_id = ?",
                (int(playlist_id), int(profile_id)),
            ).fetchone()
            if owned is None:
                return None
            self._conn.execute(
                "DELETE FROM music_playlist_items WHERE playlist_id = ? AND track_id = ?",
                (int(playlist_id), str(track_id or "").strip()),
            )
            self._conn.execute(
                "UPDATE music_playlists SET updated_at = ? WHERE id = ?",
                (now, int(playlist_id)),
            )
            return self._get_music_playlist_locked(profile_id, playlist_id)

    def get_music_state(self, profile_id: int) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_track_id, position, volume, shuffle, repeat_mode, updated_at "
                "FROM music_state WHERE profile_id = ?",
                (int(profile_id),),
            ).fetchone()
        if row is None:
            return {
                "last_track_id": "",
                "position": 0.0,
                "volume": 1.0,
                "shuffle": False,
                "repeat_mode": "off",
            }
        data = dict(row)
        data["shuffle"] = bool(data["shuffle"])
        return data

    def save_music_state(
        self,
        profile_id: int,
        *,
        last_track_id: str = "",
        position: float = 0.0,
        volume: float = 1.0,
        shuffle: bool = False,
        repeat_mode: str = "off",
    ) -> dict:
        eff_repeat = repeat_mode if repeat_mode in ("off", "all", "one") else "off"
        eff_vol = max(0.0, min(1.0, float(volume)))
        eff_pos = max(0.0, float(position))
        now = time.time()
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            self._conn.execute(
                """
                INSERT INTO music_state (
                    profile_id, last_track_id, position, volume, shuffle, repeat_mode, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    last_track_id=excluded.last_track_id,
                    position=excluded.position,
                    volume=excluded.volume,
                    shuffle=excluded.shuffle,
                    repeat_mode=excluded.repeat_mode,
                    updated_at=excluded.updated_at
                """,
                (pid, str(last_track_id or "")[:64], eff_pos, eff_vol, 1 if shuffle else 0, eff_repeat, now),
            )
        return {
            "last_track_id": str(last_track_id or "")[:64],
            "position": eff_pos,
            "volume": eff_vol,
            "shuffle": bool(shuffle),
            "repeat_mode": eff_repeat,
        }

    # --- Books & Comics Per-Viewer Reading Progress --------------------
    def get_book_progress(self, profile_id: int, book_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM book_progress WHERE profile_id = ? AND book_id = ?",
                (int(profile_id), str(book_id or "")),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["finished"] = bool(data["finished"])
        return data

    def all_book_progress(self, profile_id: int) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM book_progress WHERE profile_id = ?",
                (int(profile_id),),
            ).fetchall()
        out: dict[str, dict] = {}
        for row in rows:
            data = dict(row)
            data["finished"] = bool(data["finished"])
            out[data["book_id"]] = data
        return out

    def save_book_progress(
        self,
        profile_id: int,
        book_id: str,
        *,
        page_number: int,
        total_pages: int,
        reading_mode: str = "single",
        direction: str = "ltr",
        finished: bool | None = None,
    ) -> dict:
        eff_total = max(0, int(total_pages or 0))
        eff_page = max(1, min(int(page_number or 1), eff_total)) if eff_total > 0 else max(1, int(page_number or 1))
        eff_mode = reading_mode if reading_mode in ("single", "double", "webtoon") else "single"
        eff_dir = direction if direction in ("ltr", "rtl") else "ltr"
        percent = round((eff_page / eff_total) * 100.0, 1) if eff_total > 0 else 0.0
        eff_finished = bool(finished) if finished is not None else (eff_total > 0 and eff_page >= eff_total)
        now = time.time()
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            self._conn.execute(
                """
                INSERT INTO book_progress (
                    profile_id, book_id, page_number, total_pages, percent,
                    reading_mode, direction, finished, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, book_id) DO UPDATE SET
                    page_number=excluded.page_number,
                    total_pages=excluded.total_pages,
                    percent=excluded.percent,
                    reading_mode=excluded.reading_mode,
                    direction=excluded.direction,
                    finished=excluded.finished,
                    updated_at=excluded.updated_at
                """,
                (pid, str(book_id), eff_page, eff_total, percent, eff_mode, eff_dir, 1 if eff_finished else 0, now),
            )
        return {
            "profile_id": pid,
            "book_id": str(book_id),
            "page_number": eff_page,
            "total_pages": eff_total,
            "percent": percent,
            "reading_mode": eff_mode,
            "direction": eff_dir,
            "finished": eff_finished,
            "updated_at": now,
        }

    # --- Books & Comics Per-Viewer Bookmarks ---------------------------
    def list_book_bookmarks(self, profile_id: int, book_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, profile_id, book_id, page_number, label, created_at
                FROM book_bookmarks
                WHERE profile_id = ? AND book_id = ?
                ORDER BY page_number ASC, id ASC
                """,
                (int(profile_id), str(book_id or "")),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_book_bookmark(
        self,
        profile_id: int,
        book_id: str,
        page_number: int,
        label: str = "",
    ) -> dict:
        clean_page = max(1, int(page_number or 1))
        clean_label = str(label or "").strip()[:120]
        now = time.time()
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            existing = self._conn.execute(
                "SELECT id FROM book_bookmarks WHERE profile_id = ? AND book_id = ? AND page_number = ?",
                (pid, str(book_id or ""), clean_page),
            ).fetchone()
            if existing is not None:
                bm_id = int(existing["id"])
                if clean_label:
                    self._conn.execute(
                        "UPDATE book_bookmarks SET label = ? WHERE id = ?",
                        (clean_label, bm_id),
                    )
            else:
                cur = self._conn.execute(
                    """
                    INSERT INTO book_bookmarks (profile_id, book_id, page_number, label, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (pid, str(book_id or ""), clean_page, clean_label, now),
                )
                bm_id = int(cur.lastrowid)
        return {
            "id": bm_id,
            "profile_id": pid,
            "book_id": str(book_id or ""),
            "page_number": clean_page,
            "label": clean_label,
            "created_at": now,
        }

    def delete_book_bookmark(self, profile_id: int, bookmark_id: int) -> bool:
        with self._lock, self._conn:
            pid = self._profile_or_default(profile_id)
            cur = self._conn.execute(
                "DELETE FROM book_bookmarks WHERE id = ? AND profile_id = ?",
                (int(bookmark_id), pid),
            )
            return cur.rowcount > 0
