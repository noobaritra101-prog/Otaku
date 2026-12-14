"""Otaku Nexus - owner only commands.

Commands here: /otbroad (owner), /cupload (owner, co-owners, bot admins) and /stats (owner, co-owners, bot admins),
plus the quest admin commands from xquest.py: /xq on|off|pause, /xstats and /xchars (owner, co-owners, bot admins).

/otbroad <mode> [text]   (or reply to a message with /otbroad <mode>)

Modes
- users  : copy to all users          - fusers : forward to all users
- gcs    : copy to all groups         - fgcs   : forward to all groups
- all    : copy to users + groups     - fall   : forward to users + groups

Copy modes send a native rich message (Rich Markdown) when they can:
- text after the mode is sent as a rich message (Rich Markdown: headings, quotes, tables, dividers...)
- a replied plain text / photo / video / animation message is rebuilt as a rich message
  (its text or caption is read as Rich Markdown, the media is kept, URL buttons are kept)
Anything else (stickers, documents, polls, or messages with Telegram formatting) is copied as before, and if the
rich send fails for a chat it falls back to a normal copy / HTML message.
Forward keeps the original header (buttons can't be forwarded).
"""
import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from html import escape

from aiogram import Router
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter,
)
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

import dbase as db
import waifu
import xquest
from configaration import (
    OWNER_ID, CO_OWNERS, RARITIES, RICH_MESSAGES, CURRENCY_NAME,
)
from richmsg import esc, send_rich

router = Router()
log = logging.getLogger("otaku.owner")
xquest.attach(router, user=False)       # /xq, /xstats, /xchars (the player commands are included from main.py)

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
    "Copy sends a rich message (text after the mode, or a replied text / photo / video / animation) and keeps URL buttons.\n"
    "Forward keeps the original header (buttons can't be forwarded)."
)

RATE = 28                # messages per second for the whole broadcast (Telegram's limit is about 30)
WORKERS = 40             # sends in flight at once, so network delay no longer slows the broadcast
PROGRESS_EVERY = 3.0     # seconds between progress edits
_running = False         # only one broadcast at a time


class Limiter:
    """Shared rate limiter: hands out send slots RATE times a second and pauses everybody on a flood-wait."""

    def __init__(self, rate: float):
        self.interval = 1.0 / rate
        self.next = 0.0
        self.pause_until = 0.0
        self.lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self.lock:
            now = time.monotonic()
            slot = max(now, self.next, self.pause_until)
            self.next = slot + self.interval
        if slot > now:
            await asyncio.sleep(slot - now)

    def pause(self, secs: float) -> None:
        self.pause_until = max(self.pause_until, time.monotonic() + secs)


# entities that are just auto-detected links etc.; any other entity means the message has Telegram formatting
PLAIN_ENTITIES = {"url", "text_link", "mention", "hashtag", "cashtag", "bot_command", "email", "phone_number"}


def rich_source(src: Message | None, text: str | None):
    """(markdown, media) for a rich send, or None when the message must be copied the old way.
    media = (file_id, kind) with kind photo / video / animation."""
    if src is None:
        return (text, None) if text else None
    entities = src.entities or src.caption_entities or []
    if any(e.type not in PLAIN_ENTITIES for e in entities):
        return None                                       # formatted message: a normal copy keeps it exactly
    raw = src.text or src.caption or ""
    if src.photo:
        media = (src.photo[-1].file_id, "photo")
    elif src.animation:
        media = (src.animation.file_id, "animation")
    elif src.video:
        media = (src.video.file_id, "video")
    elif src.text:
        media = None
    else:
        return None
    if not raw and media is None:
        return None
    return raw, media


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


