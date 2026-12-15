import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path

import httpx

import config
from db import get_conn, ensure_schema, is_schema_error, is_locked_error
from utils import now_iso, today_str, days_since, safe_json_loads, weighted_parts
from services import steam, store, hltb, guides, dlc

# In-memory sync status per user (one sync per user at a time).
_sync_status: dict[int, dict] = {}
_sync_lock = asyncio.Lock()


def get_sync_status(user_id: int) -> dict:
    return _sync_status.get(user_id, {
        "running": False, "phase": "idle", "message": "Not started",
        "progress": 0, "total": 0, "done": 0, "error": None, "last_run_at": None,
    })


def _set_status(user_id: int, **patch):
    cur = get_sync_status(user_id).copy()
    cur.update(patch)
    _sync_status[user_id] = cur
    return cur


def _get_user(user_id: int):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _query_schema_retry(conn, sql: str, params: tuple, one: bool = False):
    """Run a read query, applying pending migrations once if the schema is old.

    Returns ``(rows, conn)`` because the connection is reopened when the DB has
    to be migrated. Callers must keep using the returned connection.
    """
    try:
        cur = conn.execute(sql, params)
        return (cur.fetchone() if one else cur.fetchall()), conn
    except sqlite3.OperationalError as e:
        if not is_schema_error(e):
            raise
        conn.close()
        ensure_schema(force=True)
        conn = get_conn()
        cur = conn.execute(sql, params)
        return (cur.fetchone() if one else cur.fetchall()), conn


def _cached_rarity(conn, appid: int) -> tuple[dict[str, float], str | None]:
    rows = conn.execute(
        "SELECT api_name, percent, cached_at FROM achievement_rarity WHERE appid=?",
        (appid,),
    ).fetchall()
    if not rows:
        return {}, None
    result = {str(r["api_name"]): float(r["percent"] or 0) for r in rows}
    cached_at = max((r["cached_at"] or "" for r in rows), default=None)
    return result, cached_at or None


async def _rarity_for_game(conn, client: httpx.AsyncClient, appid: int, full: bool = False) -> dict[str, float]:
    """Return global achievement percentages, refreshing the shared cache when stale."""
    cached, cached_at = _cached_rarity(conn, appid)
    stale = (not cached_at) or days_since(cached_at) > config.RARITY_CACHE_DAYS
    if cached and not stale and not full:
        return cached
    fresh = await steam.get_global_achievement_percentages(client, appid)
    if fresh:
        refreshed_at = now_iso()
        for api_name, percent in fresh.items():
            conn.execute("""
                INSERT INTO achievement_rarity (appid, api_name, percent, cached_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(appid, api_name) DO UPDATE SET
                    percent=excluded.percent, cached_at=excluded.cached_at
            """, (appid, str(api_name), float(percent), refreshed_at))
        conn.commit()
        return fresh
    # Steam may return nothing for games without global stats; old data is still useful.
    return cached


