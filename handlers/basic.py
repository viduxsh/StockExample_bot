import os
import io
from datetime import datetime
from telegram import Update, InputMediaPhoto, ReplyKeyboardRemove, ReplyKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

DATA_DIR = "data"

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when the command /start is issued."""
    user = update.effective_user
    await update.message.reply_html(
        rf"Hello {user.mention_html()}! I am an example bot showcasing python-telegram-bot features."
        "\nUse /help to see what I can do.",
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when the command /help is issued."""
    help_text = (
        "<b>📋 Basic Commands:</b>\n"
        "/start — Welcome message\n"
        "/help — Show this message\n"
        "/format — MarkdownV2 formatting example\n"
        "/album — Photo album (MediaGroup) example\n"
        "/dynamic — Generate and send a file on the fly\n"
        "\n<b>⚙️ Advanced Features:</b>\n"
        "/feedback — Multi-step interactive survey\n"
        "/timer &lt;time&gt; — Set a timer (formula: d, h, m, s — e.g. 10s, 30m, 1h, 1d)\n"
        "/buy — Payment example (Smart Glocal Test)\n"
        "\n<b>⚡ Admin — Bot Control:</b>\n"
        "/restart — Restart the bot while preserving its state\n"
        "/shutdown — Shut down the bot gracefully\n"
        "\n<b>📊 Admin — Statistics &amp; Logs:</b>\n"
        "/stats — General statistics with buttons to download logs\n"
        "/log [type] — Download a log file (bot, err, txt, users, op)\n"
        "/ip — Show the server's public IP address\n"
        "/users — Show users registered in the database\n"
        "\n<b>🤖 Admin — Auto-Replies:</b>\n"
        "/setreply &lt;keyword&gt; # &lt;response&gt; [# &lt;mode&gt;] [# &lt;delay&gt;] — Add or edit a rule\n"
        "/delreply &lt;keyword&gt; — Delete a rule\n"
        "/listreplies — List all configured rules\n"
        "/resetfirst [user_id] — Reset the 'first' status (yours or another user's)\n"
        "\n<i>Available modes:</i>\n"
        "  • <code>contains</code> — reply if the message contains the keyword (default)\n"
        "  • <code>match</code> — reply only on an exact match\n"
        "  • <code>first</code> — reply only to the first message (resets after 24 hours of inactivity)\n"
        "  • <code>time:&lt;duration&gt;</code> — periodic message (e.g. <code>time:1d</code>, <code>time:12h</code>, <code>time:30m</code>)\n"
        "    ♻️ <i>Periodic jobs are automatically restored when the bot restarts.</i>\n"
        "\n<i>Optional delay (formula d,h,m,s — e.g. 3s, 1m, delay:5s):</i>\n"
        "  ♻️ <i>Delayed messages are saved to disk and persist across bot restarts.</i>\n"
        "\n<b>📎 Admin — Variables &amp; Media:</b>\n"
        "/setvar &lt;name&gt; &lt;value&gt; — Set a text or media variable\n"
        "    <i>(reply to a photo/file/video with <code>/setvar &lt;name&gt;</code> to capture the media)</i>\n"
        "/listvar — Show custom and system variables\n"
        "/deletevar &lt;name&gt; — Delete a variable\n"
        "\n<i>Predefined variables (always available):</i>\n"
        "  <code>$user</code> — @username or name\n"
        "  <code>$first_name</code>  <code>$last_name</code>  <code>$username</code>  <code>$full_name</code>  <code>$id</code>  <code>$language</code>\n"
        "  <code>$media</code>  <code>$photo</code>  <code>$file</code>  <code>$video</code>  <code>$audio</code>\n"
        "  <i>Insert a media variable at the beginning of the reply; the remaining text becomes the caption.</i>\n"
        "  <i>E.g.: </i><code>$media look at this lovely photo sent by $user</code>\n"
        "\n<b>🔍 Other:</b>\n"
        "Try <code>@{}</code> in any chat to test Inline Queries!".format(context.bot.username)
    )
    await update.message.reply_html(help_text)

async def format_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show advanced formatting using MarkdownV2."""
    text = (
        "*Bold*\n"
        "_Italic_\n"
        "__Underline__\n"
        "~Strikethrough~\n"
        "||Spoiler|| \- Click to read\n"
        "[Inline link](http://www\.example\.com/)\n"
        "`Inline code`\n"
        "```python\n"
        "print\\('Python formatted code'\\)\n"
        "```"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2)

async def album_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a media group (album of photos)."""
    # Using placeholder images for demonstration
    media = [
        InputMediaPhoto("https://picsum.photos/400/300?random=1", caption="Photo 1"),
        InputMediaPhoto("https://picsum.photos/400/300?random=2"),
        InputMediaPhoto("https://picsum.photos/400/300?random=3"),
    ]
    await update.message.reply_media_group(media=media)

async def dynamic_file_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Generate a file in memory and send it."""
    user = update.effective_user
    content = f"This file was dynamically generated for {user.first_name} at {datetime.now()}."
    
    # Create file in memory
    file_bytes = io.BytesIO(content.encode('utf-8'))
    file_bytes.name = f"report_{user.id}.txt"
    
    await update.message.reply_document(document=file_bytes, caption="Here is your dynamically generated file!")

async def echo_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Echo the user message (only text) and save it."""
    text = update.message.text
    user = update.effective_user
    
    # Save message to file
    with open(os.path.join(DATA_DIR, "messages.txt"), "a", encoding="utf-8") as f:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        f.write(f"[{timestamp}] {user.username or user.first_name}: {text}\n")

    if text == 'Remove Keyboard':
        await update.message.reply_text('Keyboard removed.', reply_markup=ReplyKeyboardRemove())
    else:
        await update.message.reply_text(f"You said: {text}")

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
        except Exception as e:
            logger.error("Failed to save received user photo: %s", e)
        await update.message.reply_text("Nice photo! I received it.")
    elif update.message.document:
        doc = update.message.document
        try:
            from utils.variables import save_user_media
            await save_user_media(context.bot, user_id, doc.file_id, "document", file_name=doc.file_name)
        except Exception as e:
            logger.error("Failed to save received user document: %s", e)
        await update.message.reply_text(f"Document received: {update.message.document.file_name}")
    elif update.message.location:
        await update.message.reply_text("Location received!")
