"""Optional local-AI helpers for guide search (Ollama).

Step 2: rank/filter guide candidates with embeddings (bge-m3 by default).
Step 3: synthesize one guide from several sources (or normalize a single one)
with a small local LLM, only on the manual button.

Both are best-effort: if Ollama is unavailable, callers fall back to heuristics.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re

import httpx

import config

log = logging.getLogger(__name__)

_OLLAMA_SEMAPHORE = asyncio.Semaphore(2)
_resolved_base_url: str | None = None
_resolved_base_url_lock = asyncio.Lock()


def _candidate_base_urls() -> list[str]:
    configured = (config.OLLAMA_URL or "").rstrip("/")
    urls: list[str] = []
    if configured:
        urls.append(configured)
    # When running inside Docker, localhost points to the container, not the host.
    # Try common host aliases/gateway as lazy fallbacks.
    for fallback in ("http://host.docker.internal:11434", "http://172.17.0.1:11434"):
        if fallback not in urls:
            urls.append(fallback)
    # de-dup while preserving order
    out: list[str] = []
    seen: set[str] = set()
    for u in urls:
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


async def _resolve_base_url() -> str | None:
    global _resolved_base_url
    if _resolved_base_url is not None:
        return _resolved_base_url or None
    async with _resolved_base_url_lock:
        if _resolved_base_url is not None:
            return _resolved_base_url or None
        for base in _candidate_base_urls():
            try:
                timeout = httpx.Timeout(3.0, connect=1.5)
                async with httpx.AsyncClient(timeout=timeout) as client:
                    r = await client.get(base + "/api/tags")
                if r.status_code == 200:
                    _resolved_base_url = base
                    log.info("ollama detected at %s", base)
                    return base
            except Exception:
                continue
        # remember negative result briefly by leaving as empty string; callers may retry later
        _resolved_base_url = ""
        return None


def _base_url() -> str:
    # sync accessor for config/debug; actual requests use async resolver.
    return (config.OLLAMA_URL or "").rstrip("/")


def enabled() -> bool:
    # Enabled when an URL is configured; actual availability is checked lazily.
    return bool((config.OLLAMA_URL or "").strip())


async def _post(path: str, payload: dict, timeout: float | None = None) -> dict | None:
    base = await _resolve_base_url()
    if not base:
        # allow retry on next call (host may start later)
        global _resolved_base_url
        _resolved_base_url = None
        return None
    try:
        timeout_value = timeout or config.OLLAMA_TIMEOUT
        # Fast connect fail when Ollama is not installed/running; generous read for LLM.
        client_timeout = httpx.Timeout(timeout_value, connect=min(3.0, float(timeout_value)))
        async with _OLLAMA_SEMAPHORE:
            async with httpx.AsyncClient(timeout=client_timeout) as client:
                r = await client.post(base + path, json=payload)
                if r.status_code != 200:
                    log.warning("ollama %s -> %s: %s", path, r.status_code, r.text[:200])
                    return None
                return r.json()
    except Exception as e:
        log.info("ollama unavailable (%s): %s", path, e)
        # reset so next request can re-resolve (container/host networking may change)
        _resolved_base_url = None
        return None


async def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """Return one embedding per input text, or None if embeddings unavailable."""
    items = [str(t or "").strip() for t in texts]
    if not items or not any(items):
        return None
    # keep inputs bounded (bge-m3 supports long context, but we don't need it)
    items = [t[:4000] for t in items]
    model = config.OLLAMA_EMBED_MODEL or "bge-m3"
    data = await _post("/api/embed", {"model": model, "input": items})
    if not data:
        return None
    vectors = data.get("embeddings")
    if not isinstance(vectors, list) or len(vectors) != len(items):
        # older ollama may return single "embedding"
        single = data.get("embedding")
        if isinstance(single, list) and len(items) == 1:
            vectors = [single]
        else:
            return None
    out: list[list[float]] = []
    for v in vectors:
        if not isinstance(v, list) or not v:
            return None
        out.append([float(x) for x in v])
    return out


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return -1.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return -1.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _junk_penalty(text: str, achievement_name: str) -> float:
    """Heuristic penalty for obvious junk / low-signal pages."""
    t = (text or "").strip()
    low = t.lower()
    name = (achievement_name or "").strip().lower()
    penalty = 0.0
    if len(t) < 60:
        penalty += 0.25
    if len(t) < 25:
        penalty += 0.35
    # generic hub pages / navigation junk
    nav_hits = sum(1 for s in (
        "sign in", "log in", "privacy policy", "cookie", "all rights reserved",
        "view all guides", "comments", "share this", "advertisement",
    ) if s in low)
    if nav_hits >= 2:
        penalty += 0.15
    # no useful content signals
    if not re.search(r"[A-Za-zА-Яа-яЁё]{4,}", t):
        penalty += 0.30
    # reward direct mention
    if name and name in low:
        penalty -= 0.08
    return penalty


async def rank_candidates(query: str, candidates: list[dict], *, achievement_name: str = "") -> list[dict]:
    """Score and sort candidates in-place-like (returns new list).

    Each candidate must have 'body' (text). Adds 'ai_score'.
    Falls back to original order when embeddings are unavailable.
    """
    items = [dict(c) for c in candidates if (c.get("body") or "").strip()]
    if len(items) <= 1:
        if items:
            items[0]["ai_score"] = 0.0
        return items

    texts = [query] + [str(c.get("body") or "")[:4000] for c in items]
    vectors = await embed_texts(texts)
    if not vectors or len(vectors) != len(texts):
        # no embeddings: keep heuristic order, but mark as unscored
        for c in items:
            c.setdefault("ai_score", None)
        return items

    qv = vectors[0]
    scored: list[dict] = []
    for c, v in zip(items, vectors[1:]):
        sim = cosine(qv, v)
        penalty = _junk_penalty(c.get("body") or "", achievement_name)
        c["ai_score"] = round(sim - penalty, 4)
        scored.append(c)
    scored.sort(key=lambda x: (x.get("ai_score") is not None, x.get("ai_score") or -999), reverse=True)
    return scored


def _strip_code_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


_MD_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*$", re.MULTILINE)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_MD_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]*", re.MULTILINE)
_MD_BULLET_RE = re.compile(r"^([ \t]*)[-*+][ \t]+", re.MULTILINE)
_MD_QUOTE_RE = re.compile(r"^[ \t]{0,3}>[ \t]?", re.MULTILINE)
_MD_RULE_RE = re.compile(r"^[ \t]{0,3}(?:-{3,}|\*{3,}|_{3,})[ \t]*$", re.MULTILINE)
_MD_BOLD_RE = re.compile(r"(?<![\w*])\*\*([^\n]+?)\*\*(?![\w*])")
_MD_UNDER_RE = re.compile(r"(?<![\w_])__([^\n]+?)__(?![\w_])")
_MD_ITALIC_STAR_RE = re.compile(r"(?<![\w*])\*([^*\n]+?)\*(?![\w*])")
_MD_ITALIC_UNDER_RE = re.compile(r"(?<![\w_])_([^_\n]+?)_(?![\w_])")
_MD_CODE_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_MD_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>~])")


def _plain_text(text: str) -> str:
    """Turn small-model Markdown into readable plain text for the UI.

    Steam guides are shown with ``textContent``, so Markdown markers would be
    printed literally. Normalize headings, bold/italic, code, links and bullets
    while keeping numbered steps and line breaks.
    """
    t = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    # Small multilingual models sometimes leak Chinese tokens into Russian text.
    t = re.sub(r"[\u3400-\u9fff\uf900-\ufaff]+", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = _MD_FENCE_RE.sub("", t)
    t = _MD_IMAGE_RE.sub(lambda m: m.group(1) or "", t)
    t = _MD_LINK_RE.sub(
        lambda m: m.group(1).strip() or m.group(2).strip(), t
    )
    t = _MD_HEADING_RE.sub("", t)
    t = _MD_RULE_RE.sub("", t)
    t = _MD_QUOTE_RE.sub("", t)
    t = _MD_BULLET_RE.sub(lambda m: m.group(1) + "• ", t)
    for pattern in (
        _MD_BOLD_RE, _MD_UNDER_RE, _MD_ITALIC_STAR_RE,
        _MD_ITALIC_UNDER_RE, _MD_CODE_RE,
    ):
        t = pattern.sub(r"\1", t)
    t = _MD_ESCAPE_RE.sub(r"\1", t)
    lines = [line.rstrip() for line in t.split("\n")]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def _needs_russian_translation(text: str, language: str) -> bool:
    """Small models often ignore the requested language; detect English output."""
    if not str(language).lower().startswith("ru"):
        return False
    t = str(text or "")
    latin = len(re.findall(r"[A-Za-z]", t))
    cyrillic = len(re.findall(r"[А-Яа-яЁё]", t))
    return latin >= 20 and cyrillic * 2 < latin


async def normalize_guide(
    *,
    game_name: str,
    achievement_name: str,
    achievement_description: str,
    guide_text: str,
    source: str = "",
    language: str = "ru",
) -> dict | None:
    """Use local LLM to turn raw guide text into a clean step-by-step guide.

    Returns dict with guide_ru/guide_en/summary, or None on failure.
    """
    text = (guide_text or "").strip()
    if not text:
        return None
    text = text[: max(500, config.GUIDE_AI_MAX_CHARS)]
    lang = "Russian" if str(language).lower().startswith("ru") else "English"
    system = (
        "You rewrite Steam achievement guides. Use ONLY facts from the source text. "
        "Do not invent steps, items, locations, or requirements. "
        "If the source lacks details, say so explicitly. "
        "Keep it practical and compact. "
        "Answer strictly in the requested language, even when the source text is in another language."
    )
    user = f"""Game: {game_name}