def _upsert_game(conn, user_id: int, game: dict, is_wishlist: int = 0):
    existing = conn.execute(
        "SELECT * FROM games WHERE user_id=? AND appid=? AND is_wishlist=?",
        (user_id, game["appid"], 1 if is_wishlist else 0)
    ).fetchone()
    ex = dict(existing) if existing else None

    genres_json = json.dumps(game.get("genres") or (safe_json_loads(ex["genres_json"], []) if ex else []), ensure_ascii=False)
    dlc_json = json.dumps(game.get("dlc") or (safe_json_loads(ex["dlc_json"], []) if ex else []), ensure_ascii=False)

    conn.execute("""
        INSERT INTO games (user_id, appid, name, playtime_forever, icon_url, header_image, genres_json, dlc_json,
            has_achievements, total_achievements, unlocked_achievements, achievable_total, unlocked_achievable,
            completion_pct, achievable_pct, last_played, is_wishlist, manual_completed, now_playing,
            hltb_main_hours, hltb_source, hltb_cached_at, store_cached_at, updated_at)
        VALUES (:user_id, :appid, :name, :playtime_forever, :icon_url, :header_image, :genres_json, :dlc_json,
            :has_achievements, :total_achievements, :unlocked_achievements, :achievable_total, :unlocked_achievable,
            :completion_pct, :achievable_pct, :last_played, :is_wishlist, :manual_completed, :now_playing,
            :hltb_main_hours, :hltb_source, :hltb_cached_at, :store_cached_at, :updated_at)
        ON CONFLICT(user_id, appid, is_wishlist) DO UPDATE SET
            name=excluded.name,
            playtime_forever=CASE WHEN excluded.is_wishlist=0 THEN excluded.playtime_forever ELSE games.playtime_forever END,
            icon_url=COALESCE(excluded.icon_url, games.icon_url),
            header_image=COALESCE(excluded.header_image, games.header_image),
            genres_json=CASE WHEN excluded.genres_json != '[]' THEN excluded.genres_json ELSE games.genres_json END,
            dlc_json=CASE WHEN excluded.dlc_json != '[]' THEN excluded.dlc_json ELSE games.dlc_json END,
            has_achievements=CASE WHEN excluded.is_wishlist=0 THEN excluded.has_achievements ELSE games.has_achievements END,
            total_achievements=CASE WHEN excluded.total_achievements > 0 THEN excluded.total_achievements ELSE games.total_achievements END,
            unlocked_achievements=CASE WHEN excluded.total_achievements > 0 THEN excluded.unlocked_achievements ELSE games.unlocked_achievements END,
            achievable_total=CASE WHEN excluded.total_achievements > 0 THEN excluded.achievable_total ELSE games.achievable_total END,
            unlocked_achievable=CASE WHEN excluded.total_achievements > 0 THEN excluded.unlocked_achievable ELSE games.unlocked_achievable END,
            completion_pct=CASE WHEN excluded.total_achievements > 0 THEN excluded.completion_pct ELSE games.completion_pct END,
            achievable_pct=CASE WHEN excluded.total_achievements > 0 THEN excluded.achievable_pct ELSE games.achievable_pct END,
            last_played=CASE WHEN excluded.is_wishlist=0 THEN excluded.last_played ELSE games.last_played END,
            hltb_main_hours=COALESCE(excluded.hltb_main_hours, games.hltb_main_hours),
            hltb_source=COALESCE(excluded.hltb_source, games.hltb_source),
            hltb_cached_at=COALESCE(excluded.hltb_cached_at, games.hltb_cached_at),
            store_cached_at=COALESCE(excluded.store_cached_at, games.store_cached_at),
            updated_at=excluded.updated_at
    """, {
        "user_id": user_id,
        "appid": game["appid"],
        "name": game.get("name") or (ex["name"] if ex else f"App {game['appid']}"),
        "playtime_forever": int(game.get("playtime_forever") or 0),
        "icon_url": game.get("icon_url"),
        "header_image": game.get("header_image"),
        "genres_json": genres_json,
        "dlc_json": dlc_json,
        "has_achievements": 1 if game.get("has_achievements") else 0,
        "total_achievements": int(game.get("total_achievements") or 0),
        "unlocked_achievements": int(game.get("unlocked_achievements") or 0),
        "achievable_total": int(game.get("achievable_total") or 0),
        "unlocked_achievable": int(game.get("unlocked_achievable") or 0),
        "completion_pct": float(game.get("completion_pct") or 0),
        "achievable_pct": float(game.get("achievable_pct") or 0),
        "last_played": game.get("last_played"),
        "is_wishlist": 1 if is_wishlist else 0,
        "manual_completed": int(ex["manual_completed"]) if ex else 0,
        "now_playing": int(ex["now_playing"]) if ex else 0,
        "hltb_main_hours": game.get("hltb_main_hours"),
        "hltb_source": game.get("hltb_source"),
        "hltb_cached_at": game.get("hltb_cached_at"),
        "store_cached_at": game.get("store_cached_at"),
        "updated_at": now_iso(),
    })


def _record_completion(conn, user_id: int, appid: int, is_completed: bool):
    if is_completed:
        conn.execute(
            "INSERT OR IGNORE INTO game_completions (user_id, appid, completed_at) VALUES (?, ?, ?)",
            (user_id, appid, now_iso())
        )


