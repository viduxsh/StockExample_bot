import html
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from config import (
    ADMIN_IDS,
    get_config,
    get_secretary_allowed_users,
    is_secretary_enabled,
)
from utils.logger import get_logger

logger = get_logger(__name__)

# Track chat IDs that previously received scoped Telegram commands so revoked users can be cleared
_SCOPED_SECRETARY_CHATS: set[int] = set()

USER_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Welcome message and contextual menu"),
    BotCommand("menu", "Open the contextual menu"),
    BotCommand("help", "Show available commands"),
    BotCommand("feedback", "Submit interactive feedback"),
    BotCommand("timer", "Set a timer (e.g. 10s, 5m)"),
    BotCommand("buy", "Test payment flow"),
    BotCommand("dynamic", "Generate and send a dynamic file"),
    BotCommand("album", "Send a photo album"),
    BotCommand("format", "MarkdownV2 formatting example"),
]

SECRETARY_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Secretary menu and user features"),
    BotCommand("menu", "Open secretary contextual menu"),
    BotCommand("secretary", "Secretary mode status and controls"),
    BotCommand("setreply", "Add or edit an auto-reply rule"),
    BotCommand("delreply", "Delete an auto-reply rule"),
    BotCommand("listreplies", "List configured auto-reply rules"),
    BotCommand("setvar", "Set a text or media variable"),
    BotCommand("listvar", "List custom variables"),
    BotCommand("deletevar", "Delete a custom variable"),
    BotCommand("resetfirst", "Reset first-message seen state"),
    BotCommand("help", "Secretary and user command guide"),
]

ADMIN_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Main divided menu (Admin / Secretary / User)"),
    BotCommand("menu", "Open divided menu by role"),
    BotCommand("help", "Complete command reference"),
    BotCommand("stats", "Statistics and log downloads"),
    BotCommand("log", "Download log files"),
    BotCommand("users", "List registered users"),
    BotCommand("ip", "Show server public IP"),
    BotCommand("config", "Edit .env configuration settings"),
    BotCommand("broadcast", "Send a broadcast to all users"),
    BotCommand("secretary", "Manage secretary mode and allowed users"),
    BotCommand("setreply", "Add or edit an auto-reply rule"),
    BotCommand("delreply", "Delete an auto-reply rule"),
    BotCommand("listreplies", "List configured auto-reply rules"),
    BotCommand("setvar", "Set a text or media variable"),
    BotCommand("listvar", "List custom variables"),
    BotCommand("deletevar", "Delete a custom variable"),
    BotCommand("resetfirst", "Reset first-message seen state"),
    BotCommand("restart", "Restart the bot cleanly"),
    BotCommand("shutdown", "Shut down the bot cleanly"),
]


def get_user_role(user_id: int | None) -> str:
    """Return 'admin', 'secretary', or 'user' for the given Telegram user ID."""
    if not user_id:
        return "user"
    if user_id in ADMIN_IDS:
        return "admin"
    if user_id in get_secretary_allowed_users():
        return "secretary"
    return "user"


async def sync_bot_commands(bot, removed_user_ids: set[int] | None = None) -> None:
    """Synchronize Telegram's contextual `/` command menus per role scope."""
    global _SCOPED_SECRETARY_CHATS

    try:
        await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
    except Exception as e:
        logger.warning("Failed to set default bot commands: %s", e)

    allowed_non_admins = get_secretary_allowed_users() - set(ADMIN_IDS)

    # Clear custom scope for users removed from secretary access
    to_clear = (_SCOPED_SECRETARY_CHATS - allowed_non_admins) | set(removed_user_ids or set())
    for uid in to_clear:
        if uid in ADMIN_IDS:
            continue
        try:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=uid))
        except Exception as e:
            logger.debug("Could not delete scoped commands for %s: %s", uid, e)

    for uid in allowed_non_admins:
        try:
            await bot.set_my_commands(SECRETARY_COMMANDS, scope=BotCommandScopeChat(chat_id=uid))
        except Exception as e:
            logger.debug("Could not set secretary commands for chat %s: %s", uid, e)

    for aid in ADMIN_IDS:
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=aid))
        except Exception as e:
            logger.debug("Could not set admin commands for chat %s: %s", aid, e)

    _SCOPED_SECRETARY_CHATS = set(allowed_non_admins)
    logger.info(
        "Contextual Telegram command menus synced (admins=%d, secretary=%d).",
        len(ADMIN_IDS),
        len(allowed_non_admins),
    )


