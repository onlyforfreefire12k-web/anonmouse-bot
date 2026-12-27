"""
Anonymous Chat — Telegram Anonymous Confession Bot
==================================================

Architecture (long polling only — NO webhooks):
  - Users talk to the bot in private chat.
  - /confess triggers an explicit privacy-consent flow (Agree / Decline buttons).
  - After consent, the user's next plain-text message is the confession.
  - The confession is FIRST saved to a private logging channel (with the
    sender's identity), and ONLY THEN posted anonymously to the connected
    Telegram group (no name, username, ID or forwarded identity).
  - SQLite stores consent records and per-confession delivery statuses.
  - This file contains bot logic ONLY. Run the bot via live.py
    (Flask health server in a daemon thread + one polling loop in the
    main thread).

Only three public commands exist: /start, /help, /confess.
No admin panel, no dashboard, no frontend, no separate owner DM.
"""

import html
import logging
import os
import random
import sqlite3
import string
import threading
import time
from contextlib import contextmanager

import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException

# ---------------------------------------------------------------------------
# Configuration — read from environment variables. Never hardcode credentials.
# ---------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()


def _parse_int(name, default=0):
    """Parse an integer env var; supports negative group/channel IDs."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


OWNER_ID = _parse_int("OWNER_ID")            # numeric Telegram user ID of the owner
GROUP_ID = _parse_int("GROUP_ID")            # connected group (can be negative, e.g. -100...)
LOG_CHANNEL_ID = _parse_int("LOG_CHANNEL_ID")  # private logging channel (can be negative)
COOLDOWN_SECONDS = _parse_int("COOLDOWN_SECONDS", default=30)

# SQLite file path. On Render's local (ephemeral) disk this is wiped on every
# restart/redeploy. For persistence, attach a Render Persistent Disk and set
# DB_PATH to a path inside the mounted disk (see README.md).
DB_PATH = os.environ.get("DB_PATH", "anonymous_chat.db")

# Telegram messages are limited to 4096 characters. Keep a safety margin for
# the surrounding templates (log channel message adds name/username/ID lines).
MAX_CONFESSION_LENGTH = 3500

# ---------------------------------------------------------------------------
# Logging — WARNING level for telebot so confession contents are never echoed
# into public logs. Our own logs only ever contain IDs, never message bodies.
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("telebot").setLevel(logging.WARNING)
logger = logging.getLogger("anonymous_chat")

# ---------------------------------------------------------------------------
# Bot instance (HTML parse mode; all user-supplied text is HTML-escaped).
# ---------------------------------------------------------------------------
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ---------------------------------------------------------------------------
# SQLite storage (consent + delivery records)
# ---------------------------------------------------------------------------
_LOCAL = threading.Lock()


@contextmanager
def get_db():
    """Open a short-lived SQLite connection with WAL mode for safety."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    """Create tables if they do not exist yet."""
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS consents (
                user_id     INTEGER PRIMARY KEY,
                consented   INTEGER NOT NULL DEFAULT 0,
                consented_at TEXT
            );

            CREATE TABLE IF NOT EXISTS confessions (
                confession_id TEXT PRIMARY KEY,
                user_id       INTEGER NOT NULL,
                message       TEXT NOT NULL,
                log_status    TEXT NOT NULL DEFAULT 'pending',   -- pending|logged|failed
                group_status  TEXT NOT NULL DEFAULT 'pending',   -- pending|posted|failed
                created_at    TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS cooldowns (
                user_id          INTEGER PRIMARY KEY,
                last_confession_at REAL NOT NULL
            );
            """
        )
    logger.info("Database initialised at %s", DB_PATH)


def has_consented(user_id: int) -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT consented FROM consents WHERE user_id = ?", (user_id,)
        ).fetchone()
    return bool(row and row[0] == 1)


def save_consent(user_id: int, agreed: bool):
    with get_db() as conn:
        if agreed:
            conn.execute(
                """
                INSERT INTO consents (user_id, consented, consented_at)
                VALUES (?, 1, datetime('now'))
                ON CONFLICT(user_id) DO UPDATE
                SET consented = 1, consented_at = datetime('now')
                """,
                (user_id,),
            )
        else:
            conn.execute("DELETE FROM consents WHERE user_id = ?", (user_id,))


