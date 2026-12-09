"""Optional local-AI helpers for guide search (Ollama).

Step 2: rank/filter guide candidates with embeddings (bge-m3 by default).
Step 3: normalize a guide into clear steps with a small local LLM.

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
        "Keep it practical and compact."
    )
    user = f"""Game: {game_name}
Achievement: {achievement_name}
Description: {achievement_description or 'n/a'}
Source: {source or 'n/a'}

SOURCE TEXT:
{text}

Task: produce a clean {lang} guide for unlocking this achievement.
Return STRICT JSON with keys:
- \"guide\": string (markdown, short intro + numbered steps + notes/warnings if present in source)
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

    guide = str((obj.get("guide") or "")).strip()
    short = str((obj.get("short") or "")).strip()
    if not guide:
        return None
    # safety: don't return a hallucinated giant wall
    guide = guide[:8000]
    short = short[:500]
    out = {"guide": guide, "short": short, "model": model}
    if str(language).lower().startswith("ru"):
        out["guide_ru"] = guide
    else:
        out["guide_en"] = guide
    return out
