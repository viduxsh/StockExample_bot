import json
import os
import time
from telegram import Update
from telegram.ext import ContextTypes
from config import (
    ADMIN_IDS,
    get_secretary_allowed_users,
    get_explicit_secretary_users,
    is_secretary_authorized,
    is_secretary_enabled,
    get_config,
    set_config,
)
from utils.logger import get_logger
from handlers.autoreply import (
    load_replies,
    record_time_autoreply_activity,
    get_first_seen_set,
    mark_first_seen,
    _ACTIVE_PENDING_REPLIES,
    _MODE_PRIORITY,
)

logger = get_logger(__name__)

DATA_DIR = "data"
# Key used in bot_data to persist the connection_id → admin_id mapping (in-memory)
_CONN_MAP_KEY = "business_connections"
# Backup file for conn_map — survives bot restarts reliably
_CONN_FILE = os.path.join(DATA_DIR, "business_connections.json")
_STATE_FILE = os.path.join(DATA_DIR, "secretary_state.json")


def _load_secretary_state() -> dict:
    try:
        with open(_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"paused_users": []}


def _save_secretary_state(state: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def is_user_secretary_paused(user_id: int) -> bool:
    """Return True if a specific secretary user temporarily paused their auto-replies."""
    state = _load_secretary_state()
    return user_id in set(state.get("paused_users", []))


def toggle_user_secretary_paused(user_id: int) -> bool:
    """Toggle personal pause state for user_id and return the new paused state."""
    state = _load_secretary_state()
    paused = set(state.get("paused_users", []))
    if user_id in paused:
        paused.discard(user_id)
        new_paused = False
    else:
        paused.add(user_id)
        new_paused = True
    state["paused_users"] = sorted(paused)
    _save_secretary_state(state)
    return new_paused


# ---------------------------------------------------------------------------
# Persistent connection map helpers
# ---------------------------------------------------------------------------

def _load_conn_map() -> dict:
    """Load the connection_id → admin_id map from disk (fallback for restarts)."""
    try:
        with open(_CONN_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_conn_map(conn_map: dict) -> None:
    """Persist the connection_id → admin_id map to disk."""
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_CONN_FILE, "w", encoding="utf-8") as f:
        json.dump(conn_map, f, ensure_ascii=False, indent=2)


async def business_connection_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle business connections (when the bot is added or removed from a business account)."""
    connection = update.business_connection
    if not connection:
        return

    # Check authorized users for secretary mode
    allowed_users = get_secretary_allowed_users()
    if connection.user_id not in allowed_users:
        logger.warning(
            "Unauthorized user %s attempted business secretary connection (ID: %s). Allowed users: %s",
            connection.user_id,
            connection.id,
            allowed_users,
        )
        # Clean up if a previously allowed connection is now revoked
        if _CONN_MAP_KEY in context.bot_data and connection.id in context.bot_data[_CONN_MAP_KEY]:
            context.bot_data[_CONN_MAP_KEY].pop(connection.id, None)
            _save_conn_map(context.bot_data[_CONN_MAP_KEY])
        else:
            disk_map = _load_conn_map()
            if connection.id in disk_map:
                disk_map.pop(connection.id, None)
                _save_conn_map(disk_map)
        return

    # Initialise the in-memory mapping dict if not present
    if _CONN_MAP_KEY not in context.bot_data:
        context.bot_data[_CONN_MAP_KEY] = _load_conn_map()  # seed from file

    if connection.is_enabled:
        # Map this opaque connection ID to the admin's Telegram user ID
        context.bot_data[_CONN_MAP_KEY][connection.id] = connection.user_id
        logger.info(
            "Bot CONNECTED to secretary account %s (connection ID: %s) | can_reply=%s",
            connection.user_id,
            connection.id,
            getattr(connection, "can_reply", "N/A"),
        )
    else:
        # Remove the mapping when disconnected
        context.bot_data[_CONN_MAP_KEY].pop(connection.id, None)
        logger.info(
            "Bot DISCONNECTED from secretary account %s (connection ID: %s)",
            connection.user_id,
            connection.id,
        )

    # Persist to file so it survives bot restarts
    _save_conn_map(context.bot_data[_CONN_MAP_KEY])
    logger.info("Connection map saved: %s", context.bot_data[_CONN_MAP_KEY])


async def business_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle messages sent to the connected business account."""
    message = update.business_message
    if not message:
        return

    # Check if secretary mode is enabled globally
    if not is_secretary_enabled():
        logger.debug("Secretary mode disabled globally — skipping business message.")
        return

    # Avoid answering our own replies or loops
    if message.from_user and message.from_user.is_bot:
        return

    # ── Resolve which admin owns this connection ─────────────────────────────
    # 1. Try in-memory map (fastest, populated when connection event fires)
    conn_map: dict = context.bot_data.get(_CONN_MAP_KEY, {})
    # 2. Fallback to file-persisted map (survives bot restarts)
    if not conn_map:
        conn_map = _load_conn_map()
        if conn_map:
            context.bot_data[_CONN_MAP_KEY] = conn_map  # restore in-memory cache
            logger.info("Connection map restored from file: %s", conn_map)

    admin_id: int | None = conn_map.get(message.business_connection_id)

    admin_id_str = str(admin_id) if admin_id else "unknown"

    if admin_id is None:
        # Connection not in memory (e.g. bot restarted) — fall back to ADMIN_IDS order
        logger.warning(
            "Unknown business_connection_id %s — connection map: %s. "
            "Falling back to first admin.",
            message.business_connection_id,
            list(conn_map.keys()),
        )
        admin_id = ADMIN_IDS[0] if ADMIN_IDS else None
        admin_id_str = str(admin_id)

    if admin_id is None:
        logger.error("No admin_id available to handle business message.")
        return

    # Enforce active secretary authorization at message-handling time too
    if not is_secretary_authorized(admin_id):
        logger.warning(
            "Ignoring business message for connection %s: user %s is not in SECRETARY_ALLOWED_USERS.",
            message.business_connection_id,
            admin_id,
        )
        return

    if is_user_secretary_paused(admin_id):
        logger.debug("Secretary auto-replies paused by user %s — skipping business message.", admin_id)
        return

    # Skip messages sent by the business account owner (would cause "Messages must not be sent to self")
    if message.from_user and message.from_user.id == admin_id:
        logger.debug("Skipping business message from the account owner (admin_id=%s).", admin_id)
        return

    text = message.text or message.caption or ""
    text_lower = text.lower().strip()
    # is_media = True for stickers, photos without text/caption, etc.
    is_media = not (message.text or message.caption)

    replies = load_replies(admin_id)
    record_time_autoreply_activity(
        chat_id=message.chat_id,
        job_queue=context.job_queue,
        admin_id=admin_id,
        business_connection_id=message.business_connection_id,
    )

    biz_user_id = message.from_user.id if message.from_user else message.chat_id
    first_seen_set = get_first_seen_set("business", biz_user_id, context.user_data)

    # Evaluate 'first' rules before 'match' and 'contains'
    ordered_biz_rules = sorted(
        replies.items(),
        key=lambda item: _MODE_PRIORITY.get(item[1].get("mode", "contains"), 9),
    )

    for keyword, rule in ordered_biz_rules:
        response = rule.get("response", "")
        mode = rule.get("mode", "contains")

        # Time rules monitor inactivity and never match business message content.
        if mode == "time":
            continue

        matched = False

        if mode == "first":
            # Trigger on ANY message type (including stickers) if this rule
            # has not yet fired for this user.
            first_key = (admin_id_str, keyword)
            if first_key not in first_seen_set:
                matched = True
        elif is_media:
            k_lower = keyword.lower()
            if getattr(message, "photo", None) and k_lower in ("photo", "image", "media"):
                matched = True
            elif getattr(message, "document", None) and k_lower in ("document", "doc", "file", "media"):
                matched = True
            elif getattr(message, "video", None) and k_lower in ("video", "media"):
                matched = True
            elif getattr(message, "audio", None) and k_lower in ("audio", "music", "song", "voice", "media"):
                matched = True
            elif getattr(message, "sticker", None) and k_lower == "sticker":
                matched = True
        else:
            k_lower = keyword.lower()
            if mode == "match":
                matched = (text_lower == k_lower)
            else:  # "contains"
                matched = (k_lower in text_lower)
            if not matched:
                if getattr(message, "photo", None) and k_lower in ("photo", "image", "media"):
                    matched = True
                elif getattr(message, "document", None) and k_lower in ("document", "doc", "file", "media"):
                    matched = True
                elif getattr(message, "video", None) and k_lower in ("video", "media"):
                    matched = True
                elif getattr(message, "audio", None) and k_lower in ("audio", "music", "song", "voice", "media"):
                    matched = True

        if matched:
            active_key = (message.chat_id, admin_id_str, keyword)
            if active_key in _ACTIVE_PENDING_REPLIES:
                logger.debug(
                    "Business delayed reply already pending for chat %s keyword %r — skipping duplicate activation.",
                    message.chat_id, keyword
                )
                return

            # Mark 'first' rule immediately upon activation to prevent concurrent duplicate sends
            if mode == "first":
                mark_first_seen("business", biz_user_id, admin_id_str, keyword, context.user_data)

            logger.info(
                "Business auto-reply triggered: mode=%r keyword=%r (admin=%s) for user=%s chat_id=%s connection=%s",
                mode,
                keyword,
                admin_id,
                message.from_user.id if message.from_user else "?",
                message.chat_id,
                message.business_connection_id,
            )
            try:
                # Extract media and resolve caption
                from utils.variables import extract_media_and_caption
                from handlers.autoreply import send_media_or_text, _delayed_reply_callback
                from telegram.constants import ChatAction

                media_info, resolved_caption = extract_media_and_caption(
                    response, admin_id, message.from_user, incoming_message=message
                )

                delay = rule.get("delay", 0)
                if delay > 0 and mode != "time":
                    _ACTIVE_PENDING_REPLIES.add(active_key)
                    import asyncio
                    if delay <= 5:
                        action = ChatAction.TYPING
                        if media_info:
                            atype = media_info.get("type")
                            if atype in ("photo", "image"):
                                action = ChatAction.UPLOAD_PHOTO
                            elif atype in ("document", "file", "doc"):
                                action = ChatAction.UPLOAD_DOCUMENT
                            elif atype == "video":
                                action = ChatAction.UPLOAD_VIDEO
                            elif atype in ("audio", "voice"):
                                action = ChatAction.UPLOAD_VOICE
                        try:
                            await context.bot.send_chat_action(
                                chat_id=message.from_user.id,
                                action=action,
                                business_connection_id=message.business_connection_id,
                            )
                        except Exception:
                            pass
                        await asyncio.sleep(delay)
                        _ACTIVE_PENDING_REPLIES.discard(active_key)
                        await send_media_or_text(
                            bot=context.bot,
                            chat_id=message.from_user.id,
                            text=resolved_caption,
                            media=media_info,
                            business_connection_id=message.business_connection_id,
                        )
                    else:
                        from handlers.autoreply import add_pending_delay
                        delay_id = add_pending_delay(
                            chat_id=message.from_user.id,
                            text=resolved_caption,
                            media=media_info,
                            delay_seconds=delay,
                            reply_to_message_id=None,
                            business_connection_id=message.business_connection_id,
                        )
                        if context.job_queue:
                            context.job_queue.run_once(
                                _delayed_reply_callback,
                                when=delay,
                                chat_id=message.from_user.id,
                                data={
                                    "delay_id": delay_id,
                                    "chat_id": message.from_user.id,
                                    "text": resolved_caption,
                                    "media": media_info,
                                    "business_connection_id": message.business_connection_id,
                                    "active_key": active_key,
                                },
                            )
                        else:
                            async def _bg_biz_delayed(c_id, conn_id, txt, med, sec, d_id, a_key):
                                await asyncio.sleep(sec)
                                _ACTIVE_PENDING_REPLIES.discard(a_key)
                                from handlers.autoreply import remove_pending_delay
                                remove_pending_delay(d_id)
                                await send_media_or_text(
                                    bot=context.bot,
                                    chat_id=c_id,
                                    text=txt,
                                    media=med,
                                    business_connection_id=conn_id,
                                )
                            asyncio.create_task(_bg_biz_delayed(
                                message.from_user.id,
                                message.business_connection_id,
                                resolved_caption,
                                media_info,
                                delay,
                                delay_id,
                                active_key,
                            ))
                else:
                    await send_media_or_text(
                        bot=context.bot,
                        chat_id=message.from_user.id,
                        text=resolved_caption,
                        media=media_info,
                        business_connection_id=message.business_connection_id,
                    )
                logger.info("Business reply sent successfully.")
            except Exception as e:
                err_str = str(e)
                if any(k in err_str for k in ("Business_peer_invalid", "bot was blocked", "not found", "to self", "Forbidden")):
                    logger.warning(
                        "Business reply skipped (chat_id=%s, conn=%s): %s",
                        message.from_user.id if message.from_user else "?",
                        message.business_connection_id,
                        e,
                    )
                else:
                    logger.error(
                        "Failed to send business reply (chat_id=%s, conn=%s): %s",
                        message.from_user.id if message.from_user else "?",
                        message.business_connection_id,
                        e,
                    )
            return

    # No keyword matched — ignore silently in secretary mode
    logger.debug("Ignored business message without matching keywords: %s", text)


async def secretary_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/secretary [toggle|pause|add <id>|del <id>] — Manage secretary / business mode."""
    user = update.effective_user
    if not user or not is_secretary_authorized(user.id):
        await update.effective_message.reply_text("⛔ Not authorized.")
        return

    is_admin = user.id in ADMIN_IDS
    args = context.args or []
    sub = args[0].lower() if args else ""

    if sub in ("pause", "pausa", "resume", "riprendi"):
        new_paused = toggle_user_secretary_paused(user.id)
        state_label = "paused ⏸️" if new_paused else "active ▶️"
        await update.effective_message.reply_html(f"✅ Your personal secretary is now <b>{state_label}</b>.")
        return

    if sub == "toggle":
        if not is_admin:
            # Non-admin secretary users toggle their personal pause state
            new_paused = toggle_user_secretary_paused(user.id)
            state_label = "paused ⏸️" if new_paused else "active ▶️"
            await update.effective_message.reply_html(f"✅ Your personal secretary is now <b>{state_label}</b>.")
            return
        curr = is_secretary_enabled()
        new_val = "false" if curr else "true"
        set_config("SECRETARY_ENABLED", new_val)
        status_txt = "enabled 🟢" if new_val == "true" else "disabled 🔴"
        await update.effective_message.reply_html(
            f"✅ Global secretary mode <b>{status_txt}</b> and saved to <code>.env</code>!"
        )
        return

    elif sub in ("add", "aggiungi") and len(args) > 1:
        if not is_admin:
            await update.effective_message.reply_text("⛔ Only administrators can add users to the secretary list.")
            return
        target_raw = args[1].strip()
        if not target_raw.isdigit():
            await update.effective_message.reply_text("❌ Invalid user ID. Usage: /secretary add <user_id>")
            return
        target_id = int(target_raw)
        explicit = get_explicit_secretary_users()
        explicit.add(target_id)
        serialized = ",".join(str(uid) for uid in sorted(explicit))
        set_config("SECRETARY_ALLOWED_USERS", serialized)
        try:
            from utils.menus import sync_bot_commands
            await sync_bot_commands(context.bot)
        except Exception as e:
            logger.debug("sync_bot_commands after add failed: %s", e)
        await update.effective_message.reply_html(
            f"✅ User <code>{target_id}</code> added to the secretary allowed list!\n"
            f"<b>Configured list (.env):</b> <code>{serialized or '(admins only)'}</code>"
        )
        return

    elif sub in ("del", "remove", "rimuovi") and len(args) > 1:
        if not is_admin:
            await update.effective_message.reply_text("⛔ Only administrators can remove users from the secretary list.")
            return
        target_raw = args[1].strip()
        if not target_raw.isdigit():
            await update.effective_message.reply_text("❌ Invalid user ID. Usage: /secretary del <user_id>")
            return
        target_id = int(target_raw)
        if target_id in ADMIN_IDS:
            await update.effective_message.reply_html(
                f"ℹ️ User <code>{target_id}</code> is in <code>ADMIN_IDS</code> and is always authorized."
            )
            return
        explicit = get_explicit_secretary_users()
        if target_id in explicit:
            explicit.discard(target_id)
            serialized = ",".join(str(uid) for uid in sorted(explicit))
            set_config("SECRETARY_ALLOWED_USERS", serialized)

            # Revoke any active business connections belonging to target_id
            conn_map = context.bot_data.get(_CONN_MAP_KEY)
            if conn_map is None:
                conn_map = _load_conn_map()
            removed_conns = [cid for cid, owner_id in list(conn_map.items()) if owner_id == target_id]
            for cid in removed_conns:
                conn_map.pop(cid, None)
            context.bot_data[_CONN_MAP_KEY] = conn_map
            _save_conn_map(conn_map)

            try:
                from utils.menus import sync_bot_commands
                await sync_bot_commands(context.bot, removed_user_ids={target_id})
            except Exception as e:
                logger.debug("sync_bot_commands after del failed: %s", e)

            await update.effective_message.reply_html(
                f"🗑️ User <code>{target_id}</code> removed from the secretary allowed list.\n"
                f"<b>Configured list (.env):</b> <code>{serialized or '(admins only)'}</code>"
            )
        else:
            await update.effective_message.reply_text(f"❌ User {target_id} is not in the list.")
        return

    # Default: Show Secretary Panel & Status (scoped by role)
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    enabled = is_secretary_enabled()
    paused = is_user_secretary_paused(user.id)
    status_emoji = "🟢 Enabled" if enabled else "🔴 Disabled"
    personal_emoji = "⏸️ Paused" if paused else "▶️ Active"
    conn_map = _load_conn_map()

    if is_admin:
        allowed_users = get_secretary_allowed_users()
        allowed_str = ", ".join(f"<code>{uid}</code>" for uid in sorted(allowed_users)) if allowed_users else "<i>(none)</i>"
        conn_lines = [
            f"  • User: <code>{a_id}</code> | Connection: <code>{c_id[:16]}...</code>"
            for c_id, a_id in conn_map.items()
        ] or ["  <i>(no active business connections)</i>"]
        msg = (
            "💼 <b>Secretary Mode Management (Admin):</b>\n\n"
            f"<b>Global status:</b> {status_emoji} | <b>Your status:</b> {personal_emoji}\n\n"
            f"<b>👥 Authorized Users/Admins:</b>\n{allowed_str}\n\n"
            f"<b>🔗 Active Connections:</b>\n" + "\n".join(conn_lines) + "\n\n"
            "<b>Available commands:</b>\n"
            "• <code>/secretary toggle</code> — Enable/disable globally\n"
            "• <code>/secretary pause</code> — Pause/resume your account\n"
            "• <code>/secretary add &lt;user_id&gt;</code> — Authorize a Telegram account\n"
            "• <code>/secretary del &lt;user_id&gt;</code> — Remove an authorized account"
        )
    else:
        user_conns = [cid for cid, a_id in conn_map.items() if a_id == user.id]
        conn_text = (
            "\n".join(f"  • Active connection: <code>{cid[:16]}...</code>" for cid in user_conns)
            if user_conns
            else "  <i>(no active connection — link the bot in Telegram Business settings)</i>"
        )
        replies_count = len(load_replies(user.id))
        msg = (
            "💼 <b>Secretary Panel (Authorized User):</b>\n\n"
            f"<b>System status:</b> {status_emoji}\n"
            f"<b>Your status:</b> {personal_emoji}\n"
            f"<b>Configured rules:</b> <code>{replies_count}</code>\n\n"
            f"<b>🔗 Your Business Connection:</b>\n{conn_text}\n\n"
            "<b>Available commands:</b>\n"
            "• <code>/secretary pause</code> — Pause or resume your secretary\n"
            "• <code>/setreply</code> / <code>/listreplies</code> — Manage auto-replies\n"
            "• <code>/setvar</code> / <code>/listvar</code> — Manage variables and media"
        )

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📋 Auto-Replies", callback_data="menu_action_listreplies"),
            InlineKeyboardButton("📦 Variables", callback_data="menu_action_listvar"),
        ],
        [
            InlineKeyboardButton(
                "▶️ Resume" if paused else "⏸️ Personal Pause",
                callback_data="menu_action_sec_pause",
            ),
            InlineKeyboardButton("🎛️ Contextual Menu", callback_data="menu_section_main"),
        ],
    ])
    await update.effective_message.reply_html(msg, reply_markup=kb)