def _upsert_achievements(conn, user_id: int, appid: int, schema_achs: list, player_achs: list) -> dict:
    player_map = {str(a.get("apiname")): a for a in (player_achs or []) if a.get("apiname")}
    existing_rows = conn.execute(
        "SELECT * FROM achievements WHERE user_id=? AND appid=?", (user_id, appid)
    ).fetchall()
    existing = {row["api_name"]: dict(row) for row in existing_rows}
    # Only flag achievements that appear after the game already had a baseline.
    new_names = (set(s.get("name") for s in schema_achs if s.get("name")) - set(existing)) if existing else set()

    total = 0
    unlocked = 0
    achievable_total = 0
    unlocked_achievable = 0
    new_count = 0
    seen_api_names: set[str] = set()

    for s in schema_achs:
        api_name = str(s.get("name"))
        if not api_name:
            continue
        seen_api_names.add(api_name)
        p = player_map.get(api_name)
        prev = existing.get(api_name)
        # If GetPlayerAchievements is unavailable (private game details) keep
        # the previous unlock state instead of resetting everything to locked.
        achieved = bool(int(p.get("achieved", 0))) if p else bool(prev and prev.get("achieved"))
        unlock_time = int(p.get("unlocktime") or 0) if p and p.get("unlocktime") else (prev.get("unlock_time") if prev else None)
        if unlock_time == 0:
            unlock_time = prev.get("unlock_time") if prev else None
        unachievable = bool(prev.get("unachievable")) if prev else False
        unach_reason = prev.get("unachievable_reason") if prev else None
        new_since = now_iso() if api_name in new_names else (prev.get("new_since") if prev else None)
        if api_name in new_names:
            new_count += 1

        total += 1
        if achieved:
            unlocked += 1
        if not unachievable:
            achievable_total += 1
            if achieved:
                unlocked_achievable += 1

        conn.execute("""
            INSERT INTO achievements (user_id, appid, api_name, display_name, description, hidden, icon, icon_gray,
                icon_local, icon_gray_local, achieved, unlock_time, unachievable, unachievable_reason, new_since, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, appid, api_name) DO UPDATE SET
                display_name=excluded.display_name,
                description=CASE WHEN excluded.description IS NOT NULL AND excluded.description != '' THEN excluded.description ELSE achievements.description END,
                hidden=excluded.hidden,
                icon=COALESCE(excluded.icon, achievements.icon),
                icon_gray=COALESCE(excluded.icon_gray, achievements.icon_gray),
                icon_local=COALESCE(achievements.icon_local, excluded.icon_local),
                icon_gray_local=COALESCE(achievements.icon_gray_local, excluded.icon_gray_local),
                achieved=excluded.achieved,
                unlock_time=excluded.unlock_time,
                unachievable=CASE WHEN achievements.unachievable=1 THEN 1 ELSE excluded.unachievable END,
                unachievable_reason=COALESCE(achievements.unachievable_reason, excluded.unachievable_reason),
                new_since=COALESCE(excluded.new_since, achievements.new_since),
                updated_at=excluded.updated_at
        """, (
            user_id, appid, api_name,
            s.get("displayName") or api_name,
            s.get("description") or "",
            1 if s.get("hidden") else 0,
            s.get("icon") or None,
            s.get("icongray") or None,
            prev.get("icon_local") if prev else None,
            prev.get("icon_gray_local") if prev else None,
            1 if achieved else 0,
            unlock_time,
            1 if unachievable else 0,
            unach_reason,
            new_since,
            now_iso(),
        ))
        conn.execute(
            "INSERT OR IGNORE INTO achievement_meta (user_id, appid, api_name) VALUES (?, ?, ?)",
            (user_id, appid, api_name)
        )

    # Drop achievements that vanished from the schema (renamed/removed by the
    # developer) so they cannot inflate the game page or completion counts.
    if seen_api_names:
        stale = [name for name in existing if name not in seen_api_names]
        if stale:
            marks = ",".join("?" for _ in stale)
            conn.execute(
                f"DELETE FROM achievements WHERE user_id=? AND appid=? AND api_name IN ({marks})",
                (user_id, appid, *stale),
            )
            conn.execute(
                f"DELETE FROM achievement_meta WHERE user_id=? AND appid=? AND api_name IN ({marks})",
                (user_id, appid, *stale),
            )

    return {
        "total": total,
        "unlocked": unlocked,
        "achievable_total": achievable_total,
        "unlocked_achievable": unlocked_achievable,
        "new_count": new_count,
    }


async def _download_icon(client: httpx.AsyncClient, url: str, dest: Path) -> bool:
    if not url:
        return False
    try:
        r = await client.get(url, timeout=20.0)
        if r.status_code != 200:
            return False
        content = r.content
        if len(content) < 50:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        return True
    except Exception:
        return False


async def _ensure_icons_for_game(conn, client: httpx.AsyncClient, user_id: int, appid: int, limit: int = 400):
    rows = conn.execute(
        "SELECT api_name, icon, icon_gray, icon_local, icon_gray_local FROM achievements WHERE user_id=? AND appid=?",
        (user_id, appid)
    ).fetchall()
    for row in rows[:limit]:
        r = dict(row)
        icon_local = r.get("icon_local")
        icon_gray_local = r.get("icon_gray_local")
        # Verify local files still exist (storage may have been cleared).
        if icon_local and not (config.STORAGE_DIR / icon_local.replace("/storage/", "").replace("storage/", "")).exists():
            icon_local = None
        if icon_gray_local and not (config.STORAGE_DIR / icon_gray_local.replace("/storage/", "").replace("storage/", "")).exists():
            icon_gray_local = None

        changed = False
        safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in r["api_name"])[:80]
        if not icon_local and r.get("icon"):
            ext = (r["icon"].split("?")[0].rsplit(".", 1)[-1].lower() or "jpg")
            if ext not in ("png", "jpg", "jpeg", "webp", "gif"):
                ext = "jpg"
            rel = f"icons/{appid}/color_{safe_name}.{ext}"
            dest = config.STORAGE_DIR / rel
            if await _download_icon(client, r["icon"], dest):
                icon_local = f"/storage/{rel}"
                changed = True
        if not icon_gray_local and r.get("icon_gray"):
            ext = (r["icon_gray"].split("?")[0].rsplit(".", 1)[-1].lower() or "jpg")
            if ext not in ("png", "jpg", "jpeg", "webp", "gif"):
                ext = "jpg"
            rel = f"icons/{appid}/gray_{safe_name}.{ext}"
            dest = config.STORAGE_DIR / rel
            if await _download_icon(client, r["icon_gray"], dest):
                icon_gray_local = f"/storage/{rel}"
                changed = True
        if changed:
            conn.execute(
                "UPDATE achievements SET icon_local=COALESCE(?, icon_local), icon_gray_local=COALESCE(?, icon_gray_local) WHERE user_id=? AND appid=? AND api_name=?",
                (icon_local, icon_gray_local, user_id, appid, r["api_name"])
            )


