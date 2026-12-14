"""Guide / lifehack aggregation.

Priority:
  1. Steam Community guides (official-tagged first)
  2. SteamHunters
  3. TrueSteamAchievements

Step 2 (optional, local): rank/filter candidates with Ollama embeddings
(bge-m3) + heuristics so obvious junk is deprioritized. If Ollama is not
available, heuristics-only ranking is used.

If nothing is found the UI clearly says "нет гайда" and the user can fill the
text manually (it is persisted in SQLite).
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from difflib import SequenceMatcher
from urllib.parse import quote_plus

from bs4 import BeautifulSoup, NavigableString
import httpx

import config
from services import guide_ai

# Short in-process caches so opening several achievements of one game does not
# re-download the same listing/detail pages. Only the guide listing caches
# failures (briefly); details are cached only when fetched successfully.
_GUIDES_LIST_TTL = 300.0
_GUIDE_DETAIL_TTL = 1800.0
_guides_cache: dict[int, tuple[float, list[dict], str]] = {}
_guide_detail_cache: dict[str, tuple[float, dict | None]] = {}

_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SteamAchievementTracker/1.0",
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}

# Minimum semantic score to trust a weak (non-mention) candidate when embeddings
# are available. Mentioned Steam sections bypass this.
_MIN_AI_SCORE = 0.18

_ACHIEVEMENT_TITLE_RE = re.compile(
    r"("
    r"\b100%\b"
    r"|achievement"          # achievement / achievements
    r"|достижен"            # достижение / достижения / достижений
    r"|ачивк"               # ачивка / ачивки / ачивок
    r"|все\s+достижения"
    r"|all\s+achievements?"
    r"|completionist"
    r"|perfect\s+game"
    r")",
    re.IGNORECASE,
)


def _title_looks_like_achievement_guide(title: str) -> bool:
    return bool(_ACHIEVEMENT_TITLE_RE.search((title or "").strip()))


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def _norm_match_text(s: str | None) -> str:
    """Normalize for fuzzy achievement-name matching (keeps unicode letters/digits)."""
    t = (s or "").lower().replace("ё", "е")
    t = re.sub(r"[^0-9a-zа-я]+", " ", t, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", t).strip()


def _name_similarity(a: str, b: str) -> float:
    na, nb = _norm_match_text(a), _norm_match_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        shorter, longer = sorted((na, nb), key=len)
        return 0.82 + 0.18 * (len(shorter) / max(1, len(longer)))
    return SequenceMatcher(None, na, nb).ratio()


async def _fetch_text(client: httpx.AsyncClient, url: str) -> str | None:
    text, _ = await _fetch_with_reason(client, url)
    return text


async def _fetch_with_reason(client: httpx.AsyncClient, url: str) -> tuple[str | None, str]:
    """Fetch a page and return ``(html, human-readable error reason)``."""
    try:
        r = await client.get(url, headers=_HTTP_HEADERS, timeout=20.0, follow_redirects=True)
    except Exception as e:
        return None, f"сетевая ошибка ({e.__class__.__name__})"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    return r.text, ""


def _extract_lifehacks(text: str, source: str, url: str) -> list[dict]:
    hacks: list[dict] = []
    seen: set[str] = set()
    pattern = (
        r"(?P<s>[^.!?\n]{0,60}(?:quick|fast|easy|easiest|farm|trick|skip|exploit|"
        r"console command|cheat|idling|boost|save scum|glitch|clicker|autoclicker|"
        r"быстро|фарм|легко|трюк|консол)[^.!?\n]{0,180}[.!?])"
    )
    for m in re.finditer(pattern, text or "", re.IGNORECASE):
        line = _clean(m.group("s"))
        if len(line) < 30 or len(line) > 320:
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        risky = bool(re.search(
            r"console|cheat|trainer|\bmod\b|sv_|developer console|noclip|чит|консол",
            line, re.IGNORECASE,
        ))
        outdated = bool(re.search(
            r"patched|no longer works|doesn't work|removed|устарел|больше не работает|после патча",
            line, re.IGNORECASE,
        ))
        hacks.append({
            "text": line,
            "source": source or "web",
            "url": url or "",
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "risky": risky,
            "outdated": outdated,
        })
        if len(hacks) >= 6:
            break
    return hacks


def _parse_steam_guides_list(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    guides: list[dict] = []
    seen: set[str] = set()
    # Steam переверстал карточки: старые .workshopItem — пустые скелеты.
    # Реальные ссылки живут в якорях внутри div.workshopItemCollectionContainer,
    # а текст карточки (заголовок + автор + описание) — внутри самого якоря.
    for a in soup.select("a[href*='/sharedfiles/filedetails/']"):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        if href.startswith("/"):
            href = config.STEAM_COMMUNITY_BASE + href
        if href in seen:
            continue
        seen.add(href)
        card = a.find_parent(class_="workshopItemCollectionContainer") or a.parent
        title_el = card.select_one(".workshopItemTitle") if card is not None else None
        if title_el:
            title = _clean(title_el.get_text(" ", strip=True))
        else:
            # fallback: заголовок = часть текста ссылки до " by <автор>"
            title = _clean(a.get_text(" ", strip=True)).split(" by ")[0][:120]
        if not title:
            continue
        is_official = bool(re.search(r"official", title, re.IGNORECASE))
        has_keyword = _title_looks_like_achievement_guide(title)
        guides.append({
            "title": title,
            "url": href,
            "is_official": is_official,
            "has_achievement_keyword": has_keyword,
        })
    # Prefer official guides, then titles that explicitly mention achievements/100%,
    # then the original top-rated order.
    guides.sort(key=lambda g: (
        0 if g.get("is_official") else 1,
        0 if g.get("has_achievement_keyword") else 1,
    ))
    return guides


async def _search_steam_guides(client: httpx.AsyncClient, appid: int) -> tuple[list[dict], str]:
    now = time.monotonic()
    cached = _guides_cache.get(appid)
    if cached and now - cached[0] < _GUIDES_LIST_TTL:
        return cached[1], cached[2]

    reasons: list[str] = []
    guides: list[dict] = []
    seen_urls: set[str] = set()

    # 1) Main source: Steam guides explicitly tagged as Achievements.
    tagged_url = (
        f"{config.STEAM_COMMUNITY_BASE}/app/{appid}/guides/"
        "?browsefilter=toprated&requiredtags%5B%5D=Achievements"
    )
    html, err = await _fetch_with_reason(client, tagged_url)
    if html:
        for g in _parse_steam_guides_list(html):
            if g["url"] in seen_urls:
                continue
            seen_urls.add(g["url"])
            guides.append(g)
    else:
        reasons.append(f"не удалось загрузить список гайдов Steam ({err or 'пустой ответ'})")

    # 2) Fallback/addition: some authors don't tag the guide but put
    # "Achievements/100%/достижения" in the title. Fetch a broader list and keep
    # only keyword-matching titles to avoid noise.
    keyword_matches = [g for g in guides if g.get("has_achievement_keyword") or g.get("is_official")]
    need_broader = len(keyword_matches) < 3
    if need_broader:
        broad_url = f"{config.STEAM_COMMUNITY_BASE}/app/{appid}/guides/?browsefilter=toprated"
        broad_html, broad_err = await _fetch_with_reason(client, broad_url)
        if broad_html:
            for g in _parse_steam_guides_list(broad_html):
                if g["url"] in seen_urls:
                    continue
                if not (g.get("has_achievement_keyword") or g.get("is_official")):
                    continue
                seen_urls.add(g["url"])
                guides.append(g)
        elif not guides:
            reasons.append(f"не удалось загрузить общий список гайдов Steam ({broad_err or 'пустой ответ'})")

    guides.sort(key=lambda g: (
        0 if g.get("is_official") else 1,
        0 if g.get("has_achievement_keyword") else 1,
    ))

    if not guides:
        return [], "; ".join(dict.fromkeys(reasons)) or "на Steam нет гайдов по этому достижению"
    # Keep a few more candidates; ranking below picks the best one.
    result = (guides[:8], "")
    _guides_cache[appid] = (now, *result)
    return result


_BLOCK_TAGS = {
    "br", "p", "div", "li", "ul", "ol", "tr", "td", "table", "blockquote",
    "h1", "h2", "h3", "h4", "h5", "h6",
}
_BOLD_TAGS = ("b", "strong", "u", "h1", "h2", "h3", "h4", "h5", "h6")


def _section_lines(el) -> list[str]:
    """Split a Steam guide section into readable lines, keeping ``<br>`` breaks."""
    chunks: list[str] = []

    def walk(node) -> None:
        if isinstance(node, NavigableString):
            chunks.append(str(node))
            return
        name = getattr(node, "name", None)
        if name == "br":
            chunks.append("\n")
            return
        if name in _BLOCK_TAGS:
            if chunks and not chunks[-1].endswith("\n"):
                chunks.append("\n")
            for child in node.children:
                walk(child)
            if chunks and not chunks[-1].endswith("\n"):
                chunks.append("\n")
            return
        for child in node.children:
            walk(child)

    walk(el)
    raw = "".join(chunks)
    lines = [_clean(line) for line in raw.split("\n")]
    return [line for line in lines if line]


def _section_bold_phrases(el) -> list[str]:
    phrases: list[str] = []
    for tag in el.find_all(list(_BOLD_TAGS)):
        text = _clean(tag.get_text(" ", strip=True))
        if text and len(text) <= 80:
            phrases.append(text)
    return phrases


def _split_steam_guide_sections(soup: BeautifulSoup) -> list[dict]:
    sections: list[dict] = []
    seen: set[str] = set()
    for sub in soup.select(".guide.subSections .subSection"):
        title_el = sub.select_one(".subSectionTitle")
        desc_el = sub.select_one(".subSectionDesc")
        title = _clean(title_el.get_text(" ", strip=True) if title_el else "")
        lines = _section_lines(desc_el) if desc_el else []
        text = "\n".join(lines)
        if not text and not title:
            continue
        combined = (title + "\n" + text).strip() if (title and text) else (title or text)
        if len(combined) < 15:
            continue
        key = _norm_match_text(combined)[:220]
        if key in seen:
            continue
        seen.add(key)
        sections.append({
            "title": title,
            "text": text,
            "combined": combined[:6000],
            "lines": lines,
            "bold_phrases": _section_bold_phrases(desc_el) if desc_el else [],
        })
    return sections


async def _fetch_steam_guide_detail(client: httpx.AsyncClient, url: str) -> dict | None:
    now = time.monotonic()
    cached = _guide_detail_cache.get(url)
    if cached and now - cached[0] < _GUIDE_DETAIL_TTL:
        return cached[1]

    html = await _fetch_text(client, url)
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    title_el = soup.select_one(".workshopItemTitle") or soup.select_one("title")
    title = _clean(title_el.get_text(" ", strip=True) if title_el else "")

    sections = _split_steam_guide_sections(soup)
    parts: list[str] = []
    if sections:
        for sec in sections:
            if sec.get("combined"):
                parts.append(sec["combined"])
    else:
        for el in soup.select(
            ".guide.subSections .subSection.desc, "
            ".subSection.detailBox .subSectionDesc, "
            ".guide .subSectionDesc"
        ):
            t = _clean(el.get_text(" ", strip=True))
            if t:
                parts.append(t)
    body = "\n".join(parts)
    if not body:
        desc = soup.select_one(".workshopItemDescription")
        body = _clean(desc.get_text(" ", strip=True) if desc else "")

    screenshots: list[str] = []
    seen: set[str] = set()
    for img in soup.select("img"):
        src = (img.get("src") or "").strip()
        if "steamuserimages" in src or "images.steamusercontent" in src:
            if src.startswith("//"):
                src = "https:" + src
            if src.startswith("http"):
                clean = src.split("?")[0]
                if clean not in seen:
                    seen.add(clean)
                    screenshots.append(clean)

    result = {
        "title": title,
        "body": body[:16000],
        "sections": sections[:120],
        "screenshots": screenshots[:10],
        "url": url,
    }
    _guide_detail_cache[url] = (now, result)
    return result


async def fetch_full_guide_text(client: httpx.AsyncClient, url: str) -> str:
    """Fetch full guide text for manual AI normalization.

    Prefer the full page body over the short achievement-specific fragment so the
    LLM has enough context when the parser picked a wrong/too-narrow section.
    """
    u = (url or "").strip()
    if not u:
        return ""
    # Steam community guide detail page (best supported source).
    if "steamcommunity.com" in u and "/sharedfiles/filedetails/" in u:
        detail = await _fetch_steam_guide_detail(client, u)
        if detail and (detail.get("body") or "").strip():
            return (detail.get("body") or "").strip()[:16000]

    # Generic fallback: fetch page and extract readable text.
    html = await _fetch_text(client, u)
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "form"]):
        tag.decompose()
    text = _clean(soup.get_text(" ", strip=True))
    return text[:16000]


def _pick_relevant_section(body: str, achievement_name: str) -> str:
    if not body:
        return ""
    name = (achievement_name or "").strip()
    if not name:
        return body[:1500]
    low = body.lower()
    needle = name.lower()
    idx = low.find(needle)
    if idx == -1:
        return body[:1500]
    start = max(0, idx - 250)
    end = min(len(body), idx + 1800)
    return body[start:end].strip()


_HEADING_LABELS = {
    "subchapter", "note", "notes", "tip", "tips", "warning", "missable",
    "reward", "rewards", "location", "video", "walkthrough", "description",
    "important", "hint", "objective", "objectives", "collectible",
}
_ENTRY_START_RE = re.compile(
    r"^(souvenir|flower|secret\s+chest|chest|tool|collectible|achievement|achievements|"
    r"chapter|part|act|section)\b",
    re.IGNORECASE,
)


def _heading_norm(text: str) -> str:
    return _norm_match_text(text).rstrip(":")


def _section_is_dedicated(sec: dict, name_norm: str) -> bool:
    """True when the section title is basically just the achievement name."""
    title_norm = _norm_match_text(sec.get("title") or "")
    if not title_norm or not name_norm:
        return False
    return title_norm == name_norm or title_norm.startswith(name_norm + " ")


_ACH_ENTRY_RE = re.compile(r"\bachievement\b|\bдостижен", re.IGNORECASE)
_TIME_ENTRY_RE = re.compile(r"^\s*[!\-*]*\s*\d{1,2}:\d{2}")


def _is_entry_line(line: str) -> bool:
    """True for walkthrough-style lines like ``12:34 - Achievement X``."""
    return bool(_ACH_ENTRY_RE.search(line) or _TIME_ENTRY_RE.match(line))


def _trim_section_for_achievement(
    sec: dict, achievement_name: str, max_chars: int = 2600
) -> str:
    """Cut a mixed guide section down to the block for one achievement.

    Some guides put several achievements (mixed with souvenirs/collectibles)
    inside one chapter section and list them one after another. Returning the
    whole section dumps unrelated entries. When the achievement is listed as
    its own entry (``12:34 - Achievement X``) keep just that entry, so a run of
    achievements in the text does not leak into the answer. Otherwise fall back
    to the block that starts at the section line mentioning the name.
    """
    lines = sec.get("lines") or []
    if not lines:
        return (sec.get("text") or "").strip()[:max_chars]
    name_norm = _norm_match_text(achievement_name)
    if not name_norm:
        return "\n".join(lines)[:max_chars]

    matches = [i for i, line in enumerate(lines) if name_norm in _norm_match_text(line)]
    if not matches:
        return "\n".join(lines)[:max_chars]

    bold_heads = {
        _heading_norm(p) for p in (sec.get("bold_phrases") or []) if _heading_norm(p)
    }

    def _heading_of(line: str) -> str:
        ln = _norm_match_text(line)
        for b in bold_heads:
            if ln == b or ln.startswith(b + " "):
                return b
        return ""

    # Walkthrough guides list each achievement on its own timestamped line.
    # Return only the entry blocks for this achievement, never neighbouring ones.
    entry_starts = [i for i in matches if _is_entry_line(lines[i])]
    if entry_starts:
        blocks: list[str] = []
        seen_lines: set[str] = set()
        for start in entry_starts:
            block = [lines[start]]
            total = len(lines[start])
            j = start + 1
            while j < len(lines):
                line = lines[j]
                head = _heading_of(line)
                is_label = bool(head) and head in _HEADING_LABELS
                starts_new_entry = _is_entry_line(line) or bool(_ENTRY_START_RE.match(line))
                if starts_new_entry or (head and not is_label):
                    break
                if total + len(line) > max_chars:
                    break
                key = _norm_match_text(line)
                if key and key not in seen_lines:
                    block.append(line)
                    seen_lines.add(key)
                    total += len(line) + 1
                j += 1
            blocks.append("\n".join(block))
        merged = "\n".join(blocks).strip()
        if merged:
            return merged[:max_chars]

    start = matches[0]
    end = start + 1
    total = len(lines[start])
    while end < len(lines):
        line = lines[end]
        head = _heading_of(line)
        is_label = bool(head) and head in _HEADING_LABELS
        entry_start = _is_entry_line(line) or bool(_ENTRY_START_RE.match(line))
        # Stop before the next achievement/collectible block (but keep the
        # current achievement's "Subchapter:", "Note", "MISSABLE" labels).
        if (head or entry_start) and not is_label and name_norm not in _norm_match_text(line):
            break
        if total + len(line) > max_chars:
            break
        end += 1
        total += len(line) + 1
    return "\n".join(lines[start:end]).strip()[:max_chars]


def _section_payload(
    sec: dict,
    *,
    name_norm: str,
    achievement_name: str,
    dedicated: bool,
) -> str:
    title = (sec.get("title") or "").strip()
    text = (sec.get("text") or sec.get("combined") or "").strip()
    if dedicated:
        picked = ((title + "\n\n" + text).strip() if title else text).strip()
        return picked[:8000]
    return _trim_section_for_achievement(sec, achievement_name)


def _extract_steam_guide_section(
    detail: dict,
    *,
    achievement_name: str,
    achievement_description: str = "",
    game_name: str = "",
) -> tuple[str, bool]:
    """Pick the most relevant Steam-guide section for one achievement.

    Preference order:
      1) exact/fuzzy section-title match to achievement name
      2) best-scoring section by name/description/text heuristics
      3) full guide body fallback (lets AI see context instead of a bad cut)
    """
    sections = detail.get("sections") or []
    body = (detail.get("body") or "").strip()
    name = (achievement_name or "").strip()
    if not sections:
        section = _pick_relevant_section(body, name)
        mentions = bool(name) and _norm_match_text(name) in _norm_match_text(section or body)
        return section or body[:4000], mentions

    best = None
    best_score = -999.0
    best_title_sim = 0.0
    best_mentions = False
    name_norm = _norm_match_text(name)
    # Some achievements are split across several sections (e.g. collectibles
    # "Explorer (Chapters 1-9)" + "Explorer (Chapters 10-13)"). Keep every
    # section whose title is clearly this achievement so the result is complete.
    title_matches: list[dict] = []

    for sec in sections:
        title = (sec.get("title") or "").strip()
        text = (sec.get("text") or sec.get("combined") or "").strip()
        combined = (sec.get("combined") or (title + "\n" + text).strip()).strip()
        if not combined:
            continue
        title_norm = _norm_match_text(title)
        title_sim = _name_similarity(name, title)
        mentions = bool(name_norm) and (name_norm in _norm_match_text(combined))
        title_is_achievement = bool(
            name_norm and title_norm and
            (title_norm == name_norm or name_norm in title_norm)
        )
        if title_is_achievement:
            title_matches.append(sec)
        score = _heuristic_score(
            combined,
            achievement_name=achievement_name,
            achievement_description=achievement_description,
            game_name=game_name,
        )
        if title_sim >= 0.93:
            score += 8.0
        elif title_sim >= 0.80:
            score += 5.0 + (title_sim - 0.8) * 5.0
        elif title_sim >= 0.62:
            score += 2.0
        if mentions and title_norm and name_norm and (name_norm in title_norm or title_norm in name_norm):
            score += 2.5
        if len(text) < 30 and title_sim < 0.8:
            score -= 0.8

        if (score > best_score
                or (score == best_score and title_sim > best_title_sim)
                or (score == best_score and title_sim == best_title_sim and mentions and not best_mentions)):
            best = sec
            best_score = score
            best_title_sim = title_sim
            best_mentions = mentions

    if title_matches:
        chunks: list[str] = []
        seen_chunks: set[str] = set()
        for sec in title_matches:
            picked = _section_payload(
                sec,
                name_norm=name_norm,
                achievement_name=name,
                dedicated=_section_is_dedicated(sec, name_norm),
            )
            key = _norm_match_text(picked)[:160]
            if not picked or key in seen_chunks:
                continue
            seen_chunks.add(key)
            chunks.append(picked)
        if chunks:
            limit = 12000
            if sum(len(c) for c in chunks) > limit:
                # Fair share per section so every split part is represented.
                parts: list[str] = []
                remaining = limit
                left = len(chunks)
                for c in chunks:
                    share = max(800, remaining // max(1, left))
                    piece = c[:share]
                    parts.append(piece)
                    remaining -= len(piece)
                    left -= 1
                    if remaining <= 0:
                        break
                merged = "\n\n".join(parts).strip()
            else:
                merged = "\n\n".join(chunks).strip()
            if merged:
                return merged[:limit], True

    if best:
        picked = _section_payload(
            best,
            name_norm=name_norm,
            achievement_name=name,
            dedicated=_section_is_dedicated(best, name_norm),
        )
        # A strong title/name match means we can trust this section alone.
        if best_title_sim >= 0.80 or (best_mentions and best_score >= 2.5):
            return picked[:8000], True
        # Weak match: still cap the output; full context is only useful to the
        # optional AI step, not to the short on-demand guide.
        body_mentions = bool(name_norm) and name_norm in _norm_match_text(body)
        return picked[:4000], (best_mentions or body_mentions)

    section = _pick_relevant_section(body, name)
    mentions = bool(name_norm) and name_norm in _norm_match_text(section or body)
    return section or body[:3000], mentions


def _heuristic_score(text: str, *, achievement_name: str, achievement_description: str = "", game_name: str = "") -> float:
    """Cheap local relevance score used even without Ollama."""
    t = (text or "").strip()
    if not t:
        return -999.0
    low = t.lower()
    score = 0.0
    name = (achievement_name or "").strip().lower()
    desc = (achievement_description or "").strip().lower()
    game = (game_name or "").strip().lower()

    if len(t) < 40:
        score -= 2.0
    elif len(t) < 120:
        score -= 0.6
    elif len(t) > 250:
        score += 0.4
    if len(t) > 800:
        score += 0.15

    if name:
        name_norm = _norm_match_text(name)
        t_norm = _norm_match_text(t)
        if name_norm and name_norm in t_norm:
            score += 3.0
        else:
            # partial token overlap (punctuation/ё-insensitive)
            name_tokens = [
                tok for tok in re.findall(r"[a-z0-9а-я]{3,}", name_norm)
                if tok not in {"the", "and", "for"}
            ]
            if name_tokens:
                hits = sum(1 for tok in name_tokens if tok in t_norm)
                score += min(1.5, 0.35 * hits)
                if hits == 0:
                    score -= 0.8

    if desc:
        desc_tokens = [tok for tok in re.findall(r"[a-z0-9а-яё]{4,}", desc)][:8]
        hits = sum(1 for tok in desc_tokens if tok in low)
        score += min(0.8, 0.12 * hits)

    if game and game in low:
        score += 0.1

    # junk/navigation signals
    junk_hits = sum(1 for s in (
        "sign in", "log in", "privacy policy", "cookie policy", "all rights reserved",
        "related achievements", "view all guides", "advertisement",
    ) if s in low)
    score -= junk_hits * 0.5

    # very link-heavy / no sentences
    letters = len(re.findall(r"[A-Za-zА-Яа-яЁё]", t))
    if letters < 40:
        score -= 1.5
    return round(score, 4)


async def _search_steamhunters(
    client: httpx.AsyncClient, appid: int, achievement_name: str
) -> tuple[dict | None, str]:
    url = f"https://steamhunters.com/apps/{appid}/achievements"
    html, err = await _fetch_with_reason(client, url)
    if not html:
        return None, f"SteamHunters недоступен ({err or 'пустой ответ'})"
    soup = BeautifulSoup(html, "lxml")
    needle = (achievement_name or "").lower()
    if not needle:
        return None, ""
    found = ""
    for el in soup.find_all(["div", "li", "section", "article", "p", "span"]):
        txt = _clean(el.get_text(" ", strip=True))
        if not txt or len(txt) > 2500:
            continue
        if needle in txt.lower():
            if not found or len(txt) < len(found):
                found = txt
    if not found:
        return None, "на SteamHunters совпадений нет"
    return {"body": found[:1800], "url": url, "source": "SteamHunters", "screenshots": []}, ""


async def _search_truesteamachievements(
    client: httpx.AsyncClient, game_name: str, achievement_name: str
) -> tuple[dict | None, str]:
    if not game_name:
        return None, ""
    try:
        search_url = (
            "https://truesteamachievements.com/searchresults.aspx?search="
            + quote_plus(game_name)
        )
        html, err = await _fetch_with_reason(client, search_url)
        if not html:
            return None, f"TrueSteamAchievements недоступен ({err or 'пустой ответ'})"
        soup = BeautifulSoup(html, "lxml")
        game_url = ""
        for a in soup.select("a[href*='/game/']"):
            href = a.get("href") or ""
            if "/achievement" in href or "/forum" in href:
                continue
            if href.startswith("/"):
                href = "https://truesteamachievements.com" + href
            if href.startswith("https://truesteamachievements.com/game/"):
                game_url = href.rstrip("/")
                break
        if not game_url:
            return None, "игра не найдена на TrueSteamAchievements"

        ach_url = game_url + "/achievements"
        html, err = await _fetch_with_reason(client, ach_url)
        if not html:
            return None, f"страница достижений TrueSteamAchievements недоступна ({err or 'пустой ответ'})"
        soup = BeautifulSoup(html, "lxml")
        needle = (achievement_name or "").lower()
        found = ""
        for el in soup.find_all(["div", "li", "tr", "p", "span"]):
            txt = _clean(el.get_text(" ", strip=True))
            if not txt or len(txt) > 2500:
                continue
            if needle and needle in txt.lower():
                if not found or len(txt) < len(found):
                    found = txt
        if not found:
            return None, "на TrueSteamAchievements совпадений нет"
        return {"body": found[:1800], "url": ach_url, "source": "TrueSteamAchievements", "screenshots": []}, ""
    except Exception as e:
        return None, f"ошибка TrueSteamAchievements ({e.__class__.__name__})"


def _build_query(game_name: str, achievement_name: str, achievement_description: str) -> str:
    parts = [
        f"Steam achievement guide for game: {game_name}",
        f"Achievement: {achievement_name}",
    ]
    desc = _clean(achievement_description)
    if desc:
        parts.append(f"Description: {desc[:300]}")
    parts.append("Need specific steps to unlock this achievement.")
    return "\n".join(parts)


async def _rank_candidates(
    *,
    game_name: str,
    achievement_name: str,
    achievement_description: str,
    candidates: list[dict],
) -> list[dict]:
    # First pass: cheap local heuristics (always available).
    for c in candidates:
        c["heuristic_score"] = (
            _heuristic_score(
                c.get("body") or "",
                achievement_name=achievement_name,
                achievement_description=achievement_description,
                game_name=game_name,
            )
            + _candidate_title_bonus(c)
        )
    candidates.sort(key=lambda c: c.get("heuristic_score", -999), reverse=True)

    # Second pass: semantic rerank with local embeddings when available.
    # Only send top candidates to keep it lazy/fast.
    top = candidates[:6]
    query = _build_query(game_name, achievement_name, achievement_description)
    try:
        ranked = await guide_ai.rank_candidates(query, top, achievement_name=achievement_name)
    except Exception:
        ranked = top

    # merge back: ranked top first, then the rest (preserve candidate dicts)
    merged: list[dict] = []
    seen_keys: set[tuple] = set()
    for c in ranked:
        k = (c.get("url"), c.get("source"), (c.get("body") or "")[:120])
        seen_keys.add(k)
        merged.append(c)
    for c in candidates:
        k = (c.get("url"), c.get("source"), (c.get("body") or "")[:120])
        if k in seen_keys:
            continue
        merged.append(c)
    return merged


def _ai_snippet(text: str, achievement_name: str, budget: int) -> str:
    """Cut a source to ``budget`` chars, preferring a window around the
    achievement name so the model still sees the relevant part of a long guide."""
    t = (text or "").strip()
    if not t:
        return ""
    budget = max(400, int(budget))
    if len(t) <= budget:
        return t
    name = (achievement_name or "").strip()
    if name:
        idx = t.lower().find(name.lower())
        if idx != -1:
            start = max(0, idx - budget // 4)
            end = min(len(t), start + budget)
            start = max(0, end - budget)
            return t[start:end].strip()
    return t[:budget]


async def _collect_candidates(
    client: httpx.AsyncClient,
    *,
    appid: int,
    game_name: str,
    achievement_name: str,
    achievement_description: str = "",
    cache: dict | None = None,
) -> tuple[list[dict], list[str]]:
    """Collect guide candidates from Steam + external sources."""
    cache = cache if cache is not None else {}
    reasons: list[str] = []

    if "_steam_guides" not in cache:
        cache["_steam_guides"] = await _search_steam_guides(client, appid)
    guides, list_reason = cache.get("_steam_guides") or ([], "")
    if list_reason:
        reasons.append(list_reason)

    details = cache.setdefault("_steam_details", {})
    candidates: list[dict] = []

    for g in guides:
        url = g["url"]
        if url not in details:
            details[url] = await _fetch_steam_guide_detail(client, url)
        detail = details.get(url)
        if not detail or not detail.get("body"):
            continue
        full_body = (detail.get("body") or "")[:16000]
        section, mentions = _extract_steam_guide_section(
            detail,
            achievement_name=achievement_name,
            achievement_description=achievement_description,
            game_name=game_name,
        )
        source = "Steam Community Guide (official)" if g.get("is_official") else "Steam Community Guide"
        body_for_result = (section or full_body).strip()
        candidates.append({
            "body": body_for_result,
            "section": section,
            "full_body": full_body,
            "title": g.get("title") or "",
            "title_keyword": bool(g.get("has_achievement_keyword")),
            "url": g["url"],
            "source": source,
            "screenshots": detail.get("screenshots") or [],
            "mentions_name": mentions,
            "is_official": bool(g.get("is_official")),
            "origin": "steam",
        })

    if guides and not candidates:
        reasons.append("гайды Steam найдены, но текст не удалось извлечь")

    sh, sh_reason = await _search_steamhunters(client, appid, achievement_name)
    if sh and (sh.get("body") or "").strip():
        candidates.append({
            "body": sh["body"],
            "url": sh.get("url") or "",
            "source": sh.get("source") or "SteamHunters",
            "screenshots": sh.get("screenshots") or [],
            "mentions_name": True,
            "is_official": False,
            "origin": "steamhunters",
        })
    elif sh_reason:
        reasons.append(sh_reason)

    tsa, tsa_reason = await _search_truesteamachievements(client, game_name, achievement_name)
    if tsa and (tsa.get("body") or "").strip():
        candidates.append({
            "body": tsa["body"],
            "url": tsa.get("url") or "",
            "source": tsa.get("source") or "TrueSteamAchievements",
            "screenshots": tsa.get("screenshots") or [],
            "mentions_name": True,
            "is_official": False,
            "origin": "tsa",
        })
    elif tsa_reason:
        reasons.append(tsa_reason)

    return candidates, reasons


def _candidate_title_bonus(c: dict) -> float:
    bonus = 0.0
    if c.get("title_keyword"):
        bonus += 0.45
    if c.get("is_official"):
        bonus += 0.2
    return bonus


def _prepare_ai_sources(
    candidates: list[dict],
    *,
    achievement_name: str,
    achievement_description: str = "",
    game_name: str = "",
    max_sources: int = 3,
    total_chars: int = 8000,
) -> list[dict]:
    """Rank candidates and cut up to ``max_sources`` windows for the LLM."""
    if not candidates:
        return []

    for c in candidates:
        c["heuristic_score"] = (
            _heuristic_score(
                c.get("section") or c.get("full_body") or c.get("body") or "",
                achievement_name=achievement_name,
                achievement_description=achievement_description,
                game_name=game_name,
            )
            + _candidate_title_bonus(c)
        )
    candidates.sort(key=lambda c: c.get("heuristic_score", -999), reverse=True)
    mentioned = [c for c in candidates if c.get("mentions_name")]
    ordered = mentioned + [c for c in candidates if not c.get("mentions_name")]

    selected: list[dict] = []
    seen_keys: set[str] = set()
    for c in ordered:
        text = (c.get("section") or c.get("full_body") or c.get("body") or "").strip()
        if (
            text
            and len(text) < 300
            and not c.get("mentions_name")
            and (c.get("full_body") or "").strip()
        ):
            # No focused snippet: use the full guide and let the window below
            # find the achievement inside it.
            text = (c.get("full_body") or text).strip()
        if not text:
            continue
        key = (c.get("url") or "") or text[:120]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        selected.append({
            "source": c.get("source") or "",
            "url": c.get("url") or "",
            "title": c.get("title") or "",
            "_text": text,
        })
        if len(selected) >= max(1, int(max_sources)):
            break

    if not selected:
        return []
    per_source = max(1200, int(total_chars) // len(selected))
    out: list[dict] = []
    for item in selected:
        snippet = _ai_snippet(item.pop("_text"), achievement_name, per_source)
        if not snippet:
            continue
        item["text"] = snippet
        out.append(item)
    return out


async def collect_guides_for_ai(
    client: httpx.AsyncClient,
    *,
    appid: int,
    game_name: str,
    achievement_name: str,
    achievement_description: str = "",
    max_sources: int = 3,
    total_chars: int = 8000,
    cache: dict | None = None,
) -> list[dict]:
    """Pick up to ``max_sources`` distinct guide texts for LLM synthesis.

    Unlike the parser, this does not commit to a single narrow fragment: it
    ranks sources cheaply and gives the LLM a sliced window of each so it can
    decide which parts are relevant. Total payload is bounded by
    ``total_chars`` to keep the CPU model fast and within context.
    """
    candidates, _ = await _collect_candidates(
        client,
        appid=appid,
        game_name=game_name,
        achievement_name=achievement_name,
        achievement_description=achievement_description,
        cache=cache,
    )
    return _prepare_ai_sources(
        candidates,
        achievement_name=achievement_name,
        achievement_description=achievement_description,
        game_name=game_name,
        max_sources=max_sources,
        total_chars=total_chars,
    )


def _empty_guide_result() -> dict:
    return {
        "guide_ru": "",
        "guide_en": "",
        "source": "",
        "url": "",
        "lifehacks": [],
        "screenshots": [],
        "status": "not_found",
        "reason": "",
    }


def _dedupe_lifehacks(items: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for h in items or []:
        key = (h.get("text") or "").lower().strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(h)
    return out[:8]


async def _select_best_candidate(
    candidates: list[dict],
    *,
    game_name: str,
    achievement_name: str,
    achievement_description: str,
) -> dict | None:
    """Rank candidates and pick one, preferring ones that mention the name."""
    if not candidates:
        return None

    # Rank using a focused section for Steam candidates (less noisy than full page).
    ranking_candidates = []
    for c in candidates:
        rc = dict(c)
        if c.get("origin") == "steam":
            rc["body"] = (c.get("section") or c.get("body") or "")[:6000]
        ranking_candidates.append(rc)

    ranked = await _rank_candidates(
        game_name=game_name,
        achievement_name=achievement_name,
        achievement_description=achievement_description,
        candidates=ranking_candidates,
    )

    # Map ranking back to original candidates (which may carry full_body).
    def _key(c: dict) -> tuple:
        return (
            c.get("url"),
            c.get("source"),
            (c.get("full_body") or c.get("body") or "")[:120],
        )

    by_key = {_key(c): c for c in candidates}
    ranked_full: list[dict] = []
    for c in ranked:
        orig = by_key.get(_key(c))
        if orig:
            merged = dict(orig)
            merged["ai_score"] = c.get("ai_score")
            merged["heuristic_score"] = c.get("heuristic_score")
            ranked_full.append(merged)
        else:
            ranked_full.append(c)

    mentioned = [c for c in ranked_full if c.get("mentions_name")]
    pool = mentioned if mentioned else ranked_full
    best = pool[0] if pool else None

    # Guard against obvious junk when we only have weak non-mention matches.
    if best and not best.get("mentions_name"):
        ai_score = best.get("ai_score")
        h_score = float(best.get("heuristic_score") or 0.0)
        if ai_score is not None and float(ai_score) < _MIN_AI_SCORE and h_score < 1.2:
            best = None
        elif ai_score is None and h_score < 1.2:
            best = None

    if best is None and mentioned:
        best = mentioned[0]
    return best


def _apply_best_to_result(result: dict, best: dict) -> dict:
    body = (best.get("body") or "").strip()
    if not body:
        return result
    max_len = 12000 if best.get("origin") == "steam" else 4000
    result["guide_en"] = body[:max_len]
    result["source"] = best.get("source") or ""
    result["url"] = best.get("url") or ""
    result["screenshots"] = list(best.get("screenshots") or [])[:8]
    result["status"] = "ok"
    result["reason"] = ""
    result["lifehacks"].extend(
        _extract_lifehacks(body, result["source"], result["url"])
    )
    # If the source is already Russian, mirror it to the RU tab.
    if re.search(r"[А-Яа-яЁё]", body):
        result["guide_ru"] = body[:max_len]
    return result


async def find_guide_for_achievement(
    client: httpx.AsyncClient,
    *,
    appid: int,
    game_name: str,
    achievement_name: str,
    achievement_description: str,
    cache: dict | None = None,
    fresh: bool = False,
) -> dict:
    """Find a guide + lifehacks for one achievement (fast parser path).

    Used by the bulk "refresh all guides" action and as an AI fallback.
    ``fresh=True`` ignores the short-lived in-process Steam caches as well, so
    the explicit "re-search" button really fetches sources again.
    """
    result = _empty_guide_result()
    if fresh:
        _guides_cache.pop(appid, None)
        _guide_detail_cache.clear()
    cache = cache if cache is not None else {}
    try:
        candidates, reasons = await _collect_candidates(
            client,
            appid=appid,
            game_name=game_name,
            achievement_name=achievement_name,
            achievement_description=achievement_description,
            cache=cache,
        )
        best = await _select_best_candidate(
            candidates,
            game_name=game_name,
            achievement_name=achievement_name,
            achievement_description=achievement_description,
        )
        if best:
            _apply_best_to_result(result, best)
        if result["status"] != "ok":
            result["reason"] = "; ".join(dict.fromkeys(reasons)) or "совпадений не найдено"
        result["lifehacks"] = _dedupe_lifehacks(result["lifehacks"])
        return result
    except Exception as e:
        result["status"] = "error"
        result["reason"] = f"ошибка поиска ({e.__class__.__name__})"
        return result
