"""SQLite schema creation, permissions, and legacy database migration helpers."""

from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)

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



def prepare_profiles(conn: sqlite3.Connection, default_profile_name: str) -> None:
    """Create the profile tables, moving single-viewer progress to the first profile."""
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
                         (default_profile_name, time.time()))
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
            log.info("Watch history moved to the %s profile", default_profile_name)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise



def init_schema(conn: sqlite3.Connection) -> None:
    """Create all LiteJelly tables and indexes idempotently."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS media_identity (
            root TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            video_id TEXT NOT NULL UNIQUE,
            PRIMARY KEY (root, relative_path)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS library_cache (
            video_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    conn.execute("""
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
    conn.execute("""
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_preferences (
            profile_id  INTEGER NOT NULL,
            pref_key    TEXT NOT NULL,
            pref_value  TEXT NOT NULL,
            updated_at  REAL NOT NULL,
            PRIMARY KEY (profile_id, pref_key)
        )
    """)
    conn.execute("""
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tracker_app_configs (
            profile_id    INTEGER NOT NULL,
            provider      TEXT NOT NULL,
            client_id     TEXT NOT NULL DEFAULT '',
            client_secret TEXT NOT NULL DEFAULT '',
            updated_at    REAL NOT NULL,
            PRIMARY KEY (profile_id, provider)
        )
    """)
    conn.execute("""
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
    conn.execute("DROP TABLE IF EXISTS tracker_mappings")
    conn.execute("""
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tracker_state (
            profile_id      INTEGER NOT NULL,
            provider        TEXT NOT NULL,
            video_id        TEXT NOT NULL,
            synced_progress INTEGER NOT NULL DEFAULT 0,
            synced_at       REAL NOT NULL,
            PRIMARY KEY (profile_id, provider, video_id)
        )
    """)
    conn.execute("""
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
    conn.execute("""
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ext_user_access (
            ext_id     TEXT NOT NULL,
            profile_id INTEGER NOT NULL,
            allowed    INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY (ext_id, profile_id)
        )
    """)
    conn.execute("""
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
    conn.execute("""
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
    conn.execute("""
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
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "can_download_subtitles" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN can_download_subtitles INTEGER NOT NULL DEFAULT 1")
    ext_inst_cols = {row[1] for row in conn.execute("PRAGMA table_info(ext_installed)")}
    if "strict_hosts" not in ext_inst_cols:
        conn.execute("ALTER TABLE ext_installed ADD COLUMN strict_hosts INTEGER NOT NULL DEFAULT 0")
    ext_ep_cols = {row[1] for row in conn.execute("PRAGMA table_info(ext_episode_index)")}
    if "item_key" not in ext_ep_cols:
        conn.execute("ALTER TABLE ext_episode_index ADD COLUMN item_key TEXT NOT NULL DEFAULT ''")
    if "media_type" not in ext_ep_cols:
        conn.execute("ALTER TABLE ext_episode_index ADD COLUMN media_type TEXT NOT NULL DEFAULT ''")
    conn.execute("""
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ext_stream_preferences (
            profile_id  INTEGER NOT NULL,
            ext_id      TEXT NOT NULL,
            server_id   TEXT NOT NULL DEFAULT '',
            audio_type  TEXT NOT NULL DEFAULT '',
            quality     TEXT NOT NULL DEFAULT '',
            direct_play TEXT NOT NULL DEFAULT '',
            updated_at  REAL NOT NULL,
            PRIMARY KEY (profile_id, ext_id)
        )
    """)
    ext_pref_cols = {row[1] for row in conn.execute("PRAGMA table_info(ext_stream_preferences)")}
    if "direct_play" not in ext_pref_cols:
        conn.execute("ALTER TABLE ext_stream_preferences ADD COLUMN direct_play TEXT NOT NULL DEFAULT ''")
    conn.execute("""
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS music_playlists (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id INTEGER NOT NULL,
            name       TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS music_playlist_items (
            playlist_id INTEGER NOT NULL,
            track_id    TEXT NOT NULL,
            position    INTEGER NOT NULL,
            PRIMARY KEY (playlist_id, track_id)
        )
    """)
    conn.execute("""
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
    conn.execute("""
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS book_bookmarks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id  INTEGER NOT NULL,
            book_id     TEXT NOT NULL,
            page_number INTEGER NOT NULL DEFAULT 1,
            label       TEXT NOT NULL DEFAULT '',
            created_at  REAL NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_book_bookmarks_lookup ON book_bookmarks(profile_id, book_id, page_number)"
    )
    conn.commit()