def generate_confession_id() -> str:
    """Generate a unique, non-sequential confession ID like 'AC-7K2X9Q4T'."""
    alphabet = string.ascii_uppercase + string.digits
    with get_db() as conn:
        while True:
            suffix = "".join(random.SystemRandom().choice(alphabet) for _ in range(8))
            confession_id = f"AC-{suffix}"
            row = conn.execute(
                "SELECT 1 FROM confessions WHERE confession_id = ?", (confession_id,)
            ).fetchone()
            if row is None:
                return confession_id


def save_confession_record(confession_id: str, user_id: int, message_text: str):
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO confessions (confession_id, user_id, message)
            VALUES (?, ?, ?)
            """,
            (confession_id, user_id, message_text),
        )


def mark_log_status(confession_id: str, status: str):
    with get_db() as conn:
        conn.execute(
            "UPDATE confessions SET log_status = ? WHERE confession_id = ?",
            (status, confession_id),
        )


def mark_group_status(confession_id: str, status: str):
    with get_db() as conn:
        conn.execute(
            "UPDATE confessions SET group_status = ? WHERE confession_id = ?",
            (status, confession_id),
        )


# ---------------------------------------------------------------------------
# Per-user cooldown (simple, in-memory)
# ---------------------------------------------------------------------------
_cooldowns = {}  # user_id -> timestamp of last successful confession
_cooldown_lock = threading.Lock()


def get_cooldown_remaining(user_id: int) -> int:
    with _cooldown_lock:
        last = _cooldowns.get(user_id)
    if not last:
        return 0
    elapsed = time.time() - last
    return max(0, int(COOLDOWN_SECONDS - elapsed))


def set_cooldown(user_id: int):
    with _cooldown_lock:
        _cooldowns[user_id] = time.time()


# ---------------------------------------------------------------------------
# Conversation state: users waiting to send a confession after /confess
# ---------------------------------------------------------------------------
_waiting = set()
_waiting_lock = threading.Lock()


def set_waiting(user_id: int, waiting: bool):
    with _waiting_lock:
        if waiting:
            _waiting.add(user_id)
        else:
            _waiting.discard(user_id)


def is_waiting(user_id: int) -> bool:
    with _waiting_lock:
        return user_id in _waiting


def is_private_chat(message) -> bool:
    """
    The bot ONLY talks to users in private chat (DM).
    Group and channel messages are completely ignored — the bot must never
    reply to, quote or tag group members' messages in the connected group.
    """
    return getattr(message.chat, "type", None) == "private"


# ---------------------------------------------------------------------------
# Message templates
# ---------------------------------------------------------------------------
START_TEXT = (
    "Anonymous Chat :\n"
    "\n"
    "Hey there! 👀🤍\n"
    "\n"
    "Welcome to Anonymous Chat!\n"
    "\n"
    "Share your thoughts, secrets and feelings anonymously with group members.\n"
    "\n"
    "Your identity stays 100% hidden — no name, no username, no ID.\n"
    "\n"
    "Use /help to understand how the bot works."
)

HELP_TEXT = (
    "Anonymous Chat :\n"
    "\n"
    "🎭 How to use Anonymous Chat?\n"
    "\n"
    "1. Send /confess.\n"
    "2. Tap ✅ Agree to continue.\n"
    "3. Write your confession.\n"
    "4. Send your message.\n"
    "5. Your confession will be posted anonymously in the connected group.\n"
    "\n"
    "Example: /confess Hello everyone!\n"
    "\n"
    "Your identity stays 100% hidden — no name, no username, no ID."
)

CONSENT_TEXT = (
    "Anonymous Chat :\n"
    "\n"
    "🔐 <b>Quick Notice</b>\n"
    "\n"
    "Before you send a confession, please confirm:\n"
    "\n"
    "• Your confession will be posted <b>anonymously</b> in the connected "
    "group.\n"
    "• Group members will never see your name, username or ID.\n"
    "• Send fresh messages only, not forwarded messages.\n"
    "• Only plain text confessions are supported.\n"
    "\n"
    "Ready to continue?"
)

CONSENT_AGREED_TEXT = (
    "✅ All set!\n"
    "\n"
    "Ab apna confession bhejo 👀"
)

CONSENT_DECLINED_TEXT = (
    "❌ No problem!\n"
    "\n"
    "No confession was sent. You can send /confess again anytime you want."
)

WAITING_PROMPT = "Ab apna confession bhejo 👀"

FRESH_MESSAGE_ONLY_TEXT = (
    "🔄 Please send fresh messages, not forwarded messages.\n"
    "\n"
    "Write your confession as a new, original message."
)

UNSUPPORTED_MEDIA_TEXT = (
    "⚠️ Only plain text confessions are supported.\n"
    "\n"
    "Photos, videos, stickers, voice notes, files and other media are not "
    "accepted. Please send your confession as text."
)

EMPTY_MESSAGE_TEXT = (
    "⚠️ Your message looks empty.\n"
    "\n"
    "Please write your confession as plain text and send it again."
)

TOO_LONG_TEXT = (
    "⚠️ Your confession is too long (over 3500 characters).\n"
    "\n"
    "Telegram messages are limited to 4096 characters. Please shorten your "
    "confession and send it again."
)

COMMAND_WHILE_WAITING_TEXT = (
    "⚠️ I'm waiting for your confession text, and that looks like a command.\n"
    "\n"
    "Send your confession as a plain text message, or use /confess to start over."
)

HINT_TEXT = (
    "👀 Use /confess to send an anonymous confession to the group.\n"
    "\n"
    "Use /help to see how it works."
)

SUCCESS_TEXT = (
    "✅ Your confession has been posted anonymously in the group! 🎭\n"
    "\n"
    "Confession ID: <code>{confession_id}</code>"
)

LOG_FAILED_TEXT = (
    "⚠️ Sorry, something went wrong while sending your confession.\n"
    "\n"
    "Your confession was <b>NOT</b> posted to the group. Please try again "
    "in a few minutes."
)

GROUP_FAILED_TEXT = (
    "⚠️ Your confession could <b>not</b> be posted to the group right now.\n"
    "\n"
    "Confession ID: <code>{confession_id}</code>\n"
    "\n"
    "Please try again later. We never falsely claim success."
)

RATE_LIMITED_TEXT = (
    "⏳ Telegram is currently rate-limiting the bot. Please wait a few "
    "minutes and try again."
)

COOLDOWN_TEXT = (
    "⏳ Please wait {remaining} more second(s) before sending another "
    "confession."
)

# ---------------------------------------------------------------------------
# Message builders (HTML-escape EVERYTHING user-supplied)
# ---------------------------------------------------------------------------
def build_group_message(confession_text: str) -> str:
    """Group post — strictly anonymous, no identity whatsoever."""
    return (
        "🎭 <b>Anonymous Confession</b>\n"
        "\n"
        f"{html.escape(confession_text)}"
    )


def build_log_message(user, confession_text: str, confession_id: str) -> str:
    """Private channel log — full identity for moderation."""
    first_name = html.escape(user.first_name or "")
    last_name = html.escape(user.last_name or "")
    full_name = f"{first_name} {last_name}".strip() or "NA"

    username = f"@{user.username}" if getattr(user, "username", None) else "NA"

    return (
        "🔐 <b>New Confession Received</b>\n"
        "\n"
        f"Name: {full_name}\n"
        f"Username: {html.escape(username)}\n"
        f"User ID: <code>{user.id}</code>\n"
        "\n"
        f"Message: {html.escape(confession_text)}\n"
        "\n"
        f"Confession ID: <code>{confession_id}</code>"
    )


# ---------------------------------------------------------------------------
# Consent keyboard
# ---------------------------------------------------------------------------
def consent_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        types.InlineKeyboardButton("✅ Agree", callback_data="consent:agree"),
        types.InlineKeyboardButton("❌ Decline", callback_data="consent:decline"),
    )
    return keyboard


# ---------------------------------------------------------------------------
# Public commands
# ---------------------------------------------------------------------------
@bot.message_handler(commands=["start"])
def cmd_start(message):
    """Introduction. Only in private chat — never in groups."""
    if not is_private_chat(message):
        return  # ignore group messages completely (no reply, no tag)
    set_waiting(message.from_user.id, False)
    bot.reply_to(message, START_TEXT)


@bot.message_handler(commands=["help"])
def cmd_help(message):
    """Usage instructions. Only in private chat — never in groups."""
    if not is_private_chat(message):
        return  # ignore group messages completely (no reply, no tag)
    set_waiting(message.from_user.id, False)
    bot.reply_to(message, HELP_TEXT)


@bot.message_handler(commands=["confess"])
def cmd_confess(message):
    """
    Submit a confession. Two supported flows:

    1. /confess  -> consent flow (if needed) -> "Ab apna confession bhejo 👀"
                    -> next plain-text message is the confession.
    2. /confess Hello everyone!  -> processed directly, but ONLY if the user
       previously accepted the privacy notice. Content supplied BEFORE consent
       is never retained or processed; the user is asked to accept the notice
       first and then resubmit.

    Only works in private chat — group messages are ignored entirely.
    """
    if not is_private_chat(message):
        return  # ignore group messages completely (no reply, no tag)
    user_id = message.from_user.id

    if not has_consented(user_id):
        # Do NOT retain or process any confession text supplied before consent.
        set_waiting(user_id, False)
        bot.reply_to(
            message,
            CONSENT_TEXT,
            reply_markup=consent_keyboard(),
        )
        return

    # Already consented.
    if message.text.strip() == "/confess":
        # Flow 1: wait for the next text message.
        set_waiting(user_id, True)
        bot.reply_to(message, WAITING_PROMPT)
    else:
        # Flow 2: /confess <text> supplied directly.
        # Strip the command itself (handles /confess@BotName too).
        parts = message.text.split(maxsplit=1)
        confession_text = parts[1].strip() if len(parts) > 1 else ""
        set_waiting(user_id, True)
        if confession_text:
            process_confession(message, confession_text)
        else:
            bot.reply_to(message, WAITING_PROMPT)


# ---------------------------------------------------------------------------
# Consent buttons
# ---------------------------------------------------------------------------
@bot.callback_query_handler(func=lambda call: call.data in ("consent:agree", "consent:decline"))
def on_consent_choice(call):
    user_id = call.from_user.id

    if call.data == "consent:agree":
        save_consent(user_id, agreed=True)
        set_waiting(user_id, True)
        try:
            bot.edit_message_text(
                CONSENT_TEXT,
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=None,
            )
        except Exception:
            pass  # Message may be identical / too old; not critical.
        bot.answer_callback_query(call.id, "✅ You agreed. Ready for your confession!")
        bot.send_message(user_id, CONSENT_AGREED_TEXT)
    else:  # decline
        save_consent(user_id, agreed=False)  # removes any previous consent
        set_waiting(user_id, False)
        try:
            bot.edit_message_text(
                CONSENT_TEXT,
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=None,
            )
        except Exception:
            pass
        bot.answer_callback_query(call.id, "You declined. No confession was sent.")
        bot.send_message(user_id, CONSENT_DECLINED_TEXT)


# ---------------------------------------------------------------------------
# Confession processing
# ---------------------------------------------------------------------------
def process_confession(message, confession_text: str):
    """
    Validate -> log to the private channel -> post to the group.

    Delivery statuses are tracked separately. The group post happens ONLY
    after the private channel log succeeds. Each message is sent exactly
    once (no automatic retries), so duplicates cannot occur.
    """
    user_id = message.from_user.id

    # --- Forwarded messages are rejected -------------------------------
    is_forwarded = bool(
        getattr(message, "forward_from", None)
        or getattr(message, "forward_from_chat", None)
        or getattr(message, "forward_origin", None)
        or getattr(message, "forward_date", None)
        or getattr(message, "forward_sender_name", None)
    )
    if is_forwarded:
        bot.reply_to(message, FRESH_MESSAGE_ONLY_TEXT)
        return  # stay in waiting state

    # --- Empty message ---------------------------------------------------
    if not confession_text.strip():
        bot.reply_to(message, EMPTY_MESSAGE_TEXT)
        return

    # --- Length limit -----------------------------------------------------
    if len(confession_text) > MAX_CONFESSION_LENGTH:
        bot.reply_to(message, TOO_LONG_TEXT)
        return

    # --- Per-user cooldown (owner is exempt) ------------------------------
    remaining = get_cooldown_remaining(user_id)
    if remaining > 0 and user_id != OWNER_ID:
        bot.reply_to(message, COOLDOWN_TEXT.format(remaining=remaining))
        return

    confession_id = generate_confession_id()
    save_confession_record(confession_id, user_id, confession_text)

    log_text = build_log_message(message.from_user, confession_text, confession_id)
    group_text = build_group_message(confession_text)

    # --- Step 1: private logging channel (must succeed first) -------------
    try:
        bot.send_message(LOG_CHANNEL_ID, log_text)
        mark_log_status(confession_id, "logged")
    except ApiTelegramException as e:
        mark_log_status(confession_id, "failed")
        logger.error(
            "Log channel delivery FAILED for confession %s (error %s: %s). "
            "Group posting skipped.",
            confession_id,
            e.error_code,
            e.description,
        )
        set_waiting(user_id, False)
        _safe_reply(message, LOG_FAILED_TEXT)
        return
    except Exception as e:
        mark_log_status(confession_id, "failed")
        logger.error(
            "Log channel delivery FAILED for confession %s: %s. "
            "Group posting skipped.",
            confession_id,
            e,
        )
        set_waiting(user_id, False)
        _safe_reply(message, LOG_FAILED_TEXT)
        return

    # --- Step 2: anonymous group post -------------------------------------
    try:
        bot.send_message(GROUP_ID, group_text)
        mark_group_status(confession_id, "posted")
        set_cooldown(user_id)
        set_waiting(user_id, False)
        _safe_reply(message, SUCCESS_TEXT.format(confession_id=confession_id))
    except ApiTelegramException as e:
        mark_group_status(confession_id, "failed")
        logger.error(
            "Group delivery FAILED for confession %s (error %s: %s). "
            "Logged in private channel only.",
            confession_id,
            e.error_code,
            e.description,
        )
        set_waiting(user_id, False)
        if e.error_code == 429:
            _safe_reply(message, RATE_LIMITED_TEXT)
        else:
            _safe_reply(
                message, GROUP_FAILED_TEXT.format(confession_id=confession_id)
            )
    except Exception as e:
        mark_group_status(confession_id, "failed")
        logger.error(
            "Group delivery FAILED for confession %s: %s. "
            "Logged in private channel only.",
            confession_id,
            e,
        )
        set_waiting(user_id, False)
        _safe_reply(message, GROUP_FAILED_TEXT.format(confession_id=confession_id))


def _safe_reply(message, text):
    """Reply to the user; never let a reply failure crash the polling loop."""
    try:
        bot.reply_to(message, text)
    except Exception as e:
        logger.error("Could not deliver confirmation message to user: %s", e)


# ---------------------------------------------------------------------------
# Non-command text messages (confessions + everything else)
# ---------------------------------------------------------------------------
@bot.message_handler(content_types=["text"])
def on_text(message):
    """
    Handle plain text: a confession if we are waiting for one.
    Group messages are ignored COMPLETELY — the bot never replies to,
    quotes or tags group members' messages in the connected group.
    """
    if not is_private_chat(message):
        return  # group message: stay silent, no reply, no tag

    user_id = message.from_user.id
    text = (message.text or "").strip()

    if is_waiting(user_id):
        if text.startswith("/"):
            # Unknown command while waiting (start/help/confess are handled
            # by their own handlers above).
            bot.reply_to(message, COMMAND_WHILE_WAITING_TEXT)
            return
        process_confession(message, text)
    else:
        # Not waiting for a confession — gently point to /confess.
        bot.reply_to(message, HINT_TEXT)


# ---------------------------------------------------------------------------
# Media / other content types
# ---------------------------------------------------------------------------
NON_TEXT_CONTENT_TYPES = [
    "audio", "photo", "video", "video_note", "voice", "document",
    "sticker", "animation", "dice", "poll", "contact", "location",
    "venue", "story",
]


@bot.message_handler(content_types=NON_TEXT_CONTENT_TYPES)
def on_media(message):
    """Reject unsupported media while waiting for a confession."""
    if not is_private_chat(message):
        return  # group message: stay silent
    if is_waiting(message.from_user.id):
        bot.reply_to(message, UNSUPPORTED_MEDIA_TEXT)
    # When not waiting: silently ignore media.


# ---------------------------------------------------------------------------
# Startup (called ONLY from live.py — runs exactly one polling instance)
# ---------------------------------------------------------------------------
def run():
    """Validate config, remove any old webhook, start long polling."""
    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN is not set. Add it to your environment variables first."
        )
    if not GROUP_ID:
        raise SystemExit("GROUP_ID is not set (the connected group).")
    if not LOG_CHANNEL_ID:
        raise SystemExit("LOG_CHANNEL_ID is not set (the private logging channel).")

    init_db()

    # Remove any previously configured webhook — required before polling.
    try:
        bot.delete_webhook(drop_pending_updates=False)
        logger.info("Any existing Telegram webhook removed.")
    except Exception as e:
        logger.warning("Could not delete a pre-existing webhook: %s", e)

    logger.info(
        "Anonymous Chat bot starting long polling (single instance)..."
    )
    # infinity_polling() blocks the main thread and auto-reconnects on
    # network errors / Telegram timeouts. Exactly ONE polling instance runs
    # (live.py calls run() once, from the main thread).
    bot.infinity_polling(logger_level=logging.WARNING)


if __name__ == "__main__":
    # Direct local run (live.py is the recommended entry point).
    run()