async def _send_one(bot, chat_id: int, forward: bool, src: Message | None, text: str | None, markup,
                    limiter: Limiter, rich=None, spoiler: bool = False) -> str:
    """Returns 'ok', 'blocked' (user blocked the bot / bot was removed) or 'failed'."""
    for attempt in range(3):
        await limiter.wait()
        try:
            if rich is not None:
                try:
                    md, media = rich
                    await send_rich(bot, chat_id, md, media=media, reply_markup=markup, spoiler=spoiler)
                    return "ok"
                except (TelegramNotFound, TelegramBadRequest) as e:
                    msg = str(e).lower()
                    if "chat not found" in msg or "deactivated" in msg or "kicked" in msg:
                        raise
                    log.debug("rich send to %s failed, using normal send: %s", chat_id, e)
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
            limiter.pause(e.retry_after + 1)          # everybody waits, then this send is retried
            if attempt == 2:
                return "failed"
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
    rich = None if forward else rich_source(src, text if src is None else None)
    spoiler = bool(src is not None and src.has_media_spoiler)
    count = {"ok": 0, "blocked": 0, "failed": 0}
    started = time.monotonic()
    total = len(targets)
    limiter = Limiter(RATE)
    queue: asyncio.Queue = asyncio.Queue()
    for chat_id in targets:
        queue.put_nowait(chat_id)

    async def worker() -> None:
        while True:
            try:
                chat_id = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            count[await _send_one(bot, chat_id, forward, src, text, markup, limiter, rich, spoiler)] += 1

    async def progress() -> None:
        last = -1
        while True:
            await asyncio.sleep(PROGRESS_EVERY)
            done = sum(count.values())
            if done != last:
                last = done
                try:
                    await status.edit_text(f"<b>Broadcasting...</b>\n{done}/{total} done")
                except TelegramAPIError:
                    pass

    ticker = asyncio.create_task(progress())
    try:
        await asyncio.gather(*(worker() for _ in range(min(WORKERS, total))))
        ticker.cancel()
        ok, blocked, failed = count["ok"], count["blocked"], count["failed"]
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
            await status.edit_text(f"<b>Broadcast stopped</b>\nSent {count['ok']}/{total} before an error. See the log.")
        except TelegramAPIError:
            pass
    finally:
        ticker.cancel()
        _running = False


@router.message(Command("otbroad"))
async def otbroad_cmd(m: Message, command: CommandObject):
    global _running
    if not m.from_user or m.from_user.id != OWNER_ID:
        return                                            # owner only: stay silent for everyone else
    args = (command.args or "").strip()
    parts = args.split(None, 1)                           # also works when the text starts on a new line
    mode = parts[0].lower() if parts else ""
    rest = parts[1] if len(parts) > 1 else ""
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


# ───────────── /cupload: manage community uploads (owner + co-owners) ─────────────
CUPLOAD_HELP = (
    "<b>Community uploads</b>\n\n"
    "/cupload on | off\n"
    "/cupload ban | unban (reply, user id or @username)\n"
    "/cupload list\n"
    "/cupload request\n\n"
    "<code>on</code> / <code>off</code> turn member uploads on or off\n"
    "<code>ban</code> / <code>unban</code> block or allow a member\n"
    "<code>list</code> banned members\n"
    "<code>request</code> all uploads waiting for approval"
)


def _mention(uid, name: str) -> str:
    return f'<a href="tg://user?id={uid}">{escape(name or str(uid))}</a>'


async def _resolve_target(m: Message, arg: str) -> tuple[int, str] | None:
    """(user_id, name) from a reply, a numeric id or an @username."""
    if m.reply_to_message and m.reply_to_message.from_user and not m.reply_to_message.from_user.is_bot:
        u = m.reply_to_message.from_user
        return u.id, u.first_name or str(u.id)
    arg = arg.strip()
    if arg.isdigit():
        uid = int(arg)
        return uid, (await db.get_user_name(uid)) or str(uid)
    if arg:
        uname = arg.lstrip("@").lower()
        async with db._db.execute(
                "SELECT user_id, first_name FROM users WHERE lower(username)=?", (uname,)) as cur:
            r = await cur.fetchone()
        if r:
            return r[0], r[1] or str(r[0])
        try:
            chat = await m.bot.get_chat(f"@{uname}")
            if chat.type == ChatType.PRIVATE:
                return chat.id, chat.first_name or str(chat.id)
        except Exception:
            pass
    return None


