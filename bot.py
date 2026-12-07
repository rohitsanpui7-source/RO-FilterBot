"""
bot.py - RO Filter Bot (python-telegram-bot 20+/21, MongoDB storage).

Run with:  python bot.py
Needs the environment variables BOT_TOKEN and MONGODB_URI (see config.py).
"""

import asyncio
import html
import logging
import re
import socket
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from typing import Optional

from pymongo.errors import PyMongoError
from telegram import Message, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

import config
from database import Database

log = logging.getLogger("ro_filterbot")

GROUP_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)
MAX_DELETE_RETRIES = 3

START_TEXT = (
    "<b>👋 RO Filter Bot</b>\n\n"
    "I reply automatically when someone writes a saved keyword in your group.\n\n"
    "<b>Commands (group admins only unless noted)</b>\n"
    "/filter <code>keyword reply text</code> – create a text filter\n"
    '/filter <code>"two words" reply text</code> – multi-word keyword\n'
    "Reply to a photo/video/document/sticker/audio/voice/GIF with "
    "/filter <code>keyword</code> – save that media as the reply\n"
    "/filters – list filters of this group (everyone)\n"
    "/stop <code>keyword</code> – delete one filter\n"
    "/stopall – delete ALL filters (group owner only)\n"
    "/autodelete <code>on</code> | <code>off</code> – delete my filter replies "
    "after 5 minutes (/autodelete alone shows the setting)\n\n"
    "<b>Placeholders</b>\n"
    "<code>{first}</code> first name · <code>{mention}</code> clickable mention · "
    "<code>{chat}</code> group name\n\n"
    "Keywords are not case-sensitive. If several keywords match, the longest wins, "
    "and only one reply is sent per message."
)


# =============================================================================
# Small helpers
# =============================================================================
def get_db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


async def run_db(func, *args):
    """Run a (blocking) MongoDB call in a worker thread."""
    return await asyncio.to_thread(func, *args)


def guarded(notify: bool = True):
    """Decorator: a MongoDB problem must never crash a handler."""

    def decorator(func):
        @wraps(func)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            try:
                await func(update, context)
            except PyMongoError:
                log.exception("MongoDB error in %s", func.__name__)
                if notify and update.effective_message:
                    try:
                        await update.effective_message.reply_text(
                            "⚠️ Database is temporarily unavailable. Please try again shortly."
                        )
                    except TelegramError:
                        pass

        return wrapper

    return decorator


async def reply_html(message: Message, text: str) -> None:
    await message.reply_text(text, parse_mode=ParseMode.HTML)


def get_args_text(message: Message) -> str:
    """Everything after the command word, newlines preserved."""
    parts = (message.text or "").split(None, 1)
    return parts[1] if len(parts) > 1 else ""


# keyword may be "quoted with spaces" (straight or curly quotes) or a single word
_KEYWORD_RE = re.compile(
    r'^\s*(?:["“](?P<quoted>[^"“”]+)["”]|(?P<word>\S+))(?:\s+(?P<rest>.*))?$',
    re.DOTALL,
)


def parse_keyword_and_rest(raw: str) -> Optional[tuple]:
    """'"good morning" hello' -> ('good morning', 'hello'). None if empty."""
    match = _KEYWORD_RE.match(raw or "")
    if not match:
        return None
    keyword = (match.group("quoted") or match.group("word") or "").strip()
    if not keyword:
        return None
    return keyword, (match.group("rest") or "").strip()


@lru_cache(maxsize=4096)
def keyword_pattern(keyword_lower: str) -> "re.Pattern":
    """Whole-word, case-insensitive pattern for a keyword."""
    return re.compile(r"(?<!\w)" + re.escape(keyword_lower) + r"(?!\w)", re.IGNORECASE)


def find_match(text: str, docs: list) -> Optional[dict]:
    """`docs` must be sorted longest keyword first; the first hit wins."""
    for doc in docs:
        if keyword_pattern(doc["keyword_lower"]).search(text):
            return doc
    return None


