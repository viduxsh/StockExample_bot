import asyncio
import html
import json
import os
import time
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes, Application
from config import ADMIN_IDS
from utils.logger import get_logger
from utils.variables import (
    resolve_variables,
    get_vars,
    set_var,
    delete_var,
    get_message_media,
    parse_media_value,
    extract_media_and_caption,
    save_user_media,
    save_url_media,
)
from utils.time_parser import parse_time_formula, format_time_formula

logger = get_logger(__name__)

DATA_DIR = "data"
REPLIES_FILE = os.path.join(DATA_DIR, "autoreplies.json")
DELAYS_FILE = os.path.join(DATA_DIR, "pending_delays.json")

# Valid reply modes (exact was renamed to match; time is for periodic timed messages)
MODES = ("contains", "match", "first", "time")
# Alias mapping
_ALIAS = {"exact": "match", "timed": "time", "tempo": "time"}

# In-memory tracking of active pending reply deliveries to prevent duplicate spam triggers
# Key: (chat_id, admin_id_str, keyword)
_ACTIVE_PENDING_REPLIES: set = set()


# ---------------------------------------------------------------------------
# Persistence helpers — pending delayed replies (survives bot restarts)
# ---------------------------------------------------------------------------

def _load_pending_delays() -> dict:
    try:
        with open(DELAYS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_pending_delays(data: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    temp_file = DELAYS_FILE + ".tmp"
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(temp_file, DELAYS_FILE)


def add_pending_delay(
    chat_id: int,
    text: str,
    media: dict | None,
    delay_seconds: int,
    reply_to_message_id: int | None = None,
    business_connection_id: str | None = None,
) -> str:
    """Register a pending delayed reply to disk so it survives restarts."""
    import uuid
    delay_id = str(uuid.uuid4())
    data = _load_pending_delays()
    data[delay_id] = {
        "target_time": time.time() + delay_seconds,
        "chat_id": chat_id,
        "text": text,
        "media": media,
        "reply_to_message_id": reply_to_message_id,
        "business_connection_id": business_connection_id,
    }
    _save_pending_delays(data)
    logger.debug("Registered pending delay %s for chat %s (due in %ds)", delay_id, chat_id, delay_seconds)
    return delay_id


def remove_pending_delay(delay_id: str) -> None:
    """Remove a pending delay from disk after it has been executed."""
    data = _load_pending_delays()
    if delay_id in data:
        del data[delay_id]
        _save_pending_delays(data)
        logger.debug("Removed executed pending delay %s", delay_id)



# ---------------------------------------------------------------------------
# Persistence helpers — autoreplies
# ---------------------------------------------------------------------------

def _load_all() -> dict:
    """Load the autoreplies file into the internal format:
        { "admin_id": { "keyword": {"response": "...", "mode": "..."} } }

    Auto-migrates from previous JSON structures on disk.
    """
    try:
        with open(REPLIES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    needs_save = False
    internal_data = {}

    # Auto-migration: very old flat format {keyword: "reply_str"}
    if data and any(isinstance(v, str) for v in data.values()):
        logger.warning("Old flat autoreplies.json detected — migrating to per-admin format.")
        first_admin = str(ADMIN_IDS[0]) if ADMIN_IDS else "unknown"
        migrated_rules = {k: {"response": v, "mode": "contains"} for k, v in data.items()}
        internal_data = {first_admin: migrated_rules}
        _save_all(internal_data)
        return internal_data

    # Parse JSON which could be Format 2, Format 3, or Format 4 (newest)
    for admin_id_str, rules_or_modes in data.items():
        internal_data[admin_id_str] = {}
        for key, value in rules_or_modes.items():
            if isinstance(value, str):
                # Format 2: {admin: {keyword: "reply"}}
                internal_data[admin_id_str][key] = {"response": value, "mode": "contains"}
                needs_save = True
            elif isinstance(value, dict):
                if "response" in value and "mode" in value:
                    # Format 3: {admin: {keyword: {"response": "...", "mode": "..."}}}
                    mode = _ALIAS.get(value["mode"], value["mode"])
                    rule_entry = {"response": value["response"], "mode": mode}
                    for extra_field in ("interval", "interval_str", "targets", "delay", "delay_str"):
                        if extra_field in value:
                            rule_entry[extra_field] = value[extra_field]
                    internal_data[admin_id_str][key] = rule_entry
                    needs_save = True
                elif key in MODES or key in _ALIAS:
                    # Format 4 (New): {admin: {mode: {keyword: "response" or {dict}}}}
                    mode = _ALIAS.get(key, key)
                    for keyword, item in value.items():
                        if isinstance(item, dict):
                            rule_entry = {
                                "response": item.get("response", ""),
                                "mode": mode,
                            }
                            for field in ("interval", "interval_str", "targets", "delay", "delay_str"):
                                if field in item:
                                    rule_entry[field] = item[field]
                            if mode == "time" and "interval" not in rule_entry:
                                rule_entry["interval"] = 86400
                                rule_entry["interval_str"] = "1d"
                                rule_entry["targets"] = []
                            internal_data[admin_id_str][keyword] = rule_entry
                        else:
                            internal_data[admin_id_str][keyword] = {"response": item, "mode": mode}

    if needs_save:
        _save_all(internal_data)

    return internal_data


def _save_all(internal_data: dict) -> None:
    """Persist the autoreplies dict to disk in the grouped format:
       { "admin_id": { "mode": { "keyword": "response" or {dict} } } }
    """
    os.makedirs(DATA_DIR, exist_ok=True)

    out_data = {}
    for admin_id_str, rules in internal_data.items():
        out_data[admin_id_str] = {"contains": {}, "match": {}, "first": {}, "time": {}}
        for keyword, rule in rules.items():
            mode = rule.get("mode", "contains")
            # Normalise legacy aliases to canonical mode
            mode = _ALIAS.get(mode, mode)
            response = rule.get("response", "")
            if mode not in out_data[admin_id_str]:
                out_data[admin_id_str][mode] = {}
            if mode == "time":
                time_entry = {
                    "response": response,
                    "interval": rule.get("interval", 86400),
                    "interval_str": rule.get("interval_str", "1d"),
                    "targets": rule.get("targets", [])
                }
                if rule.get("delay"):
                    time_entry["delay"] = rule["delay"]
                    time_entry["delay_str"] = rule.get("delay_str", "")
                out_data[admin_id_str][mode][keyword] = time_entry
            else:
                if rule.get("delay"):
                    out_data[admin_id_str][mode][keyword] = {
                        "response": response,
                        "delay": rule["delay"],
                        "delay_str": rule.get("delay_str", "")
                    }
                else:
                    out_data[admin_id_str][mode][keyword] = response

        # Remove empty modes for a cleaner JSON file
        for mode in list(out_data[admin_id_str].keys()):
            if not out_data[admin_id_str][mode]:
                del out_data[admin_id_str][mode]

    with open(REPLIES_FILE, "w", encoding="utf-8") as f:
        json.dump(out_data, f, ensure_ascii=False, indent=2)


def load_replies(admin_id: int) -> dict:
    """Return the keyword->rule map for a specific admin."""
    return _load_all().get(str(admin_id), {})


def save_replies(admin_id: int, replies: dict) -> None:
    """Save the keyword->rule map for a specific admin."""
    data = _load_all()
    data[str(admin_id)] = replies
    _save_all(data)


# ---------------------------------------------------------------------------
# Helper: Known Users for Broadcast
# ---------------------------------------------------------------------------

def get_known_user_ids() -> set[int]:
    """Extract all unique user IDs who have interacted with the bot."""
    user_ids = set(ADMIN_IDS)
    log_file = os.path.join(DATA_DIR, "operations_log.jsonl")
    if os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        user_obj = entry.get("user", {})
                        uid = user_obj.get("id")
                        if uid and not user_obj.get("is_bot", False):
                            user_ids.add(int(uid))
                    except Exception:
                        pass
        except Exception as e:
            logger.error("Error reading operations_log for user IDs: %s", e)
    return user_ids


# ---------------------------------------------------------------------------
# Job Queue Scheduling for Time Mode
# ---------------------------------------------------------------------------

def get_time_job_name(admin_id: int | str, keyword: str) -> str:
    """Generate unique job name for a timed autoreply rule."""
    return f"autoreply_time_{admin_id}_{keyword}"


def cancel_scheduled_time_job(job_queue, admin_id: int | str, keyword: str) -> None:
    """Remove existing scheduled jobs for this rule from job_queue."""
    if not job_queue:
        return
    job_name = get_time_job_name(admin_id, keyword)
    jobs = job_queue.get_jobs_by_name(job_name)
    for job in jobs:
        job.schedule_removal()
    logger.info("Cancelled scheduled time job: %s", job_name)


async def _scheduled_time_message_callback(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback triggered periodically by JobQueue for timed autoreply messages."""
    job = context.job
    if not job or not job.data:
        return
    data = job.data
    admin_id = data.get("admin_id", 0)
    keyword = data.get("keyword", "")
    response_template = data.get("response", "")
    targets = data.get("targets", [])

    send_targets = set()
    if "all" in targets or keyword.lower() in ("all", "broadcast", "tutti"):
        send_targets.update(get_known_user_ids())
    else:
        for t in targets:
            if isinstance(t, int) or (isinstance(t, str) and (t.isdigit() or t.startswith("-"))):
                try:
                    send_targets.add(int(t))
                except ValueError:
                    pass

    if not send_targets and admin_id:
        send_targets.add(int(admin_id))

    logger.info("Running scheduled time job for keyword %r with %d target(s)", keyword, len(send_targets))
    for chat_id in send_targets:
        try:
            media_info, resolved_caption = extract_media_and_caption(
                response_template, admin_id, None, None
            )
            await send_media_or_text(
                bot=context.bot,
                chat_id=chat_id,
                text=resolved_caption,
                media=media_info,
            )
            logger.info("Sent scheduled time message %r to %s", keyword, chat_id)
        except Exception as e:
            logger.error("Failed to send scheduled message %r to %s: %s", keyword, chat_id, e)


async def send_media_or_text(
    bot,
    chat_id: int | str,
    text: str,
    media: dict | None = None,
    reply_to_message_id: int | None = None,
    business_connection_id: str | None = None,
    parse_mode: str | None = None,
) -> None:
    """Send a message with media and caption if media is provided, or plain text if not.

    Supports photo, document, video, audio, voice, animation, and sticker.
    Supports local files (opened safely), URLs, and Telegram file_ids.
    Gracefully falls back to text if media sending fails.
    """
    if not media or not media.get("source"):
        kwargs = {"chat_id": chat_id, "text": text or ""}
        if reply_to_message_id:
            kwargs["reply_to_message_id"] = reply_to_message_id
        if business_connection_id:
            kwargs["business_connection_id"] = business_connection_id
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        await bot.send_message(**kwargs)
        return

    m_type = media.get("type", "photo")
    source = media.get("source")

    is_local_file = isinstance(source, str) and os.path.isfile(source)
    file_handle = open(source, "rb") if is_local_file else None
    payload = file_handle if file_handle is not None else source

    caption_kwargs = {}
    if text:
        caption_kwargs["caption"] = text
    if reply_to_message_id:
        caption_kwargs["reply_to_message_id"] = reply_to_message_id
    if business_connection_id:
        caption_kwargs["business_connection_id"] = business_connection_id
    if parse_mode:
        caption_kwargs["parse_mode"] = parse_mode

    try:
        if m_type in ("photo", "image"):
            await bot.send_photo(chat_id=chat_id, photo=payload, **caption_kwargs)
        elif m_type in ("document", "file", "doc"):
            await bot.send_document(chat_id=chat_id, document=payload, **caption_kwargs)
        elif m_type == "video":
            await bot.send_video(chat_id=chat_id, video=payload, **caption_kwargs)
        elif m_type == "audio":
            await bot.send_audio(chat_id=chat_id, audio=payload, **caption_kwargs)
        elif m_type == "voice":
            await bot.send_voice(chat_id=chat_id, voice=payload, **caption_kwargs)
        elif m_type in ("animation", "gif"):
            await bot.send_animation(chat_id=chat_id, animation=payload, **caption_kwargs)
        elif m_type == "sticker":
            stk_kwargs = {"chat_id": chat_id, "sticker": payload}
            if reply_to_message_id:
                stk_kwargs["reply_to_message_id"] = reply_to_message_id
            if business_connection_id:
                stk_kwargs["business_connection_id"] = business_connection_id
            await bot.send_sticker(**stk_kwargs)
            if text:
                await bot.send_message(chat_id=chat_id, text=text, business_connection_id=business_connection_id)
        else:
            await bot.send_photo(chat_id=chat_id, photo=payload, **caption_kwargs)
        logger.info("Sent %s media reply to chat %s (caption length=%d)", m_type, chat_id, len(text or ""))
    except Exception as e:
        logger.error("Failed to send %s media reply to %s: %s. Falling back to text.", m_type, chat_id, e)
        if text:
            fb_kwargs = {"chat_id": chat_id, "text": text}
            if reply_to_message_id:
                fb_kwargs["reply_to_message_id"] = reply_to_message_id
            if business_connection_id:
                fb_kwargs["business_connection_id"] = business_connection_id
            await bot.send_message(**fb_kwargs)
    finally:
        if file_handle:
            try:
                file_handle.close()
            except Exception:
                pass


async def _delayed_reply_callback(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback triggered by JobQueue to deliver a delayed autoreply message."""
    job = context.job
    if not job or not job.data:
        return
    data = job.data
    delay_id = data.get("delay_id")
    if delay_id:
        remove_pending_delay(delay_id)

    active_key = data.get("active_key")
    if active_key:
        _ACTIVE_PENDING_REPLIES.discard(active_key)

    chat_id = data.get("chat_id")
    text = data.get("text")
    media = data.get("media")
    reply_to_message_id = data.get("reply_to_message_id")
    business_connection_id = data.get("business_connection_id")

    try:
        await send_media_or_text(
            bot=context.bot,
            chat_id=chat_id,
            text=text,
            media=media,
            reply_to_message_id=reply_to_message_id,
            business_connection_id=business_connection_id,
        )
        logger.info("Sent delayed autoreply to chat %s", chat_id)
    except Exception as e:
        logger.error("Failed to send delayed reply to chat %s: %s", chat_id, e)


def has_matching_rule(update: Update, context: ContextTypes.DEFAULT_TYPE = None) -> bool:
    """Check if incoming message matches any autoreply rule without side-effects."""
    if not update or not update.message:
        return False
    msg = update.message
    text = msg.text or msg.caption or ""
    text_lower = text.lower().strip()
    is_media = not (msg.text or msg.caption)
    all_data = _load_all()

    first_seen = set()
    if context and hasattr(context, "user_data") and context.user_data:
        first_seen = context.user_data.get("first_reply_seen", set())

    for admin_id_str, rules in all_data.items():
        for keyword, rule in rules.items():
            mode = rule.get("mode", "contains")
            if mode == "time":
                continue
            k_lower = keyword.lower()
            if mode == "first":
                if (admin_id_str, keyword) not in first_seen:
                    return True
            elif is_media:
                if msg.photo and k_lower in ("photo", "foto", "image", "immagine", "media"):
                    return True
                if msg.document and k_lower in ("document", "documento", "doc", "file", "media"):
                    return True
                if msg.video and k_lower in ("video", "filmato", "media"):
                    return True
                if msg.audio and k_lower in ("audio", "musica", "canzone", "voce", "voice", "media"):
                    return True
                if msg.sticker and k_lower in ("sticker", "adesivo"):
                    return True
            else:
                if mode == "match" and text_lower == k_lower:
                    return True
                elif mode == "contains" and k_lower in text_lower:
                    return True
                if msg.photo and k_lower in ("photo", "foto", "image", "immagine", "media"):
                    return True
                if msg.document and k_lower in ("document", "documento", "doc", "file", "media"):
                    return True
                if msg.video and k_lower in ("video", "filmato", "media"):
                    return True
                if msg.audio and k_lower in ("audio", "musica", "canzone", "voce", "voice", "media"):
                    return True
    return False


def schedule_time_autoreply(
    job_queue,
    admin_id: int | str,
    keyword: str,
    response: str,
    interval_seconds: int,
    targets: list,
    first_delay: int | None = None
) -> None:
    """Schedule a recurring timed message job in python-telegram-bot job_queue."""
    if not job_queue:
        logger.warning("No job_queue available to schedule time autoreply for %r", keyword)
        return

    cancel_scheduled_time_job(job_queue, admin_id, keyword)

    job_name = get_time_job_name(admin_id, keyword)
    job_data = {
        "admin_id": int(admin_id) if str(admin_id).isdigit() else 0,
        "keyword": keyword,
        "response": response,
        "targets": list(targets or []),
    }
    delay = first_delay if first_delay is not None else interval_seconds

    job_queue.run_repeating(
        callback=_scheduled_time_message_callback,
        interval=interval_seconds,
        first=delay,
        name=job_name,
        data=job_data,
    )
    logger.info(
        "Scheduled repeating time job %s every %ds (delay=%ds)",
        job_name, interval_seconds, delay
    )


def init_scheduled_autoreplies(application: Application) -> None:
    """Reload and schedule all 'time' mode autoreply jobs into job_queue on bot startup."""
    if not application.job_queue:
        logger.warning("Job queue not available on application; cannot start scheduled autoreplies.")
        return

    all_data = _load_all()
    count = 0
    for admin_id_str, rules in all_data.items():
        for keyword, rule in rules.items():
            if rule.get("mode") == "time":
                interval = rule.get("interval", 86400)
                targets = rule.get("targets", [])
                response = rule.get("response", "")
                delay = rule.get("delay")
                schedule_time_autoreply(
                    job_queue=application.job_queue,
                    admin_id=admin_id_str,
                    keyword=keyword,
                    response=response,
                    interval_seconds=interval,
                    targets=targets,
                    first_delay=delay,
                )
                count += 1
    logger.info("Initialized %d scheduled time autoreply job(s).", count)


def init_pending_delayed_replies(application: Application) -> None:
    """Reload and schedule all pending delayed messages into JobQueue on bot startup."""
    if not application.job_queue:
        logger.warning("Job queue not available; cannot restore pending delays.")
        return

    data = _load_pending_delays()
    if not data:
        return

    now = time.time()
    count = 0
    for delay_id, item in list(data.items()):
        target_time = item.get("target_time", now)
        remaining = max(1, int(target_time - now))
        application.job_queue.run_once(
            _delayed_reply_callback,
            when=remaining,
            chat_id=item.get("chat_id"),
            data={
                "delay_id": delay_id,
                "chat_id": item.get("chat_id"),
                "text": item.get("text"),
                "media": item.get("media"),
                "reply_to_message_id": item.get("reply_to_message_id"),
                "business_connection_id": item.get("business_connection_id"),
            },
            name=f"pending_delay_{delay_id}",
        )
        count += 1
    logger.info("Restored %d pending delayed reply job(s) from persistence.", count)



# ---------------------------------------------------------------------------
# Auto-reply message handler (normal chat messages)
# ---------------------------------------------------------------------------

async def handle_autoreply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check if the incoming text matches any rule and reply accordingly.

    Modes:
      - "first"    -> reply only to the very first message ever from this user (works on text and media)
      - "match"    -> reply only if the message matches the keyword exactly (requires text)
      - "contains" -> reply if the keyword is found anywhere in the message (default, requires text)

    Responses support $variable placeholders:
      Built-in: $first_name, $last_name, $username, $full_name, $id, $language
      Custom:   any variable set by the admin via /setvar
      Missing fields resolve to empty string (no errors).
    """
    if not update.message:
        return

    # Text can be empty for media/stickers.
    text = update.message.text or update.message.caption or ""
    text_lower = text.lower().strip()
    user = update.effective_user
    user_id = user.id

    # is_media = True for stickers, photos without caption, etc. (no usable text)
    is_media = not (update.message.text or update.message.caption)

    # Save incoming user photo/document in data/<user_id>/
    if update.message.photo:
        try:
            photo = update.message.photo[-1]
            await save_user_media(context.bot, user_id, photo.file_id, "photo")
        except Exception as e:
            logger.error("Failed to save incoming user photo: %s", e)
    elif update.message.document:
        try:
            doc = update.message.document
            await save_user_media(context.bot, user_id, doc.file_id, "document", file_name=doc.file_name)
        except Exception as e:
            logger.error("Failed to save incoming user document: %s", e)

    all_data = _load_all()

    # -- 24h inactivity timeout for "first" rule --
    now = time.time()
    last_interaction = context.user_data.get("last_interaction_time", 0)
    if now - last_interaction > 86400:  # 24 hours
        context.user_data["first_reply_seen"] = set()
    context.user_data["last_interaction_time"] = now

    first_seen_set: set = context.user_data.setdefault("first_reply_seen", set())
    rule_matched = False

    for admin_id_str, rules in all_data.items():
        try:
            admin_id_int = int(admin_id_str)
        except ValueError:
            admin_id_int = 0

        for keyword, rule in rules.items():
            response = rule.get("response", "")
            mode = rule.get("mode", "contains")

            # Periodic 'time' rules are scheduled by JobQueue and must NOT trigger on incoming text messages
            if mode == "time":
                continue

            matched = False

            if mode == "first":
                # Trigger on ANY message (including stickers) if this specific rule
                # has not fired yet for this user. Key = (admin_id, keyword) so that
                # multiple "first" rules per admin are each tracked independently.
                first_key = (admin_id_str, keyword)
                if first_key not in first_seen_set:
                    matched = True
            elif is_media:
                # Trigger on media keywords if incoming message has media
                k_lower = keyword.lower()
                if update.message.photo and k_lower in ("photo", "foto", "image", "immagine", "media"):
                    matched = True
                elif update.message.document and k_lower in ("document", "documento", "doc", "file", "media"):
                    matched = True
                elif update.message.video and k_lower in ("video", "filmato", "media"):
                    matched = True
                elif update.message.audio and k_lower in ("audio", "musica", "canzone", "voce", "voice", "media"):
                    matched = True
                elif update.message.sticker and k_lower in ("sticker", "adesivo"):
                    matched = True
            else:  # Text message or media with caption
                k_lower = keyword.lower()
                if mode == "match":
                    matched = (text_lower == k_lower)
                else:  # "contains"
                    matched = (k_lower in text_lower)
                # Also allow matching by media type even with caption
                if not matched:
                    if update.message.photo and k_lower in ("photo", "foto", "image", "immagine", "media"):
                        matched = True
                    elif update.message.document and k_lower in ("document", "documento", "doc", "file", "media"):
                        matched = True
                    elif update.message.video and k_lower in ("video", "filmato", "media"):
                        matched = True
                    elif update.message.audio and k_lower in ("audio", "musica", "canzone", "voce", "voice", "media"):
                        matched = True

            if matched:
                logger.info(
                    "Auto-reply triggered: mode=%r keyword=%r (admin=%s) for user=%s",
                    mode, keyword, admin_id_str, user_id,
                )
                active_key = (update.effective_chat.id, admin_id_str, keyword)
                if active_key in _ACTIVE_PENDING_REPLIES:
                    logger.debug(
                        "Delayed reply already pending for chat %s keyword %r — skipping duplicate activation.",
                        update.effective_chat.id, keyword
                    )
                    rule_matched = True
                    break

                # Mark 'first' rule immediately upon activation to prevent concurrent duplicate sends
                if mode == "first":
                    first_seen_set.add((admin_id_str, keyword))

                # Extract media and resolve caption variables
                media_info, resolved_caption = extract_media_and_caption(
                    response, admin_id_int, user, incoming_message=update.message
                )

                delay = rule.get("delay", 0)
                if delay > 0:
                    _ACTIVE_PENDING_REPLIES.add(active_key)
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
                            await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=action)
                        except Exception:
                            pass
                        await asyncio.sleep(delay)
                        _ACTIVE_PENDING_REPLIES.discard(active_key)
                        await send_media_or_text(
                            bot=context.bot,
                            chat_id=update.effective_chat.id,
                            text=resolved_caption,
                            media=media_info,
                            reply_to_message_id=update.message.message_id,
                        )
                    else:
                        delay_id = add_pending_delay(
                            chat_id=update.effective_chat.id,
                            text=resolved_caption,
                            media=media_info,
                            delay_seconds=delay,
                            reply_to_message_id=update.message.message_id,
                        )
                        if context.job_queue:
                            context.job_queue.run_once(
                                _delayed_reply_callback,
                                when=delay,
                                chat_id=update.effective_chat.id,
                                data={
                                    "delay_id": delay_id,
                                    "chat_id": update.effective_chat.id,
                                    "text": resolved_caption,
                                    "media": media_info,
                                    "reply_to_message_id": update.message.message_id,
                                    "active_key": active_key,
                                },
                            )
                        else:
                            async def _bg_delayed(c_id, m_id, txt, med, sec, d_id, a_key):
                                await asyncio.sleep(sec)
                                _ACTIVE_PENDING_REPLIES.discard(a_key)
                                remove_pending_delay(d_id)
                                await send_media_or_text(
                                    bot=context.bot,
                                    chat_id=c_id,
                                    text=txt,
                                    media=med,
                                    reply_to_message_id=m_id,
                                )
                            asyncio.create_task(_bg_delayed(
                                update.effective_chat.id,
                                update.message.message_id,
                                resolved_caption,
                                media_info,
                                delay,
                                delay_id,
                                active_key,
                            ))
                else:
                    await send_media_or_text(
                        bot=context.bot,
                        chat_id=update.effective_chat.id,
                        text=resolved_caption,
                        media=media_info,
                        reply_to_message_id=update.message.message_id,
                    )

                rule_matched = True
                break

        if rule_matched:
            break

    if not rule_matched and not is_media:
        # Fallback to echoing if it is a text message and no rule matched
        await update.message.reply_text(f"You said: {text}")


# ---------------------------------------------------------------------------
# Admin commands — auto-replies
# ---------------------------------------------------------------------------

async def setreply_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/setreply <keyword> # <response> [# <mode>] [# <delay>] — add or update an auto-reply rule.

    Modes:
      • contains       — reply if keyword is in message (default)
      • match          — reply only on exact match
      • first          — reply only to the user's first message ever
      • time:<duration> — send periodic message at a set interval (formula: d, h, m, s)
                         e.g. time:1d, time:12h, time:30m, time:10s, time:1d, 2h

    Delay (optional):
      Formula using d, h, m, s (e.g. 3s, 5s, 10s, 1m, delay:5s).
      The bot will wait this duration before sending the reply.

    Responses may contain $variables:
      Built-in: $user, $first_name, $last_name, $username, $full_name, $id, $language
      Media:    $media (media sent by the user), $photo, $file, or media variables set with /setvar.
                The remaining text is sent as the media caption.
      Custom:   anything set via /setvar
    """
    admin_id = update.effective_user.id
    if admin_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Not authorized.")
        return

    full_args = " ".join(context.args)
    if "#" not in full_args:
        await update.message.reply_text(
            "Usage: /setreply <keyword> # <response> [# <mode>] [# <delay>]\n\n"
            "*Modes:*\n"
            "  • `contains` — reply if the keyword is contained in the message _(default)_\n"
            "  • `match`    — reply only on an exact match\n"
            "  • `first`    — reply only to the user's first message\n"
            "  • `time:<duration>` or `time # <interval>` — send a scheduled message at regular intervals (e.g. every set period)\n"
            "    _Formula: `d` (days), `h` (hours), `m` (minutes), `s` (seconds)_\n"
            "    _Examples: `time:1d`, `time:12h`, `time # 1d`_\n\n"
            "*Delay (after activation):*\n"
            "  How long to wait after activation before sending a one-time reply (NOT a periodic message).\n"
            "  _Formula: `d, h, m, s` (e.g. `3s`, `5s`, `10s`, `1m` or `delay:5s`)_\n"
            "  _Note: In `time` mode, this parameter specifies how often to send the message._\n\n"
            "*Media & Captions:*\n"
            "  Use `$media` (for media sent by the user), `$photo`, `$file`, or variables set with `/setvar`.\n"
            "  The remaining text is sent as the media caption.\n\n"
            "*Available variables:*\n"
            "  `$user`, `$first_name`, `$last_name`, `$username`, `$full_name`, `$id`, `$language`\n"
            "  + any variable defined with /setvar\n\n"
            "*Examples:*\n"
            "  /setreply hi # Hello $first_name! 👋 # match # 3s\n"
            "  /setreply photo # $media here's your photo from $user # contains # 5s\n"
            "  /setreply welcome # Welcome $full_name! 🎉 # first # 5s\n"
            "  /setreply promo # Special offer today! 🎉 # 10s\n"
            "  /setreply daily # Good morning! Here's your tip of the day. # time # 1d",
            parse_mode="Markdown",
        )
        return

    parts = [p.strip() for p in full_args.split("#")]
    keyword = parts[0].strip().lower()
    response = parts[1].strip() if len(parts) > 1 else ""

    if not keyword or not response:
        await update.message.reply_text("❌ You must specify both the keyword and the response.")
        return

    mode_raw = "contains"
    delay_seconds = 0
    delay_str = ""
    is_time_mode = False
    interval_seconds = 86400
    interval_str = "1d"

    if len(parts) >= 4:
        # /setreply <kw> # <resp> # <part3> # <part4>
        p2 = parts[2].strip()
        p3 = parts[3].strip()
        p2_lower = p2.lower()
        p3_lower = p3.lower()

        if p2_lower in ("time", "timed", "tempo"):
            is_time_mode = True
            mode_raw = "time"
            clean_interval = p3_lower
            for prefix in ("every:", "every ", "ogni:", "ogni ", "interval:", "interval ", "time:", "tempo:"):
                if clean_interval.startswith(prefix):
                    clean_interval = clean_interval[len(prefix):].strip()
            try:
                interval_seconds = parse_time_formula(clean_interval)
                interval_str = format_time_formula(interval_seconds)
            except ValueError as e:
                await update.message.reply_text(f"❌ Invalid periodic interval: {e}")
                return
        elif p2_lower.startswith(("time:", "time ", "timed:", "timed ", "tempo:", "tempo ", "ogni:", "ogni ")):
            is_time_mode = True
            mode_raw = "time"
            prefix_val = p2.split(":", 1)[1] if ":" in p2 else p2.split(None, 1)[1]
            try:
                interval_seconds = parse_time_formula(prefix_val.strip())
                interval_str = format_time_formula(interval_seconds)
            except ValueError as e:
                await update.message.reply_text(f"❌ Invalid periodic interval: {e}")
                return
            clean_delay = p3_lower
            for prefix in ("delay:", "delay ", "ritardo:", "ritardo "):
                if clean_delay.startswith(prefix):
                    clean_delay = clean_delay[len(prefix):].strip()
            try:
                delay_seconds = parse_time_formula(clean_delay)
                delay_str = format_time_formula(delay_seconds)
            except ValueError as e:
                await update.message.reply_text(f"❌ Invalid initial delay: {e}")
                return
        elif p2_lower in ("contains", "match", "exact", "first"):
            mode_raw = _ALIAS.get(p2_lower, p2_lower)
            clean_delay = p3_lower
            for prefix in ("delay:", "delay ", "ritardo:", "ritardo "):
                if clean_delay.startswith(prefix):
                    clean_delay = clean_delay[len(prefix):].strip()
            try:
                delay_seconds = parse_time_formula(clean_delay)
                delay_str = format_time_formula(delay_seconds)
            except ValueError as e:
                await update.message.reply_text(f"❌ Invalid delay: {e}")
                return
        elif p3_lower in ("contains", "match", "exact", "first"):
            mode_raw = _ALIAS.get(p3_lower, p3_lower)
            clean_delay = p2_lower
            for prefix in ("delay:", "delay ", "ritardo:", "ritardo "):
                if clean_delay.startswith(prefix):
                    clean_delay = clean_delay[len(prefix):].strip()
            try:
                delay_seconds = parse_time_formula(clean_delay)
                delay_str = format_time_formula(delay_seconds)
            except ValueError as e:
                await update.message.reply_text(f"❌ Invalid delay: {e}")
                return
        else:
            await update.message.reply_text(
                f"❌ Unrecognized mode `{p2}`.\n\n"
                "Valid modes:\n"
                "• `contains` — reply if the keyword is contained (default)\n"
                "• `match` — reply only on an exact match\n"
                "• `first` — reply only to the user's first message\n"
                "• `time` — send a periodic message (e.g. `time # 1d` or `time:1d`)\n\n"
                "Optional delay: `# <delay>` (e.g. `3s`, `5s`, `10s`, `1m`)",
                parse_mode="Markdown",
            )
            return

    elif len(parts) == 3:
        p2 = parts[2].strip()
        p2_lower = p2.lower()

        if p2_lower.startswith(("delay:", "delay ", "ritardo:", "ritardo ")):
            clean_delay = p2_lower
            for prefix in ("delay:", "delay ", "ritardo:", "ritardo "):
                if clean_delay.startswith(prefix):
                    clean_delay = clean_delay[len(prefix):].strip()
            try:
                delay_seconds = parse_time_formula(clean_delay)
                delay_str = format_time_formula(delay_seconds)
                mode_raw = "contains"
            except ValueError as e:
                await update.message.reply_text(f"❌ Invalid delay: {e}")
                return

        elif "," in p2:
            sub = [s.strip() for s in p2.split(",", 1)]
            cand_mode = sub[0].lower()
            cand_delay = sub[1]
            if cand_mode in ("contains", "match", "exact", "first"):
                mode_raw = _ALIAS.get(cand_mode, cand_mode)
                clean_delay = cand_delay.lower()
                for prefix in ("delay:", "delay ", "ritardo:", "ritardo "):
                    if clean_delay.startswith(prefix):
                        clean_delay = clean_delay[len(prefix):].strip()
                try:
                    delay_seconds = parse_time_formula(clean_delay)
                    delay_str = format_time_formula(delay_seconds)
                except ValueError as e:
                    await update.message.reply_text(f"❌ Invalid delay: {e}")
                    return
            else:
                await update.message.reply_text(f"❌ Invalid mode `{cand_mode}` in `mode, delay` format.")
                return

        elif p2_lower.startswith(("time:", "time ", "timed:", "timed ", "tempo:", "tempo ", "ogni:", "ogni ", "every:", "every ")):
            is_time_mode = True
            mode_raw = "time"
            prefix_val = p2.split(":", 1)[1] if ":" in p2 else p2.split(None, 1)[1]
            try:
                interval_seconds = parse_time_formula(prefix_val.strip())
                interval_str = format_time_formula(interval_seconds)
            except ValueError as e:
                await update.message.reply_text(f"❌ Invalid periodic interval: {e}")
                return

        elif p2_lower in ("time", "timed", "tempo"):
            is_time_mode = True
            mode_raw = "time"
            interval_seconds = 86400
            interval_str = "1d"

        elif p2_lower in ("contains", "match", "exact", "first"):
            mode_raw = _ALIAS.get(p2_lower, p2_lower)
            delay_seconds = 0

        else:
            # Check if p2 is directly a duration formula like 5s, 10s, 1m, 2h.
            # This is a DELAY after activation for the default contains mode, NOT a repeating time job.
            try:
                d_sec = parse_time_formula(p2)
                mode_raw = "contains"
                delay_seconds = d_sec
                delay_str = format_time_formula(d_sec)
                is_time_mode = False
            except ValueError:
                await update.message.reply_text(
                    f"❌ Unrecognized mode or delay `{p2}`.\n\n"
                    "Valid modes:\n"
                    "• `contains` — reply if the keyword is contained (default)\n"
                    "• `match` — reply only on an exact match\n"
                    "• `first` — reply only to the user's first message\n"
                    "• `time:<duration>` — send a periodic message (e.g. `time:1d`, `time:12h`)\n\n"
                    "Delay: time to wait before sending (e.g. `3s`, `5s`, `10s`, `1m`)",
                    parse_mode="Markdown",
                )
                return

    replies = load_replies(admin_id)
    action = "updated" if keyword in replies else "added"

    current_chat_id = update.effective_chat.id
    targets = ["all"] if keyword in ("all", "broadcast", "tutti") else [current_chat_id]

    rule_dict = {"response": response, "mode": mode_raw}
    if delay_seconds > 0:
        rule_dict["delay"] = delay_seconds
        rule_dict["delay_str"] = delay_str

    if is_time_mode:
        rule_dict["interval"] = interval_seconds
        rule_dict["interval_str"] = interval_str
        rule_dict["targets"] = targets

        # Schedule repeating job in job_queue
        if context.job_queue:
            first_delay = delay_seconds if delay_seconds > 0 else interval_seconds
            schedule_time_autoreply(
                job_queue=context.job_queue,
                admin_id=admin_id,
                keyword=keyword,
                response=response,
                interval_seconds=interval_seconds,
                targets=targets,
                first_delay=first_delay,
            )
    else:
        # Cancel any previous time job for this keyword if changing mode away from time
        if context.job_queue:
            cancel_scheduled_time_job(context.job_queue, admin_id, keyword)

    replies[keyword] = rule_dict
    save_replies(admin_id, replies)

    mode_emoji = {"contains": "🔍", "match": "🎯", "first": "👋", "time": "⏰"}.get(mode_raw, "")
    logger.info(
        "Auto-reply %s by admin %s: %r -> %r (mode=%s, delay=%s)",
        action, admin_id, keyword, response, mode_raw, delay_str or "0s"
    )

    extra_info = ""
    if is_time_mode:
        target_desc = "All users (broadcast)" if "all" in targets else f"Chat ID <code>{current_chat_id}</code>"
        extra_info += (
            f"\n⏱ Periodic message (interval): <b>{interval_str}</b> ({interval_seconds}s)\n"
            f"🎯 Initial recipient: {target_desc}\n"
            f"♻️ <i>The job is automatically restored when the bot restarts.</i>"
        )
    elif delay_seconds > 0:
        extra_info += (
            f"\n⏳ Delay after activation: <b>{delay_str}</b> ({delay_seconds}s)\n"
            f"ℹ️ <i>The message will be sent {delay_str} after activation (one-time reply).</i>\n"
            f"♻️ <i>Pending delays are saved to disk and persist across bot restarts.</i>"
        )

    await update.message.reply_text(
        f"✅ Response {action}:\n"
        f"🔑 <code>{html.escape(keyword)}</code>\n"
        f"↩️ {html.escape(response)}\n"
        f"{mode_emoji} Mode: <code>{mode_raw}</code>"
        f"{extra_info}",
        parse_mode="HTML",
    )


async def delreply_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/delreply <keyword> — remove an auto-reply rule."""
    admin_id = update.effective_user.id
    if admin_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Not authorized.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /delreply <keyword or phrase>")
        return

    keyword = " ".join(context.args).lower()
    replies = load_replies(admin_id)

    if keyword not in replies:
        await update.message.reply_text(f"❌ Keyword `{keyword}` not found.", parse_mode="Markdown")
        return

    # If it was a time mode rule, cancel the scheduled job in JobQueue
    rule = replies[keyword]
    if rule.get("mode") == "time" and context.job_queue:
        cancel_scheduled_time_job(context.job_queue, admin_id, keyword)

    del replies[keyword]
    save_replies(admin_id, replies)

    logger.info("Auto-reply deleted by admin %s: %r", admin_id, keyword)
    await update.message.reply_text(f"🗑️ Response for `{keyword}` deleted.", parse_mode="Markdown")


async def listreplies_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/listreplies — show your own configured auto-reply rules."""
    admin_id = update.effective_user.id
    if admin_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Not authorized.")
        return

    replies = load_replies(admin_id)

    if not replies:
        await update.message.reply_text("📭 No auto-replies configured.\nUse /setreply to add one.")
        return

    mode_titles = {
        "time":     "⏰ Timed messages (Time)",
        "first":    "👋 First messages (First)",
        "match":    "🎯 Exact match (Match)",
        "contains": "🔍 Keyword contained (Contains)",
    }

    grouped = {"time": [], "first": [], "match": [], "contains": [], "other": []}
    for keyword, rule in replies.items():
        mode = rule.get("mode", "contains")
        response = rule.get("response", "?")
        delay_str = rule.get("delay_str", "")
        if mode == "time":
            interval_str = rule.get("interval_str", format_time_formula(rule.get("interval", 86400)))
            targets = rule.get("targets", [])
            grouped["time"].append((keyword, response, interval_str, targets, delay_str))
        elif mode in grouped:
            grouped[mode].append((keyword, response, delay_str))
        else:
            grouped["other"].append((keyword, response, mode, delay_str))

    lines = ["📋 <b>Auto-replies configured:</b>"]

    if grouped["time"]:
        lines.append(f"\n<b>{mode_titles['time']}</b>")
        for keyword, response, interval_str, targets, delay_str in grouped["time"]:
            target_desc = "All (broadcast)" if "all" in targets else f"{len(targets)} chats"
            delay_info = f" | initial delay: {delay_str}" if delay_str else ""
            lines.append(f"  🔑 <code>{html.escape(keyword)}</code> (every <b>{interval_str}</b>{delay_info} | {target_desc})")
            lines.append(f"  ↩️ {html.escape(response)}")

    for mode in ["first", "match", "contains"]:
        if grouped[mode]:
            lines.append(f"\n<b>{mode_titles[mode]}</b>")
            for keyword, response, delay_str in grouped[mode]:
                delay_info = f" ⏳ <i>(delay: {delay_str})</i>" if delay_str else ""
                lines.append(f"  🔑 <code>{html.escape(keyword)}</code>{delay_info}")
                lines.append(f"  ↩️ {html.escape(response)}")

    if grouped["other"]:
        lines.append("\n❓ <b>Other modes</b>")
        for keyword, response, mode, delay_str in grouped["other"]:
            delay_info = f"\n  ⏳ Delay: <code>{delay_str}</code>" if delay_str else ""
            lines.append(
                f"  🔑 <code>{html.escape(keyword)}</code>\n"
                f"  ↩️ {html.escape(response)}\n"
                f"  Mode: <code>{mode}</code>"
                f"{delay_info}"
            )

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ---------------------------------------------------------------------------
# Admin commands — custom variables
# ---------------------------------------------------------------------------

async def setvar_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/setvar <name> [value] — define a custom variable usable in auto-reply templates.

    Usage options:
      1. Plain text: /setvar <name> <value> (e.g. /setvar shop_name My Store)
      2. File/Media path/URL: /setvar <name> ./data/logo.png
      3. In reply to a photo/file/video: /setvar <name>
      4. As caption of a photo/file/video: /setvar <name>
    """
    admin_id = update.effective_user.id
    if admin_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Not authorized.")
        return

    _BUILTIN = {
        "first_name", "last_name", "username", "full_name", "id", "language", "user",
        "name", "nome", "firstname", "cognome", "lastname", "fullname", "lingua", "utente"
    }

    # Check if media is attached to this message or the replied message
    incoming_media = get_message_media(update.message)

    if incoming_media and context.args:
        name = context.args[0].lower()
        if name in _BUILTIN:
            await update.message.reply_text(
                f"❌ `${name}` is a built-in variable and cannot be overridden.\n"
                f"System variables: {', '.join(f'`${v}`' for v in sorted(_BUILTIN))}",
                parse_mode="Markdown",
            )
            return

        m_type, file_id = incoming_media
        local_path = await save_user_media(
            bot=context.bot,
            user_id=admin_id,
            file_id=file_id,
            media_type=m_type,
            file_name=name,
        )
        val = local_path
        existing = get_vars(admin_id)
        action = "updated" if name in existing else "created"
        set_var(admin_id, name, val)

        await update.message.reply_text(
            f"✅ Media variable {action}!\n"
            f"📁 Saved to: <code>{html.escape(local_path)}</code>\n"
            f"📎 <code>${html.escape(name)}</code> = [<b>{m_type}</b>] <code>{html.escape(local_path)}</code>\n\n"
            f"You can use it in replies, e.g.: <code>${html.escape(name)} See this file sent by $user</code>",
            parse_mode="HTML",
        )
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "<b>How to use /setvar:</b>\n"
            "• Text: <code>/setvar &lt;name&gt; &lt;value&gt;</code>\n"
            "• File/Path: <code>/setvar logo ./data/logo.png</code>\n"
            "• Media: Reply to a photo/file/video with <code>/setvar &lt;name&gt;</code>\n"
            "• Media: Send a photo/file with the caption <code>/setvar &lt;name&gt;</code>\n\n"
            "<b>Examples:</b>\n"
            "  <code>/setvar shop_name My Store</code>\n"
            "  <code>/setvar logo ./data/logo.png</code>\n"
            "  <i>(replying to a photo)</i> <code>/setvar logo</code>\n\n"
            "Then use <code>$name</code> in any auto-reply (/setreply).",
            parse_mode="HTML",
        )
        return

    name = context.args[0].lower()
    value = " ".join(context.args[1:])

    # Disallow names that clash with built-in variables
    if name in _BUILTIN:
        await update.message.reply_text(
            f"❌ `${name}` is a built-in variable and cannot be overridden.\n"
            f"Built-in variables: {', '.join(f'`${v}`' for v in sorted(_BUILTIN))}",
            parse_mode="Markdown",
        )
        return

    # If value is a direct media URL (e.g. image/photo), download and save to data/<admin_id>/
    parsed_media = parse_media_value(value)
    if parsed_media and value.startswith(("http://", "https://")):
        downloaded = await save_url_media(admin_id, value, file_name=name)
        if downloaded:
            value = downloaded

    existing = get_vars(admin_id)
    action = "updated" if name in existing else "created"
    set_var(admin_id, name, value)

    is_media = parse_media_value(value) is not None
    media_badge = " (Media saved locally)" if is_media else ""

    await update.message.reply_text(
        f"✅ Variable {action}{media_badge}:\n"
        f"🔑 <code>${html.escape(name)}</code> = <code>{html.escape(value)}</code>",
        parse_mode="HTML",
    )


async def listvar_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/listvar — list all custom variables defined by this admin."""
    admin_id = update.effective_user.id
    if admin_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Not authorized.")
        return

    custom_vars = get_vars(admin_id)

    lines = ["📦 <b>Custom variables:</b>\n"]
    if custom_vars:
        for name, value in sorted(custom_vars.items()):
            parsed = parse_media_value(value)
            badge = f" [<i>media: {parsed[0]}</i>]" if parsed else ""
            lines.append(f"  <code>${html.escape(name)}</code>{badge} = <code>{html.escape(value)}</code>")
    else:
        lines.append("  <i>(no variables defined)</i>")

    lines.append(
        "\n📌 <b>Predefined variables (always available):</b>\n"
        "  <code>$user</code>, <code>$first_name</code>, <code>$last_name</code>, <code>$username</code>\n"
        "  <code>$full_name</code>, <code>$id</code>, <code>$language</code>\n"
        "  <code>$media</code>, <code>$photo</code>, <code>$file</code> <i>(to send media with a caption)</i>"
    )

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def deletevar_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/deletevar <name> — remove a custom variable."""
    admin_id = update.effective_user.id
    if admin_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Not authorized.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /deletevar <name>")
        return

    name = context.args[0].lower()
    deleted = delete_var(admin_id, name)

    if deleted:
        await update.message.reply_text(f"🗑️ Variable `${name}` deleted.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"❌ Variable `${name}` not found.", parse_mode="Markdown")


# ---------------------------------------------------------------------------
# Admin commands — first-reply state management
# ---------------------------------------------------------------------------

async def resetfirst_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/resetfirst — reset the 'first message seen' state for a user so 'first' rules fire again.

    Resets both the normal bot chat state and the business/secretary chat state.

    Usage:
      /resetfirst              — reset YOUR OWN first-seen state (for testing)
      /resetfirst <user_id>    — reset a specific user's first-seen state
    """
    caller_id = update.effective_user.id
    if caller_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Not authorized.")
        return

    def _reset(user_data: dict) -> list:
        """Clear both first-seen keys and return which ones were cleared."""
        cleared = []
        for key in ("first_reply_seen", "business_first_reply_seen"):
            if key in user_data:
                user_data[key] = set()
                cleared.append(key)
            else:
                user_data[key] = set()  # create it so next message works
                cleared.append(key)
        return cleared

    if context.args:
        try:
            target_user_id = int(context.args[0])
        except ValueError:
            await update.message.reply_text("❌ Invalid user ID. Usage: /resetfirst [user_id]")
            return

        app = context.application
        target_data = app.user_data.get(target_user_id, {})
        if not target_data:
            # initialise empty entry
            app.user_data[target_user_id] = {}
            target_data = app.user_data[target_user_id]
        _reset(target_data)
        await update.message.reply_text(
            f"✅ First-seen state reset for user `{target_user_id}`.\n"
            "Both bot-chat and business-chat states cleared.",
            parse_mode="Markdown",
        )
    else:
        _reset(context.user_data)
        await update.message.reply_text(
            "✅ Your first-seen state has been reset (bot chat + business chat).\n"
            "The next message you send will trigger 'first' rules again."
        )
