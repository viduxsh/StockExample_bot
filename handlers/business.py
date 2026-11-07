import json
import os
import time
from telegram import Update
from telegram.ext import ContextTypes
from config import ADMIN_IDS
from utils.logger import get_logger
from handlers.autoreply import load_replies, _ACTIVE_PENDING_REPLIES

logger = get_logger(__name__)

DATA_DIR = "data"
# Key used in bot_data to persist the connection_id → admin_id mapping (in-memory)
_CONN_MAP_KEY = "business_connections"
# Backup file for conn_map — survives bot restarts reliably
_CONN_FILE = os.path.join(DATA_DIR, "business_connections.json")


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

    # Skip messages sent by the business account owner (would cause "Messages must not be sent to self")
    if message.from_user and message.from_user.id == admin_id:
        logger.debug("Skipping business message from the account owner (admin_id=%s).", admin_id)
        return

    text = message.text or message.caption or ""
    text_lower = text.lower().strip()
    # is_media = True for stickers, photos without text/caption, etc.
    is_media = not (message.text or message.caption)

    # Save any incoming user photos/documents to data/<user_id>/
    if message.from_user:
        u_id = message.from_user.id
        if getattr(message, "photo", None):
            try:
                from utils.variables import save_user_media
                photo = message.photo[-1]
                await save_user_media(context.bot, u_id, photo.file_id, "photo")
            except Exception as e:
                logger.error("Failed to save incoming business photo: %s", e)
        elif getattr(message, "document", None):
            try:
                from utils.variables import save_user_media
                doc = message.document
                await save_user_media(context.bot, u_id, doc.file_id, "document", file_name=doc.file_name)
            except Exception as e:
                logger.error("Failed to save incoming business document: %s", e)

    replies = load_replies(admin_id)

    # -- 24h inactivity timeout for "first" rule --
    now = time.time()
    last_interaction = context.user_data.get("last_business_interaction_time", 0)
    if now - last_interaction > 86400:  # 24 hours
        context.user_data["business_first_reply_seen"] = set()
    context.user_data["last_business_interaction_time"] = now

    # Separate key for business first-seen to avoid mixing with normal bot chats.
    # Key = (admin_id_str, keyword) so each "first" rule is tracked independently.
    first_seen_set: set = context.user_data.setdefault("business_first_reply_seen", set())

    for keyword, rule in replies.items():
        response = rule.get("response", "")
        mode = rule.get("mode", "contains")

        # Periodic 'time' rules are scheduled by JobQueue and must NOT trigger on incoming business chat messages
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
                first_seen_set.add((admin_id_str, keyword))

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