Achievement: {achievement_name}
Description: {achievement_description or 'n/a'}
Source: {source or 'n/a'}

SOURCE TEXT:
{text}

Task: produce a clean {lang} guide for unlocking this achievement.
Write PLAIN TEXT only, no Markdown: no #, no ** or *, no backticks, no code fences, no link syntax. Use "1." for steps and "- " for short bullet lists; keep line breaks.
Return STRICT JSON with keys:
- \"guide\": string (short intro + numbered steps + notes/warnings if present in source)
- \"short\": string (one-sentence summary)
No extra keys, no code fences."""

    model = config.OLLAMA_LLM_MODEL or "qwen2.5:1.5b-instruct"
    data = await _post(
        "/api/chat",
        {
            "model": model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.2, "num_predict": 700},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        },
        timeout=max(30.0, config.OLLAMA_TIMEOUT),
    )
    if not data:
        return None
    msg = ((data.get("message") or {}).get("content")) or data.get("response") or ""
    msg = _strip_code_fences(str(msg))
    if not msg:
        return None
    try:
        obj = json.loads(msg)
    except Exception:
        # model sometimes returns plain text; accept it as guide body
        obj = {"guide": msg, "short": ""}

    guide = _plain_text(obj.get("guide") or "")
    short = " ".join(_plain_text(obj.get("short") or "").split())
    if not guide:
        return None
    # safety: don't return a hallucinated giant wall
    guide = guide[:8000]
    short = short[:500]
    if _needs_russian_translation(guide, language):
        translated = await translate_to_russian(
            text=guide, game_name=game_name, achievement_name=achievement_name
        )
        if translated:
            guide = translated["guide"]
            short = translated["short"] or short
            model = model + " + translate"
    out = {"guide": guide, "short": short, "model": model}
    if str(language).lower().startswith("ru"):
        out["guide_ru"] = guide
    else:
        out["guide_en"] = guide
    return out


def _extract_json_text_field(raw: str, field: str) -> str:
    """Pull a string field out of JSON that may be cut off or malformed.

    Small local models occasionally exceed the token budget and return valid
    JSON prefix without the closing brace. Recovering the ``guide`` text still
    gives the user a usable draft instead of dumping raw JSON into the modal.
    """
    m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % re.escape(field), raw or "")
    if not m:
        return ""
    try:
        return str(json.loads('"' + m.group(1) + '"'))
    except Exception:
        return m.group(1).replace("\\n", "\n").replace('\\"', '"')


def _first_sentence(text: str, limit: int = 300) -> str:
    t = re.sub(r"^[#>*\-\s]+", "", (text or "").strip())
    if not t:
        return ""
    first = re.split(r"(?<=[.!?])\s+", t, maxsplit=1)[0]
    return first.strip()[:limit]


def _dedupe_numbered_blocks(text: str) -> str:
    """Remove identical numbered steps that small models tend to repeat.

    Only blocks with exactly the same text (ignoring the leading number) are
    dropped; the remaining numbered steps are renumbered.
    """
    lines = (text or "").splitlines()
    preamble: list[str] = []
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        if re.match(r"^\s*\d+[.)]\s+", line):
            if current:
                blocks.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
        else:
            preamble.append(line)
    if current:
        blocks.append(current)
    if len(blocks) < 2:
        return text

    def key(block: list[str]) -> str:
        body = "\n".join(block)
        body = re.sub(r"^\s*\d+[.)]\s+", "", body, count=1)
        return re.sub(r"[\s#*`_]+", " ", body).strip().lower()

    seen: set[str] = set()
    kept: list[str] = []
    n = 0
    for block in blocks:
        k = key(block)
        if k and k in seen:
            continue
        seen.add(k)
        n += 1
        first = re.sub(r"^\s*\d+[.)]\s+", f"{n}. ", block[0], count=1)
        kept.extend([first] + block[1:])
    return "\n".join(preamble + kept)


async def synthesize_guides(
    *,
    game_name: str,
    achievement_name: str,
    achievement_description: str,
    sources: list[dict],
    language: str = "ru",
) -> dict | None:
    """Combine several guide texts into one clean guide with the local LLM.

    ``sources`` is a list of dicts with ``source``, ``url`` and ``text``.
    Returns dict with guide/short/used_sources/missing, or None on failure.
    """
    items = [s for s in (sources or []) if (s.get("text") or "").strip()]
    items = items[: max(1, int(config.GUIDE_AI_SYNTH_MAX_SOURCES))]
    if not items:
        return None

    # Enforce the prompt budget even if a caller passes larger texts: the
    # collect_guides_for_ai helper already slices, but this keeps the endpoint
    # and any direct callers bounded for a small CPU model.
    total_budget = max(1500, int(config.GUIDE_AI_SYNTH_MAX_CHARS))
    per_source = max(600, total_budget // len(items))
    bounded: list[dict] = []
    for s in items:
        bounded.append({
            **s,
            "text": str(s.get("text") or "").strip()[:per_source],
        })
    items = bounded

    blocks: list[str] = []
    for i, s in enumerate(items, 1):
        name = (s.get("source") or "unknown").strip()
        url = (s.get("url") or "").strip()
        blocks.append(
            f"--- SOURCE {i}: {name}" + (f" ({url})" if url else "") + " ---\n"
            + str(s.get("text") or "").strip()
        )
    joined = "\n\n".join(blocks)

    lang = "Russian" if str(language).lower().startswith("ru") else "English"
    system = (
        "You combine multiple Steam achievement guides into one reliable guide. "
        "Use ONLY facts present in the numbered sources. Never invent steps, items, "
        "locations, or requirements. If the sources disagree, prefer the most specific "
        "and complete explanation and note the disagreement. If the sources do not "
        "contain the needed information, say what is missing instead of guessing. "
        "Ignore navigation, ads, comments, and unrelated achievements. "
        "Be concise: at most 8 steps and about 200-250 words. Never repeat the same "
        "instruction for every collectible item; group them and point to the source list. "
        "Do not repeat identical steps. "
        "Answer strictly in the requested language, even when all sources are in another language."
    )
    user = f"""Game: {game_name}