def extract_media(msg: Message) -> Optional[tuple]:
    """Return (type, file_id) of the media in a message, or None."""
    if msg.photo:
        return "photo", msg.photo[-1].file_id  # largest size
    if msg.animation:  # must be checked before document (GIFs also carry a document)
        return "animation", msg.animation.file_id
    if msg.video:
        return "video", msg.video.file_id
    if msg.document:
        return "document", msg.document.file_id
    if msg.sticker:
        return "sticker", msg.sticker.file_id
    if msg.audio:
        return "audio", msg.audio.file_id
    if msg.voice:
        return "voice", msg.voice.file_id
    if msg.video_note:
        return "video_note", msg.video_note.file_id
    return None


# Media types that cannot have a caption in Telegram
NO_CAPTION_TYPES = {"sticker", "video_note"}


def render_template(template: str, user, chat) -> str:
    """Escape for HTML, then fill {first}, {mention}, {chat}."""
    first = html.escape(user.first_name if user else "there")
    mention = (
        f'<a href="tg://user?id={user.id}">{first}</a>' if user else first
    )
    title = html.escape(chat.title or "this chat")
    return (
        html.escape(template)
        .replace("{first}", first)
        .replace("{mention}", mention)
        .replace("{chat}", title)
    )


# =============================================================================
# Permission checks
# =============================================================================
async def require_group(update: Update) -> bool:
    chat = update.effective_chat
    if chat is None or chat.type not in GROUP_TYPES:
        if update.effective_message:
            await update.effective_message.reply_text("ℹ️ This command only works in groups.")
        return False
    return True


async def require_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user

    # Admin posting anonymously: Telegram sets sender_chat to the group itself.
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        return True

    try:
        member = await chat.get_member(user.id)
        if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return True
    except TelegramError:
        log.warning("Could not check admin status in chat %s", chat.id, exc_info=True)

    await msg.reply_text("🚫 Only group admins can use this command.")
    return False


# =============================================================================
# Auto-delete (scheduling, running, restoring after restart)
# =============================================================================
def _job_name(chat_id: int, message_id: int) -> str:
    return f"del:{chat_id}:{message_id}"


def schedule_job(application: Application, chat_id: int, message_id: int,
                 delay: float, attempt: int = 0) -> None:
    application.job_queue.run_once(
        delete_job,
        when=delay,
        data={"chat_id": chat_id, "message_id": message_id, "attempt": attempt},
        name=_job_name(chat_id, message_id),
    )


