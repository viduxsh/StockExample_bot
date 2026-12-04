import os
import re
from dotenv import load_dotenv, dotenv_values
from utils.logger import get_logger

logger = get_logger(__name__)

# Find path to .env file
_ENV_FILE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".env"))
_env_mtime: float | None = os.path.getmtime(_ENV_FILE) if os.path.exists(_ENV_FILE) else None

# Load environment variables from .env file
load_dotenv(_ENV_FILE)

# Read the bot token
BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN is not set in the environment variables.")

# Parse ADMIN_IDS as a list of integers
admin_ids_raw = os.getenv("ADMIN_IDS", "")
ADMIN_IDS = [int(x.strip()) for x in admin_ids_raw.split(",") if x.strip().isdigit()]

# Bot metadata
BOT_NAME = os.getenv("BOT_NAME", "StockExample")
BOT_VERSION = os.getenv("BOT_VERSION", "v1.0")
BOT_DESCRIPTION = os.getenv("BOT_DESCRIPTION", "Sample bot for managing Telegram content and features.")
OWNER = os.getenv("OWNER", "@viduxsh")
CHANGELOG = os.getenv("CHANGELOG", "v1.0 - Initial release")

# Smart Glocal (TEST) payment provider token (obtained via @BotFather → Payments → Smart Glocal)
PAYMENT_PROVIDER_TOKEN = os.getenv("PAYMENT_PROVIDER_TOKEN", "")

# Secretary / Business Mode settings
SECRETARY_ALLOWED_USERS_RAW = os.getenv("SECRETARY_ALLOWED_USERS", "")
SECRETARY_ENABLED = os.getenv("SECRETARY_ENABLED", "true").lower() in ("true", "1", "yes", "on")

# Editable fields: .env key -> (UI label, description)
EDITABLE_CONFIG: dict[str, tuple[str, str]] = {
    "BOT_NAME":                 ("🤖 Bot Name",            "Bot display name (e.g. StockExample)"),
    "BOT_VERSION":              ("🏷️ Version",             "Bot version (e.g. v1.0)"),
    "OWNER":                    ("👤 Owner",               "Owner Telegram username (e.g. @viduxsh)"),
    "BOT_DESCRIPTION":          ("📝 Description",         "Bot description (version is appended on a new line)"),
    "CHANGELOG":                ("📋 Changelog",           "Release notes (use \\n for new lines)"),
    "SECRETARY_ALLOWED_USERS":  ("👥 Secretary Users",     "Telegram IDs authorized for secretary mode (e.g. 123456,789101)"),
    "SECRETARY_ENABLED":        ("🟢 Secretary Active",    "Enable/disable secretary auto-replies (true/false)"),
}

# Runtime values in memory
_config: dict[str, str] = {
    "BOT_NAME":                BOT_NAME,
    "BOT_VERSION":             BOT_VERSION,
    "OWNER":                   OWNER,
    "BOT_DESCRIPTION":         BOT_DESCRIPTION,
    "CHANGELOG":               CHANGELOG,
    "SECRETARY_ALLOWED_USERS": SECRETARY_ALLOWED_USERS_RAW,
    "SECRETARY_ENABLED":       "true" if SECRETARY_ENABLED else "false",
}


def _reload_env_if_changed() -> None:
    """Reload editable values if .env file on disk was modified externally."""
    global _env_mtime
    if not os.path.exists(_ENV_FILE):
        return
    try:
        mtime = os.path.getmtime(_ENV_FILE)
    except OSError:
        return
    if _env_mtime is not None and mtime <= _env_mtime:
        return
    _env_mtime = mtime
    try:
        vals = dotenv_values(_ENV_FILE)
        for key in EDITABLE_CONFIG:
            if key in vals and vals[key] is not None:
                _config[key] = vals[key]
                os.environ[key] = vals[key]
    except Exception as e:
        logger.debug("Could not reload .env on change: %s", e)