@router.message(Command("cupload"))
async def cupload_cmd(m: Message, command: CommandObject):
    if not m.from_user or not await waifu.allowed(m.from_user.id):
        return                                            # owner, co-owners and bot admins only: silent for everyone else
    parts = (command.args or "").split(None, 1)
    act = parts[0].lower() if parts else ""
    arg = parts[1] if len(parts) > 1 else ""
    st = waifu.CSTATE

    if act in ("on", "off"):
        st["on"] = act == "on"
        waifu.cstate_save()
        return await m.reply(f"<b>Community uploads are now {'ON' if st['on'] else 'OFF'}</b>")

    if act in ("ban", "unban"):
        target = await _resolve_target(m, arg)
        if not target:
            return await m.reply("<b>User not found</b>\nReply to the member, or send their user id or @username.")
        uid, name = target
        if await waifu.allowed(uid):
            return await m.reply("You can't ban an owner, co-owner or admin.")
        if act == "ban":
            st["banned"][str(uid)] = name
            waifu.cstate_save()
            return await m.reply(f"<b>Banned</b>\n{_mention(uid, name)} can't send community uploads.")
        if st["banned"].pop(str(uid), None) is None:
            return await m.reply(f"{_mention(uid, name)} is not banned.")
        waifu.cstate_save()
        return await m.reply(f"<b>Unbanned</b>\n{_mention(uid, name)} can send community uploads again.")

    if act == "list":
        if not st["banned"]:
            return await m.reply("<b>Banned members</b>\nNobody is banned.")
        lines = [f"{i}) {_mention(uid, name)} · <code>{uid}</code>"
                 for i, (uid, name) in enumerate(st["banned"].items(), 1)]
        return await m.reply("<b>Banned members</b>\n\n" + "\n".join(lines))

    if act == "request":
        if not waifu.SUBS:
            return await m.reply("<b>Upload requests</b>\nNothing is waiting for approval.")
        lines = []
        for i, sub in enumerate(waifu.SUBS.values(), 1):
            link = f'<a href="{waifu.post_link(sub["msg_id"])}">{escape(sub["name"])}</a>'
            lines.append(f"{i}) {link} ({escape(sub['series'])}) - command by {_mention(sub['uid'], sub['uname'])}")
        chunks, cur, size = [], [], 0
        for ln in lines:
            if size + len(ln) > 3500:
                chunks.append(cur); cur, size = [], 0
            cur.append(ln); size += len(ln) + 1
        chunks.append(cur)
        no_prev = LinkPreviewOptions(is_disabled=True)
        for i, ch in enumerate(chunks):
            head = "<b>Upload requests</b>\n\n" if i == 0 else ""
            await m.reply(head + "\n".join(ch), link_preview_options=no_prev)
        return

    await m.reply(CUPLOAD_HELP + f"\n\nNow: community uploads {'ON' if st['on'] else 'OFF'}, {len(st['banned'])} banned.")


# ───────────── /stats (staff) ─────────────
def _growth(today: int, yesterday: int) -> str:
    diff = today - yesterday
    if yesterday:
        return f"{diff:+d} ({diff / yesterday * 100:+.0f}%) vs yesterday"
    return f"{diff:+d} vs yesterday"


async def simple_stats(m: Message):
    """What everyone sees: total characters and the bot's ping, plain text (no table)."""
    t0 = time.perf_counter()
    sent = await m.reply("Checking...")
    ping = (time.perf_counter() - t0) * 1000
    text = f"<b>Bot stats</b>\nTotal characters: <b>{await db.count_characters()}</b>\nPing: <b>{ping:.0f} ms</b>"
    try:
        await sent.edit_text(text)
    except TelegramAPIError:
        await m.reply(text)


async def _reply_rich(m: Message, md: str, html: str) -> None:
    """Rich message reply (same topic, threaded to the command) with HTML fallback."""
    if RICH_MESSAGES:
        try:
            await send_rich(m.bot, m.chat.id, md, reply_to_message_id=m.message_id,
                            message_thread_id=m.message_thread_id if m.is_topic_message else None)
            return
        except Exception as e:
            log.warning("rich reply failed in chat %s, using HTML fallback: %s", m.chat.id, e)
    await m.reply(html)


@router.message(Command("stats"))
async def stats_cmd(m: Message):
    """Staff only. Owner: full stats everywhere. Co-owners and bot admins: full stats in DM, total characters
    and ping in groups. Normal users are ignored (no reply)."""
    uid = m.from_user.id if m.from_user else 0
    if not uid:
        return
    if uid != OWNER_ID and uid not in CO_OWNERS:
        try:
            from waifu import allowed        # lazy: waifu may import this module
            if not await allowed(uid):          # normal users: ignored, no reply
                return
        except Exception:
            log.exception("/stats admin check failed")
            return
    full = uid == OWNER_ID or m.chat.type == ChatType.PRIVATE
    if not full:
        return await simple_stats(m)
    await owner_stats(m)


_elig_cache: dict[int, tuple[float, int | None]] = {}      # chat id -> (time, member count)
ELIG_TTL = 600.0