def _game_progress(g: dict) -> tuple[int, int]:
    """Return (achievable_total, unlocked_achievable) with old-DB fallback."""
    if g.get("achievable_total") is not None:
        total = int(g.get("achievable_total") or 0)
    else:
        total = int(g.get("total_achievements") or 0)
    if g.get("unlocked_achievable") is not None:
        unlocked = int(g.get("unlocked_achievable") or 0)
    else:
        unlocked = int(g.get("unlocked_achievements") or 0)
    return total, unlocked


def _compute_and_store_snapshot(conn, user_id: int):
    games = conn.execute(
        "SELECT * FROM games WHERE user_id=? AND is_wishlist=0 AND has_achievements=1", (user_id,)
    ).fetchall()
    total_games = len(games)
    completed_games = 0
    almost_ready = 0
    total_unlocked = 0
    total_achievable = 0
    sum_pct = 0.0
    rarity_done = 0.0
    rarity_total = 0.0
    for g in games:
        g = dict(g)
        achievable, unlocked_a = _game_progress(g)
        pct = (unlocked_a / achievable * 100.0) if achievable > 0 else 0.0
        sum_pct += pct
        is_completed = (achievable > 0 and unlocked_a >= achievable) or bool(g.get("manual_completed"))
        if is_completed:
            completed_games += 1
        remaining = max(0, achievable - unlocked_a)
        if (not is_completed) and 0 < remaining <= 2:
            almost_ready += 1
        total_unlocked += unlocked_a
        total_achievable += achievable
        rarity_rows = conn.execute(
            """
            SELECT a.achieved, a.unachievable, COALESCE(r.percent, 100.0) AS percent
            FROM achievements a
            LEFT JOIN achievement_rarity r
              ON r.appid=a.appid AND r.api_name=a.api_name
            WHERE a.user_id=? AND a.appid=?
            """,
            (user_id, g["appid"]),
        ).fetchall()
        done_w, total_w = weighted_parts(rarity_rows)
        rarity_done += done_w
        rarity_total += total_w
    avg_completion = (sum_pct / total_games) if total_games > 0 else 0.0
    rarity_pct = ((rarity_done / rarity_total * 100.0) if rarity_total > 0 else None)
    snap_date = today_str()
    conn.execute("""
        INSERT INTO progress_snapshots (user_id, snapshot_date, total_games, completed_games, avg_completion, rarity_pct, almost_ready, total_unlocked, total_achievable)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, snapshot_date) DO UPDATE SET
            total_games=excluded.total_games,
            completed_games=excluded.completed_games,
            avg_completion=excluded.avg_completion,
            rarity_pct=excluded.rarity_pct,
            almost_ready=excluded.almost_ready,
            total_unlocked=excluded.total_unlocked,
            total_achievable=excluded.total_achievable
    """, (user_id, snap_date, total_games, completed_games, avg_completion, rarity_pct, almost_ready, total_unlocked, total_achievable))
    return {"snapshot_date": snap_date, "total_games": total_games, "completed_games": completed_games, "avg_completion": avg_completion, "rarity_pct": rarity_pct}


async def sync_user(user_id: int, full: bool = False) -> dict:
    status = get_sync_status(user_id)
    if status.get("running"):
        return {"started": False, "reason": "already_running", "status": status}
    user = _get_user(user_id)
    if not user:
        raise ValueError("User not found")
    ensure_schema()

    _set_status(user_id, running=True, phase="starting", message="Starting sync...", progress=0, total=0, done=0, error=None)
    # Run in background so the HTTP request returns immediately and the UI can
    # poll /api/sync/status for the progress bar.
    asyncio.create_task(_run_sync(user_id, user, full))
    return {"started": True, "status": get_sync_status(user_id)}


