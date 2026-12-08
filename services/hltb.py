import httpx

# Best-effort HowLongToBeat lookup.
# HLTB has no stable official public API; endpoints change. On failure return
# None => the UI shows "нет данных" instead of a fake estimate.
async def search_hltb(client: httpx.AsyncClient, game_name: str) -> dict | None:
    name = (game_name or "").strip()
    if not name:
        return None
    try:
        payload = {
            "searchType": "games",
            "searchTerms": name.split()[:8],
            "searchPage": 1,
            "size": 5,
            "searchOptions": {
                "games": {
                    "userId": 0,
                    "platform": "",
                    "sortCategory": "popular",
                    "rangeCategory": "main",
                    "rangeTime": {"min": None, "max": None},
                    "gameplay": {"perspective": "", "flow": "", "genre": ""},
                    "rangeYear": {"min": "", "max": ""},
                    "modifier": "",
                },
                "users": {"sortCategory": "postcount"},
                "lists": {"sortCategory": "follows"},
                "filter": "",
                "sort": 0,
                "randomizer": 0,
            },
            "useCache": True,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SteamAchievementTracker/1.0",
            "Referer": "https://howlongtobeat.com/",
            "Origin": "https://howlongtobeat.com",
        }
        r = await client.post("https://howlongtobeat.com/api/search", json=payload, headers=headers, timeout=12.0)
        if r.status_code != 200:
            return None
        data = r.json()
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return None
        lower = name.lower()
        best = items[0]
        for item in items:
            n = str(item.get("game_name", "")).lower()
            if n == lower:
                best = item
                break
            if lower in n or n in lower:
                best = item

        # Prefer completionist estimate ("до 100%"), then main+extra, then main.
        for key, label in (("comp_100", "100%"), ("comp_plus", "main+extra"), ("comp_main", "main")):
            raw = best.get(key)
            if raw is None:
                continue
            try:
                hours = float(raw)
            except (TypeError, ValueError):
                continue
            if hours <= 0:
                continue
            # Some versions of the endpoint return seconds instead of hours.
            if hours > 2000:
                hours = hours / 3600.0
            if hours > 500:
                hours = hours / 3600.0
            if hours <= 0 or hours > 2000:
                continue
            return {"hours": round(hours, 1), "source": f"HowLongToBeat ({label})"}
        return None
    except Exception:
        return None
