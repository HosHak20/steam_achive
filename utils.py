import time, json, math, re, secrets
from datetime import datetime, timezone
from typing import Any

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