async def _run_sync(user_id: int, user: dict, full: bool):
    conn = get_conn()
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            # Refresh profile
            _set_status(user_id, phase="profile", message="Checking Steam profile...")
            try:
                profile = await steam.validate_credentials(client, user["api_key"], user["steam_id"])
            except Exception:
                # Fall back to stored profile; owned-games request below will
                # surface a proper private/invalid-key error if needed.
                profile = None
            if profile:
                conn.execute(
                    "UPDATE users SET persona_name=?, avatar=?, profile_url=?, updated_at=? WHERE id=?",
                    (profile["persona_name"], profile["avatar"], profile["profile_url"], now_iso(), user_id)
                )
                conn.commit()

            # Owned games
            _set_status(user_id, phase="library", message="Fetching owned games...")
            owned = await steam.get_owned_games(client, user["api_key"], user["steam_id"])
            if owned.get("private") and not owned.get("games"):
                raise RuntimeError(
                    "Steam profile game details are private. Make your profile and "
                    "Game details public (Steam -> Privacy Settings) and try again."
                )

            owned_games = [g for g in (owned.get("games") or []) if g.get("appid")]
            total_games = len(owned_games)
            _set_status(user_id, phase="library", message=f"Found {total_games} owned games. Fetching achievements...", total=total_games, done=0, progress=0)

            done = 0
            for g in owned_games:
                done += 1
                name = g.get("name") or f"App {g.get('appid')}"
                _set_status(
                    user_id, phase="achievements",
                    message=f"Processing ({done}/{total_games}): {name}",
                    total=total_games, done=done,
                    progress=int(done / total_games * 100) if total_games else 100,
                )

                appid = int(g["appid"])
                schema = await steam.get_schema_for_game(client, user["api_key"], appid, "english")
                if schema is None:
                    # Network/API error: keep whatever we already have.
                    continue
                schema_achs = (((schema or {}).get("availableGameStats") or {}).get("achievements")) or []
                if not schema_achs:
                    # No achievements -> ignore completely per spec.
                    conn.execute(
                        "UPDATE games SET has_achievements=0, updated_at=? WHERE user_id=? AND appid=? AND is_wishlist=0",
                        (now_iso(), user_id, appid),
                    )
                    # Drop stale achievement/guide data so the game cannot show
                    # up anywhere with old progress.
                    conn.execute("DELETE FROM achievements WHERE user_id=? AND appid=?", (user_id, appid))
                    conn.execute("DELETE FROM achievement_meta WHERE user_id=? AND appid=?", (user_id, appid))
                    conn.commit()
                    continue

                # Global rarity is shared between users; refresh only when stale.
                try:
                    await _rarity_for_game(conn, client, appid, full=full)
                except Exception:
                    pass

                player = await steam.get_player_achievements(client, user["api_key"], user["steam_id"], appid)
                counts = _upsert_achievements(conn, user_id, appid, schema_achs, player.get("achievements") or [])

                # Store details (cached)
                existing = conn.execute(
                    "SELECT * FROM games WHERE user_id=? AND appid=? AND is_wishlist=0", (user_id, appid)
                ).fetchone()
                ex = dict(existing) if existing else None
                store_stale = (not ex) or (not ex.get("store_cached_at")) or (days_since(ex.get("store_cached_at")) > config.STORE_CACHE_DAYS)
                store_data = None
                if store_stale or full:
                    store_data = await store.get_app_details(client, appid)

                header = (store_data or {}).get("header_image") or f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg"
                icon_url = f"https://media.steampowered.com/steamcommunity/public/images/apps/{appid}/{g['img_icon_url']}.jpg" if g.get("img_icon_url") else None

                # HLTB best-effort (cached; completionist estimate when available)
                hltb_hours = ex.get("hltb_main_hours") if ex else None
                hltb_source = ex.get("hltb_source") if ex else None
                hltb_cached_at = ex.get("hltb_cached_at") if ex else None
                hltb_stale = (not hltb_cached_at) or (days_since(hltb_cached_at) > config.HLTB_CACHE_DAYS)
                if hltb_stale or full:
                    h = await hltb.search_hltb(client, name)
                    if h:
                        hltb_hours, hltb_source, hltb_cached_at = h["hours"], h["source"], now_iso()
                    else:
                        hltb_cached_at = now_iso()

                total = counts["total"]
                unlocked_count = counts["unlocked"]
                achievable_total = counts["achievable_total"]
                unlocked_achievable = counts["unlocked_achievable"]
                completion_pct = (unlocked_count / total * 100.0) if total > 0 else 0.0
                achievable_pct = (unlocked_achievable / achievable_total * 100.0) if achievable_total > 0 else 0.0

                _upsert_game(conn, user_id, {
                    "appid": appid,
                    "name": name,
                    "playtime_forever": int(g.get("playtime_forever") or 0),
                    "icon_url": icon_url,
                    "header_image": header,
                    "genres": (store_data or {}).get("genres") if store_data else None,
                    "dlc": (store_data or {}).get("dlc") if store_data else None,
                    "has_achievements": True,
                    "total_achievements": total,
                    "unlocked_achievements": unlocked_count,
                    "achievable_total": achievable_total,
                    "unlocked_achievable": unlocked_achievable,
                    "completion_pct": completion_pct,
                    "achievable_pct": achievable_pct,
                    "last_played": g.get("rtime_last_played"),
                    "hltb_main_hours": hltb_hours,
                    "hltb_source": hltb_source,
                    "hltb_cached_at": hltb_cached_at,
                    "store_cached_at": now_iso() if store_data else (ex.get("store_cached_at") if ex else None),
                }, is_wishlist=0)

                _record_completion(conn, user_id, appid, achievable_total > 0 and unlocked_achievable >= achievable_total)

                # DLC metadata / heuristic achievement association.
                try:
                    dlc.update_metadata(conn, user_id, appid)
                except Exception:
                    pass

                # Download icons locally (best-effort)
                try:
                    await _ensure_icons_for_game(conn, client, user_id, appid)
                except Exception:
                    pass

                conn.commit()

            # Wishlist (separate list, never mixed with the library).
            _set_status(user_id, phase="wishlist", message="Fetching wishlist...")
            try:
                wl = await store.get_wishlist(client, user["steam_id"])
                for item in wl:
                    appid = int(item["appid"])
                    existing = conn.execute(
                        "SELECT * FROM games WHERE user_id=? AND appid=? AND is_wishlist=1", (user_id, appid)
                    ).fetchone()
                    ex = dict(existing) if existing else None
                    has_achievements = bool(ex and ex.get("has_achievements"))
                    total = int(ex.get("total_achievements") or 0) if ex else 0
                    if (not ex) or full:
                        schema = await steam.get_schema_for_game(client, user["api_key"], appid, "english")
                        schema_achs = (((schema or {}).get("availableGameStats") or {}).get("achievements")) or []
                        has_achievements = len(schema_achs) > 0
                        total = len(schema_achs)
                    if not has_achievements:
                        continue  # ignore games without achievements
                    store_stale = (not ex) or (not ex.get("store_cached_at")) or (days_since(ex.get("store_cached_at")) > config.STORE_CACHE_DAYS)
                    store_data = None
                    if store_stale or full:
                        store_data = await store.get_app_details(client, appid)
                    _upsert_game(conn, user_id, {
                        "appid": appid,
                        "name": item.get("name") or (store_data or {}).get("name") or f"App {appid}",
                        "playtime_forever": 0,
                        "icon_url": None,
                        "header_image": (store_data or {}).get("header_image") or item.get("capsule"),
                        "genres": (store_data or {}).get("genres") or [],
                        "dlc": (store_data or {}).get("dlc") or [],
                        "has_achievements": True,
                        "total_achievements": total,
                        "unlocked_achievements": 0,
                        "achievable_total": total,
                        "unlocked_achievable": 0,
                        "completion_pct": 0,
                        "achievable_pct": 0,
                        "last_played": None,
                        "store_cached_at": now_iso() if store_data else (ex.get("store_cached_at") if ex else None),
                    }, is_wishlist=1)
                    conn.commit()
            except Exception as e:
                # Wishlist may be private; don't fail the whole sync.
                _set_status(user_id, message=f"Wishlist skipped: {e}")

            conn.commit()

            # Guides are fetched on demand when an achievement card is opened
            # (see fetch_guide_for_achievement), so a library sync stays fast
            # and never silently caches "no guide" for an entire game.

            # Snapshot
            _set_status(user_id, phase="snapshot", message="Saving progress snapshot...")
            _compute_and_store_snapshot(conn, user_id)
            conn.commit()

        _set_status(user_id, running=False, phase="done", message="Sync complete.", progress=100, last_run_at=now_iso(), error=None)
    except Exception as e:
        conn.rollback()
        _set_status(user_id, running=False, phase="error", message="Sync failed.", error=str(e))
    finally:
        conn.close()


