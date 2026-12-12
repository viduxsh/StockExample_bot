import logging
import os
from logging.handlers import RotatingFileHandler

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
BOT_LOG_PATH = os.path.join(DATA_DIR, "bot.log")
ERROR_LOG_PATH = os.path.join(DATA_DIR, "errors.log")
LOG_TXT_PATH = os.path.join(DATA_DIR, "log.txt")
DATA_TXT_PATH = os.path.join(DATA_DIR, "data.txt")
OPERATIONS_LOG_PATH = os.path.join(DATA_DIR, "operations_log.jsonl")

_configured = False


class TransientNetworkFilter(logging.Filter):
    """Filter out routine long-polling connection drops and transient network retries
    (httpx.ReadError, Bad Gateway, NetworkError) so they don't pollute errors.log.
    """
    _SKIP_LOGGERS = {"telegram.ext.Updater", "httpx", "httpcore"}
    _SKIP_TERMS = ("ReadError", "Bad Gateway", "NetworkError", "Timed out", "ConnectError")

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name in self._SKIP_LOGGERS:
            msg = record.getMessage()
            if any(term in msg for term in self._SKIP_TERMS):
                return False
        return True


def get_public_ip() -> str:
    """Retrieve the server's public IP address with a fast timeout."""
    try:
        import requests
        return requests.get("https://api.ipify.org/", timeout=5).text.strip()
    except Exception:
        return "Unknown"


def setup_logging() -> None:
    """Configure root logger with console + rotating file handlers.

    Call this ONCE at application startup (in bot.py __main__).
    After calling this, every module can simply use:
        from utils.logger import get_logger
        logger = get_logger(__name__)
    """
    global _configured
    if _configured:
        return
    _configured = True

    os.makedirs(DATA_DIR, exist_ok=True)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)  # capture everything; handlers filter

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # ── Console handler (INFO+) ──────────────────────────────────────────────
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(fmt)

    # ── bot.log  — all INFO+ messages, rotating 5 MB × 3 files ─────────────
    bot_log_path = os.path.join(DATA_DIR, "bot.log")
    file_handler = RotatingFileHandler(
        bot_log_path,
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(fmt)

    # ── errors.log — ERROR+ only, rotating 2 MB × 3 files ──────────────────
    error_log_path = os.path.join(DATA_DIR, "errors.log")
    error_handler = RotatingFileHandler(
        error_log_path,
        maxBytes=2 * 1024 * 1024,  # 2 MB
        backupCount=3,
        encoding="utf-8",
    )
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(fmt)
    error_handler.addFilter(TransientNetworkFilter())

    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(error_handler)

    # Suppress spammy third-party loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    # Suppress transient network errors (httpx.ReadError, Bad Gateway) from telegram poller
    logging.getLogger("telegram.ext.Updater").setLevel(logging.CRITICAL)

    logging.getLogger(__name__).info(
        "Logging system initialised — bot.log / errors.log in '%s/'", DATA_DIR
    )


def get_logger(name: str) -> logging.Logger:
    """Return a named logger. setup_logging() must have been called first."""
    return logging.getLogger(name)