def build_contextual_menu(user_id: int, section: str = "main", is_paused: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    """Build role-aware contextual menu text and inline keyboard.

    - 'admin': divided hub with Admin / Secretary / User sections.
    - 'secretary': contextual Secretary + User menu (no Admin controls).
    - 'user': User features only.
    """
    role = get_user_role(user_id)
    bot_name = html.escape(get_config("BOT_NAME").strip() or "StockExample", quote=False)
    bot_version = html.escape(get_config("BOT_VERSION").strip() or "v1.0", quote=False)

    # Enforce role access boundaries on requested sections
    if section == "admin" and role != "admin":
        section = "main"
    if section == "secretary" and role not in ("admin", "secretary"):
        section = "main"

    if section == "admin" and role == "admin":
        text = (
            f"🛡️ <b>Admin Area — {bot_name}</b> <code>{bot_version}</code>\n"
            "──────────────────────\n"
            "<b>📊 Monitoring &amp; Logs:</b>\n"
            "• <code>/stats</code> — Statistics and log downloads\n"
            "• <code>/log [bot|err|txt|users|op]</code> — Download a log file\n"
            "• <code>/users</code> — Registered users list\n"
            "• <code>/ip</code> — Server public IP\n\n"
            "<b>⚙️ System &amp; Broadcasts:</b>\n"
            "• <code>/config</code> — Edit <code>.env</code> configuration\n"
            "• <code>/broadcast &lt;msg&gt;</code> — Send a message to all users\n"
            "• <code>/restart</code> / <code>/shutdown</code> — Bot lifecycle control"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📊 Stats & Logs", callback_data="menu_action_stats"),
                InlineKeyboardButton("🛠️ Settings (.env)", callback_data="admin_config_panel"),
            ],
            [
                InlineKeyboardButton("👥 Users", callback_data="menu_action_users"),
                InlineKeyboardButton("🌐 Server IP", callback_data="admin_ip"),
            ],
            [
                InlineKeyboardButton("📢 Broadcast", callback_data="admin_broadcast_prompt"),
                InlineKeyboardButton("💼 Go to Secretary", callback_data="menu_section_secretary"),
            ],
            [
                InlineKeyboardButton("🔙 Main Divided Menu", callback_data="menu_section_main"),
            ],
        ])
        return text, kb

    if section == "secretary" and role in ("admin", "secretary"):
        global_status = "🟢 Active" if is_secretary_enabled() else "🔴 Disabled"
        personal_status = "⏸️ Paused" if is_paused else "▶️ Active"
        admin_hint = (
            "\n<b>👥 Access Management (Admin):</b>\n"
            "• <code>/secretary add &lt;id&gt;</code> / <code>del &lt;id&gt;</code>\n"
            "• <code>/secretary toggle</code>\n"
            if role == "admin"
            else ""
        )
        text = (
            "💼 <b>Secretary Area (Telegram Business)</b>\n"
            "──────────────────────\n"
            f"<b>Global status:</b> {global_status} | <b>Your status:</b> {personal_status}\n\n"
            "<b>🤖 Auto-Replies:</b>\n"
            "• <code>/setreply kw # response [# mode] [# delay]</code>\n"
            "• <code>/listreplies</code> / <code>/delreply kw</code>\n"
            "• <code>/resetfirst [user_id|all]</code>\n\n"
            "<b>📎 Variables &amp; Media:</b>\n"
            "• <code>/setvar name value</code> (or reply to photo/file)\n"
            "• <code>/listvar</code> / <code>/deletevar name</code>"
            f"{admin_hint}"
        )
        rows = [
            [
                InlineKeyboardButton("💼 Secretary Panel", callback_data="menu_action_secretary"),
                InlineKeyboardButton("📋 Replies", callback_data="menu_action_listreplies"),
            ],
            [
                InlineKeyboardButton("📦 Variables", callback_data="menu_action_listvar"),
                InlineKeyboardButton(
                    "▶️ Resume" if is_paused else "⏸️ Pause Secretary",
                    callback_data="menu_action_sec_pause",
                ),
            ],
        ]
        if role == "admin":
            rows.append([
                InlineKeyboardButton("🛡️ Go to Admin", callback_data="menu_section_admin"),
                InlineKeyboardButton("🔙 Main Divided Menu", callback_data="menu_section_main"),
            ])
        else:
            rows.append([
                InlineKeyboardButton("👤 User Features", callback_data="menu_section_user"),
                InlineKeyboardButton("🔙 Secretary Menu", callback_data="menu_section_main"),
            ])
        return text, InlineKeyboardMarkup(rows)

    if section == "user" or role == "user":
        text = (
            f"👤 <b>User Menu — {bot_name}</b> <code>{bot_version}</code>\n"
            "──────────────────────\n"
            "• <code>/start</code> — Welcome message\n"
            "• <code>/help</code> — Command reference\n"
            "• <code>/feedback</code> — Interactive survey\n"
            "• <code>/timer &lt;duration&gt;</code> — Set a timer (e.g. <code>/timer 10s</code>, <code>1m</code>)\n"
            "• <code>/buy</code> — Test Telegram payments\n"
            "• <code>/dynamic</code> — Generate a file on the fly\n"
            "• <code>/album</code> — Photo album example\n"
            "• <code>/format</code> — MarkdownV2 formatting"
        )
        rows = [
            [
                InlineKeyboardButton("📁 Dynamic File", callback_data="menu_action_dynamic"),
                InlineKeyboardButton("🖼️ Album", callback_data="menu_action_album"),
            ],
            [
                InlineKeyboardButton("✨ Formatting", callback_data="menu_action_format"),
                InlineKeyboardButton("❓ Help (/help)", callback_data="menu_action_help"),
            ],
        ]
        if role in ("admin", "secretary"):
            rows.append([InlineKeyboardButton("🔙 Back to Main Menu", callback_data="menu_section_main")])
        return text, InlineKeyboardMarkup(rows)

    # Default "main" view for Admin (divided) or Secretary
    if role == "admin":
        text = (
            f"🎛️ <b>Divided Contextual Menu — {bot_name}</b> <code>{bot_version}</code>\n"
            "──────────────────────\n"
            "Detected role: <b>🛡️ Administrator</b>\n"
            "Choose a section below:\n\n"
            "• <b>🛡️ Admin</b>: statistics, logs, users, <code>.env</code> settings, broadcast, restart/shutdown.\n"
            "• <b>💼 Secretary</b>: authorized users, auto-replies, variables/media, and Telegram Business status.\n"
            "• <b>👤 User</b>: public bot commands and demos."
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🛡️ Admin Section", callback_data="menu_section_admin"),
                InlineKeyboardButton("💼 Secretary Section", callback_data="menu_section_secretary"),
            ],
            [
                InlineKeyboardButton("👤 User Section", callback_data="menu_section_user"),
                InlineKeyboardButton("❓ Help (/help)", callback_data="menu_action_help"),
            ],
        ])
        return text, kb

    # Default "main" view for Secretary-authorized users
    global_status = "🟢 Active" if is_secretary_enabled() else "🔴 Disabled"
    personal_status = "⏸️ Paused" if is_paused else "▶️ Active"
    text = (
        f"💼 <b>Secretary Menu — {bot_name}</b> <code>{bot_version}</code>\n"
        "──────────────────────\n"
        "Detected role: <b>💼 Authorized Secretary User</b>\n"
        f"Global status: {global_status} | Your secretary: {personal_status}\n\n"
        "Manage your auto-reply rules, media variables, and Telegram Business connection here."
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💼 Secretary Panel", callback_data="menu_action_secretary"),
            InlineKeyboardButton("📋 My Replies", callback_data="menu_action_listreplies"),
        ],
        [
            InlineKeyboardButton("📦 My Variables", callback_data="menu_action_listvar"),
            InlineKeyboardButton(
                "▶️ Resume Secretary" if is_paused else "⏸️ Pause Secretary",
                callback_data="menu_action_sec_pause",
            ),
        ],
        [
            InlineKeyboardButton("👤 User Features", callback_data="menu_section_user"),
            InlineKeyboardButton("❓ Help (/help)", callback_data="menu_action_help"),
        ],
    ])
    return text, kb


