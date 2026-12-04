import asyncio
import json
import os
import re
import time
import urllib.request
from utils.logger import get_logger

logger = get_logger(__name__)

DATA_DIR = "data"
VARS_FILE = os.path.join(DATA_DIR, "variables.json")


# ---------------------------------------------------------------------------
# Persistence helpers — custom variables
# ---------------------------------------------------------------------------

def _load_vars() -> dict:
    """Load variables file: { "admin_id": { "var_name": "value" } }"""
    try:
        with open(VARS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_vars(data: dict) -> None:
    """Persist variables dict to disk."""
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(VARS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_vars(admin_id: int) -> dict:
    """Return the variable map for a specific admin."""
    return _load_vars().get(str(admin_id), {})


def set_var(admin_id: int, name: str, value: str) -> None:
    """Set (or update) a custom variable for an admin."""
    data = _load_vars()
    key = str(admin_id)
    if key not in data:
        data[key] = {}
    data[key][name] = value
    _save_vars(data)
    logger.info("Variable set by admin %s: $%s = %r", admin_id, name, value)


def delete_var(admin_id: int, name: str) -> bool:
    """Delete a custom variable. Returns True if it existed."""
    data = _load_vars()
    key = str(admin_id)
    if key in data and name in data[key]:
        del data[key][name]
        if not data[key]:
            del data[key]
        _save_vars(data)
        logger.info("Variable deleted by admin %s: $%s", admin_id, name)
        return True
    return False


# ---------------------------------------------------------------------------
# Variable interpolation
# ---------------------------------------------------------------------------

# Built-in variables resolved from Telegram user object.
_USER_VAR_MAP = {
    "first_name": lambda u: (getattr(u, "first_name", "") or getattr(u, "username", "") or "") if u else "",
    "name":       lambda u: (getattr(u, "first_name", "") or getattr(u, "username", "") or "") if u else "",
    "nome":       lambda u: (getattr(u, "first_name", "") or getattr(u, "username", "") or "") if u else "",
    "firstname":  lambda u: (getattr(u, "first_name", "") or getattr(u, "username", "") or "") if u else "",
    "last_name":  lambda u: (getattr(u, "last_name", "") or "") if u else "",
    "lastname":   lambda u: (getattr(u, "last_name", "") or "") if u else "",
    "cognome":    lambda u: (getattr(u, "last_name", "") or "") if u else "",
    "username":   lambda u: (getattr(u, "username", "") or "") if u else "",
    "id":         lambda u: str(getattr(u, "id", "")) if u else "",
    "full_name":  lambda u: (getattr(u, "full_name", "") or getattr(u, "first_name", "") or "") if u else "",
    "fullname":   lambda u: (getattr(u, "full_name", "") or getattr(u, "first_name", "") or "") if u else "",
    "language":   lambda u: (getattr(u, "language_code", "") or "") if u else "",
    "lingua":     lambda u: (getattr(u, "language_code", "") or "") if u else "",
    "user":       lambda u: (f"@{u.username}" if getattr(u, "username", None) else (getattr(u, "first_name", "") or str(getattr(u, "id", "")))) if u else "",
    "utente":     lambda u: (f"@{u.username}" if getattr(u, "username", None) else (getattr(u, "first_name", "") or str(getattr(u, "id", "")))) if u else "",
}


def resolve_variables(text: str, admin_id: int, user) -> str:
    """Replace $variable or {variable} placeholders in *text* and return the interpolated string.

    Resolution order (first match wins):
      1. Built-in user variables  ($user, $first_name, $last_name, $username, $id, $full_name, $language, etc.)
      2. Custom admin variables   (set via /setvar)
      3. Global fallback across any admin variables if not found under admin_id
      4. Unknown variables        -> replaced with empty string (except currency amounts like $100)

    Parameters
    ----------
    text:     The template string, e.g. "Ciao $username!"
    admin_id: ID of the admin who owns the reply rule
    user:     telegram.User object of the person who sent the message
    """
    if not text or ("$" not in text and "{" not in text):
        return text or ""

    custom_vars = get_vars(admin_id)
    custom_vars_lower = {k.lower(): v for k, v in custom_vars.items()}

    def replacer(m: re.Match) -> str:
        var_name = m.group(1) or m.group(2)
        if not var_name:
            return m.group(0)

        # Preserve currency amounts like $10, $100, $50
        if var_name.isdigit():
            return m.group(0)

        v_lower = var_name.lower()

        # 1. Built-in user variable
        if v_lower in _USER_VAR_MAP:
            try:
                res = _USER_VAR_MAP[v_lower](user)
                return str(res) if res is not None else ""
            except Exception:
                return ""

        # 2. Custom admin variable (exact or case-insensitive)
        if var_name in custom_vars:
            return str(custom_vars[var_name])
        if v_lower in custom_vars_lower:
            return str(custom_vars_lower[v_lower])

        # 3. Fallback across all admins in case admin_id was different or shared
        all_v = _load_vars()
        for a_vars in all_v.values():
            if isinstance(a_vars, dict):
                for k, v in a_vars.items():
                    if k.lower() == v_lower:
                        return str(v)

        # 4. Unknown -> empty string, silent
        logger.debug("Unknown variable $%s in reply template", var_name)
        return ""

    pattern = r"\$\{?([a-zA-Z0-9_]+)\}?|\{([a-zA-Z0-9_]+)\}"
    return re.sub(pattern, replacer, text)


# ---------------------------------------------------------------------------
# Media extraction and resolution
# ---------------------------------------------------------------------------

MEDIA_KEYWORDS = {
    "media", "photo", "image", "file", "document", "doc",
    "video", "audio", "voice", "animation", "sticker",
    "foto", "immagine", "documento", "filmato", "musica", "canzone", "adesivo", "voce"
}

MEDIA_FAMILY_ALIASES = {
    "photo": ("photo", "foto", "image", "immagine", "media"),
    "foto": ("photo", "foto", "image", "immagine", "media"),
    "image": ("photo", "foto", "image", "immagine", "media"),
    "immagine": ("photo", "foto", "image", "immagine", "media"),
    "document": ("document", "documento", "doc", "file", "media"),
    "documento": ("document", "documento", "doc", "file", "media"),
    "doc": ("document", "documento", "doc", "file", "media"),
    "file": ("file", "document", "documento", "doc", "media"),
    "video": ("video", "filmato", "media"),
    "filmato": ("video", "filmato", "media"),
    "audio": ("audio", "voice", "musica", "canzone", "voce", "media"),
    "voice": ("voice", "audio", "voce", "musica", "media"),
    "animation": ("animation", "gif", "media"),
    "sticker": ("sticker", "adesivo"),
    "media": ("media", "photo", "foto", "image", "file", "document", "video", "audio"),
}

MEDIA_EXTENSIONS = {
    "photo": {".jpg", ".jpeg", ".png", ".webp", ".bmp"},
    "video": {".mp4", ".mov", ".avi", ".mkv", ".webm"},
    "audio": {".mp3", ".wav", ".m4a", ".flac", ".aac"},
    "voice": {".ogg", ".oga"},
    "animation": {".gif"},
    "document": {
        ".pdf", ".zip", ".tar", ".gz", ".7z", ".rar",
        ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".txt", ".csv", ".json", ".xml"
    },
}


def get_message_media(msg) -> tuple[str, str] | None:
    """Extract (media_type, file_id) from a Telegram Message or its replied message."""
    if not msg:
        return None

    # Check the message itself first, then the replied message if available
    targets = [msg]
    reply = getattr(msg, "reply_to_message", None)
    if reply:
        targets.append(reply)

    for m in targets:
        photo_list = getattr(m, "photo", None)
        if photo_list:
            # Telegram photos come as a list of sizes; the last one is the largest
            return ("photo", photo_list[-1].file_id)
        if getattr(m, "document", None):
            return ("document", m.document.file_id)
        if getattr(m, "video", None):
            return ("video", m.video.file_id)
        if getattr(m, "audio", None):
            return ("audio", m.audio.file_id)
        if getattr(m, "voice", None):
            return ("voice", m.voice.file_id)
        if getattr(m, "animation", None):
            return ("animation", m.animation.file_id)
        if getattr(m, "video_note", None):
            return ("video_note", m.video_note.file_id)
        if getattr(m, "sticker", None):
            return ("sticker", m.sticker.file_id)

    return None


def parse_media_value(val: str) -> tuple[str, str] | None:
    """Check if a string represents a media value and return (media_type, source).

    Supported formats:
      - Prefix: 'photo:<source>', 'doc:<source>', 'document:<source>', 'file:<source>',
                'video:<source>', 'audio:<source>', 'voice:<source>', 'animation:<source>',
                'sticker:<source>'
      - Local files: existing filesystem path with media extensions (or located in data/)
      - HTTP/HTTPS URLs: with media extensions
      - Telegram file IDs: strings of length >= 15 matching base64/url-safe chars
    """
    if not isinstance(val, str):
        return None
    val = val.strip()
    if not val:
        return None

    # Handle combined local_path#file_id or local_path|file_id
    if "#" in val and not val.startswith("http"):
        parts = val.split("#", 1)
        if os.path.isfile(parts[0]):
            val = parts[0]
        elif len(parts[1]) >= 15:
            val = parts[1]
    elif "|" in val and not val.startswith("http"):
        parts = val.split("|", 1)
        if os.path.isfile(parts[0]):
            val = parts[0]
        elif len(parts[1]) >= 15:
            val = parts[1]

    # 1. Explicit prefix: photo:..., doc:..., document:..., file:..., video:..., audio:...
    prefixes = {
        "photo:": "photo",
        "image:": "photo",
        "foto:": "photo",
        "immagine:": "photo",
        "doc:": "document",
        "document:": "document",
        "documento:": "document",
        "file:": "document",
        "video:": "video",
        "filmato:": "video",
        "audio:": "audio",
        "voice:": "voice",
        "animation:": "animation",
        "gif:": "animation",
        "sticker:": "sticker",
        "adesivo:": "sticker",
    }
    for prefix, mtype in prefixes.items():
        if val.lower().startswith(prefix):
            source = val[len(prefix):].strip()
            if source:
                return (mtype, source)

    # 2. Local filesystem file (or resolvable within DATA_DIR)
    resolved_path = None
    if os.path.isfile(val):
        resolved_path = val
    else:
        # Try finding in DATA_DIR
        candidate1 = os.path.join(DATA_DIR, val).replace("\\", "/")
        if os.path.isfile(candidate1):
            resolved_path = candidate1
        elif val.startswith(("data/", "data\\")):
            candidate2 = os.path.join(DATA_DIR, val[5:]).replace("\\", "/")
            if os.path.isfile(candidate2):
                resolved_path = candidate2
        if not resolved_path:
            base = os.path.basename(val)
            for root, _, files in os.walk(DATA_DIR):
                if base in files:
                    resolved_path = os.path.join(root, base).replace("\\", "/")
                    break

    if resolved_path and os.path.isfile(resolved_path):
        ext = os.path.splitext(resolved_path)[1].lower()
        for mtype, exts in MEDIA_EXTENSIONS.items():
            if ext in exts:
                return (mtype, resolved_path)
        return ("document", resolved_path)

    # 3. HTTP / HTTPS URL
    if val.startswith(("http://", "https://")):
        path_without_query = val.split("?")[0].lower()
        ext = os.path.splitext(path_without_query)[1]
        for mtype, exts in MEDIA_EXTENSIONS.items():
            if ext in exts:
                return (mtype, val)
        # Web URLs without a media extension (e.g. https://linktr.ee/..., https://google.com)
        # are plain links / text variables, NOT media attachments.
        return None

    # 4. Known media file extension even if file is missing locally (e.g. Docker path or remote backup)
    path_without_query = val.split("?")[0].lower()
    ext = os.path.splitext(path_without_query)[1]
    if ext:
        for mtype, exts in MEDIA_EXTENSIONS.items():
            if ext in exts:
                return (mtype, val)

    # 5. Raw Telegram File IDs
    # Telegram file_ids are alphanumeric strings with - and _, typically >= 15 chars, without whitespace or slashes
    if len(val) >= 15 and re.match(r"^[A-Za-z0-9_-]+$", val):
        if val.startswith("AgAC"):
            return ("photo", val)
        elif val.startswith(("BQAC", "BAAC")):
            return ("document", val)
        # Default raw Telegram file_id to photo
        return ("photo", val)

    return None


def extract_media_and_caption(
    template: str,
    admin_id: int,
    user,
    incoming_message=None,
) -> tuple[dict | None, str]:
    """Inspect *template* for media variable placeholders.

    If found:
      - Resolves media from incoming_message (dynamic) or custom admin vars (static).
      - Strips the media placeholder from the template.
      - Resolves all remaining variables (e.g. $user, $first_name) in the caption text.
      - Returns (media_dict, resolved_caption) where media_dict is {'type': ..., 'source': ...}.

    If no media is found:
      - Returns (None, resolve_variables(template, admin_id, user)).
    """
    template = (template or "").replace("\\n", "\n")
    if not template or ("$" not in template and "{" not in template):
        return None, resolve_variables(template, admin_id, user)

    custom_vars = get_vars(admin_id)
    custom_vars_lower = {k.lower(): v for k, v in custom_vars.items()}
    incoming_media = get_message_media(incoming_message)

    # Find all variables in template in order of appearance
    matches = list(re.finditer(r"\$\{?([a-zA-Z0-9_]+)\}?|\{([a-zA-Z0-9_]+)\}", template))
    vars_found = [(m.group(1) or m.group(2)) for m in matches if (m.group(1) or m.group(2))]

    media_dict = None
    target_var_name = None

    for var_name in vars_found:
        if var_name.isdigit():
            continue
        v_lower = var_name.lower()

        # Check A: Built-in media variable ($media, $photo, $file, etc.)
        if v_lower in MEDIA_KEYWORDS:
            if incoming_media:
                in_type, in_source = incoming_media
                if v_lower == "media":
                    media_dict = {"type": in_type, "source": in_source}
                    target_var_name = var_name
                    break
                elif v_lower in ("photo", "image") and in_type in ("photo", "animation"):
                    media_dict = {"type": in_type, "source": in_source}
                    target_var_name = var_name
                    break
                elif v_lower in ("file", "document", "doc") and in_type == "document":
                    media_dict = {"type": in_type, "source": in_source}
                    target_var_name = var_name
                    break
                elif v_lower == "video" and in_type in ("video", "video_note"):
                    media_dict = {"type": in_type, "source": in_source}
                    target_var_name = var_name
                    break
                elif v_lower in ("audio", "voice") and in_type in ("audio", "voice"):
                    media_dict = {"type": in_type, "source": in_source}
                    target_var_name = var_name
                    break
                elif v_lower == "sticker" and in_type == "sticker":
                    media_dict = {"type": in_type, "source": in_source}
                    target_var_name = var_name
                    break
                else:
                    # Specific keyword did not strictly match, but incoming media exists: use it
                    media_dict = {"type": in_type, "source": in_source}
                    target_var_name = var_name
                    break

            # If no incoming media, check if admin configured a custom variable with this name or alias
            val_to_check = custom_vars.get(var_name) or custom_vars_lower.get(v_lower)

            # Check family aliases (e.g. photo -> foto, image, media)
            if not val_to_check and v_lower in MEDIA_FAMILY_ALIASES:
                for alias in MEDIA_FAMILY_ALIASES[v_lower]:
                    candidate = custom_vars.get(alias) or custom_vars_lower.get(alias)
                    if candidate:
                        cand_parsed = parse_media_value(candidate)
                        if cand_parsed:
                            val_to_check = candidate
                            break

            # Fallback across all admin custom variables for any matching media
            if not val_to_check:
                for c_k, c_v in custom_vars.items():
                    cand_parsed = parse_media_value(c_v)
                    if cand_parsed:
                        cand_type = cand_parsed[0]
                        if v_lower in ("media", "all") or cand_type == v_lower or (v_lower in ("photo", "foto", "image") and cand_type == "photo"):
                            val_to_check = c_v
                            break

            # Global fallback across all admins
            if not val_to_check:
                for a_vars in _load_vars().values():
                    if isinstance(a_vars, dict):
                        for alias in MEDIA_FAMILY_ALIASES.get(v_lower, (v_lower,)):
                            if alias in a_vars or alias.lower() in [k.lower() for k in a_vars]:
                                for k, v in a_vars.items():
                                    if k.lower() == alias.lower():
                                        cand_parsed = parse_media_value(v)
                                        if cand_parsed:
                                            val_to_check = v
                                            break
                                if val_to_check:
                                    break
                    if val_to_check:
                        break

            if val_to_check:
                parsed = parse_media_value(val_to_check)
                if parsed:
                    media_dict = {"type": parsed[0], "source": parsed[1]}
                    target_var_name = var_name
                    break

            # If $media was used but neither incoming media nor custom variable exists:
            target_var_name = var_name
            logger.warning("No media source available for $%s in template: %r", var_name, template)
            break

        # Check B: Custom variable that holds a media value
        val_to_check = custom_vars.get(var_name) or custom_vars_lower.get(v_lower)
        if not val_to_check:
            for a_vars in _load_vars().values():
                if isinstance(a_vars, dict):
                    for k, v in a_vars.items():
                        if k.lower() == v_lower:
                            val_to_check = v
                            break
                    if val_to_check:
                        break

        if val_to_check:
            parsed = parse_media_value(val_to_check)
            if parsed:
                media_dict = {"type": parsed[0], "source": parsed[1]}
                target_var_name = var_name
                break

    # Strip the media placeholder from the template to form the caption
    if target_var_name:
        p_esc = re.escape(target_var_name)
        var_pattern = rf"(?:\$\{{?{p_esc}\}}?|\{{{p_esc}\}})"
        cleaned_text = re.sub(rf"^{var_pattern}\s*", "", template, flags=re.IGNORECASE)
        if cleaned_text == template:
            cleaned_text = re.sub(rf"\s*{var_pattern}", "", template, flags=re.IGNORECASE)
        cleaned_text = cleaned_text.strip()
    else:
        cleaned_text = template

    # Resolve all remaining user & text variables in the caption
    resolved_caption = resolve_variables(cleaned_text, admin_id, user)

    # Telegram caption limit is 1024 characters
    if media_dict and len(resolved_caption) > 1024:
        resolved_caption = resolved_caption[:1021] + "..."

    return media_dict, resolved_caption


# ---------------------------------------------------------------------------
# Media persistence helpers — user folders in data/<user_id>/
# ---------------------------------------------------------------------------

def get_user_folder(user_id: int | str) -> str:
    """Return the folder path for a specific user ID under data/, creating it if needed."""
    folder = os.path.join(DATA_DIR, str(user_id))
    os.makedirs(folder, exist_ok=True)
    return folder


async def save_user_media(
    bot,
    user_id: int | str,
    file_id: str,
    media_type: str = "photo",
    file_name: str | None = None,
) -> str:
    """Download Telegram media and persist to disk in data/<user_id>/<filename>.

    Returns the normalized local file path (e.g. 'data/2075258859/profile_photo.jpg').
    Falls back to 'media_type:file_id' if download fails.
    """
    user_dir = get_user_folder(user_id)

    try:
        tg_file = await bot.get_file(file_id)
        remote_path = getattr(tg_file, "file_path", "") or ""
        ext = os.path.splitext(remote_path)[1].lower()
        if not ext:
            if media_type in ("photo", "image"):
                ext = ".jpg"
            elif media_type == "video":
                ext = ".mp4"
            elif media_type in ("audio", "voice"):
                ext = ".ogg"
            elif media_type in ("animation", "gif"):
                ext = ".gif"
            elif media_type == "sticker":
                ext = ".webp"
            else:
                ext = ".dat"

        if file_name:
            clean_name = re.sub(r'[^\w\-_\.]', '_', file_name)
            if not clean_name.lower().endswith(ext):
                clean_name = f"{clean_name}{ext}"
        else:
            timestamp = int(time.time())
            uid = getattr(tg_file, "file_unique_id", "file")
            clean_name = f"{media_type}_{timestamp}_{uid}{ext}"

        local_path = os.path.join(user_dir, clean_name).replace("\\", "/")
        await tg_file.download_to_drive(custom_path=local_path)
        logger.info("Saved %s for user %s to: %s (file_id=%s)", media_type, user_id, local_path, file_id)
        return f"{local_path}#{file_id}"
    except Exception as e:
        logger.error("Failed to download media %s for user %s: %s", file_id, user_id, e)
        return f"{media_type}:{file_id}"


async def save_url_media(
    user_id: int | str,
    url: str,
    file_name: str | None = None,
) -> str | None:
    """Download media from an HTTP/HTTPS URL and save to data/<user_id>/<filename>.

    Returns the local path or None on failure.
    """
    user_dir = get_user_folder(user_id)

    try:
        path_without_query = url.split("?")[0].lower()
        ext = os.path.splitext(path_without_query)[1]
        if not ext:
            ext = ".jpg"

        if file_name:
            clean_name = re.sub(r'[^\w\-_\.]', '_', file_name)
            if not clean_name.lower().endswith(ext):
                clean_name = f"{clean_name}{ext}"
        else:
            clean_name = f"media_{int(time.time())}{ext}"

        local_path = os.path.join(user_dir, clean_name).replace("\\", "/")
        loop = asyncio.get_running_loop()

        def _download():
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp, open(local_path, "wb") as out:
                out.write(resp.read())

        await loop.run_in_executor(None, _download)
        logger.info("Downloaded URL media for user %s to: %s", user_id, local_path)
        return local_path
    except Exception as e:
        logger.error("Failed to download URL media %r for user %s: %s", url, user_id, e)
        return None


async def sync_remote_variable_media(bot) -> None:
    """Scan variables.json and download any remote Telegram file_ids or URLs to data/<user_id>/."""
    data = _load_vars()
    modified = False

    for user_id_str, user_vars in data.items():
        if not isinstance(user_vars, dict):
            continue
        for var_name, val in list(user_vars.items()):
            if not isinstance(val, str):
                continue
            parsed = parse_media_value(val)
            if not parsed:
                continue

            mtype, source = parsed
            # If source is already a local existing file, normalize path and continue
            if isinstance(source, str) and os.path.isfile(source):
                normalized = source.replace("\\", "/")
                if normalized != val:
                    user_vars[var_name] = normalized
                    modified = True
                continue

            # If it's a Telegram file_id (starts with AgAC, BQAC, BAAC or length >= 20 without spaces and not a URL)
            if isinstance(source, str) and len(source) >= 20 and not re.search(r"\s", source) and not source.startswith(("http://", "https://")):
                user_dir = get_user_folder(user_id_str)
                ext = ".jpg" if mtype in ("photo", "image") else ".dat"
                candidate = os.path.join(user_dir, f"{var_name}{ext}").replace("\\", "/")
                if os.path.isfile(candidate):
                    user_vars[var_name] = candidate
                    modified = True
                    continue

                local_path = await save_user_media(
                    bot=bot,
                    user_id=user_id_str,
                    file_id=source,
                    media_type=mtype,
                    file_name=var_name,
                )
                if local_path and os.path.isfile(local_path):
                    user_vars[var_name] = local_path
                    modified = True

    if modified:
        _save_vars(data)
        logger.info("Synchronized existing variable media to local disk in data/<user_id>/")


