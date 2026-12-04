import html
import io
from datetime import datetime
from telegram import Update, InputMediaPhoto
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from config import get_config
from utils.logger import get_logger
from utils.menus import build_contextual_help, build_contextual_menu

logger = get_logger(__name__)


def _is_paused(user_id: int) -> bool:
    try:
        from handlers.business import is_user_secretary_paused
        return is_user_secretary_paused(user_id)
    except Exception:
        return False


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a welcome message and the role-appropriate contextual menu."""
    user = update.effective_user
    user_id = user.id if user else 0
    bot_name = html.escape(get_config("BOT_NAME").strip(), quote=False)
    bot_version = html.escape(get_config("BOT_VERSION").strip(), quote=False)
    bot_description = html.escape(
        get_config("BOT_DESCRIPTION").replace("\\n", "\n").strip(),
        quote=False,
    )
    menu_text, menu_kb = build_contextual_menu(user_id, section="main", is_paused=_is_paused(user_id))
    await update.effective_message.reply_html(
        f"Hello {user.mention_html()}! I am <b>{bot_name}</b> <code>{bot_version}</code>.\n\n"
        f"{bot_description}\n\n"
        f"{menu_text}",
        reply_markup=menu_kb,
    )


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/menu — Open the contextual menu divided by user role (Admin / Secretary / User)."""
    user = update.effective_user
    user_id = user.id if user else 0
    menu_text, menu_kb = build_contextual_menu(user_id, section="main", is_paused=_is_paused(user_id))
    await update.effective_message.reply_html(menu_text, reply_markup=menu_kb)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send role-aware help documentation when /help is issued."""
    user = update.effective_user
    user_id = user.id if user else 0
    help_text = build_contextual_help(user_id, context.bot.username)
    await update.effective_message.reply_html(help_text)


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle inline navigation and quick actions for the contextual menu."""
    query = update.callback_query
    if not query:
        return

    user_id = query.from_user.id
    data = query.data or ""

    if data.startswith("menu_section_"):
        section = data[len("menu_section_"):]
        text, kb = build_contextual_menu(user_id, section=section, is_paused=_is_paused(user_id))
        await query.answer()
        if query.message:
            try:
                await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
                return
            except Exception:
                pass
        await context.bot.send_message(chat_id=user_id, text=text, parse_mode="HTML", reply_markup=kb)
        return

    if data == "menu_action_help":
        await query.answer()
        help_text = build_contextual_help(user_id, context.bot.username)
        await context.bot.send_message(chat_id=query.message.chat_id, text=help_text, parse_mode="HTML")
        return

    if data == "menu_action_sec_pause":
        from config import is_secretary_authorized
        if not is_secretary_authorized(user_id):
            await query.answer("⛔ Not authorized.", show_alert=True)
            return
        from handlers.business import toggle_user_secretary_paused
        new_paused = toggle_user_secretary_paused(user_id)
        await query.answer("Secretary paused ⏸️" if new_paused else "Secretary active ▶️")
        text, kb = build_contextual_menu(user_id, section="secretary", is_paused=new_paused)
        if query.message:
            try:
                await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
            except Exception:
                pass
        return

    if data == "menu_action_secretary":
        await query.answer()
        from handlers.business import secretary_command
        await secretary_command(update, context)
        return

    if data == "menu_action_listreplies":
        await query.answer()
        from handlers.autoreply import listreplies_command
        await listreplies_command(update, context)
        return

    if data == "menu_action_listvar":
        await query.answer()
        from handlers.autoreply import listvar_command
        await listvar_command(update, context)
        return

    if data == "menu_action_stats":
        await query.answer()
        from handlers.admin import stats_command
        await stats_command(update, context)
        return

    if data == "menu_action_users":
        await query.answer()
        from handlers.admin import users_command
        await users_command(update, context)
        return

    if data == "menu_action_dynamic":
        await query.answer()
        await dynamic_file_command(update, context)
        return

    if data == "menu_action_album":
        await query.answer()
        await album_command(update, context)
        return

    if data == "menu_action_format":
        await query.answer()
        await format_command(update, context)
        return

async def format_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show advanced formatting using MarkdownV2."""
    text = (
        "*Bold*\n"
        "_Italic_\n"
        "__Underline__\n"
        "~Strikethrough~\n"
        "||Spoiler|| \\- Click to read\n"
        "[Inline link](http://www\\.example\\.com/)\n"
        "`Inline code`\n"
        "```python\n"
        "print\\('Python formatted code'\\)\n"
        "```"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2)

async def album_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a media group (album of photos)."""
    # Using placeholder images for demonstration
    media = [
        InputMediaPhoto("https://picsum.photos/400/300?random=1", caption="Photo 1"),
        InputMediaPhoto("https://picsum.photos/400/300?random=2"),
        InputMediaPhoto("https://picsum.photos/400/300?random=3"),
    ]
    await update.effective_message.reply_media_group(media=media)

async def dynamic_file_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Generate a file in memory and send it."""
    user = update.effective_user
    content = f"This file was dynamically generated for {user.first_name} at {datetime.now()}."
    
    # Create file in memory
    file_bytes = io.BytesIO(content.encode('utf-8'))
    file_bytes.name = f"report_{user.id}.txt"
    
    await update.effective_message.reply_document(document=file_bytes, caption="Here is your dynamically generated file!")

async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Echo when media is received, unless an auto-reply rule matches."""
    if not update.message:
        return

    # Check if an auto-reply rule handles this message
    from handlers.autoreply import has_matching_rule
    if has_matching_rule(update, context):
        return

    user = update.effective_user
    user_id = user.id if user else "common"

    if update.message.photo:
        try:
            from utils.variables import save_user_media
            photo = update.message.photo[-1]
            await save_user_media(context.bot, user_id, photo.file_id, "photo")
            context.chat_data["_last_media_msg_id"] = update.message.message_id
        except Exception as e:
            logger.error("Failed to save received user photo: %s", e)
        await update.message.reply_text("Nice photo! I received it.")
    elif update.message.document:
        doc = update.message.document
        try:
            from utils.variables import save_user_media
            await save_user_media(context.bot, user_id, doc.file_id, "document", file_name=doc.file_name)
            context.chat_data["_last_media_msg_id"] = update.message.message_id
        except Exception as e:
            logger.error("Failed to save received user document: %s", e)
        await update.message.reply_text(f"Document received: {update.message.document.file_name}")
    elif update.message.location:
        await update.message.reply_text("Location received!")