async def schedule_deletion(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> None:
    """Remember the deletion in MongoDB (restart-safe) and schedule the job."""
    delete_at = datetime.now(timezone.utc) + timedelta(seconds=config.AUTO_DELETE_SECONDS)
    try:
        await run_db(get_db(context).add_scheduled_delete, chat_id, message_id, delete_at)
    except PyMongoError:
        # Still schedule in memory; it just would not survive a restart.
        log.warning("Could not persist scheduled deletion", exc_info=True)
    schedule_job(context.application, chat_id, message_id, config.AUTO_DELETE_SECONDS)


async def delete_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete one bot message. Never raises."""
    data = context.job.data
    chat_id, message_id, attempt = data["chat_id"], data["message_id"], data["attempt"]
    forget = True  # remove the MongoDB record unless we are going to retry

    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        log.info("Auto-deleted message %s in chat %s", message_id, chat_id)
    except (BadRequest, Forbidden) as exc:
        # Already deleted, too old, bot removed from chat, ... -> nothing more to do.
        log.info("Telegram refused to delete message %s in chat %s: %s", message_id, chat_id, exc)
    except RetryAfter as exc:
        wait = exc.retry_after
        wait = wait.total_seconds() if isinstance(wait, timedelta) else float(wait)
        if attempt < MAX_DELETE_RETRIES:
            schedule_job(context.application, chat_id, message_id, wait + 1, attempt + 1)
            forget = False
        else:
            log.warning("Giving up deleting message %s (flood limit)", message_id)
    except (TimedOut, NetworkError) as exc:
        if attempt < MAX_DELETE_RETRIES:
            log.warning("Network problem deleting message %s, retrying: %s", message_id, exc)
            schedule_job(context.application, chat_id, message_id, 30, attempt + 1)
            forget = False
        else:
            log.warning("Giving up deleting message %s (network)", message_id)
    except TelegramError:
        log.exception("Unexpected Telegram error while deleting message %s", message_id)

    if forget:
        try:
            await run_db(get_db(context).remove_scheduled_delete, chat_id, message_id)
        except PyMongoError:
            log.warning("Could not remove scheduled-delete record", exc_info=True)


async def restore_scheduled_deletes(application: Application) -> None:
    """After a restart: re-create jobs for messages that are still waiting."""
    db: Database = application.bot_data["db"]
    try:
        pending = await run_db(db.get_scheduled_deletes)
    except PyMongoError:
        log.exception("Could not load scheduled deletions")
        return

    now = datetime.now(timezone.utc)
    for index, doc in enumerate(pending):
        delete_at = doc["delete_at"]
        if delete_at.tzinfo is None:
            delete_at = delete_at.replace(tzinfo=timezone.utc)
        delay = max(1.0, (delete_at - now).total_seconds())
        delay += min(index * 0.2, 30)  # small stagger to avoid flood limits
        schedule_job(application, doc["chat_id"], doc["message_id"], delay)
    if pending:
        log.info("Restored %d pending auto-deletions", len(pending))


# =============================================================================
# Sending a filter reply
# =============================================================================
async def send_filter_reply(message: Message, doc: dict) -> Optional[Message]:
    """Send the stored reply (text or media). Returns the sent message."""
    user, chat = message.from_user, message.chat
    ftype = doc["type"]
    text = render_template(doc["text"], user, chat) if doc.get("text") else None

    if ftype == "text":
        args, method = {"text": text or "(empty filter)"}, "text"
    else:
        args = {ftype: doc["file_id"]}
        if text and ftype not in NO_CAPTION_TYPES:
            args["caption"] = text
        method = ftype
    args["parse_mode"] = ParseMode.HTML if ("text" in args or "caption" in args) else None

    reply_fn = getattr(message, "reply_text" if method == "text" else f"reply_{method}")
    send_fn = getattr(chat, "send_message" if method == "text" else f"send_{method}")
    try:
        return await reply_fn(**args)
    except BadRequest as exc:
        if "not found" in str(exc).lower():
            # The user's message was deleted meanwhile: send without replying to it.
            return await send_fn(**args)
        raise


# =============================================================================
# Command handlers
# =============================================================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply_html(update.effective_message, START_TEXT)


@guarded()
async def filter_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not await require_group(update) or not await require_admin(update, context):
        return

    usage = (
        "Usage:\n"
        "/filter keyword reply text\n"
        '/filter "multiple words" reply text\n'
        "or reply to a message (photo, video, document, sticker, audio, voice, GIF, "
        "text) with /filter keyword"
    )
    parsed = parse_keyword_and_rest(get_args_text(msg))
    if not parsed:
        await msg.reply_text(usage)
        return
    keyword, rest = parsed

    if len(keyword) > config.MAX_KEYWORD_LENGTH:
        await msg.reply_text(f"❌ Keyword is too long (max {config.MAX_KEYWORD_LENGTH} characters).")
        return

    replied = msg.reply_to_message
    media = extract_media(replied) if replied else None
    ftype = file_id = text = None

    if media:
        ftype, file_id = media
        if ftype not in NO_CAPTION_TYPES:
            text = rest or (replied.caption or "") or None
        if text and len(text) > config.MAX_CAPTION_LENGTH:
            await msg.reply_text(f"❌ Caption is too long (max {config.MAX_CAPTION_LENGTH} characters).")
            return
    elif rest:
        ftype, text = "text", rest
    elif replied and replied.text:
        ftype, text = "text", replied.text
    else:
        await msg.reply_text(usage)
        return

    if ftype == "text" and len(text) > config.MAX_TEXT_LENGTH:
        await msg.reply_text(f"❌ Reply text is too long (max {config.MAX_TEXT_LENGTH} characters).")
        return

    created = await run_db(get_db(context).add_filter, chat.id, keyword, ftype, file_id, text, user.id)
    verb = "saved" if created else "updated (it already existed)"
    await reply_html(
        msg, f"✅ Filter <code>{html.escape(keyword)}</code> {verb} ({ftype})."
    )


@guarded()
async def filters_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat = update.effective_message, update.effective_chat
    if not await require_group(update):
        return

    docs = await run_db(get_db(context).list_filters, chat.id)
    if not docs:
        await msg.reply_text("No filters in this group yet. Use /filter to add one.")
        return

    # Build pages below Telegram's 4096-character limit.
    pages, current = [], f"<b>Filters in this group ({len(docs)}):</b>\n"
    for doc in docs:
        line = f"• <code>{html.escape(doc['keyword'])}</code> – {doc['type']}\n"
        if len(current) + len(line) > 3800:
            pages.append(current)
            current = ""
        current += line
    pages.append(current)
    for page in pages:
        await reply_html(msg, page)


@guarded()
async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat = update.effective_message, update.effective_chat
    if not await require_group(update) or not await require_admin(update, context):
        return

    parsed = parse_keyword_and_rest(get_args_text(msg))
    if not parsed:
        await msg.reply_text('Usage: /stop keyword  (or /stop "multiple words")')
        return
    keyword = parsed[0]

    deleted = await run_db(get_db(context).delete_filter, chat.id, keyword)
    if deleted:
        await reply_html(msg, f"🗑 Filter <code>{html.escape(keyword)}</code> deleted.")
    else:
        await reply_html(msg, f"❌ No filter named <code>{html.escape(keyword)}</code>.")


@guarded()
async def stopall_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not await require_group(update):
        return

    # Anonymous admins cannot be identified, so ownership cannot be verified.
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        await msg.reply_text(
            "🚫 I can't verify the owner while you post anonymously. "
            "Turn off 'Remain anonymous' and try again."
        )
        return

    try:
        member = await chat.get_member(user.id)
        is_owner = member.status == ChatMemberStatus.OWNER
    except TelegramError:
        log.warning("Could not check owner status in chat %s", chat.id, exc_info=True)
        is_owner = False
    if not is_owner:
        await msg.reply_text("🚫 Only the group owner can use /stopall.")
        return

    count = await run_db(get_db(context).delete_all_filters, chat.id)
    await msg.reply_text(f"🗑 Deleted {count} filter(s).")


@guarded()
async def autodelete_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat = update.effective_message, update.effective_chat
    if not await require_group(update):
        return
    db = get_db(context)
    minutes = config.AUTO_DELETE_SECONDS // 60

    if not context.args:  # show current setting (anyone may look)
        enabled = await run_db(db.get_autodelete, chat.id)
        state = "ON ✅" if enabled else "OFF ❌"
        await msg.reply_text(
            f"Auto-delete is {state} for this group.\n"
            f"When ON, my filter replies disappear after {minutes} minutes.\n"
            "Admins can use /autodelete on or /autodelete off."
        )
        return

    choice = context.args[0].lower()
    if choice not in ("on", "off") or len(context.args) > 1:
        await msg.reply_text("Usage: /autodelete on | off | (nothing to show the setting)")
        return
    if not await require_admin(update, context):
        return

    await run_db(db.set_autodelete, chat.id, choice == "on")
    if choice == "on":
        await msg.reply_text(f"✅ Auto-delete ON: filter replies will be removed after {minutes} minutes.")
    else:
        await msg.reply_text("✅ Auto-delete OFF: filter replies will stay.")


# =============================================================================
# Filter matching on normal messages
# =============================================================================
@guarded(notify=False)
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat = update.effective_message, update.effective_chat
    if msg is None or chat is None:
        return
    if msg.from_user and msg.from_user.is_bot:
        return  # never react to bots (avoids loops)
    text = msg.text or msg.caption
    if not text:
        return

    db = get_db(context)
    docs = await run_db(db.get_filters_for_matching, chat.id)
    doc = find_match(text, docs)  # only ONE filter, the longest keyword
    if doc is None:
        return

    try:
        sent = await send_filter_reply(msg, doc)
    except TelegramError:
        # e.g. bot muted, file_id no longer valid, flood limit ...
        log.warning("Could not send filter reply in chat %s", chat.id, exc_info=True)
        return

    if sent and await run_db(db.get_autodelete, chat.id):
        await schedule_deletion(context, chat.id, sent.message_id)  # only the BOT's message


# =============================================================================
# Errors, start-up and shut-down
# =============================================================================
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict):
        log.error("Telegram Conflict: another instance of this bot is polling with the same token.")
        return
    log.error("Unhandled error", exc_info=context.error)


async def renew_lock_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    owner = context.application.bot_data["instance_id"]
    try:
        ok = await run_db(db.renew_lock, owner, config.LOCK_TTL_SECONDS)
    except PyMongoError:
        log.warning("Could not renew instance lock (will retry)", exc_info=True)
        return
    if not ok:
        log.critical("Instance lock was taken by another process. Shutting down.")
        context.application.stop_running()


async def post_init(application: Application) -> None:
    if application.job_queue is None:
        raise RuntimeError(
            'JobQueue missing. Install with: pip install "python-telegram-bot[job-queue]"'
        )
    application.job_queue.run_repeating(
        renew_lock_job, interval=config.LOCK_RENEW_SECONDS, first=config.LOCK_RENEW_SECONDS
    )
    await restore_scheduled_deletes(application)
    me = await application.bot.get_me()
    log.info("Bot started as @%s", me.username)


async def post_shutdown(application: Application) -> None:
    db: Database = application.bot_data["db"]
    try:
        await run_db(db.release_lock, application.bot_data["instance_id"])
    except PyMongoError:
        log.warning("Could not release instance lock")
    db.close()
    log.info("Bot stopped.")


def setup_logging() -> None:
    logging.basicConfig(
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        level=logging.INFO,
    )
    # IMPORTANT: httpx logs full request URLs, which contain the bot token.
    for noisy in ("httpx", "httpcore", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def build_application(db: Database, instance_id: str) -> Application:
    application = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["db"] = db
    application.bot_data["instance_id"] = instance_id

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("filter", filter_command))
    application.add_handler(CommandHandler("filters", filters_command))
    application.add_handler(CommandHandler("stop", stop_command))
    application.add_handler(CommandHandler("stopall", stopall_command))
    application.add_handler(CommandHandler("autodelete", autodelete_command))
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            on_message,
        )
    )
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    setup_logging()

    try:
        config.validate()
    except config.ConfigError as exc:
        log.critical("%s", exc)
        sys.exit(1)

    # --- MongoDB -----------------------------------------------------------
    db = Database(config.MONGODB_URI)
    try:
        db.connect()
    except PyMongoError as exc:
        # Only the error class is logged: never print the connection string.
        log.critical(
            "Could not connect to MongoDB (%s). Check MONGODB_URI and the "
            "network-access (IP allow-list) settings of your MongoDB cluster.",
            type(exc).__name__,
        )
        sys.exit(1)

    # --- Prevent duplicate running instances ------------------------------
    instance_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    deadline = time.monotonic() + config.LOCK_TTL_SECONDS + 15
    try:
        while not db.acquire_lock(instance_id, config.LOCK_TTL_SECONDS):
            if time.monotonic() > deadline:
                log.critical("Another instance of the bot is already running. Exiting.")
                sys.exit(1)
            log.warning("Another instance holds the lock; waiting (maybe a restart in progress)...")
            time.sleep(5)
    except PyMongoError:
        log.critical("MongoDB error while acquiring the instance lock.", exc_info=True)
        sys.exit(1)

    application = build_application(db, instance_id)
    # drop_pending_updates: ignore messages that piled up while the bot was offline,
    # so it does not answer old chat messages in a burst after a restart.
    application.run_polling(allowed_updates=["message"], drop_pending_updates=True)


if __name__ == "__main__":
    main()
