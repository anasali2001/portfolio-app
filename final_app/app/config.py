"""Environment configuration. Everything has a local-dev default;
in production set these as platform secrets (see README)."""
import os
from dotenv import load_dotenv

load_dotenv()

# Postgres URL from Supabase/Neon in production; SQLite for local dev.
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./tracker.db")

# Master secret: signs session cookies AND derives the Fernet key that
# encrypts Gmail app passwords at rest. Set a long random value in prod.
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")

# How often the background scheduler syncs every active user, in minutes.
SYNC_INTERVAL_MIN = int(os.getenv("SYNC_INTERVAL_MIN", "60"))

# Session cookie lifetime, seconds (default 30 days).
SESSION_MAX_AGE = int(os.getenv("SESSION_MAX_AGE", str(30 * 24 * 3600)))

PRICE_CACHE_TTL = 300  # seconds
