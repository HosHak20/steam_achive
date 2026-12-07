import asyncio
import time
from typing import Any, Optional
import httpx
import config

# Simple global rate limiter (async-friendly)
_last_steam_call = 0.0
_last_store_call = 0.0
_steam_lock = asyncio.Lock()
_store_lock = asyncio.Lock()

async def _pace(lock: asyncio.Lock, attr_name: str, delay: float):
    global _last_steam_call, _last_store_call
    async with lock:
        now = time.monotonic()
        last = _last_steam_call if attr_name == "steam" else _last_store_call
        wait = delay - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        if attr_name == "steam":
            _last_steam_call = time.monotonic()
        else:
            _last_store_call = time.monotonic()

async def steam_get(client: httpx.AsyncClient, path: str, params: dict) -> Any:
    """GET Steam Web API with pacing + basic retry on 429/5xx."""
    url = config.STEAM_API_BASE + path
    last_err = None
    for attempt in range(4):
        await _pace(_steam_lock, "steam", config.STEAM_API_DELAY)
        try:
            r = await client.get(url, params=params, timeout=25.0)
            if r.status_code == 429 or 500 <= r.status_code <= 504:
                last_err = RuntimeError(f"Steam API HTTP {r.status_code} for {path}")
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            if not r.text:
                return None
            return r.json()
        except Exception as e:
            last_err = e
            if attempt < 3:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
    raise last_err  # type: ignore

def normalize_steam_id(inp: str) -> str | dict | None:
    s = (inp or "").strip()
    if not s:
        return None
    m = re_search(r"steamcommunity\.com/profiles/(\d{17})", s)
    if m:
        return m.group(1)
    m = re_search(r"steamcommunity\.com/id/([^/?#]+)", s)
    if m:
        return {"vanity": m.group(1)}
    if re_fullmatch(r"\d{17}", s):
        return s
    if re_fullmatch(r"\d+", s):
        return s  # let API validate
    if re_fullmatch(r"[a-zA-Z0-9_-]{2,64}", s):
        return {"vanity": s}
    return None

import re as _re
def re_search(pattern, s):
    return _re.search(pattern, s, _re.IGNORECASE)
def re_fullmatch(pattern, s):
    return _re.fullmatch(pattern, s)

async def resolve_vanity(client: httpx.AsyncClient, api_key: str, vanity: str) -> Optional[str]:
    data = await steam_get(client, "/ISteamUser/ResolveVanityURL/v1/", {"key": api_key, "vanityurl": vanity})
    if data and data.get("response", {}).get("success") == 1:
        return str(data["response"]["steamid"])
    return None

async def get_player_summaries(client: httpx.AsyncClient, api_key: str, steam_id: str) -> Optional[dict]:
    data = await steam_get(client, "/ISteamUser/GetPlayerSummaries/v2/", {"key": api_key, "steamids": steam_id})
    players = (data or {}).get("response", {}).get("players") or []
    return players[0] if players else None

async def validate_credentials(client: httpx.AsyncClient, api_key: str, steam_id_input: str) -> dict:
    key = (api_key or "").strip()
    if not key:
        raise ValueError("Steam Web API key is required.")
    normalized = normalize_steam_id(steam_id_input)
    if not normalized:
        raise ValueError("Invalid SteamID64 or profile URL.")
    if isinstance(normalized, dict):
        steam_id = await resolve_vanity(client, key, normalized["vanity"])
        if not steam_id:
            raise ValueError("Could not resolve vanity URL to SteamID64. Check the profile URL/name.")
    else:
        steam_id = str(normalized)

    try:
        summary = await get_player_summaries(client, key, steam_id)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403):
            raise ValueError("Invalid Steam Web API key or access denied.")
        raise ValueError(f"Failed to contact Steam API: {e}")
    except Exception as e:
        raise ValueError(f"Failed to contact Steam API: {e}")

    if not summary:
        raise ValueError("Steam profile not found. Check SteamID64.")
    visibility = int(summary.get("communityvisibilitystate", 0))
    return {
        "steam_id": str(summary.get("steamid", steam_id)),
        "persona_name": summary.get("personaname") or steam_id,
        "avatar": summary.get("avatarfull") or summary.get("avatar") or "",
        "profile_url": summary.get("profileurl") or f"https://steamcommunity.com/profiles/{steam_id}",
        "is_public": visibility == 3,
        "visibility": visibility,
    }

async def get_owned_games(client: httpx.AsyncClient, api_key: str, steam_id: str) -> dict:
    data = await steam_get(client, "/IPlayerService/GetOwnedGames/v1/", {
        "key": api_key,
        "steamid": steam_id,
        "include_appinfo": True,
        "include_played_free_games": False,
        "format": "json",
    })
    resp = (data or {}).get("response") or {}
    # When profile is private, response can be empty / missing games
    games = resp.get("games")
    if games is None:
        return {"games": [], "game_count": 0, "private": True}
    return {"games": games, "game_count": resp.get("game_count", len(games)), "private": False}

async def get_schema_for_game(client: httpx.AsyncClient, api_key: str, appid: int, lang: str = "english") -> Optional[dict]:
    try:
        data = await steam_get(client, "/ISteamUserStats/GetSchemaForGame/v2/", {
            "key": api_key,
            "appid": appid,
            "l": lang,
        })
    except Exception:
        return None
    if not data or not data.get("game"):
        return None
    return data["game"]

async def get_player_achievements(client: httpx.AsyncClient, api_key: str, steam_id: str, appid: int) -> dict:
    try:
        data = await steam_get(client, "/ISteamUserStats/GetPlayerAchievements/v1/", {
            "key": api_key,
            "steamid": steam_id,
            "appid": appid,
        })
    except Exception:
        return {"achievements": [], "success": False}
    stats = (data or {}).get("playerstats") or {}
    return {"achievements": stats.get("achievements") or [], "success": bool(stats.get("success"))}

async def get_global_achievement_percentages(client: httpx.AsyncClient, appid: int) -> dict:
    # No key needed; best-effort
    try:
        await _pace(_steam_lock, "steam", config.STEAM_API_DELAY)
        r = await client.get(config.STEAM_API_BASE + "/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/", params={"gameid": appid}, timeout=20.0)
        if r.status_code != 200:
            return {}
        data = r.json()
        lst = (((data or {}).get("achievementpercentages") or {}).get("achievements")) or []
        return {str(a.get("name")): float(a.get("percent", 0)) for a in lst if a.get("name")}
    except Exception:
        return {}
