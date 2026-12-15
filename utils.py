import json, math, re, secrets
from datetime import datetime, timezone

def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

def today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

def days_since(iso: str | None) -> float:
    if not iso:
        return math.inf
    try:
        # handle both "Z" and "+00:00" and naive
        s = iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
    except Exception:
        return math.inf

def safe_json_loads(s: str | None, default):
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default

def slug_token(nbytes: int = 12) -> str:
    return secrets.token_urlsafe(nbytes)

def clamp_pct(v: float) -> float:
    if v != v or v is None:  # NaN
        return 0.0
    return max(0.0, min(100.0, float(v)))


def rarity_weight(percent) -> float:
    """Weight for one achievement: rare achievements count for more.

    Missing global percentage is treated as a common achievement (weight 1).
    """
    try:
        p = float(percent)
    except (TypeError, ValueError):
        p = 100.0
    if p <= 0:
        p = 0.01
    p = min(100.0, p)
    return math.log(100.0 / p) + 1.0


def weighted_parts(rows) -> tuple[float, float]:
    """Return (done_weight, total_weight) for rarity-weighted completion."""
    total_w = 0.0
    done_w = 0.0
    for row in rows:
        r = dict(row)
        if int(r.get("unachievable") or 0):
            continue
        w = rarity_weight(r.get("percent"))
        total_w += w
        if int(r.get("achieved") or 0):
            done_w += w
    return done_w, total_w


def weighted_completion(rows) -> float | None:
    """Rarity-weighted completion from rows with achieved/unachievable/percent."""
    done_w, total_w = weighted_parts(rows)
    return (done_w / total_w * 100.0) if total_w > 0 else None

def sanitize_filename(name: str) -> str:
    name = re.sub(r"[^a-zA-Z0-9._-]+", "_", name or "file")
    return name[:120] or "file"

def minutes_to_hours_str(minutes: int | float | None) -> str:
    if minutes is None:
        return "0.0"
    try:
        return f"{float(minutes) / 60.0:.1f}"
    except Exception:
        return "0.0"
