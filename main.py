import json
import base64
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone

import httpx

from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import config
from db import init_db, get_conn, ensure_schema, is_schema_error, is_locked_error
from utils import now_iso, safe_json_loads, slug_token, sanitize_filename, days_since, weighted_parts
from services import steam as steam_svc
from services import dlc as dlc_svc
from services.sync import sync_user, get_sync_status, refresh_guides_for_game, fetch_guide_for_achievement

app = FastAPI(title="Steam Achievement Tracker")
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, max_age=60 * 60 * 24 * 30, same_site="lax")

app.mount("/static", StaticFiles(directory=str(config.BASE_DIR / "static")), name="static")
app.mount("/storage", StaticFiles(directory=str(config.STORAGE_DIR)), name="storage")

templates = Jinja2Templates(directory=str(config.BASE_DIR / "templates"))


def get_current_user(request: Request):
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT id, steam_id, persona_name, avatar, profile_url, api_key FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def require_user(request: Request):
    return get_current_user(request)


def tpl(request: Request, name: str, status_code: int = 200, **ctx):
    ctx.setdefault("request", request)
    ctx.setdefault("current_user", get_current_user(request))
    ctx.setdefault("base_url", config.BASE_URL)
    ctx.setdefault("guide_cache_days", config.GUIDE_CACHE_DAYS)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def game_metrics(g: dict) -> dict:
    """Progress metrics used by dashboard/game pages.

    Unachievable achievements are excluded (achievable_total / unlocked_achievable)
    while the raw numbers are kept so the UI can show the factual percentage.
    """
    total = int(g.get("achievable_total") or 0)
    unlocked = int(g.get("unlocked_achievable") or 0)
    raw_total = int(g.get("total_achievements") or 0)
    raw_unlocked = int(g.get("unlocked_achievements") or 0)
    remaining = max(0, total - unlocked)
    pct = (unlocked / total * 100.0) if total > 0 else 0.0
    raw_pct = (raw_unlocked / raw_total * 100.0) if raw_total > 0 else 0.0
    completed = (total > 0 and unlocked >= total) or bool(g.get("manual_completed"))
    return {
        "total": total,
        "unlocked": unlocked,
        "remaining": remaining,
        "pct": pct,
        "completed": completed,
        "raw_total": raw_total,
        "raw_unlocked": raw_unlocked,
        "raw_pct": raw_pct,
    }


def format_unlock_time(value) -> str:
    try:
        ts = int(value or 0)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _float_or_none(value: str) -> float | None:
    try:
        if value is None or str(value).strip() == "":
            return None
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _is_new_achievement(new_since) -> bool:
    """A Steam-added achievement stays marked "new" for a limited time."""
    if not new_since:
        return False
    return days_since(str(new_since)) <= config.NEW_ACHIEVEMENT_DAYS


def _remaining_hours(game: dict) -> float | None:
    """Rough hours left to 100%: HLTB estimate minus already played hours."""
    estimate = _float_or_none(game.get("hltb_main_hours"))
    if estimate is None or estimate <= 0:
        return None
    played = int(game.get("playtime_forever") or 0) / 60.0
    return round(max(0.0, estimate - played), 1)


def _achievement_derived_map(conn, user_id: int) -> dict[int, dict]:
    """Rarity/new counters grouped by appid, in one query for the dashboard."""
    rows = conn.execute(
        """
        SELECT a.appid, a.achieved, a.unachievable, a.new_since, r.percent
        FROM achievements a
        LEFT JOIN achievement_rarity r ON r.appid=a.appid AND r.api_name=a.api_name
        WHERE a.user_id=?
        """,
        (user_id,),
    ).fetchall()
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        grouped.setdefault(int(row["appid"]), []).append(dict(row))

    result: dict[int, dict] = {}
    for appid, items in grouped.items():
        done_w, total_w = weighted_parts(items)
        rarity_pct = round(done_w / total_w * 100.0, 2) if total_w > 0 else None
        new_count = sum(1 for item in items if _is_new_achievement(item.get("new_since")))
        rarest = None
        for item in items:
            if item.get("achieved") or item.get("unachievable") or item.get("percent") is None:
                continue
            try:
                percent = float(item["percent"])
            except (TypeError, ValueError):
                continue
            rarest = percent if rarest is None else min(rarest, percent)
        result[appid] = {
            "rarity_pct": rarity_pct,
            "new_count": new_count,
            "rarest_remaining_percent": round(rarest, 3) if rarest is not None else None,
        }
    return result


def recompute_game_totals(conn, user_id: int, appid: int):
    row = conn.execute(
        """
        SELECT
            COUNT(*) as total,
            SUM(CASE WHEN achieved = 1 THEN 1 ELSE 0 END) as unlocked,
            SUM(CASE WHEN unachievable = 0 THEN 1 ELSE 0 END) as achievable_total,
            SUM(CASE WHEN unachievable = 0 AND achieved = 1 THEN 1 ELSE 0 END) as unlocked_achievable
        FROM achievements WHERE user_id = ? AND appid = ?
        """,
        (user_id, appid),
    ).fetchone()
    if not row or not row["total"]:
        return
    total = int(row["total"] or 0)
    unlocked = int(row["unlocked"] or 0)
    achievable_total = int(row["achievable_total"] or 0)
    unlocked_achievable = int(row["unlocked_achievable"] or 0)
    completion_pct = (unlocked / total * 100.0) if total > 0 else 0.0
    achievable_pct = (unlocked_achievable / achievable_total * 100.0) if achievable_total > 0 else 0.0
    conn.execute(
        """
        UPDATE games SET total_achievements=?, unlocked_achievements=?, achievable_total=?, unlocked_achievable=?,
            completion_pct=?, achievable_pct=?, updated_at=?
        WHERE user_id=? AND appid=? AND is_wishlist=0
        """,
        (total, unlocked, achievable_total, unlocked_achievable, completion_pct, achievable_pct, now_iso(), user_id, appid),
    )


@app.on_event("startup")
def on_startup():
    init_db()


log = logging.getLogger("steam_tracker")


@app.exception_handler(sqlite3.OperationalError)
async def sqlite_operational_error(request: Request, exc: sqlite3.OperationalError):
    """Turn database-level failures into a readable message instead of a raw 500."""
    log.error("SQLite OperationalError on %s: %s", request.url.path, exc)
    if is_schema_error(exc):
        # The live DB is older than the code (e.g. an update was deployed but
        # the process/database was not migrated). Migrate now and ask for a reload.
        try:
            ensure_schema(force=True)
        except Exception:
            log.exception("Schema self-heal failed")
        message = "База данных обновляется. Обновите страницу."
    elif is_locked_error(exc):
        message = "База данных занята (идёт синхронизация). Попробуйте ещё раз через минуту."
    else:
        message = "Ошибка базы данных. Попробуйте ещё раз."

    if request.url.path.startswith("/api") or request.url.path.endswith("/guide"):
        return JSONResponse({"error": message, "detail": str(exc)}, status_code=503)
    return HTMLResponse(
        f"<html><body style='font-family:sans-serif;padding:40px'>"
        f"<h1>503</h1><p>{message}</p></body></html>",
        status_code=503,
    )


