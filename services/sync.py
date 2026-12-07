import asyncio
import json
from pathlib import Path
from typing import Optional
import httpx

import config
from db import get_conn
from utils import now_iso, today_str, days_since, safe_json_loads, clamp_pct
from services import steam, store, hltb, guides

# In-memory sync status per user
_sync_status: dict[int, dict] = {}
_sync_lock = asyncio.Lock()

def get_sync_status(user_id: int) -> dict:
    return _sync_status.get(user_id, {
        "running": False, "phase": "idle", "message": "Not started",
        "progress": 0, "total": 0, "done": 0, "error": None, "last_run_at": None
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

    total = 0
    unlocked = 0
    achievable_total = 0
    unlocked_achievable = 0

    for s in schema_achs:
        api_name = str(s.get("name"))
        if not api_name:
            continue
        p = player_map.get(api_name)
        prev = existing.get(api_name)
        achieved = bool(int(p.get("achieved", 0))) if p else bool(prev and prev.get("achieved"))
        unlock_time = int(p.get("unlocktime") or 0) if p and p.get("unlocktime") else (prev.get("unlock_time") if prev else None)
        if unlock_time == 0:
            unlock_time = prev.get("unlock_time") if prev else None
        unachievable = bool(prev.get("unachievable")) if prev else False
        unach_reason = prev.get("unachievable_reason") if prev else None

        total += 1
        if achieved:
            unlocked += 1
        if not unachievable:
            achievable_total += 1
            if achieved:
                unlocked_achievable += 1

        conn.execute("""
            INSERT INTO achievements (user_id, appid, api_name, display_name, description, hidden, icon, icon_gray,
                icon_local, icon_gray_local, achieved, unlock_time, unachievable, unachievable_reason, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            now_iso(),
        ))
        conn.execute(
            "INSERT OR IGNORE INTO achievement_meta (user_id, appid, api_name) VALUES (?, ?, ?)",
            (user_id, appid, api_name)
        )

    return {
        "total": total,
        "unlocked": unlocked,
        "achievable_total": achievable_total,
        "unlocked_achievable": unlocked_achievable,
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
        # verify files exist
        if icon_local and not (config.STORAGE_DIR / icon_local.replace("/storage/", "").replace("storage/", "")).exists():
            icon_local = None
        if icon_gray_local and not (config.STORAGE_DIR / icon_gray_local.replace("/storage/", "").replace("storage/", "")).exists():
            icon_gray_local = None

        changed = False
        safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in r["api_name"])[:80]
        if not icon_local and r.get("icon"):
            ext = (r["icon"].split("?")[0].rsplit(".", 1)[-1].lower() or "jpg")
            if ext not in ("png", "jpg", "jpeg", "webp", "gif"): ext = "jpg"
            rel = f"icons/{appid}/color_{safe_name}.{ext}"
            dest = config.STORAGE_DIR / rel
            if await _download_icon(client, r["icon"], dest):
                icon_local = f"/storage/{rel}"
                changed = True
        if not icon_gray_local and r.get("icon_gray"):
            ext = (r["icon_gray"].split("?")[0].rsplit(".", 1)[-1].lower() or "jpg")
            if ext not in ("png", "jpg", "jpeg", "webp", "gif"): ext = "jpg"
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
    for g in games:
        g = dict(g)
        achievable = int(g.get("achievable_total") or g.get("total_achievements") or 0)
        unlocked_a = int(g.get("unlocked_achievable") or g.get("unlocked_achievements") or 0)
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
    avg_completion = (sum_pct / total_games) if total_games > 0 else 0.0
    snap_date = today_str()
    conn.execute("""
        INSERT INTO progress_snapshots (user_id, snapshot_date, total_games, completed_games, avg_completion, almost_ready, total_unlocked, total_achievable)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, snapshot_date) DO UPDATE SET
            total_games=excluded.total_games,
            completed_games=excluded.completed_games,
            avg_completion=excluded.avg_completion,
            almost_ready=excluded.almost_ready,
            total_unlocked=excluded.total_unlocked,
            total_achievable=excluded.total_achievable
    """, (user_id, snap_date, total_games, completed_games, avg_completion, almost_ready, total_unlocked, total_achievable))
    return {"snapshot_date": snap_date, "total_games": total_games, "completed_games": completed_games, "avg_completion": avg_completion}

async def sync_user(user_id: int, full: bool = False) -> dict:
    status = get_sync_status(user_id)
    if status.get("running"):
        return {"started": False, "reason": "already_running", "status": status}
    user = _get_user(user_id)
    if not user:
        raise ValueError("User not found")

    _set_status(user_id, running=True, phase="starting", message="Starting sync...", progress=0, total=0, done=0, error=None)
    asyncio.create_task(_run_sync(user_id, user, full))
    return {"started": True, status: get_sync_status(user_id)}

async def _run_sync(user_id: int, user: dict, full: bool):
    conn = get_conn()
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            # Refresh profile
            _set_status(user_id, phase="profile", message="Checking Steam profile...")
            try:
                profile = await steam.validate_credentials(client, user["api_key"], user["steam_id"])
            except Exception as e:
                # fall back to stored data but warn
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
                raise RuntimeError("Steam profile game details are private. Make your game details public (including Game details) and try again.")

            owned_games = [g for g in (owned.get("games") or []) if g.get("appid")]
            total_games = len(owned_games)
            _set_status(user_id, phase="library", message=f"Found {total_games} owned games. Fetching achievements...", total=total_games, done=0, progress=0)

            done = 0
            for g in owned_games:
                done += 1
                name = g.get("name") or f"App {g.get('appid')}"
                _set_status(user_id, phase="achievements", message=f"Processing ({done}/{total_games}): {name}",
                            total=total_games, done=done, progress=int(done / total_games * 100) if total_games else 100)

                appid = int(g["appid"])
                schema = await steam.get_schema_for_game(client, user["api_key"], appid, "english")
                schema_achs = (((schema or {}).get("availableGameStats") or {}).get("achievements")) or []
                if not schema_achs:
                    # No achievements -> ignore completely per spec
                    continue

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

                # HLTB best-effort (cached 30 days)
                hltb_hours = ex.get("hltb_main_hours") if ex else None
                hltb_source = ex.get("hltb_source") if ex else None
                hltb_cached_at = ex.get("hltb_cached_at") if ex else None
                hltb_stale = (not hltb_cached_at) or (days_since(hltb_cached_at) > 30)
                if hltb_stale:
                    h = await hltb.search_hltb(client, name)
                    if h:
                        hltb_hours, hltb_source, hltb_cached_at = h["hours"], h["source"], now_iso()
                    else:
                        hltb_cached_at = now_iso()
                        # keep source/hours as None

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

                # Download icons locally (best-effort)
                try:
                    await _ensure_icons_for_game(conn, client, user_id, appid)
                except Exception:
                    pass

                conn.commit()

            # Wishlist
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
                        "store_cached_at": now_iso() if store_data else None,
                    }, is_wishlist=1)
                    conn.commit()
            except Exception as e:
                # Wishlist may be private; don't fail whole sync
                _set_status(user_id, message=f"Wishlist skipped: {e}")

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

async def refresh_guides_for_game(user_id: int, appid: int, force: bool = False) -> dict:
    user = _get_user(user_id)
    if not user:
        raise ValueError("User not found")
    conn = get_conn()
    try:
        game = conn.execute("SELECT * FROM games WHERE user_id=? AND appid=? AND is_wishlist=0", (user_id, appid)).fetchone()
        if not game:
            raise ValueError("Game not found")
        game = dict(game)
        achs = conn.execute("""
            SELECT a.api_name, a.display_name, a.description, a.achieved, m.guide_cached_at
            FROM achievements a
            LEFT JOIN achievement_meta m ON m.user_id=a.user_id AND m.appid=a.appid AND m.api_name=a.api_name
            WHERE a.user_id=? AND a.appid=?
            ORDER BY a.achieved ASC, a.display_name ASC
        """, (user_id, appid)).fetchall()
        updated = 0
        async with httpx.AsyncClient(follow_redirects=True) as client:
            for row in achs:
                a = dict(row)
                stale = (not a.get("guide_cached_at")) or (days_since(a.get("guide_cached_at")) > config.GUIDE_CACHE_DAYS)
                if not force and not stale:
                    continue
                try:
                    res = await guides.find_guide_for_achievement(
                        client,
                        appid=appid,
                        game_name=game["name"],
                        achievement_name=a["display_name"],
                        achievement_description=a.get("description") or "",
                    )
                    conn.execute("""
                        INSERT INTO achievement_meta (user_id, appid, api_name, guide_ru, guide_en, guide_source, guide_url, lifehacks_json, guide_cached_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(user_id, appid, api_name) DO UPDATE SET
                            guide_ru=CASE WHEN excluded.guide_ru != '' THEN excluded.guide_ru ELSE achievement_meta.guide_ru END,
                            guide_en=CASE WHEN excluded.guide_en != '' THEN excluded.guide_en ELSE achievement_meta.guide_en END,
                            guide_source=CASE WHEN excluded.guide_source != '' THEN excluded.guide_source ELSE achievement_meta.guide_source END,
                            guide_url=CASE WHEN excluded.guide_url != '' THEN excluded.guide_url ELSE achievement_meta.guide_url END,
                            lifehacks_json=CASE WHEN excluded.lifehacks_json != '[]' THEN excluded.lifehacks_json ELSE achievement_meta.lifehacks_json END,
                            guide_cached_at=excluded.guide_cached_at,
                            updated_at=excluded.updated_at
                    """, (
                        user_id, appid, a["api_name"],
                        res.get("guide_ru") or "",
                        res.get("guide_en") or "",
                        res.get("source") or "",
                        res.get("url") or "",
                        json.dumps(res.get("lifehacks") or [], ensure_ascii=False),
                        now_iso(), now_iso()
                    ))
                    updated += 1
                except Exception:
                    conn.execute("""
                        INSERT INTO achievement_meta (user_id, appid, api_name, guide_cached_at, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(user_id, appid, api_name) DO UPDATE SET guide_cached_at=excluded.guide_cached_at, updated_at=excluded.updated_at
                    """, (user_id, appid, a["api_name"], now_iso(), now_iso()))
                conn.commit()
                await asyncio.sleep(0.25)
        return {"updated": updated, "total": len(achs)}
    finally:
        conn.close()
