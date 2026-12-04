import os
import sys
import json
import signal
import asyncio
import time
from datetime import datetime
from telegram import Update
from telegram.ext import (
    ApplicationBuilder, 
    CommandHandler, 
    MessageHandler, 
    CallbackQueryHandler, 
    InlineQueryHandler,
    PreCheckoutQueryHandler,
    filters, 
    ContextTypes, 
    Application, 
    TypeHandler,
    PicklePersistence,
)

from config import BOT_TOKEN, ADMIN_IDS, update_telegram_profile_description
from handlers.basic import (
    start_command, menu_command, help_command, format_command, album_command, 
    dynamic_file_command, handle_media, menu_callback,
)
from handlers.conversation import feedback_conv_handler
from handlers.inline import inline_query_handler
from handlers.payment import buy_command, precheckout_callback, successful_payment_callback
from handlers.admin import (
    stats_command, error_handler, restart_command, shutdown_command,
    admin_log_callback, log_command, ip_command, users_command,
    config_command, broadcast_command,
)
from handlers.autoreply import (
    handle_autoreply,
    track_time_autoreply_activity,
    setreply_command, delreply_command, listreplies_command,
    setvar_command, listvar_command, deletevar_command,
    resetfirst_command,
    resetfirst_all_callback,
    init_scheduled_autoreplies,
    init_pending_delayed_replies,
)
from handlers.business import business_connection_handler, business_message_handler, secretary_command
from utils.time_parser import parse_time_formula, format_time_formula


from utils.logger import setup_logging, get_logger, get_public_ip

# Initialise file + console logging (must happen before any handler imports log)
setup_logging()
logger = get_logger(__name__)

# Ensure data directory exists for saving files
DATA_DIR = "data"
os.makedirs(DATA_DIR, exist_ok=True)

# Application reference for shutdown/restart helpers
application: Application | None = None

# Global state for shutdown/restart tracking
IS_RESTARTING = False
_shutdown_signal_name = None

# Background tasks (e.g. Docker healthcheck heartbeat loop)
_background_tasks: list[asyncio.Task] = []


