import asyncio
import time
from typing import Optional
import httpx
import config

_last_store_call = 0.0
_store_lock = asyncio.Lock()

async def _pace_store():
    global _last_store_call
    async with _store_lock:
        now = time.monotonic()
        wait = config.STORE_API_DELAY - (now - _last_store_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_store_call = time.monotonic()

async def get_app_details(client: httpx.AsyncClient, appid: int) -> Optional[dict]:
    """Fetch Store appdetails (cc=ru per spec). Returns normalized dict or None."""
    for attempt in range(3):
        await _pace_store()
        try:
            r = await client.get(
                f"{config.STEAM_STORE_BASE}/api/appdetails",
                params={"appids": appid, "cc": "ru", "l": "english"},
                timeout=25.0,
            )
            if r.status_code == 429 or 500 <= r.status_code <= 504:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code != 200:
                return None
            data = r.json()
            entry = (data or {}).get(str(appid))
            if not entry or not entry.get("success") or not entry.get("data"):
                return None
            d = entry["data"]
            genres = [g.get("description") for g in (d.get("genres") or []) if g.get("description")]
            return {
                "appid": appid,
                "name": d.get("name") or "",
                "header_image": d.get("header_image") or "",
                "genres": genres,
                "dlc": d.get("dlc") or [],
                "type": d.get("type") or "",
                "is_free": bool(d.get("is_free")),
            }
        except Exception:
            if attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
            return None
    return None

async def get_wishlist(client: httpx.AsyncClient, steam_id: str) -> list[dict]:
    """Fetch wishlist via public wishlistdata endpoint. Returns list of {appid, name, added, capsule}.
    Raises ValueError with code-like message when private/inaccessible.
    """
    results: list[dict] = []
    page = 0
    while page < 20:  # safety cap
        await _pace_store()
        url = f"{config.STEAM_STORE_BASE}/wishlist/profiles/{steam_id}/wishlistdata/"
        try:
            r = await client.get(url, params={"p": page, "cc": "ru"}, timeout=25.0)
        except Exception:
            if page == 0:
                return await _wishlist_vanity_fallback(client, steam_id)
            break
        if r.status_code in (401, 403):
            raise ValueError("Wishlist is private or inaccessible")
        if r.status_code != 200:
            if page == 0:
                return await _wishlist_vanity_fallback(client, steam_id)
            break
        text = r.text.strip()
        if not text or text in ("[]", "{}", "null"):
            break
        try:
            data = r.json()
        except Exception:
            break
        if isinstance(data, list):
            break
        if not isinstance(data, dict) or len(data) == 0:
            break
        for k, v in data.items():
            try:
                appid = int(k)
            except Exception:
                continue
            if not isinstance(v, dict):
                v = {}
            results.append({
                "appid": appid,
                "name": v.get("name") or f"App {appid}",
                "added": v.get("added"),
                "capsule": v.get("capsule"),
            })
        if len(data) < 100:
            break
        page += 1

    # dedupe
    seen = set()
    out = []
    for item in results:
        if item["appid"] in seen:
            continue
        seen.add(item["appid"])
        out.append(item)
    return out

async def _wishlist_vanity_fallback(client: httpx.AsyncClient, steam_id_or_vanity: str) -> list[dict]:
    results: list[dict] = []
    page = 0
    while page < 20:
        await _pace_store()
        url = f"{config.STEAM_STORE_BASE}/wishlist/id/{steam_id_or_vanity}/wishlistdata/"
        try:
            r = await client.get(url, params={"p": page, "cc": "ru"}, timeout=20.0)
        except Exception:
            break
        if r.status_code != 200:
            break
        text = r.text.strip()
        if not text or text in ("[]", "{}", "null"):
            break
        try:
            data = r.json()
        except Exception:
            break
        if isinstance(data, list) or not isinstance(data, dict) or len(data) == 0:
            break
        for k, v in data.items():
            try:
                appid = int(k)
            except Exception:
                continue
            v = v if isinstance(v, dict) else {}
            results.append({"appid": appid, "name": v.get("name") or f"App {appid}", "added": v.get("added"), "capsule": v.get("capsule")})
        if len(data) < 100:
            break
        page += 1
    return results
