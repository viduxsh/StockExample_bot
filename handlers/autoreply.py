import asyncio
import html
import json
import os
import time
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes, Application
from config import ADMIN_IDS, is_secretary_authorized, get_secretary_allowed_users
from utils.logger import DATA_DIR, get_logger
from utils.variables import (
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

REPLIES_FILE = os.path.join(DATA_DIR, "autoreplies.json")
DELAYS_FILE = os.path.join(DATA_DIR, "pending_delays.json")
FIRST_SEEN_FILE = os.path.join(DATA_DIR, "first_seen.json")

# Valid reply modes (exact was renamed to match; time is for periodic timed messages)
MODES = ("contains", "match", "first", "time")
# Alias mapping
_ALIAS = {"exact": "match", "timed": "time", "tempo": "time"}
_MODE_PRIORITY = {"first": 0, "match": 1, "contains": 2}

# In-memory tracking of active pending reply deliveries to prevent duplicate spam triggers
# Key: (chat_id, admin_id_str, keyword)
_ACTIVE_PENDING_REPLIES: set = set()


# ---------------------------------------------------------------------------
# Persistence helpers — "first" message tracking (survives restarts & resets)
# ---------------------------------------------------------------------------

def _load_first_seen_store() -> dict:
    try:
        with open(FIRST_SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("bot", {})
                data.setdefault("business", {})
                return data
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {"bot": {}, "business": {}}


def _save_first_seen_store(data: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    temp_file = FIRST_SEEN_FILE + ".tmp"
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(temp_file, FIRST_SEEN_FILE)


def get_first_seen_set(scope: str, user_id: int, user_data: dict | None = None) -> set[tuple[str, str]]:
    """Return the set of (admin_id_str, keyword) 'first' rules already triggered for user_id.

    Respects the 24-hour inactivity reset window and synchronizes persistent disk state
    with context.user_data so /resetfirst always works reliably.
    """
    now = time.time()
    uid_str = str(user_id)
    store = _load_first_seen_store()
    scope_dict = store.setdefault(scope, {})
    entry = scope_dict.get(uid_str)

    ud_seen_key = "first_reply_seen" if scope == "bot" else "business_first_reply_seen"
    ud_time_key = "last_interaction_time" if scope == "bot" else "last_business_interaction_time"

    if entry is None:
        # Migrate from existing user_data only if non-empty and not expired
        seen_set: set[tuple[str, str]] = set()
        if user_data is not None:
            last_ud = user_data.get(ud_time_key, 0)
            if last_ud and (now - last_ud <= 86400):
                seen_set = {tuple(x) for x in user_data.get(ud_seen_key, set()) if len(x) == 2}
        scope_dict[uid_str] = {
            "seen": [list(x) for x in sorted(seen_set)],
            "last_interaction": now,
        }
        _save_first_seen_store(store)
    else:
        last_ts = float(entry.get("last_interaction", 0))
        if last_ts and (now - last_ts > 86400):
            seen_set = set()
            entry["seen"] = []
        else:
            seen_set = {tuple(x) for x in entry.get("seen", []) if isinstance(x, (list, tuple)) and len(x) == 2}
        entry["last_interaction"] = now
        _save_first_seen_store(store)

    if user_data is not None:
        user_data[ud_seen_key] = set(seen_set)
        user_data[ud_time_key] = now

    return seen_set


def mark_first_seen(
    scope: str,
    user_id: int,
    admin_id_str: str,
    keyword: str,
    user_data: dict | None = None,
) -> None:
    """Persist that a 'first' rule has fired for user_id."""
    now = time.time()
    uid_str = str(user_id)
    store = _load_first_seen_store()
    scope_dict = store.setdefault(scope, {})
    entry = scope_dict.setdefault(uid_str, {"seen": [], "last_interaction": now})

    pair = [str(admin_id_str), str(keyword)]
    if pair not in entry["seen"]:
        entry["seen"].append(pair)
    entry["last_interaction"] = now
    _save_first_seen_store(store)

    if user_data is not None:
        ud_seen_key = "first_reply_seen" if scope == "bot" else "business_first_reply_seen"
        ud_time_key = "last_interaction_time" if scope == "bot" else "last_business_interaction_time"
        ud_set = user_data.setdefault(ud_seen_key, set())
        if isinstance(ud_set, set):
            ud_set.add((str(admin_id_str), str(keyword)))
        user_data[ud_time_key] = now


def clear_first_seen(
    target_user_id: int | None = None,
    app=None,
    caller_user_data: dict | None = None,
) -> None:
    """Clear 'first' seen state for one user (or all users if target_user_id is None)."""
    store = _load_first_seen_store()

    def _clear_dict_inplace(ud: dict | None) -> None:
        if not isinstance(ud, dict):
            return
        ud["first_reply_seen"] = set()
        ud["business_first_reply_seen"] = set()
        ud["last_interaction_time"] = 0
        ud["last_business_interaction_time"] = 0

    if target_user_id is None:
        store = {"bot": {}, "business": {}}
        _save_first_seen_store(store)
        _ACTIVE_PENDING_REPLIES.clear()
        _clear_dict_inplace(caller_user_data)
        if app and hasattr(app, "user_data"):
            for _, udata in list(app.user_data.items()):
                _clear_dict_inplace(udata)
        return

    uid_str = str(target_user_id)
    for scope in ("bot", "business"):
        store.setdefault(scope, {}).pop(uid_str, None)
    _save_first_seen_store(store)

    # Clear any pending delayed triggers for this user/chat so re-trigger works immediately
    for key in list(_ACTIVE_PENDING_REPLIES):
        if key[0] == target_user_id:
            _ACTIVE_PENDING_REPLIES.discard(key)

    _clear_dict_inplace(caller_user_data)
    if app and hasattr(app, "user_data") and target_user_id in app.user_data:
        _clear_dict_inplace(app.user_data[target_user_id])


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
                    for extra_field in ("interval", "interval_str", "next_send_at", "delay", "delay_str"):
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
                            for field in ("interval", "interval_str", "next_send_at", "delay", "delay_str"):
                                if field in item:
                                    rule_entry[field] = item[field]
                            if mode == "time" and "interval" not in rule_entry:
                                rule_entry["interval"] = 86400
                                rule_entry["interval_str"] = "1d"
                                rule_entry["next_send_at"] = {}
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
                    "next_send_at": rule.get("next_send_at", {})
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
# Job Queue Scheduling for Inactivity Mode
# ---------------------------------------------------------------------------

def get_time_job_name(admin_id: int | str, keyword: str) -> str:
    """Generate unique job name for a timed autoreply rule."""
    return f"autoreply_time_{admin_id}_{keyword}"


def cancel_scheduled_time_job(
    job_queue,
    admin_id: int | str,
    keyword: str,
    chat_id: int | str | None = None,
) -> None:
    """Remove scheduled inactivity jobs for one chat or for the whole rule."""
    if not job_queue:
        return
    job_name = get_time_job_name(admin_id, keyword)
    jobs = job_queue.get_jobs_by_name(job_name)
    for job in jobs:
        job_chat_id = (job.data or {}).get("chat_id")
        if chat_id is None or job_chat_id is None or str(job_chat_id) == str(chat_id):
            job.schedule_removal()
    logger.info("Cancelled scheduled time job(s): %s", job_name)


def get_business_conn_id_for_admin(admin_id: int | str) -> str | None:
    """Find active business_connection_id for a given admin from memory or disk."""
    try:
        from handlers.business import _load_conn_map
        conn_map = _load_conn_map()
        for conn_id, a_id in conn_map.items():
            if str(a_id) == str(admin_id):
                return conn_id
    except Exception:
        pass
    return None


def _lookup_known_user(chat_id: int | str):
    """Build a lightweight user object from data.txt or operations_log.jsonl for template variables."""
    from types import SimpleNamespace
    target_str = str(chat_id)

    def _clean(val: str | None) -> str:
        if not val or val == "None":
            return ""
        return val

    # 1. Try data.txt: "<id> - <first_name> - <last_name> - <username> - <full_name>"
    data_file = os.path.join(DATA_DIR, "data.txt")
    if os.path.exists(data_file):
        try:
            with open(data_file, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    parts = [p.strip() for p in line.strip().split(" - ")]
                    if parts and parts[0] == target_str:
                        return SimpleNamespace(
                            id=chat_id,
                            first_name=_clean(parts[1] if len(parts) > 1 else ""),
                            last_name=_clean(parts[2] if len(parts) > 2 else ""),
                            username=_clean(parts[3] if len(parts) > 3 else ""),
                            full_name=_clean(parts[4] if len(parts) > 4 else ""),
                            language_code="",
                        )
        except Exception:
            pass

    # 2. Fallback: scan operations_log.jsonl from the end
    op_file = os.path.join(DATA_DIR, "operations_log.jsonl")
    if os.path.exists(op_file):
        try:
            with open(op_file, "r", encoding="utf-8", errors="ignore") as f:
                for line in reversed(f.readlines()):
                    if f'"id": {target_str}' not in line and f'"id":{target_str}' not in line:
                        continue
                    entry = json.loads(line)
                    u = entry.get("user") or {}
                    if str(u.get("id")) == target_str:
                        fn = u.get("first_name") or ""
                        ln = u.get("last_name") or ""
                        return SimpleNamespace(
                            id=chat_id,
                            first_name=fn,
                            last_name=ln,
                            username=u.get("username") or "",
                            full_name=f"{fn} {ln}".strip(),
                            language_code=u.get("language_code") or "",
                        )
        except Exception:
            pass

    return None


async def _scheduled_time_message_callback(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a periodic message to a chat after its inactivity interval expires."""
    job = context.job
    if not job or not job.data:
        return
    data = job.data
    admin_id = data.get("admin_id", 0)
    keyword = data.get("keyword", "")
    chat_id = data.get("chat_id")
    if chat_id is None:
        return

    admin_id_str = str(admin_id)
    chat_id_str = str(chat_id)
    if admin_id and not is_secretary_authorized(int(admin_id)):
        logger.info("Skipping scheduled inactivity message %r: owner %s no longer authorized.", keyword, admin_id)
        return
    if str(chat_id).lstrip("-").isdigit() and is_secretary_authorized(int(chat_id)):
        logger.debug("Skipping scheduled inactivity message %r for authorized user %s.", keyword, chat_id)
        return
    all_data = _load_all()
    rule = all_data.get(admin_id_str, {}).get(keyword)
    if not rule or rule.get("mode") != "time":
        return

    next_send_at = rule.get("next_send_at", {})
    scheduled_for = next_send_at.get(chat_id_str)
    # Use 2.0s float tolerance to avoid floating-point/JSON serialization precision mismatches
    if scheduled_for is None:
        return
    if abs(float(scheduled_for) - float(data.get("scheduled_for", 0))) > 2.0:
        logger.debug(
            "Scheduled time job %r for chat %s superseded: scheduled_for=%s vs job_data=%s",
            keyword, chat_id, scheduled_for, data.get("scheduled_for")
        )
        return

    interval = max(1, int(rule.get("interval", 86400)))
    remaining = float(scheduled_for) - time.time()
    if remaining > 0:
        schedule_time_autoreply(
            job_queue=context.job_queue,
            admin_id=admin_id,
            keyword=keyword,
            response=rule.get("response", ""),
            interval_seconds=interval,
            targets=[chat_id],
            first_delay=max(1, int(remaining)),
            scheduled_for=scheduled_for,
            business_connection_id=data.get("business_connection_id"),
        )
        return

    biz_conn_id = data.get("business_connection_id") or get_business_conn_id_for_admin(admin_id)
    target_user = _lookup_known_user(chat_id)
    permanent_failure = False

    try:
        media_info, resolved_caption = extract_media_and_caption(
            rule.get("response", ""), int(admin_id), target_user, None
        )
        try:
            await send_media_or_text(
                bot=context.bot,
                chat_id=chat_id,
                text=resolved_caption,
                media=media_info,
                business_connection_id=biz_conn_id,
            )
            logger.info(
                "Sent scheduled inactivity message %r to chat %s (conn=%s)",
                keyword, chat_id, biz_conn_id
            )
        except Exception as first_err:
            # If failed with business_connection_id, retry directly without it; or vice-versa
            alt_conn = None if biz_conn_id else get_business_conn_id_for_admin(admin_id)
            if alt_conn != biz_conn_id:
                logger.info(
                    "Retrying scheduled message %r to %s with alt business_connection_id=%s after: %s",
                    keyword, chat_id, alt_conn, first_err
                )
                await send_media_or_text(
                    bot=context.bot,
                    chat_id=chat_id,
                    text=resolved_caption,
                    media=media_info,
                    business_connection_id=alt_conn,
                )
                logger.info("Retry succeeded for %r to chat %s", keyword, chat_id)
            else:
                raise first_err
    except Exception as e:
        err_lower = str(e).lower()
        if any(tok in err_lower for tok in (
            "chat not found",
            "peer_id_invalid",
            "business_peer_usage_missing",
            "business_peer_invalid",
            "bot was blocked",
            "forbidden",
            "user is deactivated",
        )):
            permanent_failure = True
            logger.warning(
                "Stopping scheduled inactivity message %r for unreachable chat %s (%s). "
                "It will resume if the user messages again.",
                keyword, chat_id, e
            )
        else:
            logger.error("Failed to send scheduled inactivity message %r to %s: %s", keyword, chat_id, e)

    all_data = _load_all()
    rule = all_data.get(admin_id_str, {}).get(keyword)
    if not rule or rule.get("mode") != "time":
        return
    next_send_at = rule.get("next_send_at", {})
    if abs(float(next_send_at.get(chat_id_str, 0)) - float(scheduled_for)) > 2.0:
        return

    if permanent_failure:
        next_send_at.pop(chat_id_str, None)
        _save_all(all_data)
        return

    next_send_at[chat_id_str] = time.time() + interval
    _save_all(all_data)
    schedule_time_autoreply(
        job_queue=context.job_queue,
        admin_id=admin_id,
        keyword=keyword,
        response=rule.get("response", ""),
        interval_seconds=interval,
        targets=[chat_id],
        first_delay=interval,
        scheduled_for=next_send_at[chat_id_str],
        business_connection_id=biz_conn_id,
    )


def fetch_url_bytes(url: str, timeout: int = 15):
    """Safely fetch media bytes from an HTTP/HTTPS URL with a custom User-Agent."""
    try:
        import urllib.request
        import io
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            bio = io.BytesIO(data)
            path_part = url.split("?")[0].rstrip("/")
            filename = os.path.basename(path_part) or "media.jpg"
            bio.name = filename
            bio.seek(0)
            return bio
    except Exception as e:
        logger.warning("Could not download URL media bytes for %r: %s", url, e)
        return None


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
    is_url = isinstance(source, str) and source.startswith(("http://", "https://"))

    # Resolve local file if path was relative or moved
    resolved_file = None
    if isinstance(source, str) and not is_url:
        if os.path.isfile(source):
            resolved_file = source
        else:
            base = os.path.basename(source)
            candidate = os.path.join(DATA_DIR, base)
            if os.path.isfile(candidate):
                resolved_file = candidate
            else:
                for root, _, files in os.walk(DATA_DIR):
                    if base in files:
                        resolved_file = os.path.join(root, base)
                        break

    is_local_file = resolved_file is not None and os.path.isfile(resolved_file)
    file_handle = open(resolved_file, "rb") if is_local_file else None

    # Pre-fetch URL bytes to prevent Telegram "Failed to get http url content" errors
    url_bio = None
    if is_url:
        url_bio = fetch_url_bytes(source)

    payload = file_handle if file_handle is not None else (url_bio if url_bio is not None else source)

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
        err_lower = str(e).lower()
        if any(tok in err_lower for tok in (
            "peer_flood",
            "flood",
            "chat not found",
            "peer_id_invalid",
            "business_peer_usage_missing",
            "business_peer_invalid",
            "bot was blocked",
            "forbidden",
            "user is deactivated",
        )):
            raise
        logger.warning("Failed to send %s media reply to %s: %s. Falling back to text.", m_type, chat_id, e)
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
        if url_bio:
            try:
                url_bio.close()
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
    user_id = msg.from_user.id if msg.from_user else 0
    if user_id:
        ud = context.user_data if (context and hasattr(context, "user_data")) else None
        first_seen = get_first_seen_set("bot", user_id, ud)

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
    first_delay: int | float | None = None,
    scheduled_for: float | None = None,
    business_connection_id: str | None = None,
) -> None:
    """Schedule the next inactivity message for each supplied chat."""
    if not job_queue:
        logger.warning("No job_queue available to schedule time autoreply for %r", keyword)
        return

    job_name = get_time_job_name(admin_id, keyword)
    delay = first_delay if first_delay is not None else interval_seconds
    for chat_id in set(targets or []):
        cancel_scheduled_time_job(job_queue, admin_id, keyword, chat_id)
        job_data = {
            "admin_id": int(admin_id) if str(admin_id).isdigit() else 0,
            "keyword": keyword,
            "response": response,
            "chat_id": chat_id,
            "scheduled_for": scheduled_for or time.time() + delay,
            "business_connection_id": business_connection_id,
        }
        job_queue.run_once(
            callback=_scheduled_time_message_callback,
            when=delay,
            name=job_name,
            data=job_data,
        )
        logger.info(
            "Scheduled inactivity message %s for chat %s in %ss (conn=%s)",
            job_name, chat_id, delay, business_connection_id
        )


def init_scheduled_autoreplies(application: Application) -> None:
    """Restore inactivity jobs for chats with persisted activity."""
    if not application.job_queue:
        logger.warning("Job queue not available on application; cannot start scheduled autoreplies.")
        return

    all_data = _load_all()
    count = 0
    now = time.time()
    for admin_id_str, rules in all_data.items():
        for keyword, rule in rules.items():
            if rule.get("mode") == "time":
                interval = rule.get("interval", 86400)
                for chat_id, scheduled_for in rule.get("next_send_at", {}).items():
                    try:
                        target_chat_id = int(chat_id)
                        scheduled_for = float(scheduled_for)
                    except (TypeError, ValueError):
                        logger.warning(
                            "Skipping invalid inactivity deadline for %r in chat %r",
                            keyword, chat_id,
                        )
                        continue
                    delay = max(1, scheduled_for - now)
                    schedule_time_autoreply(
                        job_queue=application.job_queue,
                        admin_id=admin_id_str,
                        keyword=keyword,
                        response=rule.get("response", ""),
                        interval_seconds=interval,
                        targets=[target_chat_id],
                        first_delay=delay,
                        scheduled_for=scheduled_for,
                    )
                    count += 1
    logger.info("Initialized %d scheduled inactivity message job(s).", count)


def record_time_autoreply_activity(
    chat_id: int,
    job_queue,
    admin_id: int | None = None,
    all_data: dict | None = None,
    business_connection_id: str | None = None,
) -> None:
    """Reset inactivity deadlines for periodic rules in a chat after a new message."""
    if is_secretary_authorized(chat_id):
        return

    all_data = all_data if all_data is not None else _load_all()
    now = time.time()
    chat_id_str = str(chat_id)
    schedules = []

    for admin_id_str, rules in all_data.items():
        if admin_id is not None and admin_id_str != str(admin_id):
            continue
        for keyword, rule in rules.items():
            if rule.get("mode") != "time":
                continue
            interval = max(1, int(rule.get("interval", 86400)))
            scheduled_for = now + interval
            rule.setdefault("next_send_at", {})[chat_id_str] = scheduled_for
            schedules.append((admin_id_str, keyword, rule.get("response", ""), interval, scheduled_for))

    if not schedules:
        return

    _save_all(all_data)
    for admin_id_str, keyword, response, interval, scheduled_for in schedules:
        schedule_time_autoreply(
            job_queue=job_queue,
            admin_id=admin_id_str,
            keyword=keyword,
            response=response,
            interval_seconds=interval,
            targets=[chat_id],
            first_delay=interval,
            scheduled_for=scheduled_for,
            business_connection_id=business_connection_id,
        )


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

    user = update.effective_user
    user_id = user.id if user else 0

    # Intercept config editing from admin panel (.env update)
    if user_id in ADMIN_IDS and context.user_data.get("editing_config_key"):
        editing_key = context.user_data.pop("editing_config_key")
        user_text = (update.message.text or update.message.caption or "").strip()
        from config import EDITABLE_CONFIG, set_config, update_telegram_profile_description
        from handlers.admin import _send_config_panel

        label, _ = EDITABLE_CONFIG.get(editing_key, (editing_key, ""))
        try:
            set_config(editing_key, user_text)
        except (OSError, UnicodeError):
            logger.exception("Could not persist configuration key %s to .env", editing_key)
            await update.message.reply_text(
                f"❌ Could not save <b>{label}</b> to .env. The current value was not changed.",
                parse_mode="HTML",
            )
            await _send_config_panel(context, update.effective_chat.id)
            return
        logger.info("Admin %s updated config %s to %r", user_id, editing_key, user_text[:80])

        if editing_key in ("BOT_NAME", "BOT_DESCRIPTION", "BOT_VERSION"):
            try:
                await update_telegram_profile_description(context.bot)
            except Exception as e:
                logger.warning("Error updating Telegram profile description: %s", e)

        if editing_key == "SECRETARY_ALLOWED_USERS":
            try:
                from utils.menus import sync_bot_commands
                await sync_bot_commands(context.bot)
            except Exception as e:
                logger.warning("Error syncing contextual commands after config update: %s", e)

        from config import get_config
        saved_val = get_config(editing_key)
        preview = saved_val.replace("\\n", "\n")
        await update.message.reply_html(
            f"✅ <b>{label}</b> saved successfully to <code>.env</code>!\n\n"
            f"<b>New value:</b>\n<code>{html.escape(preview)}</code>"
        )
        await _send_config_panel(context, update.effective_chat.id)
        return

    # Text can be empty for media/stickers.
    text = update.message.text or update.message.caption or ""
    text_lower = text.lower().strip()

    # is_media = True for stickers, photos without caption, etc. (no usable text)
    is_media = not (update.message.text or update.message.caption)

    # Save incoming user photo/document in data/<user_id>/ (user-bot chat only, avoid duplicate save)
    if context.chat_data.get("_last_media_msg_id") != update.message.message_id:
        if update.message.photo:
            try:
                photo = update.message.photo[-1]
                await save_user_media(context.bot, user_id, photo.file_id, "photo")
                context.chat_data["_last_media_msg_id"] = update.message.message_id
            except Exception as e:
                logger.error("Failed to save incoming user photo: %s", e)
        elif update.message.document:
            try:
                doc = update.message.document
                await save_user_media(context.bot, user_id, doc.file_id, "document", file_name=doc.file_name)
                context.chat_data["_last_media_msg_id"] = update.message.message_id
            except Exception as e:
                logger.error("Failed to save incoming user document: %s", e)

    all_data = _load_all()
    first_seen_set = get_first_seen_set("bot", user_id, context.user_data)

    # Flatten all rules across admins and evaluate 'first' BEFORE 'match' and 'contains'
    # so resetting 'first' triggers the welcome rule even if the user greets with 'hi'/'ciao'.
    ordered_rules = []
    for admin_id_str, rules in all_data.items():
        try:
            admin_id_int = int(admin_id_str)
        except ValueError:
            admin_id_int = 0
        for keyword, rule in rules.items():
            mode = rule.get("mode", "contains")
            if mode == "time":
                continue
            ordered_rules.append((_MODE_PRIORITY.get(mode, 9), admin_id_str, admin_id_int, keyword, rule))
    ordered_rules.sort(key=lambda item: item[0])

    rule_matched = False

    for _, admin_id_str, admin_id_int, keyword, rule in ordered_rules:
        response = rule.get("response", "")
        mode = rule.get("mode", "contains")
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
                mark_first_seen("bot", user_id, admin_id_str, keyword, context.user_data)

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

    if not rule_matched and not is_media:
        # Fallback to echoing if it is a text message and no rule matched
        await update.message.reply_text(f"You said: {text}")


async def track_time_autoreply_activity(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Reset inactivity timers for every incoming message, including commands."""
    if not update.message or not update.effective_chat:
        return
    record_time_autoreply_activity(
        chat_id=update.effective_chat.id,
        job_queue=context.job_queue,
    )


# ---------------------------------------------------------------------------
# Admin commands — auto-replies
# ---------------------------------------------------------------------------

async def setreply_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/setreply <keyword> # <response> [# <mode>] [# <delay>] — add or update an auto-reply rule.

    Modes:
      • contains       — reply if keyword is in message (default)
      • match          — reply only on exact match
      • first          — reply only to the user's first message ever
      • time:<duration> — send a message after each period of chat inactivity
                         (formula: d, h, m, s; e.g. time:1d, time:12h, time:30m)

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
    if not is_secretary_authorized(admin_id):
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
            "  • `time:<duration>` or `time # <interval>` — send a message after that much chat inactivity; new messages reset the timer\n"
            "    _Formula: `d` (days), `h` (hours), `m` (minutes), `s` (seconds)_\n"
            "    _Examples: `time:1d`, `time:12h`, `time # 1d`_\n\n"
            "*Delay (after activation):*\n"
            "  How long to wait after activation before sending a one-time reply (NOT a periodic message).\n"
            "  _Formula: `d, h, m, s` (e.g. `3s`, `5s`, `10s`, `1m` or `delay:5s`)_\n"
            "  _In `time` mode, the interval is the inactivity threshold; additional delays are not supported._\n\n"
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
                "• `time` — send a message after chat inactivity (e.g. `time # 1d` or `time:1d`)\n\n"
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
                    "• `time:<duration>` — send a message after chat inactivity (e.g. `time:1d`, `time:12h`)\n\n"
                    "Delay: time to wait before sending (e.g. `3s`, `5s`, `10s`, `1m`)",
                    parse_mode="Markdown",
                )
                return

    if is_time_mode and delay_seconds > 0:
        await update.message.reply_text(
            "❌ Periodic mode uses its interval as the inactivity threshold; an additional delay is not supported."
        )
        return

    replies = load_replies(admin_id)
    action = "updated" if keyword in replies else "added"

    rule_dict = {"response": response, "mode": mode_raw}
    if is_time_mode:
        previous_rule = replies.get(keyword, {})
        previous_deadlines = (
            previous_rule.get("next_send_at", {})
            if previous_rule.get("mode") == "time"
            else {}
        )
        rule_dict["interval"] = interval_seconds
        rule_dict["interval_str"] = interval_str
        rule_dict["next_send_at"] = {
            str(chat_id): time.time() + interval_seconds
            for chat_id in previous_deadlines
        }
        # If no previous deadlines exist (new rule), populate with all registered users from data.txt
        if not rule_dict["next_send_at"]:
            try:
                from handlers.admin import get_known_user_ids
                known_users = get_known_user_ids(exclude_admins=True)
                rule_dict["next_send_at"] = {
                    str(uid): time.time() + interval_seconds
                    for uid in known_users
                }
            except Exception:
                pass
    elif delay_seconds > 0:
        rule_dict["delay"] = delay_seconds
        rule_dict["delay_str"] = delay_str

    replies[keyword] = rule_dict
    save_replies(admin_id, replies)

    if context.job_queue:
        cancel_scheduled_time_job(context.job_queue, admin_id, keyword)
        if is_time_mode:
            now = time.time()
            for chat_id, scheduled_for in rule_dict["next_send_at"].items():
                schedule_time_autoreply(
                    job_queue=context.job_queue,
                    admin_id=admin_id,
                    keyword=keyword,
                    response=response,
                    interval_seconds=interval_seconds,
                    targets=[chat_id],
                    first_delay=max(1, scheduled_for - now),
                    scheduled_for=scheduled_for,
                )

    if is_time_mode:
        record_time_autoreply_activity(
            chat_id=update.effective_chat.id,
            job_queue=context.job_queue,
            admin_id=admin_id,
        )

    mode_emoji = {"contains": "🔍", "match": "🎯", "first": "👋", "time": "⏰"}.get(mode_raw, "")
    logger.info(
        "Auto-reply %s by admin %s: %r -> %r (mode=%s, delay=%s)",
        action, admin_id, keyword, response, mode_raw, delay_str or "0s"
    )

    extra_info = ""
    if is_time_mode:
        extra_info += (
            f"\n⏱ Periodic message (interval): <b>{interval_str}</b> ({interval_seconds}s)\n"
            "💬 A chat's inactivity timer starts after its first message and resets whenever it becomes active again.\n"
            "📨 The message is sent to that chat after the interval, then repeats while the chat remains inactive.\n"
            f"♻️ <i>The job is automatically restored when the bot restarts.</i>"
        )
        if interval_seconds > 86400:
            extra_info += (
                "\n\n⚠️ <b>Telegram Business limitation (&gt; 24h):</b> "
                "In Secretary/Business mode, Telegram closes the reply window after ~24h of user inactivity "
                "(<code>Business_peer_usage_missing</code> / <code>Peer_id_invalid</code>). "
                "Use <code>time:24h</code> (or shorter, e.g. <code>time:12h</code>) for Business chats; "
                "intervals longer than 1 day only work for users who started the bot directly."
            )
    elif delay_seconds > 0:
        extra_info += (
            f"\n⏳ Delay after activation: <b>{delay_str}</b> ({delay_seconds}s)\n"
            f"ℹ️ <i>The message will be sent {delay_str} after activation (one-time reply).</i>\n"
            f"♻️ <i>Pending delays are saved to disk and persist across bot restarts.</i>"
        )

    display_response = html.escape(response.replace("\\n", "\n"))
    await update.message.reply_text(
        f"✅ Response {action}:\n"
        f"🔑 <code>{html.escape(keyword)}</code>\n"
        f"↩️ {display_response}\n"
        f"{mode_emoji} Mode: <code>{mode_raw}</code>"
        f"{extra_info}",
        parse_mode="HTML",
    )


async def delreply_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/delreply <keyword> — remove an auto-reply rule."""
    admin_id = update.effective_user.id
    if not is_secretary_authorized(admin_id):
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
    if not is_secretary_authorized(admin_id):
        await update.effective_message.reply_text("⛔ Not authorized.")
        return

    replies = load_replies(admin_id)

    if not replies:
        await update.effective_message.reply_text("📭 No auto-replies configured.\nUse /setreply to add one.")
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
            interval_str = format_time_formula(rule.get("interval", 86400))
            active_chats = len(rule.get("next_send_at", {}))
            grouped["time"].append((keyword, response, interval_str, active_chats))
        elif mode in grouped:
            grouped[mode].append((keyword, response, delay_str))
        else:
            grouped["other"].append((keyword, response, mode, delay_str))

    lines = ["📋 <b>Auto-replies configured:</b>"]

    if grouped["time"]:
        lines.append(f"\n<b>{mode_titles['time']}</b>")
        for keyword, response, interval_str, active_chats in grouped["time"]:
            lines.append(
                f"  🔑 <code>{html.escape(keyword)}</code> "
                f"(after <b>{interval_str}</b> inactive | {active_chats} active chat(s))"
            )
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

    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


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
    if not is_secretary_authorized(admin_id):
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
    if not is_secretary_authorized(admin_id):
        await update.effective_message.reply_text("⛔ Not authorized.")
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

    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def deletevar_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/deletevar <name> — remove a custom variable."""
    admin_id = update.effective_user.id
    if not is_secretary_authorized(admin_id):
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
    """/resetfirst [user_id|all] — reset the 'first message seen' state so 'first' rules fire again.

    Resets both the normal bot chat state and the business/secretary chat state.

    Usage:
      /resetfirst              — reset YOUR OWN first-seen state (for testing)
      /resetfirst <user_id>    — reset a specific user's first-seen state
      /resetfirst all          — reset first-seen state for ALL users
    """
    caller_id = update.effective_user.id
    if not is_secretary_authorized(caller_id):
        await update.effective_message.reply_text("⛔ Not authorized.")
        return

    app = context.application
    if context.args:
        arg = context.args[0].strip().lower()
        if arg == "all":
            clear_first_seen(target_user_id=None, app=app, caller_user_data=context.user_data)
            await update.effective_message.reply_text(
                "✅ First-seen state reset for <b>all users</b> (bot chat + business chat).\n"
                "The next non-command message from any user will trigger 'first' rules again.",
                parse_mode="HTML",
            )
            return

        try:
            target_user_id = int(arg)
        except ValueError:
            await update.effective_message.reply_text("❌ Invalid user ID. Usage: /resetfirst [user_id|all]")
            return

        clear_first_seen(
            target_user_id=target_user_id,
            app=app,
            caller_user_data=context.user_data if target_user_id == caller_id else None,
        )
        await update.effective_message.reply_text(
            f"✅ First-seen state reset for user `{target_user_id}`.\n"
            "Both bot-chat and business-chat states cleared.",
            parse_mode="Markdown",
        )
    else:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        clear_first_seen(
            target_user_id=caller_id,
            app=app,
            caller_user_data=context.user_data,
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Reset All Users (Bot + Business)", callback_data="autoreply_resetfirst_all")]
        ])
        await update.effective_message.reply_text(
            f"✅ Your own first-seen state (<code>{caller_id}</code>) has been reset.\n\n"
            "💡 <i>Testing Telegram Business from another account?</i>\n"
            "Use <code>/resetfirst &lt;user_id&gt;</code>, <code>/resetfirst all</code>, or tap the button below.",
            parse_mode="HTML",
            reply_markup=kb,
        )


async def resetfirst_all_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button to reset first-seen state for all users."""
    query = update.callback_query
    if not query:
        return
    if not is_secretary_authorized(query.from_user.id):
        await query.answer("⛔ Not authorized.", show_alert=True)
        return

    clear_first_seen(target_user_id=None, app=context.application, caller_user_data=context.user_data)
    await query.answer("All users reset ✅")
    if query.message:
        try:
            await query.message.edit_text(
                "✅ First-seen state reset for <b>all users</b> (bot chat + business chat).\n"
                "The next non-command message from any user will trigger 'first' rules again.",
                parse_mode="HTML",
            )
        except Exception:
            pass
