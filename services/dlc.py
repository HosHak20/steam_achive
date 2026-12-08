"""DLC metadata + heuristic achievement association.

Steam does not expose a reliable "achievement -> DLC" mapping.  We therefore:
  * treat a DLC as owned when it appears in the user's library, or when a
    heuristically associated achievement has already been unlocked;
  * match DLC names against achievement names/descriptions;
  * mark everything that is not certain with ``requires_check`` so the UI can
    show a "требует проверки" badge instead of pretending to know.
"""
from __future__ import annotations

import re
from typing import Iterable

import config
from utils import now_iso, safe_json_loads, days_since
from services import store

_STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "pack", "packs", "dlc",
    "content", "expansion", "addon", "add", "edition", "complete", "collection",
    "bundle", "season", "pass", "game", "steam", "new", "part", "chapter",
    "для", "или", "это", "все", "всё", "игр", "игра", "игры", "дополнение",
    "набор", "коллекция", "издание", "сезон", "часть", "глава",
}


def _tokens(text: str | None) -> set[str]:
    words = re.findall(r"[a-zа-яё0-9]+", (text or "").lower())
    return {w for w in words if len(w) >= 3 and w not in _STOPWORDS}


def _is_placeholder(name: str | None, appid: int) -> bool:
    return not name or name.strip() in ("", f"DLC {appid}", f"App {appid}")


def _associate(name: str, game_name: str, achievements: list[dict]) -> tuple[list[str], str]:
    """Return (related api_names, confidence). Confidence is high/low/none."""
    dlc_tokens = _tokens(name) - _tokens(game_name)
    if not dlc_tokens or not achievements:
        return [], "none"

    scored: list[tuple[int, str]] = []
    for a in achievements:
        hay = " ".join([
            str(a.get("display_name") or ""),
            str(a.get("description") or ""),
            str(a.get("api_name") or ""),
        ]).lower()
        hits = sum(1 for token in dlc_tokens if token in hay)
        if hits:
            scored.append((hits, str(a.get("api_name"))))

    if not scored:
        return [], "none"

    top = max(hits for hits, _ in scored)
    related = [api for hits, api in scored if hits == top]
    confidence = "high" if top >= 2 else "low"
    return related, confidence


def build_rows(
    dlc_ids: Iterable,
    owned_names: dict[int, str],
    achievements: list[dict],
    existing_rows: dict[int, dict],
    game_name: str,
) -> list[dict]:
    rows: list[dict] = []
    for raw_id in dlc_ids:
        try:
            did = int(raw_id)
        except (TypeError, ValueError):
            continue

        existing = existing_rows.get(did) or {}
        existing_name = existing.get("name")
        # Prefer a name from the library, then a previously cached real name.
        if did in owned_names and owned_names[did]:
            name = owned_names[did]
        elif not _is_placeholder(existing_name, did):
            name = str(existing_name)
        else:
            name = f"DLC {did}"

        related, assoc_conf = _associate(name, game_name, achievements)
        achieved_related = False
        if related:
            by_name = {str(a.get("api_name")): a for a in achievements}
            achieved_related = any(bool(by_name.get(api, {}).get("achieved")) for api in related)

        if did in owned_names:
            owned: int | None = 1
            confidence = "library"
        elif related and achieved_related:
            owned = 1
            confidence = "achievements"
        elif related:
            owned = 0
            confidence = "heuristic"
        else:
            owned = None
            confidence = "unknown"

        requires_check = 1 if confidence in ("heuristic", "unknown") or assoc_conf == "low" else 0
        rows.append({
            "dlc_appid": did,
            "name": name,
            "owned": owned,
            "confidence": confidence,
            "related": related,
            "requires_check": requires_check,
            "store_cached_at": existing.get("store_cached_at"),
        })

    # If one achievement is matched to several DLCs, the heuristic is ambiguous.
    assoc_count: dict[str, int] = {}
    for row in rows:
        for api in row["related"]:
            assoc_count[api] = assoc_count.get(api, 0) + 1
    for row in rows:
        if any(assoc_count.get(api, 0) > 1 for api in row["related"]):
            row["requires_check"] = 1
            if row["confidence"] in ("library", "achievements"):
                row["confidence"] = "ambiguous"
    return rows


