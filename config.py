import os

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
PRSOCIAL_API_KEY = os.environ.get("PRSOCIAL_API_KEY", "").strip()   # default key; owner can override in Settings
PRSOCIAL_BASE = os.environ.get("PRSOCIAL_BASE", "https://api.pr.social/api/v1").rstrip("/")
MASTER_KEY = os.environ.get("MASTER_KEY", "").strip()               # optional; else derived from the bot token
IG_PROXY = os.environ.get("IG_PROXY", "").strip()                   # optional default proxy for Instagram
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "0") or 0)
TZ = os.environ.get("TZ_NAME", "Africa/Lagos")