def build_contextual_help(user_id: int, bot_username: str) -> str:
    """Return role-appropriate /help HTML text."""
    role = get_user_role(user_id)

    sections = [
        "<b>📋 Basic Commands:</b>\n"
        "/start — Welcome message and contextual menu\n"
        "/menu — Open role-based contextual menu\n"
        "/help — Show this message\n"
        "/format — MarkdownV2 formatting example\n"
        "/album — Photo album (MediaGroup) example\n"
        "/dynamic — Generate and send a file on the fly\n"
        "\n<b>⚙️ User Features:</b>\n"
        "/feedback — Multi-step interactive survey\n"
        "/timer &lt;time&gt; — Set a timer (formula: d, h, m, s — e.g. 10s, 30m, 1h, 1d)\n"
        "/buy — Payment example (Smart Glocal Test)"
    ]

    if role == "admin":
        sections.append(
            "\n<b>🛡️ Admin — Bot Control &amp; System:</b>\n"
            "/restart — Restart the bot while preserving its state\n"
            "/shutdown — Shut down the bot gracefully\n"
            "/config — View and edit bot configuration (.env fields)\n"
            "/broadcast &lt;msg&gt; — Send a message to all registered users\n"
            "/stats — General statistics with buttons to download logs\n"
            "/log [type] — Download a log file (bot, err, txt, users, op)\n"
            "/ip — Show the server's public IP address\n"
            "/users — Show users registered in the database"
        )

    if role in ("admin", "secretary"):
        sec_admin_extra = (
            "/secretary add &lt;id&gt; | del &lt;id&gt; — Manage allowed secretary users\n"
            "/secretary toggle — Global secretary toggle\n"
            if role == "admin"
            else ""
        )
        sections.append(
            "\n<b>💼 Secretary — Business, Auto-Replies &amp; Variables:</b>\n"
            "/secretary — View secretary status and manage your connection\n"
            f"{sec_admin_extra}"
            "/setreply &lt;keyword&gt; # &lt;response&gt; [# &lt;mode&gt;] [# &lt;delay&gt;] — Add or edit a rule\n"
            "/delreply &lt;keyword&gt; — Delete a rule\n"
            "/listreplies — List your configured rules\n"
            "/resetfirst [user_id|all] — Reset 'first' status\n"
            "/setvar &lt;name&gt; &lt;value&gt; — Set a text or media variable\n"
            "/listvar — Show your custom and system variables\n"
            "/deletevar &lt;name&gt; — Delete a variable\n"
            "<i>Modes:</i> <code>contains</code>, <code>match</code>, <code>first</code>, <code>time:&lt;duration&gt;</code>\n"
            "<i>Variables:</i> <code>$user</code>, <code>$first_name</code>, <code>$last_name</code>, <code>$username</code>, "
            "<code>$full_name</code>, <code>$id</code>, <code>$language</code>, <code>$media</code>, <code>$photo</code>, <code>$file</code>"
        )

    sections.append(
        f"\n<b>🔍 Other:</b>\nTry <code>@{html.escape(bot_username or '')}</code> in any chat to test Inline Queries!"
    )
    return "\n".join(sections)