Achievement: {achievement_name}
Description: {achievement_description or 'n/a'}

NUMBERED SOURCES:
{joined}

Task: write one clean guide for unlocking this achievement using ONLY the sources above.
IMPORTANT: the final answer MUST be in {lang}, even if every source is in English. If the sources are in another language, translate the meaning into {lang} without adding or changing facts.
Format: PLAIN TEXT only, no Markdown: no #, no ** or *, no backticks, no code fences, no link syntax or tables. Write a one-sentence summary, then numbered steps (max 8) starting with "1.", then a short Notes section only if the sources contain warnings. Do not repeat one step per collectible; summarize and refer to the source list.
Return STRICT JSON with keys:
- "guide": string (plain text as described above)
- "short": string (one-sentence summary)
No extra keys, no code fences."""

    model = config.OLLAMA_LLM_MODEL or "qwen2.5:1.5b-instruct"
    data = await _post(
        "/api/chat",
        {
            "model": model,
            "stream": False,
            "format": "json",
            "options": {
                "temperature": 0.15,
                "top_p": 0.9,
                "repeat_penalty": 1.2,
                "num_predict": 800,
            },
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        },
        timeout=max(45.0, config.OLLAMA_TIMEOUT),
    )
    if not data:
        return None
    msg = ((data.get("message") or {}).get("content")) or data.get("response") or ""
    msg = _strip_code_fences(str(msg))
    if not msg:
        return None
    obj: dict | None = None
    try:
        parsed = json.loads(msg)
        if isinstance(parsed, dict):
            obj = parsed
    except Exception:
        obj = None

    if obj is None:
        # Truncated/invalid JSON: salvage the fields we can.
        guide = _extract_json_text_field(msg, "guide")
        short = _extract_json_text_field(msg, "short")
        missing = _extract_json_text_field(msg, "missing")
        used = None
        if not guide:
            # Last resort: treat the whole answer as the guide text.
            guide = re.sub(r'^\s*\{?\s*"guide"\s*:\s*"?', "", msg).strip()
            guide = re.sub(r'"?\s*\}?\s*$', "", guide).strip()
            short = _first_sentence(guide)
    else:
        guide = str((obj.get("guide") or "")).strip()
        short = str((obj.get("short") or "")).strip()
        missing = str((obj.get("missing") or "")).strip()
        used = obj.get("used_sources")
        if not guide:
            guide = _extract_json_text_field(msg, "guide")

    if not guide:
        return None
    if not short:
        short = _first_sentence(guide)

    used_clean: list[int] = []
    if isinstance(used, list):
        for x in used:
            try:
                n = int(x)
            except Exception:
                continue
            if 1 <= n <= len(items) and n not in used_clean:
                used_clean.append(n)

    guide = _dedupe_numbered_blocks(guide)
    guide = _plain_text(guide)
    short = " ".join(_plain_text(short).split())
    missing = " ".join(_plain_text(missing).split())
    guide = guide[:8000]
    short = short[:500]
    missing = missing[:500]
    if _needs_russian_translation(guide, language):
        translated = await translate_to_russian(
            text=guide, game_name=game_name, achievement_name=achievement_name
        )
        if translated:
            guide = translated["guide"]
            short = translated["short"] or short
            model = model + " + translate"
    out = {
        "guide": guide,
        "short": short,
        "missing": missing,
        "used_sources": used_clean,
        "model": model,
    }
    if str(language).lower().startswith("ru"):
        out["guide_ru"] = guide
    else:
        out["guide_en"] = guide
    return out


async def translate_to_russian(
    *,
    text: str,
    game_name: str = "",
    achievement_name: str = "",
) -> dict | None:
    """Translate an existing guide to Russian with the local LLM (manual only).

    The result is a reviewable draft: the caller decides whether to apply it.
    Facts and step order are preserved; Markdown is not used.
    """
    src = str(text or "").strip()
    if not src:
        return None
    src = src[: max(500, int(config.GUIDE_AI_MAX_CHARS))]
    system = (
        "You translate Steam achievement guides from English into natural Russian. "
        "Keep every fact, number, item name, location and step order. Do not add, "
        "omit or invent details. Write only Russian (Latin is allowed for exact "
        "in-game names); NEVER output Chinese or other non-Russian scripts. "
        "Glossary: \"MISSABLE\" -> \"Можно пропустить\"; \"Chapter\" -> \"Глава\"; "
        "\"Sub-chapter\" -> \"Подглава\"; \"Flower\" -> \"Цветок\"; "
        "\"secret chest\" -> \"секретный сундук\"; \"souvenir\" -> \"сувенир\". "
        "If a term is an exact in-game UI name, keep it in English in parentheses "
        "after the Russian translation. Write PLAIN TEXT only, no Markdown: no #, "
        "no ** or *, no backticks, no code fences, no link syntax. Use \"1.\" for "
        "steps and \"- \" for bullets."
    )
    user = f"""Game: {game_name or 'n/a'}
