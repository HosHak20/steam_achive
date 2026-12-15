import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _env_path(name: str, default: Path) -> Path:
    """Read a directory from env. Relative paths are resolved against BASE_DIR."""
    raw = os.getenv(name)
    if not raw:
        return default
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    return p


PORT = int(os.getenv("PORT", "3000"))
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
BASE_URL = os.getenv("BASE_URL", f"http://localhost:{PORT}").rstrip("/")
STEAM_API_KEY_DEFAULT = os.getenv("STEAM_API_KEY", "")

# Cache TTLs (days)
GUIDE_CACHE_DAYS = int(os.getenv("GUIDE_CACHE_DAYS", "7"))
STORE_CACHE_DAYS = int(os.getenv("STORE_CACHE_DAYS", "3"))
HLTB_CACHE_DAYS = int(os.getenv("HLTB_CACHE_DAYS", "30"))
RARITY_CACHE_DAYS = int(os.getenv("RARITY_CACHE_DAYS", "7"))
# How long an achievement added by a Steam patch keeps the "новое" badge.
NEW_ACHIEVEMENT_DAYS = int(os.getenv("NEW_ACHIEVEMENT_DAYS", "14"))

# Safety cap for achievements processed per game when refreshing guides.
GUIDE_MAX_ACHIEVEMENTS_PER_GAME = int(os.getenv("GUIDE_MAX_ACHIEVEMENTS_PER_GAME", "80"))
# After an on-demand search finds nothing, wait this many hours before trying
# again automatically. "Повторить поиск" bypasses it.
GUIDE_RETRY_HOURS = float(os.getenv("GUIDE_RETRY_HOURS", "6"))

# Local AI (Ollama). Step 2 uses embeddings to rank/filter guide candidates.
# Step 3 (manual button) uses an LLM to synthesize a guide from several sources
# or normalize a single one. Both are optional: if Ollama is unavailable,
# search falls back to heuristics.
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_EMBED_MODEL = os.getenv("OLLAMA_EMBED_MODEL", "bge-m3").strip()
OLLAMA_LLM_MODEL = os.getenv("OLLAMA_LLM_MODEL", "qwen2.5:1.5b-instruct").strip()
# Translation needs better language fidelity than the fast 1.5B synthesis model.
# Override with a smaller model if CPU speed matters more than translation quality.
OLLAMA_TRANSLATE_MODEL = os.getenv("OLLAMA_TRANSLATE_MODEL", "qwen2.5vl:7b").strip()
OLLAMA_TIMEOUT = float(os.getenv("OLLAMA_TIMEOUT", "120"))
GUIDE_AI_MAX_CHARS = int(os.getenv("GUIDE_AI_MAX_CHARS", "12000"))
# Multi-source synthesis (manual button): combine several guides into one.
GUIDE_AI_SYNTH_MAX_SOURCES = int(os.getenv("GUIDE_AI_SYNTH_MAX_SOURCES", "3"))
GUIDE_AI_SYNTH_MAX_CHARS = int(os.getenv("GUIDE_AI_SYNTH_MAX_CHARS", "8000"))

STEAM_API_BASE = "https://api.steampowered.com"
STEAM_STORE_BASE = "https://store.steampowered.com"
STEAM_COMMUNITY_BASE = "https://steamcommunity.com"

# Pacing to respect Steam/Store rate limits
STEAM_API_DELAY = float(os.getenv("STEAM_API_DELAY", "0.35"))  # seconds between Steam Web API calls
STORE_API_DELAY = float(os.getenv("STORE_API_DELAY", "0.5"))   # seconds between Store API calls

DATA_DIR = _env_path("DATA_DIR", BASE_DIR / "data")
STORAGE_DIR = _env_path("STORAGE_DIR", BASE_DIR / "storage")
ICONS_DIR = STORAGE_DIR / "icons"
SCREENSHOTS_DIR = STORAGE_DIR / "screenshots"
GUIDE_SHOTS_DIR = STORAGE_DIR / "guide_shots"
DB_PATH = _env_path("DB_PATH", DATA_DIR / "tracker.db")

for p in (DATA_DIR, STORAGE_DIR, ICONS_DIR, SCREENSHOTS_DIR, GUIDE_SHOTS_DIR, DB_PATH.parent):
    p.mkdir(parents=True, exist_ok=True)
