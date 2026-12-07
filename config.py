import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

PORT = int(os.getenv("PORT", "3000"))
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
BASE_URL = os.getenv("BASE_URL", f"http://localhost:{PORT}").rstrip("/")
STEAM_API_KEY_DEFAULT = os.getenv("STEAM_API_KEY", "")

GUIDE_CACHE_DAYS = int(os.getenv("GUIDE_CACHE_DAYS", "7"))
STORE_CACHE_DAYS = int(os.getenv("STORE_CACHE_DAYS", "3"))

STEAM_API_BASE = "https://api.steampowered.com"
STEAM_STORE_BASE = "https://store.steampowered.com"
STEAM_COMMUNITY_BASE = "https://steamcommunity.com"

# Pacing to respect Steam/Store rate limits
STEAM_API_DELAY = 0.35  # seconds between Steam Web API calls
STORE_API_DELAY = 0.5   # seconds between Store API calls

DATA_DIR = BASE_DIR / "data"
STORAGE_DIR = BASE_DIR / "storage"
ICONS_DIR = STORAGE_DIR / "icons"
SCREENSHOTS_DIR = STORAGE_DIR / "screenshots"
DB_PATH = DATA_DIR / "tracker.db"

for p in (DATA_DIR, STORAGE_DIR, ICONS_DIR, SCREENSHOTS_DIR):
    p.mkdir(parents=True, exist_ok=True)