async def eligible_groups(bot) -> tuple[int, int, int]:
    """Groups with drops switched on, split by the member rule: (eligible, too small, unknown).
    Eligible = drops on and at least drop.MIN_GROUP_MEMBERS members. Counts are cached for 10 minutes."""
    import drop
    ids = await db.drop_enabled_group_ids()
    sem = asyncio.Semaphore(10)
    now = time.monotonic()

    async def count(cid: int) -> int | None:
        hit = _elig_cache.get(cid)
        if hit and now - hit[0] < ELIG_TTL:
            return hit[1]
        async with sem:
            try:
                n = await bot.get_chat_member_count(cid)
            except TelegramAPIError:
                n = None                      # bot removed from the group, or Telegram will not say
        _elig_cache[cid] = (now, n)
        return n

    counts = await asyncio.gather(*(count(c) for c in ids))
    ok = sum(1 for n in counts if n is not None and n >= drop.MIN_GROUP_MEMBERS)
    small = sum(1 for n in counts if n is not None and n < drop.MIN_GROUP_MEMBERS)
    return ok, small, len(counts) - ok - small


async def owner_stats(m: Message):
    import drop
    s = await db.full_stats()
    elig, small, unknown = await eligible_groups(m.bot)
    avg = s["copies"] / s["collectors"] if s["collectors"] else 0
    rar = [(name, s["by_rarity"].get(name, 0)) for name, *_ in RARITIES]
    rar += [(k, v) for k, v in s["by_rarity"].items() if k not in {n for n, _ in rar}]
    rar = [(n, c) for n, c in rar if c]

    rows = [
        ("Users", [
            ("Total", s["users"]),
            ("New today", s["users_today"]),
            ("Growth today", _growth(s["users_today"], s["users_yesterday"])),
            ("New yesterday", s["users_yesterday"]),
            ("New last 7 days", s["users_7d"]),
            ("New last 30 days", s["users_30d"]),
            ("With characters", s["collectors"]),
            ("Daily claims, last 24h", s["daily_24h"]),
            ("Daily claims, last 7 days", s["users_active_daily_7d"]),
        ]),
        ("Groups", [
            ("Total", s["chats"]),
            ("Added today", s["chats_today"]),
            ("Growth today", _growth(s["chats_today"], s["chats_yesterday"])),
            ("Added last 7 days", s["chats_7d"]),
            ("Drops enabled", s["chats_drop_on"]),
            (f"Eligible for drops ({drop.MIN_GROUP_MEMBERS}+ members)", elig),
            ("Enabled but too small", small),
            ("Enabled, count unavailable", unknown),
            ("Drops disabled", s["chats_drop_off"]),
            ("Drops waiting now", s["drops_live"]),
        ]),
        ("Characters", [
            ("Total", s["chars"]),
            ("Waifus", s["waifus"]),
            ("Husbandos", s["husbandos"]),
            ("Series", s["series"]),
            ("Added today", s["chars_today"]),
            ("Added last 7 days", s["chars_7d"]),
            ("Unique owned by someone", s["owned_unique"]),
        ]),
        ("Economy", [
            ("Copies owned", s["copies"]),
            ("Average per collector", f"{avg:.1f}"),
            (f"{CURRENCY_NAME} in circulation", f"{s['nex_total']:,}"),
            ("Bot admins", s["admins"]),
        ]),
    ]
    try:
        lb = json.loads(await db.get_setting("last_broadcast") or "{}")
    except Exception:
        lb = {}
    if lb:
        when = datetime.fromtimestamp(lb["at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        rows.append(("Last broadcast", [
            ("When", when),
            ("Mode", lb.get("mode", "?")),
            ("Sent", f"{lb.get('ok', 0)}/{lb.get('total', 0)}"),
            ("Blocked / removed", lb.get("blocked", 0)),
            ("Failed", lb.get("failed", 0)),
        ]))
    md = "## Bot stats\n\n"
    html = "<b>Bot stats</b>\n(today is the UTC day)\n"
    for title, items in rows:
        md += f"**{title}**\n\n| Stat | Value |\n|---|---:|\n" + "\n".join(f"| {esc(k)} | {esc(str(v))} |" for k, v in items) + "\n\n"
        html += f"\n<b>{title}</b>\n<blockquote>" + "\n".join(f"{escape(k)}: <b>{escape(str(v))}</b>" for k, v in items) + "</blockquote>"
    if rar:
        md += "**Characters by rarity**\n\n| Rarity | Count |\n|---|---:|\n" + "\n".join(f"| {esc(n)} | {c} |" for n, c in rar)
        html += "\n\n<b>Characters by rarity</b>\n<blockquote>" + "\n".join(f"{escape(n)}: <b>{c}</b>" for n, c in rar) + "</blockquote>"
    await _reply_rich(m, md.strip(), html)
