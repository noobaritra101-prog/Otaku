"""Otaku Nexus - activity logs.

Every log is posted to a topic of the log group (LOG_GROUP, a forum supergroup; the bot must be admin there
with permission to post). Topics are set in configaration.LOG_TOPICS.

Logged: gift, nex send, group added, group removed, drop (spawn and bind), exo (completed exchange).

Logging never blocks or breaks a command: log() runs in the background and swallows every error.
"""
import asyncio
import logging
from html import escape

from aiogram import Bot, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatMemberUpdated, LinkPreviewOptions

import dbase as db
from configaration import LOG_GROUP, LOG_TOPICS

router = Router()
_log = logging.getLogger("otaku.logs")
_tasks: set[asyncio.Task] = set()
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}


# ───────────── helpers ─────────────
def user_link(user_id: int, name: str | None, username: str | None = None) -> str:
    """'Name (@username) | ID : 123' (username only when known)."""
    at = f" (@{escape(username)})" if username else ""
    return f'<a href="tg://user?id={user_id}">{escape(name or "Collector")}</a>{at} | ID : <code>{user_id}</code>'


def chat_line(chat_id: int, title: str | None, username: str | None = None) -> str:
    """'Title | ID : -100123' (title links to the group when it is public)."""
    name = escape(title or "Unknown group")
    if username:
        name = f'<a href="https://t.me/{username}">{name}</a>'
    return f"{name} | ID : <code>{chat_id}</code>"


async def chat_line_by_id(chat_id: int) -> str:
    """Group line built from the stored title (used where only the chat id is at hand)."""
    try:
        row = await db.get_chat(chat_id)
    except Exception:
        row = None
    return chat_line(chat_id, row["title"] if row else None)


def block(title: str, *lines: str) -> str:
    return f"<b>{escape(title)}</b>\n" + "\n".join(lines)


# ───────────── sending ─────────────
async def _send(bot: Bot, kind: str, text: str) -> None:
    topic = LOG_TOPICS.get(kind)
    if not LOG_GROUP or topic is None:
        return
    try:
        await bot.send_message(f"@{LOG_GROUP}", text, message_thread_id=topic,
                               link_preview_options=_NO_PREVIEW)
    except TelegramAPIError as e:
        _log.warning("log '%s' failed: %s", kind, e)
    except Exception:
        _log.exception("log '%s' crashed", kind)


def log(bot: Bot, kind: str, text: str) -> None:
    """Fire and forget: post `text` (HTML) to the topic of `kind`."""
    t = asyncio.create_task(_send(bot, kind, text))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


# ───────────── group added / removed ─────────────
_IN = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.RESTRICTED}
_OUT = {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}


@router.my_chat_member()
async def bot_membership(ev: ChatMemberUpdated):
    if ev.chat.type not in GROUPS:
        return
    old, new = ev.old_chat_member.status, ev.new_chat_member.status
    who = user_link(ev.from_user.id, ev.from_user.first_name, ev.from_user.username) if ev.from_user else "Unknown"
    group = chat_line(ev.chat.id, ev.chat.title, ev.chat.username)
    if old in _OUT and new in _IN:
        try:
            count = str(await ev.bot.get_chat_member_count(ev.chat.id))
        except Exception:
            count = "unknown"
        log(ev.bot, "add_group", block("Group added", f"Group : {group}", f"Added by : {who}", f"Members : {count}"))
    elif old in _IN and new in _OUT:
        how = "Removed" if new == ChatMemberStatus.KICKED else "Left"
        log(ev.bot, "remove_group", block("Group removed", f"Group : {group}", f"{how} by : {who}"))