def _merge_lifehacks(existing_json, new_hacks: list) -> list[dict]:
    """Keep user-added lifehacks, then append the freshly found automatic ones.

    When the source returns nothing we keep whatever was already cached instead
    of wiping it.
    """
    existing = [h for h in safe_json_loads(existing_json, []) if isinstance(h, dict)]
    manual = [h for h in existing if h.get("manual") and (h.get("text") or "").strip()]
    if not new_hacks:
        return existing
    merged = list(manual)
    seen = {(h.get("text") or "").strip().lower() for h in manual}
    for h in new_hacks:
        if not isinstance(h, dict):
            continue
        key = (h.get("text") or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(h)
    return merged


async def _cache_guide_screenshots(client: httpx.AsyncClient, appid: int, urls: list) -> list[str]:
    """Download guide screenshots into storage/guide_shots so they survive
    guide-site changes and are not hotlinked. Only local paths are persisted."""
    out: list[str] = []
    for raw in (urls or [])[:8]:
        url = str(raw or "").strip()
        if not url:
            continue
        if url.startswith("/storage/"):
            out.append(url)
            continue
        if not url.startswith(("http://", "https://")):
            continue
        ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
        if ext not in ("png", "jpg", "jpeg", "webp", "gif"):
            ext = "jpg"
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:20]
        rel = f"guide_shots/{appid}/{digest}.{ext}"
        dest = config.STORAGE_DIR / rel
        if not dest.exists():
            try:
                r = await client.get(url, timeout=20.0, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SteamAchievementTracker/1.0",
                })
                if r.status_code == 200 and len(r.content) > 100:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(r.content)
            except Exception:
                pass
        if dest.exists():
            out.append(f"/storage/{rel}")
    return out