def update_metadata(conn, user_id: int, appid: int) -> list[dict]:
    """Rebuild game_dlc rows using data already stored in SQLite (no network)."""
    import json

    game = conn.execute(
        "SELECT name, dlc_json FROM games WHERE user_id=? AND appid=? AND is_wishlist=0",
        (user_id, appid),
    ).fetchone()
    if not game:
        return []

    dlc_ids = safe_json_loads(game["dlc_json"], [])
    if not isinstance(dlc_ids, list):
        dlc_ids = []

    owned_names = {
        int(r["appid"]): str(r["name"] or "")
        for r in conn.execute(
            "SELECT appid, name FROM games WHERE user_id=? AND is_wishlist=0",
            (user_id,),
        ).fetchall()
    }
    achievements = [dict(r) for r in conn.execute(
        "SELECT api_name, display_name, description, achieved FROM achievements WHERE user_id=? AND appid=?",
        (user_id, appid),
    ).fetchall()]
    existing_rows = {
        int(r["dlc_appid"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM game_dlc WHERE user_id=? AND appid=?",
            (user_id, appid),
        ).fetchall()
    }

    rows = build_rows(dlc_ids, owned_names, achievements, existing_rows, game["name"] or "")
    for row in rows:
        conn.execute(
            """
            INSERT INTO game_dlc (user_id, appid, dlc_appid, name, owned, confidence,
                related_json, requires_check, store_cached_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, appid, dlc_appid) DO UPDATE SET
                name=excluded.name,
                owned=excluded.owned,
                confidence=excluded.confidence,
                related_json=excluded.related_json,
                requires_check=excluded.requires_check,
                store_cached_at=COALESCE(excluded.store_cached_at, game_dlc.store_cached_at),
                updated_at=excluded.updated_at
            """,
            (
                user_id, appid, row["dlc_appid"], row["name"], row["owned"],
                row["confidence"], json.dumps(row["related"], ensure_ascii=False),
                row["requires_check"], row["store_cached_at"], now_iso(),
            ),
        )

    # Remove DLCs that disappeared from the Store response.
    keep = [row["dlc_appid"] for row in rows]
    if keep:
        placeholders = ",".join("?" for _ in keep)
        conn.execute(
            f"DELETE FROM game_dlc WHERE user_id=? AND appid=? AND dlc_appid NOT IN ({placeholders})",
            (user_id, appid, *keep),
        )
    else:
        conn.execute("DELETE FROM game_dlc WHERE user_id=? AND appid=?", (user_id, appid))
    return rows


async def refresh_names(user_id: int, appid: int, limit: int = 25) -> dict:
    """Fetch human-readable names for DLC placeholders from the Store API."""
    from db import get_conn

    conn = get_conn()
    updated = 0
    try:
        game = conn.execute(
            "SELECT name, dlc_json FROM games WHERE user_id=? AND appid=? AND is_wishlist=0",
            (user_id, appid),
        ).fetchone()
        if not game:
            return {"updated": 0, "total": 0}

        dlc_ids = safe_json_loads(game["dlc_json"], [])
        existing = {
            int(r["dlc_appid"]): dict(r)
            for r in conn.execute(
                "SELECT * FROM game_dlc WHERE user_id=? AND appid=?",
                (user_id, appid),
            ).fetchall()
        }

        import httpx

        async with httpx.AsyncClient(follow_redirects=True) as client:
            for raw_id in dlc_ids:
                if updated >= limit:
                    break
                try:
                    did = int(raw_id)
                except (TypeError, ValueError):
                    continue
                row = existing.get(did) or {}
                cached_name = row.get("name")
                fresh = days_since(row.get("store_cached_at")) <= config.STORE_CACHE_DAYS
                if not _is_placeholder(cached_name, did) and fresh:
                    continue
                details = await store.get_app_details(client, did)
                if not details or not details.get("name"):
                    continue
                conn.execute(
                    """
                    INSERT INTO game_dlc (user_id, appid, dlc_appid, name, store_cached_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, appid, dlc_appid) DO UPDATE SET
                        name=excluded.name,
                        store_cached_at=excluded.store_cached_at,
                        updated_at=excluded.updated_at
                    """,
                    (user_id, appid, did, details["name"], now_iso(), now_iso()),
                )
                updated += 1
                conn.commit()

        update_metadata(conn, user_id, appid)
        conn.commit()
        return {"updated": updated, "total": len(dlc_ids)}
    finally:
        conn.close()
