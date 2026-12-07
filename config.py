"""
config.py - Settings for RO Filter Bot.

Secrets are read from ENVIRONMENT VARIABLES only. Never write them in code.
  BOT_TOKEN    -> token from @BotFather
  MONGODB_URI  -> MongoDB connection string (e.g. from MongoDB Atlas)

For local testing you may create a file named ".env" next to this file
(it is listed in .gitignore, so it will not be uploaded to GitHub).
"""

import os

# Optional: load a local .env file when python-dotenv is installed.
# On cloud hosts the variables come from the hosting panel instead.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass


class ConfigError(Exception):
    """Raised when a required environment variable is missing."""


# ---- Secrets (from environment) ------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()

# ---- Bot behaviour --------------------------------------------------------
AUTO_DELETE_SECONDS = 300      # 5 minutes
MAX_KEYWORD_LENGTH = 100       # characters
MAX_TEXT_LENGTH = 3500         # filter text reply (Telegram limit is 4096)
MAX_CAPTION_LENGTH = 900       # media caption (Telegram limit is 1024)

# ---- Single-instance lock (stored in MongoDB) -----------------------------
LOCK_TTL_SECONDS = 60          # lock expires if the bot stops renewing it
LOCK_RENEW_SECONDS = 20        # how often a running bot renews the lock

# ---- MongoDB --------------------------------------------------------------
DEFAULT_DB_NAME = "ro_filterbot"  # used if the URI has no database name


def validate() -> None:
    """Stop early with a clear message if something is missing."""
    missing = [
        name
        for name, value in (("BOT_TOKEN", BOT_TOKEN), ("MONGODB_URI", MONGODB_URI))
        if not value
    ]
    if missing:
        raise ConfigError(
            "Missing environment variable(s): " + ", ".join(missing)
            + ". Set them in your hosting panel (or a local .env file)."
        )