_GUIDE_UPSERT = """
    INSERT INTO achievement_meta (
        user_id, appid, api_name, guide_ru, guide_en, guide_source, guide_url,
        lifehacks_json, guide_screenshots_json, guide_cached_at,
        guide_status, guide_reason, guide_checked_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(user_id, appid, api_name) DO UPDATE SET
        guide_ru=CASE WHEN excluded.guide_ru != '' THEN excluded.guide_ru ELSE achievement_meta.guide_ru END,
        guide_en=CASE WHEN excluded.guide_en != '' THEN excluded.guide_en ELSE achievement_meta.guide_en END,
        guide_source=CASE WHEN excluded.guide_source != '' THEN excluded.guide_source ELSE achievement_meta.guide_source END,
        guide_url=CASE WHEN excluded.guide_url != '' THEN excluded.guide_url ELSE achievement_meta.guide_url END,
        lifehacks_json=excluded.lifehacks_json,
        guide_screenshots_json=CASE WHEN excluded.guide_screenshots_json != '[]' THEN excluded.guide_screenshots_json ELSE achievement_meta.guide_screenshots_json END,
        guide_cached_at=COALESCE(excluded.guide_cached_at, achievement_meta.guide_cached_at),
        guide_status=excluded.guide_status,
        guide_reason=excluded.guide_reason,
        guide_checked_at=excluded.guide_checked_at,
        updated_at=excluded.updated_at
"""


def _save_guide_result(conn, user_id: int, appid: int, api_name: str,
                       res: dict, shots: list, existing_lifehacks_json) -> dict:
    """Persist a search result. Only a real guide refreshes guide_cached_at;
    "not found" keeps the old cache but records the reason and check time."""
    has_content = bool(
        (res.get("guide_ru") or "").strip()
        or (res.get("guide_en") or "").strip()
        or (res.get("url") or "").strip()
    )
    status_raw = res.get("status")
    if status_raw == "ok":
        ok = has_content
    elif status_raw in (None, ""):
        # Backward compat: old callers/fakes may omit status.
        ok = has_content
    else:
        ok = False
    merged = _merge_lifehacks(existing_lifehacks_json, res.get("lifehacks") or [])
    status = "ok" if ok else (status_raw or "not_found")
    reason = "" if ok else (res.get("reason") or "Гайд не найден.")
    now = now_iso()
    conn.execute(_GUIDE_UPSERT, (
        user_id, appid, api_name,
        (res.get("guide_ru") or "").strip(),
        (res.get("guide_en") or "").strip(),
        (res.get("source") or "").strip(),
        (res.get("url") or "").strip(),
        json.dumps(merged, ensure_ascii=False),
        json.dumps(shots, ensure_ascii=False),
        now if ok else None,
        status,
        reason,
        now,
        now,
    ))
    return {"ok": ok, "status": status, "reason": reason, "lifehacks": merged}


async def refresh_guides_for_game(user_id: int, appid: int, force: bool = False) -> dict:
    user = _get_user(user_id)
    if not user:
        raise ValueError("User not found")
    ensure_schema()
    conn = get_conn()
    try:
        game = conn.execute("SELECT * FROM games WHERE user_id=? AND appid=? AND is_wishlist=0", (user_id, appid)).fetchone()
        if not game:
            raise ValueError("Game not found")
        game = dict(game)
        achs, conn = _query_schema_retry(conn, """
            SELECT a.api_name, a.display_name, a.description, a.achieved,
                   m.guide_cached_at, m.guide_manual, m.lifehacks_json
            FROM achievements a
            LEFT JOIN achievement_meta m ON m.user_id=a.user_id AND m.appid=a.appid AND m.api_name=a.api_name
            WHERE a.user_id=? AND a.appid=?
            ORDER BY a.achieved ASC, a.display_name ASC
        """, (user_id, appid))
        updated = 0
        processed = 0
        guide_cache: dict = {}
        async with httpx.AsyncClient(follow_redirects=True) as client:
            for row in achs:
                if processed >= config.GUIDE_MAX_ACHIEVEMENTS_PER_GAME:
                    break
                a = dict(row)
                # Never overwrite a guide the user edited by hand.
                if a.get("guide_manual"):
                    conn.execute(
                        "UPDATE achievement_meta SET guide_checked_at=?, updated_at=? WHERE user_id=? AND appid=? AND api_name=?",
                        (now_iso(), now_iso(), user_id, appid, a["api_name"]),
                    )
                    conn.commit()
                    continue
                stale = (not a.get("guide_cached_at")) or (days_since(a.get("guide_cached_at")) > config.GUIDE_CACHE_DAYS)
                if not force and not stale:
                    continue
                processed += 1
                try:
                    res = await guides.find_guide_for_achievement(
                        client,
                        appid=appid,
                        game_name=game["name"],
                        achievement_name=a["display_name"],
                        achievement_description=a.get("description") or "",
                        cache=guide_cache,
                    )
                    shots = await _cache_guide_screenshots(client, appid, res.get("screenshots") or [])
                    saved = _save_guide_result(
                        conn, user_id, appid, a["api_name"], res, shots, a.get("lifehacks_json")
                    )
                    if saved["ok"]:
                        updated += 1
                except Exception as exc:
                    if is_locked_error(exc):
                        reason = "база данных занята (идёт синхронизация)"
                    elif is_schema_error(exc):
                        reason = "схема базы данных устарела, перезапустите приложение"
                    else:
                        reason = "внутренняя ошибка поиска"
                    try:
                        conn.execute("""
                            INSERT INTO achievement_meta (user_id, appid, api_name, guide_status, guide_reason, guide_checked_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(user_id, appid, api_name) DO UPDATE SET
                                guide_status=excluded.guide_status,
                                guide_reason=excluded.guide_reason,
                                guide_checked_at=excluded.guide_checked_at,
                                updated_at=excluded.updated_at
                        """, (user_id, appid, a["api_name"], "error", reason, now_iso(), now_iso()))
                    except Exception:
                        # Never let a status-write failure abort the whole refresh.
                        pass
                conn.commit()
                await asyncio.sleep(0.15)
        return {"updated": updated, "total": len(achs), "processed": processed}
    finally:
        conn.close()