def _touch_heartbeat() -> None:
    """Update data/.heartbeat timestamp for Docker HEALTHCHECK."""
    hb_path = os.path.join(DATA_DIR, ".heartbeat")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(hb_path, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except Exception as e:
        logger.debug("Heartbeat write error: %s", e)


async def _heartbeat_loop() -> None:
    """Update data/.heartbeat every 15 seconds for Docker HEALTHCHECK."""
    try:
        while True:
            _touch_heartbeat()
            await asyncio.sleep(15)
    except asyncio.CancelledError:
        return

def stop_bot(restart: bool = False, reason: str = ""):
    """Request a clean stop or restart of the bot."""
    global IS_RESTARTING, _shutdown_signal_name
    IS_RESTARTING = restart
    if reason:
        _shutdown_signal_name = reason
    elif restart:
        _shutdown_signal_name = "RESTART"
    else:
        _shutdown_signal_name = "SHUTDOWN"

    logger.info(
        "Stop requested (restart=%s, reason=%s). Signaling bot to stop...",
        restart,
        _shutdown_signal_name,
    )

    def _do_stop():
        global application
        try:
            if application and hasattr(application, "_stop_event") and application._stop_event:
                application._stop_event.set()
                return
        except Exception as e:
            logger.warning(f"Could not set _stop_event: {e}")

        # Fallback to sending SIGTERM to self
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception as e:
            logger.error(f"Fallback os.kill failed: {e}")

    try:
        loop = asyncio.get_running_loop()
        # Allow brief moment for current response to be flushed to Telegram
        loop.call_later(0.5, _do_stop)
    except RuntimeError:
        _do_stop()


# Supported termination and restart signals (cross-platform: Linux/Docker + Windows)
STOP_SIGNALS = [signal.SIGINT, signal.SIGTERM]
for _sig_name in ("SIGABRT", "SIGQUIT", "SIGHUP"):
    _sig = getattr(signal, _sig_name, None)
    if _sig is not None:
        STOP_SIGNALS.append(_sig)


def setup_signal_handlers(app: Application):
    """Wrap internal signal handler to log signal details and manage restart vs shutdown."""
    orig_handler = getattr(app, "_signal_handler", None)
    if callable(orig_handler):
        def _wrapped_signal_handler(signum, *args, **kwargs):
            global _shutdown_signal_name, IS_RESTARTING
            try:
                sig_obj = signal.Signals(signum)
                sig_name = sig_obj.name
            except Exception:
                sig_name = f"Signal-{signum}"

            if not _shutdown_signal_name:
                _shutdown_signal_name = sig_name

            # SIGHUP is conventionally used for reload/restart
            is_restart = (sig_name == "SIGHUP")
            if is_restart:
                IS_RESTARTING = True

            action_desc = "restart" if is_restart else "shutdown"
            logger.info(
                "🛑 Received system signal %s (%s). Initiating graceful %s...",
                sig_name,
                signum,
                action_desc,
            )
            return orig_handler(signum, *args, **kwargs)

        app._signal_handler = _wrapped_signal_handler


_known_users_cache: set | None = None

def register_user(user_info: str) -> None:
    """Register a new user entry in data/data.txt if not present (like mytestbot)."""
    global _known_users_cache
    data_file = os.path.join(DATA_DIR, "data.txt")
    if _known_users_cache is None:
        _known_users_cache = set()
        if os.path.exists(data_file):
            try:
                with open(data_file, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            _known_users_cache.add(line)
            except Exception as e:
                logger.warning("Error reading %s: %s", data_file, e)

    if user_info not in _known_users_cache:
        _known_users_cache.add(user_info)
        try:
            with open(data_file, "a", encoding="utf-8") as f:
                f.write(user_info + "\n")
            logger.info("New user registered in data.txt: %s", user_info)
        except Exception as e:
            logger.error("Error writing to %s: %s", data_file, e)


def write_historical_log(text: str) -> None:
    """Record event in historical log.txt like mytestbot."""
    try:
        with open(os.path.join(DATA_DIR, "log.txt"), "a", encoding="utf-8") as f:
            f.write(f"{text} | date:{datetime.now()}\n")
    except Exception as e:
        logger.warning("Unable to write to log.txt: %s", e)


async def log_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Log every update received from users to both operations_log.jsonl and log.txt."""
    if not update:
        return
    
    user = update.effective_user
    if not user:
        return

    chat = update.effective_chat
    first_name = user.first_name or "None"
    last_name = user.last_name or "None"
    username = user.username or "None"
    chat_name = (chat.title if chat and chat.title else user.full_name) or "None"
    user_info_str = f"{user.id} - {first_name} - {last_name} - {username} - {chat_name}"

    # Register user in data.txt (historical database like mytestbot)
    register_user(user_info_str)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    operation = "UNKNOWN"
    details = ""
    if update.message:
        if update.message.text:
            operation = "COMMAND" if update.message.text.startswith('/') else "TEXT_MESSAGE"
            details = update.message.text
        elif update.message.photo:
            operation = "PHOTO"
        elif update.message.document:
            operation = "DOCUMENT"
            details = update.message.document.file_name or "file"
        elif update.message.location:
            operation = "LOCATION"
        else:
            operation = "MESSAGE"
    elif update.callback_query:
        operation = "CALLBACK_QUERY"
        details = update.callback_query.data
    elif update.inline_query:
        operation = "INLINE_QUERY"
        details = update.inline_query.query
    elif update.business_message:
        if update.business_message.text:
            operation = "BUSINESS_TEXT_MESSAGE"
            details = update.business_message.text
        else:
            operation = "BUSINESS_MESSAGE"
    elif update.business_connection:
        operation = "BUSINESS_CONNECTION"
        details = f"Connection ID: {update.business_connection.id}"

    # 1. Historical log.txt (matching mytestbot format: "<user_info>| <Action> | date:<datetime>")
    action = details if details and details.startswith('/') else (f"{operation}: {details}" if details else operation)
    write_historical_log(f"{user_info_str}| {action}")

    # 2. Structured operations_log.jsonl
    user_info = {
        "id": user.id,
        "is_bot": user.is_bot,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "username": user.username,
        "language_code": user.language_code
    }
    
    log_entry = {
        "time": timestamp,
        "operation": operation,
        "details": details,
        "user": user_info
    }
    
    with open(os.path.join(DATA_DIR, "operations_log.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")

async def post_init(application: Application):
    """Actions performed on bot startup: sync remote media, record in log.txt, and notify admins."""
    try:
        await update_telegram_profile_description(application.bot)
        logger.info("Bot profile description synchronized with configured metadata.")
    except Exception as e:
        logger.warning("Unable to synchronize bot profile description: %s", e)

    # Synchronize contextual Telegram command menus per role (user, secretary, admin)
    try:
        from utils.menus import sync_bot_commands
        await sync_bot_commands(application.bot)
    except Exception as e:
        logger.warning("Unable to sync contextual bot commands: %s", e)

    ip_text = get_public_ip()
    logger.info("Bot started successfully. Public IP: %s", ip_text)

    # Record startup in log.txt (like mytestbot)
    try:
        with open(os.path.join(DATA_DIR, "log.txt"), "a", encoding="utf-8") as f:
            f.write(f"Server| Online | date:{datetime.now()} - IP: {ip_text}\n")
    except Exception as e:
        logger.warning("Unable to write startup log to log.txt: %s", e)

    # Initialize all saved 'time' mode autoreplies and pending delayed replies in JobQueue
    try:
        init_scheduled_autoreplies(application)
        init_pending_delayed_replies(application)
    except Exception as e:
        logger.error(f"Error initializing scheduled/delayed autoreplies: {e}")

    # Synchronize and download variable media (e.g. photos) to data/<user_id>/
    try:
        from utils.variables import sync_remote_variable_media
        await sync_remote_variable_media(application.bot)
    except Exception as e:
        logger.error(f"Error syncing remote variable media: {e}")

    for admin_id in ADMIN_IDS:
        try:
            await application.bot.send_message(chat_id=admin_id, text=f"🚀 Bot online (IP: {ip_text})")
        except Exception as e:
            logger.error(f"Error sending message to {admin_id}: {e}")

    # Start Docker healthcheck heartbeat loop immediately
    _touch_heartbeat()
    _background_tasks.clear()
    _background_tasks.append(asyncio.create_task(_heartbeat_loop()))


async def post_stop(application: Application):
    """Actions performed on bot shutdown: record in log.txt and notify admins."""
    # Cancel background loops cleanly before shutdown
    for task in _background_tasks:
        if not task.done():
            task.cancel()
    if _background_tasks:
        await asyncio.gather(*_background_tasks, return_exceptions=True)
        _background_tasks.clear()

    ip_text = get_public_ip()
    reason = _shutdown_signal_name or ("restart" if IS_RESTARTING else "shutdown")
    logger.info("Bot stopped (%s). Public IP: %s", reason, ip_text)

    # Record shutdown in log.txt (like mytestbot)
    try:
        with open(os.path.join(DATA_DIR, "log.txt"), "a", encoding="utf-8") as f:
            f.write(f"Server| Offline ({reason}) | date:{datetime.now()} - IP: {ip_text}\n")
    except Exception as e:
        logger.warning("Unable to write shutdown log to log.txt: %s", e)

    if IS_RESTARTING:
        icon, label = "🔄", f"Bot restarting ({reason})"
    else:
        icon, label = "🛑", f"Bot offline ({reason})"

    msg = f"{icon} <b>{label}</b>\n<code>IP: {ip_text}</code>"
    logger.info(f"Executing post_stop hook: {label}")
    for admin_id in ADMIN_IDS:
        try:
            await application.bot.send_message(chat_id=admin_id, text=msg, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Error sending message to {admin_id}: {e}")

async def post_shutdown(application: Application):
    """Post-shutdown cleanup tasks after all connections are closed."""
    logger.info("Bot shutdown sequence complete. All connections closed cleanly.")


# --- JOB QUEUE EXAMPLES ---
async def set_timer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Add a timer job to the queue using d, h, m, s formula."""
    chat_id = update.effective_message.chat_id
    try:
        if not context.args:
            raise IndexError()

        time_arg = " ".join(context.args)
        due = parse_time_formula(time_arg)
        if due <= 0:
            await update.effective_message.reply_text("You can't go back in time!")
            return

        fmt = format_time_formula(due)
        context.job_queue.run_once(alarm, due, chat_id=chat_id, name=str(chat_id), data=fmt)
        await update.effective_message.reply_text(f"Timer set! It will ring in {fmt} ({due}s).")
    except (IndexError, ValueError):
        await update.effective_message.reply_text(
            "Usage: /timer <time>\n"
            "Formula: `d` (days), `h` (hours), `m` (minutes), `s` (seconds)\n"
            "Examples: `/timer 10s`, `/timer 30m`, `/timer 1h 30m`, `/timer 1d`",
            parse_mode="Markdown",
        )

async def alarm(context: ContextTypes.DEFAULT_TYPE):
    """Send the alarm message."""
    job = context.job
    await context.bot.send_message(job.chat_id, text=f"🔔 Beep! {job.data} have passed!")

# --------------------------

if __name__ == '__main__':
    # PicklePersistence keeps user_data, chat_data and bot_data across restarts.
    persistence = PicklePersistence(filepath=os.path.join(DATA_DIR, "bot_persistence"))

    # Initialize the application
    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .persistence(persistence)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .post_init(post_init)
        .post_stop(post_stop)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Register the logging handler first (Group -1 to catch everything before other handlers)
    application.add_handler(TypeHandler(Update, log_update), group=-1)

    # Basic Command handlers
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("menu", menu_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^menu_"))
    application.add_handler(CommandHandler("format", format_command))
    application.add_handler(CommandHandler("album", album_command))
    application.add_handler(CommandHandler("dynamic", dynamic_file_command))
    
    # Timer / Job Queue Command
    application.add_handler(CommandHandler("timer", set_timer))
    
    # Admin Commands & Callbacks
    application.add_handler(CallbackQueryHandler(admin_log_callback, pattern=r"^admin_"))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("log", log_command))
    application.add_handler(CommandHandler("getlog", log_command))
    application.add_handler(CommandHandler("ip", ip_command))
    application.add_handler(CommandHandler("users", users_command))
    application.add_handler(CommandHandler("restart", restart_command))
    application.add_handler(CommandHandler("shutdown", shutdown_command))
    application.add_handler(CommandHandler("config", config_command))
    application.add_handler(CommandHandler("broadcast", broadcast_command))
    application.add_handler(CommandHandler("secretary", secretary_command))
    application.add_handler(CommandHandler("setreply", setreply_command))
    application.add_handler(CommandHandler("delreply", delreply_command))
    application.add_handler(CommandHandler("listreplies", listreplies_command))
    application.add_handler(CommandHandler("setvar", setvar_command))
    application.add_handler(CommandHandler("listvar", listvar_command))
    application.add_handler(CommandHandler("deletevar", deletevar_command))
    application.add_handler(CommandHandler("resetfirst", resetfirst_command))
    application.add_handler(CallbackQueryHandler(resetfirst_all_callback, pattern=r"^autoreply_resetfirst_all$"))

    # Conversation handler (Feedback)
    application.add_handler(feedback_conv_handler)
    
    # Inline Query Handler
    application.add_handler(InlineQueryHandler(inline_query_handler))

    # Reset periodic inactivity timers on every incoming chat message.
    application.add_handler(
        MessageHandler(filters.ALL, track_time_autoreply_activity),
        group=-1,
    )
    
    # Payment Handlers
    # Activate payments on BotFather
    application.add_handler(CommandHandler("buy", buy_command))
    application.add_handler(PreCheckoutQueryHandler(precheckout_callback))
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment_callback))

    # Business / Secretary Handlers
    # Activate secretary mode on BotFather
    # Using group 1 and 2 so they don't consume updates in the default group 0
    application.add_handler(TypeHandler(Update, business_connection_handler), group=1)
    application.add_handler(TypeHandler(Update, business_message_handler), group=2)

    # Media & Message handlers
    application.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL | filters.LOCATION, handle_media))
    # Run autoreply for ALL non-command messages (including stickers) in group 3
    application.add_handler(MessageHandler(
        ~filters.COMMAND | filters.Sticker.ALL,
        handle_autoreply
    ), group=3)

    # Error handler
    application.add_error_handler(error_handler)

    # Install custom signal tracking for graceful shutdown & restart
    setup_signal_handlers(application)
    logger.info(
        "Starting bot polling with stop_signals: %s",
        [getattr(s, "name", str(s)) for s in STOP_SIGNALS],
    )

    # Run the bot until a stop signal (SIGTERM, SIGINT, SIGHUP, SIGQUIT) is received
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        stop_signals=STOP_SIGNALS,
    )

    # Post-polling lifecycle management
    if IS_RESTARTING:
        logger.info("Restart flag active: re-executing Python process via os.execv...")
        try:
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:
            logger.error(f"os.execv failed: {e}. Exiting with code 0 to allow Docker container restart.")
            sys.exit(0)
    else:
        logger.info("Bot execution terminated cleanly. Exiting with code 0.")
        sys.exit(0)
