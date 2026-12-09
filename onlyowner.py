"""Otaku Nexus - owner only commands.

/otbroad <mode> [text]   (or reply to a message with /otbroad <mode>)

Modes
- users  : copy to all users          - fusers : forward to all users
- gcs    : copy to all groups         - fgcs   : forward to all groups
- all    : copy to users + groups     - fall   : forward to users + groups

Copy keeps media, captions, formatting and URL buttons (no "forwarded from" header).
Forward keeps the original header (buttons can't be forwarded).
Text after the mode is sent as a new message (copy modes only; HTML formatting allowed).
"""
import asyncio
import json
import logging
import time
from html import escape

from aiogram import Router
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

import dbase as db
from configaration import OWNER_ID

router = Router()
log = logging.getLogger("otaku.owner")

# mode -> (forward?, users?, groups?)
MODES = {
    "users": (False, True, False),
    "gcs": (False, False, True),
    "all": (False, True, True),
    "fusers": (True, True, False),
    "fgcs": (True, False, True),
    "fall": (True, True, True),
}
MODE_HELP = (
    "<b>Broadcast</b>\n"
    "<blockquote>/otbroad mode  (reply to a message, or add text after the mode)</blockquote>\n"
    "<code>users</code> copy to all users\n"
    "<code>gcs</code> copy to all groups\n"
    "<code>all</code> copy to users + groups\n"
    "<code>fusers</code> forward to all users\n"
    "<code>fgcs</code> forward to all groups\n"
    "<code>fall</code> forward to users + groups\n\n"
    "Copy keeps media, captions, formatting and URL buttons (no forwarded header).\n"
    "Forward keeps the original header (buttons can't be forwarded)."
)

SEND_GAP = 0.05          # seconds between sends (about 20 messages per second, under Telegram's limit)
PROGRESS_EVERY = 200     # edit the progress message every N recipients
_running = False         # only one broadcast at a time


def url_only_markup(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    """Keep only URL buttons of the original message (callback buttons would not work for the copies)."""
    if not markup:
        return None
    rows = []
    for row in markup.inline_keyboard:
        kept = [InlineKeyboardButton(text=b.text, url=b.url) for b in row if b.url]
        if kept:
            rows.append(kept)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _send_one(bot, chat_id: int, forward: bool, src: Message | None, text: str | None, markup) -> str:
    """Returns 'ok', 'blocked' (user blocked the bot / bot was removed) or 'failed'."""
    for attempt in range(2):
        try:
            if src is not None:
                if forward:
                    await bot.forward_message(chat_id, src.chat.id, src.message_id)
                else:
                    await bot.copy_message(chat_id, src.chat.id, src.message_id, reply_markup=markup)
            else:
                try:
                    await bot.send_message(chat_id, text)
                except TelegramBadRequest as e:
                    if "parse" not in str(e).lower() and "entit" not in str(e).lower():
                        raise
                    await bot.send_message(chat_id, text, parse_mode=None)       # broken HTML: send as plain text
            return "ok"
        except TelegramRetryAfter as e:
            if attempt:
                return "failed"
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError:
            return "blocked"
        except TelegramBadRequest as e:
            msg = str(e).lower()
            if "chat not found" in msg or "deactivated" in msg or "kicked" in msg:
                return "blocked"
            log.debug("broadcast to %s failed: %s", chat_id, e)
            return "failed"
        except TelegramAPIError as e:
            log.debug("broadcast to %s failed: %s", chat_id, e)
            return "failed"
    return "failed"


async def _run(bot, status: Message, mode: str, targets: list[int], src: Message | None, text: str | None) -> None:
    global _running
    forward = MODES[mode][0]
    markup = url_only_markup(src.reply_markup) if (src is not None and not forward) else None
    ok = blocked = failed = 0
    started = time.monotonic()
    total = len(targets)
    try:
        for i, chat_id in enumerate(targets, 1):
            res = await _send_one(bot, chat_id, forward, src, text, markup)
            if res == "ok":
                ok += 1
            elif res == "blocked":
                blocked += 1
            else:
                failed += 1
            if i % PROGRESS_EVERY == 0 and i < total:
                try:
                    await status.edit_text(f"<b>Broadcasting...</b>\n{i}/{total} done")
                except TelegramAPIError:
                    pass
            await asyncio.sleep(SEND_GAP)
        secs = int(time.monotonic() - started)
        summary = (f"Mode : {mode}\nTotal : {total}\nSent : {ok}\n"
                   f"Blocked / removed : {blocked}\nFailed : {failed}\nTime : {secs}s")
        try:
            await db.set_setting("last_broadcast", json.dumps({
                "at": int(time.time()), "mode": mode, "total": total, "ok": ok,
                "blocked": blocked, "failed": failed}))
        except Exception:
            log.exception("could not save broadcast summary")
        try:
            await status.edit_text(f"<b>Broadcast finished</b>\n<blockquote>{escape(summary)}</blockquote>")
        except TelegramAPIError:
            await status.answer(f"<b>Broadcast finished</b>\n<blockquote>{escape(summary)}</blockquote>")
    except Exception:
        log.exception("broadcast crashed")
        try:
            await status.edit_text(f"<b>Broadcast stopped</b>\nSent {ok}/{total} before an error. See the log.")
        except TelegramAPIError:
            pass
    finally:
        _running = False


@router.message(Command("otbroad"))
async def otbroad_cmd(m: Message, command: CommandObject):
    global _running
    if not m.from_user or m.from_user.id != OWNER_ID:
        return                                            # owner only: stay silent for everyone else
    args = (command.args or "").strip()
    mode, _, rest = args.partition(" ")
    mode = mode.lower()
    if mode not in MODES:
        return await m.reply(MODE_HELP)
    forward, to_users, to_groups = MODES[mode]
    src = m.reply_to_message
    if src is not None and (src.forum_topic_created or src.forum_topic_edited):
        src = None                                        # replying to a topic header is not a message to send
    text = rest.strip() or None
    if src is None and not text:
        return await m.reply("<b>Nothing to send</b>\nReply to a message, or add the text after the mode.")
    if src is None and forward:
        return await m.reply("<b>Forward needs a message</b>\nReply to the message you want to forward.")
    if _running:
        return await m.reply("<b>Busy</b>\nA broadcast is already running. Wait for it to finish.")

    targets: list[int] = []
    if to_users:
        targets += await db.all_user_ids()
    if to_groups:
        targets += await db.all_group_ids()
    targets = list(dict.fromkeys(targets))                # no duplicates, keeps order
    if not targets:
        return await m.reply("<b>No recipients</b>\nThe database has no users or groups yet.")

    _running = True
    status = await m.reply(f"<b>Broadcasting...</b>\n0/{len(targets)} done")
    asyncio.create_task(_run(m.bot, status, mode, targets, src, None if src is not None else text))