async def fetch_guide_for_achievement(user_id: int, appid: int, api_name: str, force: bool = False) -> dict:
    """On-demand guide lookup for one achievement (opened in the UI).

    Returns a cached guide when present. Otherwise searches the web once and
    reports a human-readable reason if nothing was found. Repeated failures are
    throttled by GUIDE_RETRY_HOURS; ``force=True`` (the re-search button)
    bypasses that throttle and the short-lived in-memory Steam caches, even
    when a cached guide already exists. Manual guides are never replaced.
    """
    ensure_schema()
    conn = get_conn()
    try:
        game = conn.execute(
            "SELECT * FROM games WHERE user_id=? AND appid=? AND is_wishlist=0",
            (user_id, appid),
        ).fetchone()
        if not game:
            return {"status": "error", "reason": "Игра не найдена в библиотеке."}
        game = dict(game)

        row, conn = _query_schema_retry(conn, """
            SELECT a.api_name, a.display_name, a.description,
                   m.guide_manual, m.guide_ru, m.guide_en, m.guide_source, m.guide_url,
                   m.lifehacks_json, m.guide_screenshots_json, m.guide_cached_at,
                   m.guide_status, m.guide_reason, m.guide_checked_at
            FROM achievements a
            LEFT JOIN achievement_meta m
              ON m.user_id=a.user_id AND m.appid=a.appid AND m.api_name=a.api_name
            WHERE a.user_id=? AND a.appid=? AND a.api_name=?
        """, (user_id, appid, api_name), one=True)
        if not row:
            return {"status": "error", "reason": "Достижение не найдено."}
        row = dict(row)

        has_guide = bool((row.get("guide_ru") or "").strip()
                         or (row.get("guide_en") or "").strip()
                         or (row.get("guide_url") or "").strip())
        cached = {
            "status": "ok" if has_guide else (row.get("guide_status") or "not_found"),
            "reason": "" if has_guide else (row.get("guide_reason") or ""),
            "guide_ru": row.get("guide_ru") or "",
            "guide_en": row.get("guide_en") or "",
            "guide_source": row.get("guide_source") or "",
            "guide_url": row.get("guide_url") or "",
            "lifehacks": safe_json_loads(row.get("lifehacks_json"), []),
            "screenshots": safe_json_loads(row.get("guide_screenshots_json"), []),
        }

        if row.get("guide_manual"):
            cached["status"] = "manual"
            cached["reason"] = "Гайд заполнен вручную."
            return cached
        if has_guide and not force:
            return cached

        checked_at = row.get("guide_checked_at")
        if (not force and not has_guide and checked_at
                and days_since(checked_at) * 24.0 < config.GUIDE_RETRY_HOURS):
            cached["status"] = row.get("guide_status") or "not_found"
            cached["reason"] = row.get("guide_reason") or "Гайд не найден."
            return cached

        async with httpx.AsyncClient(follow_redirects=True) as client:
            res = await guides.find_guide_for_achievement(
                client,
                appid=appid,
                game_name=game["name"],
                achievement_name=row.get("display_name") or api_name,
                achievement_description=row.get("description") or "",
                fresh=force,
            )
            shots = await _cache_guide_screenshots(client, appid, res.get("screenshots") or [])

        saved = _save_guide_result(
            conn, user_id, appid, api_name, res, shots, row.get("lifehacks_json")
        )
        conn.commit()
        return {
            "status": saved["status"],
            "reason": saved["reason"],
            "guide_ru": res.get("guide_ru") or (row.get("guide_ru") or ""),
            "guide_en": res.get("guide_en") or (row.get("guide_en") or ""),
            "guide_source": res.get("source") or (row.get("guide_source") or ""),
            "guide_url": res.get("url") or (row.get("guide_url") or ""),
            "lifehacks": saved["lifehacks"],
            "screenshots": shots if shots else safe_json_loads(row.get("guide_screenshots_json"), []),
        }
    finally:
        conn.close()