# -------------------- Auth --------------------

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if get_current_user(request):
        return RedirectResponse("/", status_code=303)
    return tpl(request, "login.html", error=None, steam_id="", api_key_default=config.STEAM_API_KEY_DEFAULT)


@app.post("/login", response_class=HTMLResponse)
async def login_post(request: Request, steam_id: str = Form(""), api_key: str = Form("")):
    steam_id_input = (steam_id or "").strip()
    key = (api_key or "").strip()
    import httpx

    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            profile = await steam_svc.validate_credentials(client, key, steam_id_input)
    except Exception as e:
        return tpl(request, "login.html", status_code=400, error=str(e), steam_id=steam_id_input, api_key_default="")

    if not profile.get("is_public"):
        return tpl(
            request, "login.html", status_code=400,
            error=(
                "Профиль Steam закрыт. Откройте профиль и «Game details» в настройках "
                "приватности Steam, иначе Steam API не отдаст библиотеку и достижения."
            ),
            steam_id=steam_id_input,
            api_key_default="",
        )

    conn = get_conn()
    try:
        existing = conn.execute("SELECT * FROM users WHERE steam_id = ?", (profile["steam_id"],)).fetchone()
        if existing:
            conn.execute(
                "UPDATE users SET api_key=?, persona_name=?, avatar=?, profile_url=?, updated_at=? WHERE id=?",
                (key, profile["persona_name"], profile["avatar"], profile["profile_url"], now_iso(), existing["id"]),
            )
            user_id = int(existing["id"])
        else:
            cur = conn.execute(
                "INSERT INTO users (steam_id, api_key, persona_name, avatar, profile_url, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (profile["steam_id"], key, profile["persona_name"], profile["avatar"], profile["profile_url"], now_iso(), now_iso()),
            )
            user_id = int(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()

    request.session["user_id"] = user_id
    try:
        await sync_user(user_id, full=False)
    except Exception:
        pass
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# -------------------- Dashboard --------------------

@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    q: str = "",
    category: str = "all",
    genre: str = "all",
    sort: str = "pct_desc",
    hasDlc: str = "",
    hasUnachievable: str = "",
    nowPlaying: str = "",
    hoursMin: str = "",
    hoursMax: str = "",
):
    user = require_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    user_id = user["id"]
    ensure_schema()

    conn = get_conn()
    try:
        games_rows = conn.execute(
            "SELECT * FROM games WHERE user_id=? AND is_wishlist=0 AND has_achievements=1 ORDER BY now_playing DESC, achievable_pct DESC, name ASC",
            (user_id,),
        ).fetchall()
        wishlist_rows = conn.execute(
            "SELECT * FROM games WHERE user_id=? AND is_wishlist=1 AND has_achievements=1 ORDER BY name ASC",
            (user_id,),
        ).fetchall()
        unach_rows = conn.execute("SELECT DISTINCT appid FROM achievements WHERE user_id=? AND unachievable=1", (user_id,)).fetchall()
        unach_set = {int(r["appid"]) for r in unach_rows}
        snapshots = [dict(r) for r in conn.execute(
            """SELECT snapshot_date, avg_completion, rarity_pct, completed_games, total_games, total_unlocked, total_achievable
               FROM progress_snapshots WHERE user_id=? ORDER BY snapshot_date DESC LIMIT 365""",
            (user_id,),
        ).fetchall()]
        snapshots.reverse()
        profile_link = conn.execute(
            "SELECT token FROM profile_share_links WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        profile_token = profile_link["token"] if profile_link else ""
        derived = _achievement_derived_map(conn, user_id)
        completions = [dict(r) for r in conn.execute(
            """
            SELECT gc.appid, gc.completed_at, g.name, g.header_image
            FROM game_completions gc
            JOIN games g ON g.user_id = gc.user_id AND g.appid = gc.appid AND g.is_wishlist = 0
            WHERE gc.user_id = ?
            ORDER BY gc.completed_at DESC LIMIT 50
            """,
            (user_id,),
        ).fetchall()]
    finally:
        conn.close()

    games = [dict(r) for r in games_rows]
    wishlist = [dict(r) for r in wishlist_rows]

    total_games = len(games)
    completed_games = 0
    total_unlocked = 0
    total_achievable = 0
    sum_pct = 0.0
    almost_ready_count = 0
    for g in games:
        m = game_metrics(g)
        d = derived.get(int(g["appid"]), {})
        g["_remaining_hours"] = _remaining_hours(g)
        g["_rarity_pct"] = d.get("rarity_pct")
        g["_new_count"] = d.get("new_count", 0)
        g["_rarest_remaining_percent"] = d.get("rarest_remaining_percent")
        sum_pct += m["pct"]
        if m["completed"]:
            completed_games += 1
        if (not m["completed"]) and 0 < m["remaining"] <= 2:
            almost_ready_count += 1
        total_unlocked += m["unlocked"]
        total_achievable += m["total"]
    avg_completion = (sum_pct / total_games) if total_games > 0 else 0.0
    overall_pct = (total_unlocked / total_achievable * 100.0) if total_achievable > 0 else 0.0

    categories = {
        "completed": 0, "in_progress": 0, "not_started": 0, "almost_ready": 0,
        "now_playing": 0, "dlc": 0, "unachievable": len(unach_set),
    }
    for g in games:
        m = game_metrics(g)
        if m["completed"]:
            categories["completed"] += 1
        if (not m["completed"]) and m["unlocked"] > 0:
            categories["in_progress"] += 1
        if (not m["completed"]) and m["unlocked"] == 0:
            categories["not_started"] += 1
        if (not m["completed"]) and 0 < m["remaining"] <= 2:
            categories["almost_ready"] += 1
        if g.get("now_playing"):
            categories["now_playing"] += 1
        dlc = safe_json_loads(g.get("dlc_json"), [])
        if isinstance(dlc, list) and len(dlc) > 0:
            categories["dlc"] += 1

    genre_set = set()
    for g in games:
        for gg in safe_json_loads(g.get("genres_json"), []):
            genre_set.add(gg)
    genres = sorted(genre_set)

    ql = (q or "").strip().lower()
    has_dlc_f = hasDlc == "1"
    has_unach_f = hasUnachievable == "1"
    now_playing_f = nowPlaying == "1"
    hours_min_f = _float_or_none(hoursMin)
    hours_max_f = _float_or_none(hoursMax)

    def game_matches(g):
        if ql and ql not in (g.get("name") or "").lower():
            return False
        m = game_metrics(g)
        if now_playing_f and not g.get("now_playing"):
            return False
        if has_dlc_f:
            dlc = safe_json_loads(g.get("dlc_json"), [])
            if not (isinstance(dlc, list) and len(dlc) > 0):
                return False
        if has_unach_f and int(g["appid"]) not in unach_set:
            return False
        if genre != "all":
            gs = safe_json_loads(g.get("genres_json"), [])
            if genre not in gs:
                return False
        hours = float(g.get("playtime_forever") or 0) / 60.0
        if hours_min_f is not None and hours < hours_min_f:
            return False
        if hours_max_f is not None and hours > hours_max_f:
            return False
        if category == "completed":
            return m["completed"]
        if category == "in_progress":
            return (not m["completed"]) and m["unlocked"] > 0
        if category == "not_started":
            return (not m["completed"]) and m["unlocked"] == 0
        if category == "almost_ready":
            return (not m["completed"]) and 0 < m["remaining"] <= 2
        if category == "now_playing":
            return bool(g.get("now_playing"))
        if category == "unachievable":
            return int(g["appid"]) in unach_set
        if category == "dlc":
            dlc = safe_json_loads(g.get("dlc_json"), [])
            return isinstance(dlc, list) and len(dlc) > 0
        return True

    filtered = [g for g in games if game_matches(g)]

    def sort_key(g):
        pin = 0 if g.get("now_playing") else 1
        m = game_metrics(g)
        name = (g.get("name") or "").lower()
        hours = int(g.get("playtime_forever") or 0)
        if sort == "pct_asc":
            return (pin, m["pct"], name)
        if sort == "rarity_desc":
            rarity = g.get("_rarity_pct")
            return (pin, 0 if rarity is not None else 1, -(rarity or 0), name)
        if sort == "name":
            return (pin, name)
        if sort == "hours_desc":
            return (pin, -hours, name)
        if sort == "hours_asc":
            return (pin, hours, name)
        if sort == "remaining_asc":
            return (pin, m["remaining"], -m["pct"], name)
        return (pin, -m["pct"], name)

    filtered.sort(key=sort_key)

    for g in filtered:
        m = game_metrics(g)
        g["_total"] = m["total"]
        g["_unlocked"] = m["unlocked"]
        g["_remaining"] = m["remaining"]
        g["_pct"] = m["pct"]
        g["_completed"] = m["completed"]
        g["_dlc"] = safe_json_loads(g.get("dlc_json"), [])
        g["_genres"] = safe_json_loads(g.get("genres_json"), [])
        g["_hours"] = round(int(g.get("playtime_forever") or 0) / 60.0, 1)
        g["_remaining_hours"] = _remaining_hours(g)
        g["_rarity_pct"] = derived.get(int(g["appid"]), {}).get("rarity_pct")
        g["_new_count"] = derived.get(int(g["appid"]), {}).get("new_count", 0)
        g["_rarest_remaining_percent"] = derived.get(int(g["appid"]), {}).get("rarest_remaining_percent")

    quick_wins = []
    for g in games:
        m = game_metrics(g)
        if m["completed"] or m["remaining"] not in (1, 2):
            continue
        quick_wins.append({
            "appid": g["appid"],
            "name": g.get("name") or f"App {g['appid']}",
            "remaining": m["remaining"],
            "rarity_pct": g.get("_rarity_pct"),
            "rarest_remaining_percent": g.get("_rarest_remaining_percent"),
            "hours": round(int(g.get("playtime_forever") or 0) / 60.0, 1),
            "remaining_hours": g.get("_remaining_hours"),
            "new_count": g.get("_new_count", 0),
        })
    quick_wins.sort(key=lambda x: (
        x["remaining"],
        -(x["rarity_pct"] if x["rarity_pct"] is not None else -1),
        (x["name"] or "").lower(),
    ))

    continue_game = None
    for g in games:
        if g.get("now_playing") and not game_metrics(g)["completed"]:
            continue_game = {"appid": g["appid"], "name": g.get("name") or f"App {g['appid']}", "reason": "now_playing"}
            break
    if not continue_game:
        for g in quick_wins:
            continue_game = {"appid": g["appid"], "name": g.get("name") or f"App {g['appid']}", "reason": "almost_ready"}
            break

    for w in wishlist:
        w["_genres"] = safe_json_loads(w.get("genres_json"), [])

    return tpl(
        request,
        "dashboard.html",
        games=filtered,
        wishlist=wishlist,
        categories=categories,
        stats={
            "total_games": total_games,
            "completed_games": completed_games,
            "avg_completion": avg_completion,
            "overall_pct": overall_pct,
            "total_unlocked": total_unlocked,
            "total_achievable": total_achievable,
            "almost_ready": almost_ready_count,
        },
        filters={
            "q": q, "category": category, "genre": genre, "sort": sort,
            "hasDlc": has_dlc_f, "hasUnachievable": has_unach_f,
            "onlyNowPlaying": now_playing_f,
            "hoursMin": "" if hours_min_f is None else hoursMin,
            "hoursMax": "" if hours_max_f is None else hoursMax,
        },
        genres=genres,
        snapshots=snapshots,
        completions=completions,
        quick_wins=quick_wins,
        profile_token=profile_token,
        continue_game=continue_game,
    )


# -------------------- Game page --------------------

def _load_achievement_rows(conn, user_id: int, appid: int):
    return conn.execute(
        """
        SELECT a.*, r.percent AS rarity_percent, r.percent AS percent,
               m.guide_ru, m.guide_en, m.guide_source, m.guide_url, m.lifehacks_json,
               m.guide_cached_at, m.checklist_json, m.guide_screenshots_json,
               m.guide_status, m.guide_reason, m.guide_checked_at
        FROM achievements a
        LEFT JOIN achievement_meta m ON m.user_id=a.user_id AND m.appid=a.appid AND m.api_name=a.api_name
        LEFT JOIN achievement_rarity r ON r.appid=a.appid AND r.api_name=a.api_name
        WHERE a.user_id=? AND a.appid=?
        ORDER BY a.achieved DESC, a.unachievable ASC, a.display_name ASC
        """,
        (user_id, appid),
    ).fetchall()


@app.get("/game/{appid}", response_class=HTMLResponse)
def game_page(request: Request, appid: int):
    user = require_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    user_id = user["id"]
    ensure_schema()
    conn = get_conn()
    try:
        game = conn.execute("SELECT * FROM games WHERE user_id=? AND appid=? AND is_wishlist=0", (user_id, appid)).fetchone()
        if not game:
            return HTMLResponse("Game not found", status_code=404)
        game = dict(game)
        if not int(game.get("has_achievements") or 0):
            # Games without achievements are ignored everywhere.
            return HTMLResponse("Game not found", status_code=404)

        # Build DLC metadata on first view of an older DB / newly synced game.
        dlc_rows_raw = conn.execute(
            "SELECT * FROM game_dlc WHERE user_id=? AND appid=? ORDER BY name ASC",
            (user_id, appid),
        ).fetchall()
        if not dlc_rows_raw and safe_json_loads(game.get("dlc_json"), []):
            try:
                dlc_svc.update_metadata(conn, user_id, appid)
                conn.commit()
                dlc_rows_raw = conn.execute(
                    "SELECT * FROM game_dlc WHERE user_id=? AND appid=? ORDER BY name ASC",
                    (user_id, appid),
                ).fetchall()
            except Exception:
                dlc_rows_raw = []

        try:
            ach_rows = _load_achievement_rows(conn, user_id, appid)
        except sqlite3.OperationalError as e:
            if not is_schema_error(e):
                raise
            # Live DB is older than the code: migrate once, then retry.
            conn.close()
            ensure_schema(force=True)
            conn = get_conn()
            ach_rows = _load_achievement_rows(conn, user_id, appid)
        shots_rows = conn.execute("SELECT * FROM screenshots WHERE user_id=? AND appid=? ORDER BY id DESC", (user_id, appid)).fetchall()
    finally:
        conn.close()

    shots_by: dict[str, list[dict]] = {}
    for s in shots_rows:
        sd = dict(s)
        shots_by.setdefault(sd["api_name"], []).append(sd)

    dlc_rows = []
    dlc_by_api: dict[str, list[dict]] = {}
    for r in dlc_rows_raw:
        d = dict(r)
        d["related"] = safe_json_loads(d.get("related_json"), [])
        d["owned"] = None if d.get("owned") is None else int(d["owned"])
        d["requires_check"] = bool(d.get("requires_check"))
        d["placeholder"] = not d.get("name") or str(d.get("name")) == f"DLC {d['dlc_appid']}"
        dlc_rows.append(d)
        for api in d["related"]:
            dlc_by_api.setdefault(str(api), []).append({
                "appid": d["dlc_appid"],
                "name": d["name"],
                "requires_check": d["requires_check"],
            })

    achievements = []
    achievement_names = {}
    for r in ach_rows:
        a = dict(r)
        a["lifehacks"] = safe_json_loads(a.get("lifehacks_json"), [])
        a["checklist"] = safe_json_loads(a.get("checklist_json"), [])
        a["guide_screenshots"] = safe_json_loads(a.get("guide_screenshots_json"), [])
        a["screenshots"] = shots_by.get(a["api_name"], [])
        a["unlock_date"] = format_unlock_time(a.get("unlock_time"))
        a["rarity_percent"] = _float_or_none(a.get("rarity_percent"))
        a["is_new"] = _is_new_achievement(a.get("new_since"))
        a["dlc_names"] = dlc_by_api.get(a["api_name"], [])
        a["dlc_requires_check"] = any(d.get("requires_check") for d in a["dlc_names"])
        achievements.append(a)
        achievement_names[a["api_name"]] = a.get("display_name") or a["api_name"]

    for d in dlc_rows:
        d["related_names"] = [achievement_names.get(api, api) for api in d["related"]]

    done_w, total_w = weighted_parts(ach_rows)
    rarity_pct = round(done_w / total_w * 100.0, 2) if total_w > 0 else None
    new_count = sum(1 for a in achievements if a["is_new"])

    dlc_owned = [d for d in dlc_rows if d["owned"] == 1]
    dlc_not_owned = [d for d in dlc_rows if d["owned"] == 0]
    dlc_unknown = [d for d in dlc_rows if d["owned"] is None]
    dlc_placeholders = sum(1 for d in dlc_rows if d["placeholder"])

    genres = safe_json_loads(game.get("genres_json"), [])
    m = game_metrics(game)

    achievements_json = json.dumps([
        {
            "api_name": a.get("api_name"),
            "display_name": a.get("display_name"),
            "description": a.get("description") or "",
            "hidden": bool(a.get("hidden")),
            "icon": a.get("icon_local") or a.get("icon") or "",
            "icon_gray": a.get("icon_gray_local") or a.get("icon_gray") or a.get("icon_local") or a.get("icon") or "",
            "achieved": bool(a.get("achieved")),
            "unlock_time": a.get("unlock_time"),
            "unlock_date": a.get("unlock_date") or "",
            "unachievable": bool(a.get("unachievable")),
            "unachievable_reason": a.get("unachievable_reason") or "",
            "rarity_percent": a.get("rarity_percent"),
            "is_new": bool(a.get("is_new")),
            "guide_ru": a.get("guide_ru") or "",
            "guide_en": a.get("guide_en") or "",
            "guide_source": a.get("guide_source") or "",
            "guide_url": a.get("guide_url") or "",
            "guide_status": a.get("guide_status") or "",
            "guide_reason": a.get("guide_reason") or "",
            "guide_screenshots": a.get("guide_screenshots") or [],
            "lifehacks": a.get("lifehacks") or [],
            "checklist": a.get("checklist") or [],
            "dlc_names": a.get("dlc_names") or [],
            "dlc_requires_check": bool(a.get("dlc_requires_check")),
            "screenshots": [{"file_path": s.get("file_path")} for s in (a.get("screenshots") or [])],
        } for a in achievements
    ], ensure_ascii=False).replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

    return tpl(
        request,
        "game.html",
        game=game,
        achievements=achievements,
        achievements_json=achievements_json,
        genres=genres,
        dlc_rows=dlc_rows,
        dlc_owned=dlc_owned,
        dlc_not_owned=dlc_not_owned,
        dlc_unknown=dlc_unknown,
        dlc_placeholders=dlc_placeholders,
        stats={
            "total": m["total"], "unlocked": m["unlocked"], "remaining": m["remaining"],
            "pct": m["pct"], "rawPct": m["raw_pct"], "totalRaw": m["raw_total"],
            "unlockedRaw": m["raw_unlocked"],
            "rarity_pct": rarity_pct, "new_count": new_count,
            "remaining_hours": _remaining_hours(game),
        },
    )


# -------------------- API / actions --------------------

@app.post("/api/sync")
async def api_sync(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    full = bool(body.get("full")) if isinstance(body, dict) else False
    result = await sync_user(user["id"], full=full)
    return JSONResponse(result)


@app.get("/api/sync/status")
def api_sync_status(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    return JSONResponse(get_sync_status(user["id"]))


@app.post("/game/{appid}/toggle-now-playing")
def toggle_now_playing(request: Request, appid: int):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    conn = get_conn()
    try:
        row = conn.execute("SELECT now_playing FROM games WHERE user_id=? AND appid=? AND is_wishlist=0", (user["id"], appid)).fetchone()
        if not row:
            return JSONResponse({"error": "Not found"}, status_code=404)
        nxt = 0 if row["now_playing"] else 1
        conn.execute("UPDATE games SET now_playing=?, updated_at=? WHERE user_id=? AND appid=? AND is_wishlist=0", (nxt, now_iso(), user["id"], appid))
        conn.commit()
        return JSONResponse({"ok": True, "now_playing": nxt})
    finally:
        conn.close()


@app.post("/game/{appid}/toggle-completed")
def toggle_manual_completed(request: Request, appid: int):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    conn = get_conn()
    try:
        row = conn.execute("SELECT manual_completed FROM games WHERE user_id=? AND appid=? AND is_wishlist=0", (user["id"], appid)).fetchone()
        if not row:
            return JSONResponse({"error": "Not found"}, status_code=404)
        nxt = 0 if row["manual_completed"] else 1
        conn.execute("UPDATE games SET manual_completed=?, updated_at=? WHERE user_id=? AND appid=? AND is_wishlist=0", (nxt, now_iso(), user["id"], appid))
        if nxt:
            conn.execute("INSERT OR IGNORE INTO game_completions (user_id, appid, completed_at) VALUES (?, ?, ?)", (user["id"], appid, now_iso()))
        conn.commit()
        return JSONResponse({"ok": True, "manual_completed": nxt})
    finally:
        conn.close()


@app.post("/game/{appid}/refresh-guides")
async def game_refresh_guides(request: Request, appid: int):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        # Explicit user action: refresh every achievement of this game at once,
        # bypassing the GUIDE_CACHE_DAYS interval.
        result = await refresh_guides_for_game(user["id"], appid, force=True)
        return JSONResponse({"ok": True, **result})
    except sqlite3.OperationalError as e:
        if is_locked_error(e):
            return JSONResponse({"error": "База данных занята (идёт синхронизация). Попробуйте позже."}, status_code=503)
        if is_schema_error(e):
            return JSONResponse({"error": "База данных обновляется. Обновите страницу."}, status_code=503)
        return JSONResponse({"error": f"Ошибка базы данных: {e}"}, status_code=500)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/game/{appid}/guide")
async def game_fetch_guide(request: Request, appid: int):
    """On-demand guide lookup for a single achievement (opened in the modal)."""
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    api_name = str(body.get("apiName") or "").strip()
    if not api_name:
        return JSONResponse({"error": "apiName required"}, status_code=400)
    try:
        result = await fetch_guide_for_achievement(
            user["id"], appid, api_name, force=bool(body.get("force"))
        )
        return JSONResponse({"ok": True, **result})
    except sqlite3.OperationalError as e:
        if is_locked_error(e):
            reason = "база данных занята (идёт синхронизация), попробуйте позже"
        elif is_schema_error(e):
            reason = "база данных обновляется, обновите страницу"
        else:
            reason = f"ошибка базы данных ({e})"
        return JSONResponse({"ok": False, "status": "error", "reason": reason})
    except Exception as e:
        return JSONResponse({
            "ok": False, "status": "error", "reason": f"ошибка поиска ({e.__class__.__name__})"
        })


@app.post("/api/achievement/guide/ai")
async def api_achievement_guide_ai(request: Request):
    """Step 3 (manual): synthesize one guide from several found sources via local LLM."""
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "").strip()
    language = str(body.get("language") or "ru").strip().lower()
    if language not in ("ru", "en"):
        language = "ru"
    if not appid or not api_name:
        return JSONResponse({"error": "appid and apiName required"}, status_code=400)

    from services import guide_ai
    if not guide_ai.enabled():
        return JSONResponse({"error": "Локальная AI (Ollama) не настроена. Укажите OLLAMA_URL и модель."}, status_code=503)

    conn = get_conn()
    try:
        row = conn.execute(
            """
            SELECT g.name AS game_name,
                   a.display_name, a.description,
                   m.guide_ru, m.guide_en, m.guide_source, m.guide_url
            FROM achievements a
            JOIN games g ON g.user_id=a.user_id AND g.appid=a.appid AND g.is_wishlist=0
            LEFT JOIN achievement_meta m ON m.user_id=a.user_id AND m.appid=a.appid AND m.api_name=a.api_name
            WHERE a.user_id=? AND a.appid=? AND a.api_name=?
            """,
            (user["id"], appid, api_name),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return JSONResponse({"error": "Achievement not found"}, status_code=404)
    row = dict(row)

    # Manual AI step: by default gather several guides and let the LLM synthesize
    # one clean guide from them (bounded budget). Falls back to normalizing a
    # single text if no sources were collected.
    guide_url = (row.get("guide_url") or "").strip()
    game_name = row.get("game_name") or ""
    ach_name = row.get("display_name") or api_name
    ach_desc = row.get("description") or ""

    result = None
    sources_meta: list[dict] = []
    use_multi = bool(body.get("multi", True))
    if use_multi:
        try:
            from services.guides import collect_guides_for_ai
            async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
                gathered = await collect_guides_for_ai(
                    client,
                    appid=appid,
                    game_name=game_name,
                    achievement_name=ach_name,
                    achievement_description=ach_desc,
                    max_sources=config.GUIDE_AI_SYNTH_MAX_SOURCES,
                    total_chars=config.GUIDE_AI_SYNTH_MAX_CHARS,
                )
        except Exception:
            gathered = []
        if gathered:
            sources_meta = [
                {"source": g.get("source") or "", "url": g.get("url") or ""}
                for g in gathered
            ]
            result = await guide_ai.synthesize_guides(
                game_name=game_name,
                achievement_name=ach_name,
                achievement_description=ach_desc,
                sources=gathered,
                language=language,
            )

    if result is None:
        # Fallback: single text (client-provided, full page by URL, or stored).
        source_text = str(body.get("text") or "").strip()
        full_text = ""
        if guide_url:
            try:
                from services.guides import fetch_full_guide_text
                async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
                    full_text = (await fetch_full_guide_text(client, guide_url) or "").strip()
            except Exception:
                full_text = ""
        if full_text:
            source_text = full_text
        if not source_text:
            source_text = (row.get("guide_ru") or "").strip() or (row.get("guide_en") or "").strip()
        if not source_text:
            return JSONResponse({"error": "Нет исходного текста гайда. Сначала найдите/напишите гайд, затем нажмите «Собрать гайд (ИИ)»."}, status_code=400)

        result = await guide_ai.normalize_guide(
            game_name=game_name,
            achievement_name=ach_name,
            achievement_description=ach_desc,
            guide_text=source_text,
            source=(row.get("guide_source") or guide_url or ""),
            language=language,
        )

    if not result:
        return JSONResponse({"error": "AI не смог обработать гайд (модель недоступна или вернула пустой ответ)."}, status_code=503)

    language_note = ""
    if language == "ru" and guide_ai.is_mostly_english(result.get("guide") or ""):
        language_note = "Ответ модели получился на английском — нажмите «Перевести на русский»."

    payload = {
        "ok": True,
        "language": language,
        "guide": result.get("guide") or "",
        "short": result.get("short") or "",
        "model": result.get("model") or "",
        "guide_ru": result.get("guide_ru") or "",
        "guide_en": result.get("guide_en") or "",
        "sources": sources_meta,
    }
    if result.get("missing"):
        payload["missing"] = result.get("missing")
    if result.get("used_sources"):
        payload["used_sources"] = result.get("used_sources")
    if language_note:
        payload["language_note"] = language_note
    return JSONResponse(payload)


@app.post("/api/achievement/guide/translate")
async def api_achievement_guide_translate(request: Request):
    """Manual translation of the current guide text into Russian (local LLM)."""
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "").strip()
    if not appid or not api_name:
        return JSONResponse({"error": "appid and apiName required"}, status_code=400)

    from services import guide_ai
    if not guide_ai.enabled():
        return JSONResponse({"error": "Локальная AI (Ollama) не настроена. Укажите OLLAMA_URL и модель."}, status_code=503)

    source_text = str(body.get("text") or "").strip()
    conn = get_conn()
    try:
        row = conn.execute(
            """
            SELECT g.name AS game_name, a.display_name,
                   m.guide_ru, m.guide_en, m.guide_source, m.guide_url
            FROM achievements a
            JOIN games g ON g.user_id=a.user_id AND g.appid=a.appid AND g.is_wishlist=0
            LEFT JOIN achievement_meta m ON m.user_id=a.user_id AND m.appid=a.appid AND m.api_name=a.api_name
            WHERE a.user_id=? AND a.appid=? AND a.api_name=?
            """,
            (user["id"], appid, api_name),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return JSONResponse({"error": "Achievement not found"}, status_code=404)
    row = dict(row)
    if not source_text:
        source_text = (row.get("guide_en") or "").strip() or (row.get("guide_ru") or "").strip()
    if not source_text:
        return JSONResponse({"error": "Нет текста гайда для перевода."}, status_code=400)

    result = await guide_ai.translate_to_russian(
        text=source_text,
        game_name=row.get("game_name") or "",
        achievement_name=row.get("display_name") or api_name,
    )
    if not result:
        return JSONResponse({"error": "AI не смог перевести гайд (модель недоступна или вернула пустой ответ)."}, status_code=503)
    if guide_ai.is_mostly_english(result.get("guide") or ""):
        return JSONResponse({"error": "Модель вернула английский текст вместо перевода. Попробуйте ещё раз."}, status_code=503)
    return JSONResponse({
        "ok": True,
        "language": "ru",
        "guide": result.get("guide") or "",
        "short": result.get("short") or "",
        "model": result.get("model") or "",
        "guide_ru": result.get("guide_ru") or "",
        "guide_en": "",
        "sources": [],
    })


@app.post("/game/{appid}/refresh-dlc")
async def game_refresh_dlc(request: Request, appid: int):
    """Fetch missing DLC names from the Store API (cached, rate-limited)."""
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    conn = get_conn()
    try:
        game = conn.execute(
            "SELECT appid FROM games WHERE user_id=? AND appid=? AND is_wishlist=0",
            (user["id"], appid),
        ).fetchone()
        if not game:
            return JSONResponse({"error": "Not found"}, status_code=404)
    finally:
        conn.close()
    try:
        result = await dlc_svc.refresh_names(user["id"], appid)
        return JSONResponse({"ok": True, **result})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/achievement/meta")
async def api_achievement_meta(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "")
    if not appid or not api_name:
        return JSONResponse({"error": "appid and apiName required"}, status_code=400)

    guide_ru = body.get("guideRu")
    guide_en = body.get("guideEn")
    guide_source = body.get("guideSource")
    guide_url = body.get("guideUrl")
    lifehacks = body.get("lifehacks")
    unachievable = body.get("unachievable")
    unachievable_reason = body.get("unachievableReason")

    conn = get_conn()
    try:
        conn.execute("INSERT OR IGNORE INTO achievement_meta (user_id, appid, api_name) VALUES (?, ?, ?)", (user["id"], appid, api_name))
        if any(v is not None for v in [guide_ru, guide_en, guide_source, guide_url, lifehacks]):
            existing = conn.execute("SELECT * FROM achievement_meta WHERE user_id=? AND appid=? AND api_name=?", (user["id"], appid, api_name)).fetchone()
            ex = dict(existing) if existing else {}
            next_lifehacks = None
            if lifehacks is not None:
                if isinstance(lifehacks, list):
                    next_lifehacks = json.dumps(lifehacks, ensure_ascii=False)
                else:
                    next_lifehacks = json.dumps(safe_json_loads(str(lifehacks), safe_json_loads(ex.get("lifehacks_json"), [])), ensure_ascii=False)
            touch_guide = any(v is not None for v in [guide_ru, guide_en, guide_source, guide_url])
            conn.execute(
                """
                UPDATE achievement_meta SET
                    guide_ru = COALESCE(?, guide_ru),
                    guide_en = COALESCE(?, guide_en),
                    guide_source = COALESCE(?, guide_source),
                    guide_url = COALESCE(?, guide_url),
                    lifehacks_json = COALESCE(?, lifehacks_json),
                    guide_manual = CASE WHEN ? THEN 1 ELSE guide_manual END,
                    updated_at = ?
                WHERE user_id=? AND appid=? AND api_name=?
                """,
                (
                    str(guide_ru) if guide_ru is not None else None,
                    str(guide_en) if guide_en is not None else None,
                    str(guide_source) if guide_source is not None else None,
                    str(guide_url) if guide_url is not None else None,
                    next_lifehacks,
                    1 if touch_guide else 0,
                    now_iso(), user["id"], appid, api_name,
                ),
            )
        if unachievable is not None or unachievable_reason is not None:
            conn.execute(
                "UPDATE achievements SET unachievable=COALESCE(?, unachievable), unachievable_reason=COALESCE(?, unachievable_reason), updated_at=? WHERE user_id=? AND appid=? AND api_name=?",
                (
                    (1 if unachievable else 0) if unachievable is not None else None,
                    str(unachievable_reason)[:500] if unachievable_reason is not None else None,
                    now_iso(), user["id"], appid, api_name,
                ),
            )
            recompute_game_totals(conn, user["id"], appid)
        conn.commit()
        return JSONResponse({"ok": True})
    finally:
        conn.close()


@app.post("/api/achievement/checklist")
async def api_checklist_save(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "")
    checklist = body.get("checklist") or []
    if not appid or not api_name:
        return JSONResponse({"error": "Missing fields"}, status_code=400)
    if not isinstance(checklist, list):
        checklist = []
    clean = []
    for i, it in enumerate(checklist[:500]):
        if not isinstance(it, dict):
            continue
        text = str(it.get("text") or "").strip()
        if not text:
            continue
        clean.append({
            "id": str(it.get("id") or f"item_{i+1}")[:80],
            "text": text[:500],
            "done": bool(it.get("done")),
            "location": str(it.get("location") or "")[:300],
            "coords": str(it.get("coords") or "")[:120],
            "mapNote": str(it.get("mapNote") or "")[:300],
        })
    conn = get_conn()
    try:
        conn.execute(
            """
            INSERT INTO achievement_meta (user_id, appid, api_name, checklist_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, appid, api_name) DO UPDATE SET checklist_json=excluded.checklist_json, updated_at=excluded.updated_at
            """,
            (user["id"], appid, api_name, json.dumps(clean, ensure_ascii=False), now_iso()),
        )
        conn.commit()
        return JSONResponse({"ok": True, "count": len(clean)})
    finally:
        conn.close()


@app.post("/api/achievement/checklist/toggle")
async def api_checklist_toggle(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "")
    item_id = str(body.get("itemId") or "")
    done = bool(body.get("done"))
    if not appid or not api_name or not item_id:
        return JSONResponse({"error": "Missing fields"}, status_code=400)
    conn = get_conn()
    try:
        row = conn.execute("SELECT checklist_json FROM achievement_meta WHERE user_id=? AND appid=? AND api_name=?", (user["id"], appid, api_name)).fetchone()
        items = safe_json_loads(row["checklist_json"] if row else None, [])
        found = False
        for it in items:
            if str(it.get("id")) == item_id:
                it["done"] = done
                found = True
                break
        if not found:
            return JSONResponse({"error": "Item not found"}, status_code=404)
        conn.execute("UPDATE achievement_meta SET checklist_json=?, updated_at=? WHERE user_id=? AND appid=? AND api_name=?",
                     (json.dumps(items, ensure_ascii=False), now_iso(), user["id"], appid, api_name))
        conn.commit()
        return JSONResponse({"ok": True})
    finally:
        conn.close()


@app.post("/api/achievement/share")
async def api_share(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "")
    if not appid or not api_name:
        return JSONResponse({"error": "Missing fields"}, status_code=400)
    conn = get_conn()
    try:
        existing = conn.execute("SELECT token FROM share_links WHERE user_id=? AND appid=? AND api_name=?", (user["id"], appid, api_name)).fetchone()
        if existing:
            token = existing["token"]
        else:
            token = slug_token(12)
            conn.execute("INSERT INTO share_links (token, user_id, appid, api_name) VALUES (?, ?, ?, ?)", (token, user["id"], appid, api_name))
            conn.commit()
        return JSONResponse({"ok": True, "token": token, "url": f"/share/{token}"})
    finally:
        conn.close()


@app.post("/api/profile/share")
async def api_profile_share(request: Request):
    """Create (or reuse) a read-only token for the public profile page."""
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    ensure_schema()
    conn = get_conn()
    try:
        existing = conn.execute(
            "SELECT token FROM profile_share_links WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
            (user["id"],),
        ).fetchone()
        if existing:
            token = existing["token"]
        else:
            token = slug_token(12)
            conn.execute(
                "INSERT INTO profile_share_links (token, user_id) VALUES (?, ?)",
                (token, user["id"]),
            )
            conn.commit()
        return JSONResponse({"ok": True, "token": token, "url": f"/p/{token}"})
    finally:
        conn.close()


@app.post("/api/achievement/unachievable")
async def api_unachievable(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "")
    unachievable = bool(body.get("unachievable"))
    reason = str(body.get("reason") or "")[:500]
    if not appid or not api_name:
        return JSONResponse({"error": "Missing fields"}, status_code=400)
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE achievements SET unachievable=?, unachievable_reason=?, updated_at=? WHERE user_id=? AND appid=? AND api_name=?",
            (1 if unachievable else 0, reason or None, now_iso(), user["id"], appid, api_name),
        )
        recompute_game_totals(conn, user["id"], appid)
        conn.commit()
        return JSONResponse({"ok": True})
    finally:
        conn.close()


@app.post("/api/achievement/lifehack/add")
async def api_lifehack_add(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    appid = int(body.get("appid") or 0)
    api_name = str(body.get("apiName") or "")
    text = str(body.get("text") or "").strip()
    if not appid or not api_name or not text:
        return JSONResponse({"error": "Missing fields"}, status_code=400)
    conn = get_conn()
    try:
        conn.execute("INSERT OR IGNORE INTO achievement_meta (user_id, appid, api_name) VALUES (?, ?, ?)", (user["id"], appid, api_name))
        row = conn.execute("SELECT lifehacks_json FROM achievement_meta WHERE user_id=? AND appid=? AND api_name=?", (user["id"], appid, api_name)).fetchone()
        items = safe_json_loads(row["lifehacks_json"] if row else None, [])
        items.append({
            "text": text[:1000],
            "source": str(body.get("source") or "Manual")[:200],
            "url": str(body.get("url") or "")[:500],
            "date": now_iso()[:10],
            "risky": bool(body.get("risky")),
            "outdated": bool(body.get("outdated")),
            "manual": True,
        })
        conn.execute("UPDATE achievement_meta SET lifehacks_json=?, updated_at=? WHERE user_id=? AND appid=? AND api_name=?",
                     (json.dumps(items[-50:], ensure_ascii=False), now_iso(), user["id"], appid, api_name))
        conn.commit()
        return JSONResponse({"ok": True})
    finally:
        conn.close()


@app.post("/game/{appid}/screenshot")
async def api_upload_screenshot_body(request: Request, appid: int):
    """Upload a screenshot; api_name comes from the JSON body (supports slashes)."""
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    api_name = str(body.get("apiName") or "")
    if not api_name:
        return JSONResponse({"error": "apiName required"}, status_code=400)
    return await _save_screenshot(user, appid, api_name, body.get("dataUrl"))


@app.post("/game/{appid}/achievement/{api_name:path}/screenshot")
async def api_upload_screenshot(request: Request, appid: int, api_name: str):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    body = await request.json()
    return await _save_screenshot(user, appid, api_name, body.get("dataUrl"))


async def _save_screenshot(user: dict, appid: int, api_name: str, data_url: str):
    data_url = str(data_url or "")
    m = re.match(r"^data:image/(png|jpeg|jpg|webp);base64,(.+)$", data_url, re.DOTALL)
    if not m:
        return JSONResponse({"error": "Invalid image data. Use PNG/JPEG/WEBP."}, status_code=400)
    ext = "jpg" if m.group(1) == "jpeg" else m.group(1)
    try:
        raw = base64.b64decode(m.group(2), validate=False)
    except Exception:
        return JSONResponse({"error": "Invalid base64 image data."}, status_code=400)
    if len(raw) > 5 * 1024 * 1024:
        return JSONResponse({"error": "Image too large (max 5MB)."}, status_code=400)
    folder = config.SCREENSHOTS_DIR / str(user["id"]) / str(appid)
    folder.mkdir(parents=True, exist_ok=True)
    fname = f"{int(time.time()*1000)}_{sanitize_filename(api_name)[:40]}_{slug_token(4)}.{ext}"
    dest = folder / fname
    dest.write_bytes(raw)
    rel = f"/storage/screenshots/{user['id']}/{appid}/{fname}"
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO screenshots (user_id, appid, api_name, file_path, original_name) VALUES (?, ?, ?, ?, ?)",
            (user["id"], appid, api_name, rel, fname),
        )
        conn.commit()
    finally:
        conn.close()
    return JSONResponse({"ok": True, "screenshot": {"file_path": rel}})


# -------------------- Public profile --------------------

@app.get("/p/{token}", response_class=HTMLResponse)
@app.get("/profile/{token}", response_class=HTMLResponse)
def public_profile_page(request: Request, token: str):
    """Read-only profile. Only explicitly whitelisted public fields are passed."""
    ensure_schema()
    conn = get_conn()
    try:
        link = conn.execute("SELECT user_id FROM profile_share_links WHERE token=?", (token,)).fetchone()
        if not link:
            return HTMLResponse("Profile link not found", status_code=404)
        user_id = int(link["user_id"])
        user_row = conn.execute(
            "SELECT persona_name, avatar, profile_url FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not user_row:
            return HTMLResponse("Profile link not found", status_code=404)
        game_rows = conn.execute(
            """
            SELECT appid, name, header_image, playtime_forever, total_achievements,
                   unlocked_achievements, achievable_total, unlocked_achievable,
                   hltb_main_hours, manual_completed
            FROM games
            WHERE user_id=? AND is_wishlist=0 AND has_achievements=1
            ORDER BY unlocked_achievable DESC, name ASC
            """,
            (user_id,),
        ).fetchall()
        ach_rows = conn.execute(
            """
            SELECT a.appid, a.display_name, a.description, a.hidden, a.icon, a.icon_local,
                   a.achieved, a.unlock_time, a.unachievable,
                   r.percent AS rarity_percent, r.percent AS percent
            FROM achievements a
            LEFT JOIN achievement_rarity r ON r.appid=a.appid AND r.api_name=a.api_name
            WHERE a.user_id=?
            ORDER BY a.appid, a.achieved DESC, a.display_name ASC
            """,
            (user_id,),
        ).fetchall()
    finally:
        conn.close()

    profile = {
        "persona_name": user_row["persona_name"] or "Steam profile",
        "avatar": user_row["avatar"] or "",
        "profile_url": user_row["profile_url"] or "",
    }

    games_by_appid: dict[int, list[dict]] = {}
    for row in ach_rows:
        games_by_appid.setdefault(int(row["appid"]), []).append(dict(row))

    games = []
    total_games = 0
    completed_games = 0
    total_unlocked = 0
    total_achievable = 0
    sum_pct = 0.0
    weighted_done = 0.0
    weighted_total = 0.0
    for row in game_rows:
        g = dict(row)
        m = game_metrics(g)
        appid = int(g["appid"])
        rows = games_by_appid.get(appid, [])
        done_w, all_w = weighted_parts(rows)
        weighted_done += done_w
        weighted_total += all_w
        total_games += 1
        completed_games += 1 if m["completed"] else 0
        total_unlocked += m["unlocked"]
        total_achievable += m["total"]
        sum_pct += m["pct"]
        games.append({
            "appid": appid,
            "name": g.get("name") or f"App {appid}",
            "header_image": g.get("header_image") or "",
            "hours": round(int(g.get("playtime_forever") or 0) / 60.0, 1),
            "unlocked": m["unlocked"],
            "total": m["total"],
            "remaining": m["remaining"],
            "pct": round(m["pct"], 2),
            "rarity_pct": round(done_w / all_w * 100.0, 2) if all_w > 0 else None,
            "completed": m["completed"],
        })

    game_names = {g["appid"]: g["name"] for g in games}
    achievements_by_game = []
    for appid in sorted(games_by_appid, key=lambda a: game_names.get(a, "").lower()):
        items = []
        for row in games_by_appid[appid]:
            hidden_locked = bool(row.get("hidden")) and not bool(row.get("achieved"))
            items.append({
                "display_name": row.get("display_name") or "Achievement",
                "description": "" if hidden_locked else (row.get("description") or ""),
                "icon": row.get("icon_local") or row.get("icon") or "",
                "achieved": bool(row.get("achieved")),
                "unlock_date": format_unlock_time(row.get("unlock_time")),
                "rarity_percent": _float_or_none(row.get("rarity_percent")),
                "unachievable": bool(row.get("unachievable")),
            })
        achievements_by_game.append({
            "appid": appid,
            "name": game_names.get(appid, f"App {appid}"),
            "achievements": items,
        })

    stats = {
        "total_games": total_games,
        "completed_games": completed_games,
        "total_unlocked": total_unlocked,
        "total_achievable": total_achievable,
        "avg_completion": round(sum_pct / total_games, 2) if total_games else 0.0,
        "overall_pct": round(total_unlocked / total_achievable * 100.0, 2) if total_achievable else 0.0,
        "rarity_pct": round(weighted_done / weighted_total * 100.0, 2) if weighted_total > 0 else None,
    }
    return tpl(
        request,
        "profile_public.html",
        current_user=None,
        profile=profile,
        stats=stats,
        games=games,
        achievements_by_game=achievements_by_game,
    )


# -------------------- Share page --------------------

@app.get("/share/{token}", response_class=HTMLResponse)
def share_page(request: Request, token: str):
    conn = get_conn()
    try:
        link = conn.execute("SELECT * FROM share_links WHERE token=?", (token,)).fetchone()
        if not link:
            return HTMLResponse("Share link not found", status_code=404)
        link = dict(link)
        game = conn.execute("SELECT appid, name, header_image FROM games WHERE user_id=? AND appid=? LIMIT 1", (link["user_id"], link["appid"])).fetchone()
        ach = conn.execute("SELECT api_name, display_name, description, icon, icon_local, achieved FROM achievements WHERE user_id=? AND appid=? AND api_name=?",
                           (link["user_id"], link["appid"], link["api_name"])).fetchone()
        meta = conn.execute("SELECT checklist_json FROM achievement_meta WHERE user_id=? AND appid=? AND api_name=?",
                            (link["user_id"], link["appid"], link["api_name"])).fetchone()
    finally:
        conn.close()
    checklist = safe_json_loads(meta["checklist_json"] if meta else None, [])
    game = dict(game) if game else {"appid": link["appid"], "name": f"App {link['appid']}", "header_image": ""}
    ach = dict(ach) if ach else {"api_name": link["api_name"], "display_name": link["api_name"], "description": "", "icon": "", "icon_local": "", "achieved": 0}
    return tpl(request, "share.html", token=token, game=game, achievement=ach, checklist=checklist)


@app.get("/health")
def health():
    return {"ok": True}
