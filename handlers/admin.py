import os
import json
import html
import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from telegram.error import NetworkError, TimedOut
from config import (
    ADMIN_IDS,
    EDITABLE_CONFIG,
    get_config,
    get_secretary_allowed_users,
)
from utils.logger import get_logger, get_public_ip

logger = get_logger(__name__)
DATA_DIR = "data"


def get_known_user_ids(exclude_admins: bool = True) -> set[int]:
    """Return known user IDs from data.txt and operations_log.jsonl."""
    user_ids: set[int] = set()
    excluded = get_secretary_allowed_users() if exclude_admins else set()

    users_file = os.path.join(DATA_DIR, "data.txt")
    if os.path.exists(users_file):
        with open(users_file, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.strip().split(" - ")
                if parts and parts[0].strip().lstrip("-").isdigit():
                    uid = int(parts[0].strip())
                    if uid not in excluded:
                        user_ids.add(uid)

    op_file = os.path.join(DATA_DIR, "operations_log.jsonl")
    if os.path.exists(op_file):
        with open(op_file, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    uid = (entry.get("user") or {}).get("id")
                    if isinstance(uid, int) and uid not in excluded:
                        user_ids.add(uid)
                except Exception:
                    continue

    return user_ids


def get_admin_logs_keyboard() -> InlineKeyboardMarkup:
    """Return inline keyboard with download buttons for all log files and config tools."""
    keyboard = [
        [
            InlineKeyboardButton("📄 bot.log", callback_data="admin_log_bot"),
            InlineKeyboardButton("⚠️ errors.log", callback_data="admin_log_err"),
        ],
        [
            InlineKeyboardButton("📜 log.txt", callback_data="admin_log_txt"),
            InlineKeyboardButton("👥 data.txt", callback_data="admin_log_users"),
        ],
        [
            InlineKeyboardButton("📋 operations.jsonl", callback_data="admin_log_op"),
            InlineKeyboardButton("🌐 Server IP", callback_data="admin_ip"),
        ],
        [
            InlineKeyboardButton("🛠️ Settings (.env)", callback_data="admin_config_panel"),
            InlineKeyboardButton("📢 Broadcast", callback_data="admin_broadcast_prompt"),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


async def _send_config_panel(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """Send the interactive settings panel displaying current configuration and edit buttons."""
    lines = ["🛠️ <b>Bot Settings (.env)</b>\n──────────────────────"]
    keyboard = []
    for key, (label, _) in EDITABLE_CONFIG.items():
        value = get_config(key).replace("\\n", "\n")
        preview = value[:55] + ("…" if len(value) > 55 else "")
        lines.append(f"{label}: <code>{html.escape(preview)}</code>")
        keyboard.append([InlineKeyboardButton(f"✏️ {label}", callback_data=f"admin_config_edit_{key}")])
    keyboard.append([InlineKeyboardButton("🔙 Logs & Stats Panel", callback_data="admin_panel_back")])

    await context.bot.send_message(
        chat_id=chat_id,
        text="\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def send_log_file(chat_id: int, filename: str, context: ContextTypes.DEFAULT_TYPE, caption: str = ""):
    """Helper to send a log file to the admin as a Telegram Document."""
    filepath = os.path.join(DATA_DIR, filename)
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        if filename == "errors.log":
            await context.bot.send_message(chat_id=chat_id, text="🎉 No error in <code>errors.log</code>!", parse_mode="HTML")
        else:
            await context.bot.send_message(chat_id=chat_id, text=f"⚠️ The file <code>{html.escape(filename)}</code> does not exist or is empty.", parse_mode="HTML")
        return

    try:
        with open(filepath, "rb") as doc:
            await context.bot.send_document(
                chat_id=chat_id,
                document=doc,
                filename=filename,
                caption=caption or f"📄 Log file: {filename}",
            )
        logger.info("Sent log file %s to admin %s", filename, chat_id)
    except Exception as e:
        logger.error("Error sending log %s: %s", filename, e)
        await context.bot.send_message(chat_id=chat_id, text=f"Error while sending {filename}: {e}")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show bot stats and log overview to admins with interactive download buttons."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.effective_message.reply_text("You are not authorized to use this command.")
        return

    def _file_info(filename: str) -> str:
        path = os.path.join(DATA_DIR, filename)
        if not os.path.exists(path):
            return f"{filename}: not found"
        size_kb = os.path.getsize(path) / 1024
        lines = sum(1 for _ in open(path, encoding="utf-8", errors="ignore"))
        return f"{filename}: {lines} lines ({size_kb:.1f} KB)"

    try:
        bot_log = _file_info("bot.log")
        err_log = _file_info("errors.log")
        txt_log = _file_info("log.txt")
        users_log = _file_info("data.txt")
        op_log = _file_info("operations_log.jsonl")

        # Count registered users in data.txt
        users_file = os.path.join(DATA_DIR, "data.txt")
        user_count = 0
        if os.path.exists(users_file):
            with open(users_file, "r", encoding="utf-8", errors="ignore") as f:
                user_count = sum(1 for line in f if line.strip())

        text = (
            "📊 <b>Bot Statistics &amp; Logs</b>\n\n"
            f"👥 <b>Registered users (data.txt):</b> <code>{user_count}</code>\n\n"
            "<b>Log files:</b>\n"
            f"• <code>{bot_log}</code>\n"
            f"• <code>{err_log}</code>\n"
            f"• <code>{txt_log}</code>\n"
            f"• <code>{users_log}</code>\n"
            f"• <code>{op_log}</code>\n\n"
            "<i>Click the button below to download the file directly:</i>"
        )
        await update.effective_message.reply_html(text, reply_markup=get_admin_logs_keyboard())
    except Exception as e:
        await update.effective_message.reply_text(f"Error reading statistics: {e}")


async def admin_log_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle log download callbacks from inline keyboard."""
    query = update.callback_query
    if not query:
        return

    user_id = query.from_user.id
    if user_id not in ADMIN_IDS:
        await query.answer("Unauthorized access.", show_alert=True)
        return

    data = query.data
    chat_id = query.message.chat_id if query.message else user_id

    if data == "admin_log_bot":
        await query.answer("Sending bot.log...")
        await send_log_file(chat_id, "bot.log", context, caption="📄 Principal operational log (bot.log)")
    elif data == "admin_log_err":
        await query.answer("Sending errors.log...")
        await send_log_file(chat_id, "errors.log", context, caption="⚠️ Error log (errors.log)")
    elif data == "admin_log_txt":
        await query.answer("Sending log.txt...")
        await send_log_file(chat_id, "log.txt", context, caption="📜 Textual events log (log.txt)")
    elif data == "admin_log_users":
        await query.answer("Sending data.txt...")
        await send_log_file(chat_id, "data.txt", context, caption="👥 Database registered users (data.txt)")
    elif data == "admin_log_op":
        await query.answer("Sending operations_log.jsonl...")
        await send_log_file(chat_id, "operations_log.jsonl", context, caption="📋 Structured JSONL log (operations_log.jsonl)")
    elif data == "admin_ip":
        ip = get_public_ip()
        await query.answer(f"Server IP: {ip}", show_alert=True)
    elif data == "admin_config_panel":
        await query.answer()
        await _send_config_panel(context, chat_id)
    elif data.startswith("admin_config_edit_"):
        key = data[len("admin_config_edit_"):]
        if key not in EDITABLE_CONFIG:
            await query.answer("Invalid field.", show_alert=True)
        else:
            label, description = EDITABLE_CONFIG[key]
            current = get_config(key)
            current_display = html.escape(current.replace("\\n", "\n"))
            context.user_data["editing_config_key"] = key
            await query.answer()
            cancel_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ Cancel", callback_data="admin_config_cancel")]
            ])
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"✏️ <b>Edit: {label}</b>\n"
                    f"──────────────────────\n"
                    f"<i>{description}</i>\n\n"
                    f"<b>Current value:</b>\n<code>{current_display}</code>\n\n"
                    "Send the new value in chat:"
                ),
                parse_mode="HTML",
                reply_markup=cancel_kb,
            )
    elif data == "admin_config_cancel":
        context.user_data.pop("editing_config_key", None)
        await query.answer("Edit cancelled.")
        if query.message:
            try:
                await query.message.edit_text("❌ Edit cancelled.")
            except Exception:
                pass
        await _send_config_panel(context, chat_id)
    elif data == "admin_panel_back":
        await query.answer()
        await stats_command(update, context)
    elif data == "admin_broadcast_prompt":
        await query.answer()
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "📢 <b>Send Broadcast</b>\n\n"
                "Use the command:\n"
                "<code>/broadcast &lt;message text&gt;</code>\n\n"
                "The message will be delivered to all users registered in <code>data.txt</code>."
            ),
            parse_mode="HTML",
        )


async def config_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to open settings panel and edit .env configuration."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.message.reply_text("You are not authorized to use this command.")
        return

    await _send_config_panel(context, update.effective_chat.id)


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to send a broadcast message to all registered users."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.message.reply_text("You are not authorized to use this command.")
        return

    if not context.args:
        await update.message.reply_html(
            "Usage: <code>/broadcast &lt;message to send&gt;</code>\n"
            "Example: <code>/broadcast Hello everyone! New features are available.</code>"
        )
        return

    broadcast_text = " ".join(context.args)
    users_file = os.path.join(DATA_DIR, "data.txt")
    if not os.path.exists(users_file):
        await update.message.reply_text("No registered users found in data.txt.")
        return

    delivered = 0
    failed = 0
    target_ids = set()

    with open(users_file, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            parts = line.strip().split(" - ")
            if parts and parts[0].strip().lstrip("-").isdigit():
                uid = int(parts[0].strip())
                if uid not in ADMIN_IDS:
                    target_ids.add(uid)

    status_msg = await update.message.reply_text(f"⏳ Sending broadcast to {len(target_ids)} users...")

    for tid in target_ids:
        try:
            await context.bot.send_message(chat_id=tid, text=broadcast_text)
            delivered += 1
        except Exception as e:
            failed += 1
            logger.debug("Failed broadcast delivery to %s: %s", tid, e)

    await status_msg.edit_text(
        f"📢 <b>Broadcast completed!</b>\n\n"
        f"✅ Delivered: <code>{delivered}</code>\n"
        f"⚠️ Failed / blocked: <code>{failed}</code>",
        parse_mode="HTML",
    )


async def log_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to download a specific log or open the download menu."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.message.reply_text("You are not authorized to use this command.")
        return

    chat_id = update.effective_chat.id
    args = context.args or []
    if not args:
        await update.message.reply_html(
            "📁 <b>Log Management</b>\nSelect the file to download:",
            reply_markup=get_admin_logs_keyboard(),
        )
        return

    arg = args[0].lower().strip()
    mapping = {
        "bot": ("bot.log", "📄 Principal operational log (bot.log)"),
        "err": ("errors.log", "⚠️ Error log (errors.log)"),
        "error": ("errors.log", "⚠️ Error log (errors.log)"),
        "errors": ("errors.log", "⚠️ Error log (errors.log)"),
        "txt": ("log.txt", "📜 Textual events log (log.txt)"),
        "log": ("log.txt", "📜 Textual events log (log.txt)"),
        "users": ("data.txt", "👥 Registered users (data.txt)"),
        "data": ("data.txt", "👥 Registered users (data.txt)"),
        "op": ("operations_log.jsonl", "📋 JSONL operations log (operations_log.jsonl)"),
        "jsonl": ("operations_log.jsonl", "📋 JSONL operations log (operations_log.jsonl)"),
    }

    if arg in mapping:
        filename, caption = mapping[arg]
        await send_log_file(chat_id, filename, context, caption=caption)
    else:
        await update.message.reply_html(
            f"Invalid argument <code>{html.escape(arg)}</code>.\n"
            "Use: <code>/log bot</code>, <code>/log err</code>, <code>/log txt</code>, <code>/log users</code>, <code>/log op</code>",
            reply_markup=get_admin_logs_keyboard(),
        )


async def ip_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to check server public IP."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.message.reply_text("You are not authorized to use this command.")
        return

    ip = get_public_ip()
    await update.message.reply_html(f"🌐 <b>Public Server IP:</b> <code>{html.escape(ip)}</code>")


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to show registered users list from data.txt."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.effective_message.reply_text("You are not authorized to use this command.")
        return

    users_file = os.path.join(DATA_DIR, "data.txt")
    if not os.path.exists(users_file) or os.path.getsize(users_file) == 0:
        await update.effective_message.reply_text("No registered users found in data.txt.")
        return

    with open(users_file, "r", encoding="utf-8", errors="ignore") as f:
        lines = [line.strip() for line in f if line.strip()]

    count = len(lines)
    preview_limit = 25
    preview = "\n".join(f"• <code>{html.escape(l)}</code>" for l in lines[-preview_limit:])
    extra = f"\n<i>... and {count - preview_limit} more users</i>" if count > preview_limit else ""

    text = f"👥 <b>Registered Users ({count}):</b>\n\n{preview}{extra}"
    await update.effective_message.reply_html(text)


async def restart_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to restart the bot cleanly."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.message.reply_text("You are not authorized to use this command.")
        return

    await update.message.reply_text(
        "🔄 *Bot restart in progress...*\nSaving state and restarting. You'll be notified as soon as the bot is back online.",
        parse_mode="Markdown",
    )
    logger.info("Admin %s initiated bot restart via /restart", user_id)

    # Local import to prevent circular dependency
    from bot import stop_bot
    stop_bot(restart=True, reason=f"ADMIN /restart by {user_id}")


async def shutdown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to shut down the bot cleanly."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.message.reply_text("You are not authorized to use this command.")
        return

    await update.message.reply_text(
        "🛑 *Bot shutdown in progress...*\nSaving state and cleanly closing all connections.",
        parse_mode="Markdown",
    )
    logger.info("Admin %s initiated bot shutdown via /shutdown", user_id)

    # Local import to prevent circular dependency
    from bot import stop_bot
    stop_bot(restart=False, reason=f"ADMIN /shutdown by {user_id}")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Log the error and send a message to notify the developer."""

    # httpx and NetworkError/TimedOut are transient network issues, not a bot bug — log as warning only
    if isinstance(context.error, (httpx.HTTPError, NetworkError, TimedOut)):
        logger.warning("Network or HTTP error (transient issue): %s", context.error)
        return

    logger.error("Exception while handling an update:", exc_info=context.error)

    # Send a message to the admins
    for admin_id in ADMIN_IDS:
        try:
            error_message = f"⚠️ Bot Error:\n<pre>{context.error}</pre>"
            # Avoid sending messages that are too long
            if len(error_message) > 4000:
                error_message = error_message[:4000] + "...</pre>"
            
            await context.bot.send_message(
                chat_id=admin_id, text=error_message, parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"Unable to send error message to admin {admin_id}: {e}")
