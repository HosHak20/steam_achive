import sqlite3
from contextlib import contextmanager
from config import DB_PATH


def get_conn():
    conn = sqlite3.connect(str(DB_PATH), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL allows the web process to read while a background sync writes.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


# A small helper for one-off queries
@contextmanager
def db():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _table_columns(conn, table: str) -> set[str]:
    try:
        return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.DatabaseError:
        return set()


def _migrate(conn):
    """Additive migrations for databases created by earlier versions."""
    meta_cols = _table_columns(conn, "achievement_meta")
    if meta_cols and "guide_screenshots_json" not in meta_cols:
        conn.execute("ALTER TABLE achievement_meta ADD COLUMN guide_screenshots_json TEXT")
    if meta_cols and "guide_manual" not in meta_cols:
        conn.execute("ALTER TABLE achievement_meta ADD COLUMN guide_manual INTEGER NOT NULL DEFAULT 0")
    if meta_cols and "guide_status" not in meta_cols:
        conn.execute("ALTER TABLE achievement_meta ADD COLUMN guide_status TEXT")
    if meta_cols and "guide_reason" not in meta_cols:
        conn.execute("ALTER TABLE achievement_meta ADD COLUMN guide_reason TEXT")
    if meta_cols and "guide_checked_at" not in meta_cols:
        conn.execute("ALTER TABLE achievement_meta ADD COLUMN guide_checked_at TEXT")

    game_cols = _table_columns(conn, "games")
    if game_cols and "store_price" not in game_cols:
        # Reserved for future use; kept explicit so older DBs stay compatible.
        pass


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            steam_id TEXT NOT NULL UNIQUE,
            api_key TEXT NOT NULL,
            persona_name TEXT,
            avatar TEXT,
            profile_url TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS games (
            user_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            name TEXT NOT NULL,
            playtime_forever INTEGER NOT NULL DEFAULT 0,
            icon_url TEXT,
            header_image TEXT,
            genres_json TEXT DEFAULT '[]',
            dlc_json TEXT DEFAULT '[]',
            has_achievements INTEGER NOT NULL DEFAULT 0,
            total_achievements INTEGER NOT NULL DEFAULT 0,
            unlocked_achievements INTEGER NOT NULL DEFAULT 0,
            achievable_total INTEGER NOT NULL DEFAULT 0,
            unlocked_achievable INTEGER NOT NULL DEFAULT 0,
            completion_pct REAL NOT NULL DEFAULT 0,
            achievable_pct REAL NOT NULL DEFAULT 0,
            last_played INTEGER,
            is_wishlist INTEGER NOT NULL DEFAULT 0,
            manual_completed INTEGER NOT NULL DEFAULT 0,
            now_playing INTEGER NOT NULL DEFAULT 0,
            hltb_main_hours REAL,
            hltb_source TEXT,
            hltb_cached_at TEXT,
            store_cached_at TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, appid, is_wishlist),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS achievements (
            user_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            api_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            description TEXT,
            hidden INTEGER NOT NULL DEFAULT 0,
            icon TEXT,
            icon_gray TEXT,
            icon_local TEXT,
            icon_gray_local TEXT,
            achieved INTEGER NOT NULL DEFAULT 0,
            unlock_time INTEGER,
            unachievable INTEGER NOT NULL DEFAULT 0,
            unachievable_reason TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, appid, api_name),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS achievement_meta (
            user_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            api_name TEXT NOT NULL,
            guide_ru TEXT,
            guide_en TEXT,
            guide_source TEXT,
            guide_url TEXT,
            lifehacks_json TEXT,
            guide_cached_at TEXT,
            checklist_json TEXT,
            guide_screenshots_json TEXT,
            guide_manual INTEGER NOT NULL DEFAULT 0,
            guide_status TEXT,
            guide_reason TEXT,
            guide_checked_at TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, appid, api_name),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS screenshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            api_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            original_name TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS progress_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            snapshot_date TEXT NOT NULL,
            total_games INTEGER NOT NULL DEFAULT 0,
            completed_games INTEGER NOT NULL DEFAULT 0,
            avg_completion REAL NOT NULL DEFAULT 0,
            almost_ready INTEGER NOT NULL DEFAULT 0,
            total_unlocked INTEGER NOT NULL DEFAULT 0,
            total_achievable INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE (user_id, snapshot_date),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS game_completions (
            user_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            completed_at TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, appid),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS share_links (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            api_name TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        /* DLC metadata + heuristic achievement association.
           owned: 1 = detected/owned, 0 = likely not owned, NULL = unknown. */
        CREATE TABLE IF NOT EXISTS game_dlc (
            user_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            dlc_appid INTEGER NOT NULL,
            name TEXT,
            owned INTEGER,
            confidence TEXT,
            related_json TEXT DEFAULT '[]',
            requires_check INTEGER NOT NULL DEFAULT 0,
            store_cached_at TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, appid, dlc_appid),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_games_user ON games(user_id, is_wishlist);
        CREATE INDEX IF NOT EXISTS idx_achievements_user_app ON achievements(user_id, appid);
        CREATE INDEX IF NOT EXISTS idx_meta_user_app ON achievement_meta(user_id, appid);
        CREATE INDEX IF NOT EXISTS idx_snapshots_user_date ON progress_snapshots(user_id, snapshot_date);
        CREATE INDEX IF NOT EXISTS idx_game_dlc_user_app ON game_dlc(user_id, appid);
        """)
        _migrate(conn)