Achievement: {achievement_name or 'n/a'}

SOURCE TEXT:
{src}

Task: translate the whole source text into Russian without changing its meaning.
Terminology: "MISSABLE" = "Можно пропустить"; "throughout the entire game" = "на протяжении всей игры"; "can be collected" = "можно собрать"; "Note" = "Примечание".
Return STRICT JSON with keys:
- "guide": string (full translated guide, plain text)
- "short": string (one-sentence Russian summary)
No extra keys, no code fences."""

    model = config.OLLAMA_LLM_MODEL or "qwen2.5:1.5b-instruct"
    data = await _post(
        "/api/chat",
        {
            "model": model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.15, "top_p": 0.9, "repeat_penalty": 1.1,
                        "num_predict": 1200},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        },
        timeout=max(60.0, config.OLLAMA_TIMEOUT),
    )
    if not data:
        return None
    msg = ((data.get("message") or {}).get("content")) or data.get("response") or ""
    msg = _strip_code_fences(str(msg))
    if not msg:
        return None
    obj: dict | None = None
    try:
        parsed = json.loads(msg)
        if isinstance(parsed, dict):
            obj = parsed
    except Exception:
        obj = None
    if obj is None:
        guide = _extract_json_text_field(msg, "guide")
        short = _extract_json_text_field(msg, "short")
        if not guide:
            guide = re.sub(r'^\s*\{?\s*"guide"\s*:\s*"?', "", msg).strip()
            guide = re.sub(r'"?\s*\}?\s*$', "", guide).strip()
            short = _first_sentence(guide)
    else:
        guide = str((obj.get("guide") or "")).strip()
        short = str((obj.get("short") or "")).strip()
        if not guide:
            guide = _extract_json_text_field(msg, "guide")

    guide = _plain_text(guide)
    short = " ".join(_plain_text(short).split())
    if not guide:
        return None
    return {
        "guide": guide[:12000],
        "short": short[:500],
        "model": model,
        "language": "ru",
        "guide_ru": guide[:12000],
    }
