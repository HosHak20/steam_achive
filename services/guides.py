import re
from datetime import datetime, timezone
from bs4 import BeautifulSoup
import httpx
import config

def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()

async def _fetch_text(client: httpx.AsyncClient, url: str) -> str:
    r = await client.get(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SteamAchievementTracker/1.0",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
    }, timeout=20.0, follow_redirects=True)
    r.raise_for_status()
    return r.text

def _extract_lifehacks(text: str, source: str, url: str) -> list[dict]:
    hacks = []
    seen = set()
    # Simple heuristic: sentences containing speed/farm/trick/console/mod keywords
    for m in re.finditer(r"(?P<s>[^.!?\n]{0,60}(?:quick|fast|easy|easiest|farm|trick|skip|exploit|console command|cheat|idling|boost|save scum|быстро|фарм|легко|трюк|консол)[^.!?\n]{0,180}[.!?])", text or "", re.IGNORECASE):
        line = _clean(m.group("s"))
        if len(line) < 30 or len(line) > 280:
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        risky = bool(re.search(r"console|cheat|trainer|\bmod\b|sv_|developer console|noclip|чит|консол", line, re.IGNORECASE))
        hacks.append({
            "text": line,
            "source": source or "web",
            "url": url or "",
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "risky": risky,
            "outdated": False,
        })
        if len(hacks) >= 6:
            break
    return hacks

async def _search_steam_guides(client: httpx.AsyncClient, appid: int) -> list[dict]:
    url = f"{config.STEAM_COMMUNITY_BASE}/app/{appid}/guides/?browsefilter=toprated&requiredtags%5B%5D=Achievements"
    try:
        html = await _fetch_text(client, url)
    except Exception:
        return []
    soup = BeautifulSoup(html, "lxml")
    guides = []
    for item in soup.select(".workshopItem"):
        a = item.select_one("a[href*='/sharedfiles/filedetails/']")
        title_el = item.select_one(".workshopItemTitle")
        if not a or not title_el:
            continue
        href = a.get("href") or ""
        title = _clean(title_el.get_text(" ", strip=True))
        if not href or not title:
            continue
        full = href if href.startswith("http") else config.STEAM_COMMUNITY_BASE + href
        is_official = bool(re.search(r"official", title, re.IGNORECASE))
        guides.append({"title": title, "url": full, "is_official": is_official})
    guides.sort(key=lambda g: (0 if g["is_official"] else 1))
    return guides[:5]

async def _fetch_steam_guide_detail(client: httpx.AsyncClient, url: str) -> dict | None:
    try:
        html = await _fetch_text(client, url)
    except Exception:
        return None
    soup = BeautifulSoup(html, "lxml")
    title = _clean((soup.select_one(".workshopItemTitle") or soup.select_one("title")).get_text(" ", strip=True) if (soup.select_one(".workshopItemTitle") or soup.select_one("title")) else "")
    parts = []
    for el in soup.select(".guide.subSections .subSection.desc, .subSection.detailBox .subSectionDesc, .guide .subSectionDesc"):
        t = _clean(el.get_text(" ", strip=True))
        if t:
            parts.append(t)
    body = "\n".join(parts)
    if not body:
        desc = soup.select_one(".workshopItemDescription")
        body = _clean(desc.get_text(" ", strip=True) if desc else "")
    screenshots = []
    for img in soup.select("img"):
        src = (img.get("src") or "").strip()
        if "steamuserimages" in src or "images.steamusercontent" in src:
            if src.startswith("//"):
                src = "https:" + src
            if src.startswith("http"):
                screenshots.append(src.split("?")[0])
    # dedupe
    seen = set(); uniq = []
    for s in screenshots:
        if s in seen: continue
        seen.add(s); uniq.append(s)
    return {"title": title, "body": body[:8000], "screenshots": uniq[:10], "url": url}

def _pick_relevant_section(body: str, achievement_name: str) -> str:
    if not body:
        return ""
    name = (achievement_name or "").strip()
    if not name:
        return body[:1200]
    low = body.lower()
    needle = name.lower()
    idx = low.find(needle)
    if idx == -1:
        return body[:1200]
    start = max(0, idx - 200)
    end = min(len(body), idx + 1400)
    return body[start:end].strip()

async def find_guide_for_achievement(client: httpx.AsyncClient, *, appid: int, game_name: str, achievement_name: str, achievement_description: str) -> dict:
    result = {
        "guide_ru": "",
        "guide_en": "",
        "source": "",
        "url": "",
        "lifehacks": [],
    }
    try:
        guides = await _search_steam_guides(client, appid)
        for g in guides:
            detail = await _fetch_steam_guide_detail(client, g["url"])
            if not detail or not detail.get("body"):
                continue
            section = _pick_relevant_section(detail["body"], achievement_name)
            mentions = achievement_name.lower() in section.lower() if achievement_name else False
            if mentions or not result["guide_en"]:
                text = section if mentions else detail["body"][:1200]
                result["guide_en"] = (text or "")[:4000]
                result["source"] = "Steam Community Guide (official-marked)" if g.get("is_official") else "Steam Community Guide"
                result["url"] = g["url"]
                result["lifehacks"].extend(_extract_lifehacks(detail["body"], result["source"], g["url"]))
                if mentions:
                    break

        # Fallback: SteamHunters page (best-effort, structure may vary)
        if not result["guide_en"]:
            try:
                url = f"https://steamhunters.com/apps/{appid}/achievements"
                html = await _fetch_text(client, url)
                soup = BeautifulSoup(html, "lxml")
                found = ""
                needle = (achievement_name or "").lower()
                for el in soup.find_all(["div", "li", "section", "article", "p", "span"]):
                    txt = _clean(el.get_text(" ", strip=True))
                    if not txt or len(txt) > 2000:
                        continue
                    if needle and needle in txt.lower():
                        if not found or len(txt) < len(found):
                            found = txt
                if found:
                    result["guide_en"] = found[:1500]
                    result["source"] = "SteamHunters"
                    result["url"] = url
                    result["lifehacks"].extend(_extract_lifehacks(found, "SteamHunters", url))
            except Exception:
                pass

        # If Cyrillic detected, mirror to RU
        if result["guide_en"] and re.search(r"[А-Яа-яЁё]", result["guide_en"]) and not result["guide_ru"]:
            result["guide_ru"] = result["guide_en"]

        # Dedupe lifehacks
        seen = set(); uniq = []
        for h in result["lifehacks"]:
            k = (h.get("text") or "").lower().strip()
            if not k or k in seen:
                continue
            seen.add(k); uniq.append(h)
        result["lifehacks"] = uniq[:8]
        return result
    except Exception:
        return result