def _normalize_config_value(key: str, value: str) -> str:
    """Normalize specific configuration values before persisting."""
    val = (value or "").strip()
    if key == "SECRETARY_ALLOWED_USERS":
        if val.lower() in ("nessuno", "none", "-", "clear", "empty"):
            return ""
        ids = []
        seen = set()
        for tok in re.findall(r"\d+", val):
            uid = int(tok)
            if uid not in seen:
                seen.add(uid)
                ids.append(str(uid))
        return ",".join(ids)
    if key == "SECRETARY_ENABLED":
        if val.lower() in ("true", "1", "yes", "on", "si", "sì", "attivo"):
            return "true"
        if val.lower() in ("false", "0", "no", "off", "disattivo"):
            return "false"
    return val


def get_config(key: str) -> str:
    """Return the current value of a configuration key."""
    _reload_env_if_changed()
    if key in _config:
        return _config[key]
    return os.getenv(key, "")


def update_env_file(filepath: str, key: str, value: str) -> None:
    """Safely update or append a key=value pair directly into a .env file (in-place)."""
    lines = []
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except Exception as e:
            logger.warning("Could not read %s for update: %s", filepath, e)

    found = False
    new_line = f"{key}={value}\n"
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(f"{key}=") or line.startswith(f"{key}="):
            new_lines.append(new_line)
            found = True
        else:
            new_lines.append(line)

    if not found:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        new_lines.append(new_line)

    with open(filepath, "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def set_config(key: str, value: str) -> None:
    """Update configuration in memory, in os.environ, and persist it directly to .env."""
    global _env_mtime
    norm_value = _normalize_config_value(key, value)
    _config[key] = norm_value
    os.environ[key] = norm_value
    try:
        update_env_file(_ENV_FILE, key, norm_value)
        if os.path.exists(_ENV_FILE):
            _env_mtime = os.path.getmtime(_ENV_FILE)
        logger.info("Configuration updated and saved to %s: %s = %s", _ENV_FILE, key, norm_value[:80])
    except Exception as e:
        logger.error("Error writing .env file %s for %s: %s", _ENV_FILE, key, e)


def format_description_with_version(description: str, version: str) -> str:
    """Append the version to the description on a new line."""
    desc = (description or "").replace("\\n", "\n").strip()
    ver = (version or "").strip()
    return f"{desc}\n{ver}" if desc and ver else (desc or ver)


async def update_telegram_profile_description(bot) -> None:
    """Update bot description on Telegram (profile bio and chat overview)."""
    raw_name = get_config("BOT_NAME").strip()
    raw_desc = get_config("BOT_DESCRIPTION")
    raw_ver = get_config("BOT_VERSION")
    desc_text = raw_desc.replace("\\n", "\n").strip()
    footer = " ".join(part for part in (raw_name, raw_ver.strip()) if part)
    desc = f"{desc_text}\n{footer}" if desc_text and footer else (desc_text or footer)
    if not desc:
        return

    # 1. Profile card (short_description, max 120 chars)
    try:
        short_desc = desc if len(desc) <= 120 else desc[:117] + "..."
        await bot.set_my_short_description(short_description=short_desc)
        logger.info("Bot short_description set on Telegram: %r", short_desc)
    except Exception as e:
        logger.warning("Failed to set short_description on Telegram: %s", e)

    # 2. Extended description (description, max 512 chars)
    try:
        await bot.set_my_description(description=desc[:512])
        logger.info("Bot description set on Telegram: %r", desc[:50])
    except Exception as e:
        logger.warning("Failed to set description on Telegram: %s", e)


def get_explicit_secretary_users() -> set[int]:
    """Return numeric user IDs explicitly configured in SECRETARY_ALLOWED_USERS."""
    raw = get_config("SECRETARY_ALLOWED_USERS")
    return {int(tok) for tok in re.findall(r"\d+", raw)}


def get_secretary_allowed_users() -> set[int]:
    """Return set of Telegram user IDs authorized to use secretary mode."""
    allowed = get_explicit_secretary_users()
    # Always include ADMIN_IDS by default
    allowed.update(ADMIN_IDS)
    return allowed


def is_secretary_authorized(user_id: int | None) -> bool:
    """Return True if user_id is an admin or in SECRETARY_ALLOWED_USERS."""
    if not user_id:
        return False
    return user_id in ADMIN_IDS or user_id in get_secretary_allowed_users()


def is_secretary_enabled() -> bool:
    """Return whether secretary / business mode is enabled."""
    val = get_config("SECRETARY_ENABLED")
    return str(val or "true").lower() in ("true", "1", "yes", "on")
