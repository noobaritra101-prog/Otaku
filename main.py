import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from html import escape

from aiogram import BaseMiddleware, Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, WebAppInfo,
)

import dbase as db
import inspect

import ads
import backup
import drop
import harem
import logs
import minigame
import onlyowner
import richmsg
import search
import webapi
import shop
import waifu
from minigame import fmt_wait
from richmsg import esc
from configaration import (
    BOT_TOKEN, BOT_NAME, BOT_USERNAME, MAIN_GROUP, NEWS_CHANNEL, OWNER_ID, DROP_EVERY,
    RICH_MESSAGES, CAPTION_ABOVE_MEDIA, CURRENCY_NAME, CURRENCY_SYMBOL,
    DAILY_AMOUNT, DAILY_BIO_AMOUNT, DAILY_COOLDOWN, RARITIES, SUB_RARITIES, CO_OWNERS,
)

router = Router()
log = logging.getLogger("otaku")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

_RICH_CAN_REPLY = "reply_to_message_id" in inspect.signature(richmsg.send_rich).parameters


async def send_rich(m: Message, md: str, **kw):
    """Rich message sent as a reply to the user's command message."""
    if _RICH_CAN_REPLY:
        kw["reply_to_message_id"] = m.message_id
    else:
        log.warning("richmsg.send_rich has no reply_to_message_id; rich reply is not threaded")
    return await richmsg.send_rich(m.bot, m.chat.id, md, **kw)

MAX_CMD_AGE = 60        # seconds: commands older than this are ignored


class IgnoreOldMessages(BaseMiddleware):
    """Skip messages that were sent while the bot was offline / are too old."""
    async def __call__(self, handler, event: Message, data):
        if time.time() - event.date.timestamp() > MAX_CMD_AGE:
            return None
        return await handler(event, data)


# ───────────── /start (rich message + HTML fallback) ─────────────
def start_kb(styled: bool = True) -> InlineKeyboardMarkup:
    # `style` (primary / success / danger) = coloured buttons, Bot API 10.3
    blue = {"style": "primary"} if styled else {}
    green = {"style": "success"} if styled else {}
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Main Group", **blue, url=f"https://t.me/{MAIN_GROUP}"),
         InlineKeyboardButton(text="News 🗞️", **green, url=f"https://t.me/{NEWS_CHANNEL}")],
        [InlineKeyboardButton(text="Add Me 🧿", **blue,
                              url=f"https://t.me/{BOT_USERNAME}?startgroup=true")],
    ])


def start_md(name: str) -> str:
    """Rich Markdown start text: title, divider, welcome, three steps, divider, footer. No quote."""
    return (
        f"# Welcome to {esc(BOT_NAME)}\n\n"
        "---\n\n"
        f"Hey **{esc(name)}**, ready to build your collection?\n\n"
        "1. Waifus and husbandos drop in your groups\n"
        "2. Bind them by name before anyone else\n"
        "3. Grow your harem, trade and shop\n\n"
        "---\n\n"
        "###### Add me to a group and let the drops begin"
    )


def start_html(name: str) -> str:
    return (
        f"<b>Welcome to {BOT_NAME}</b>\n"
        "──────────\n"
        f"Hey <b>{escape(name)}</b>, ready to build your collection?\n\n"
        "1. Waifus and husbandos drop in your groups\n"
        "2. Bind them by name before anyone else\n"
        "3. Grow your harem, trade and shop\n"
        "──────────\n"
        "Add me to a group and let the drops begin"
    )


async def _start_media() -> tuple[str, str] | None:
    fid = await db.get_setting("start_file_id")
    kind = await db.get_setting("start_type")
    if fid and kind in ("photo", "video", "animation"):
        return fid, kind
    return None


async def _send_start_rich(m: Message, kb: InlineKeyboardMarkup) -> None:
    """Rich message /start. The /setstart media (video / GIF / photo) is a media block inside it."""
    await send_rich(
        m, start_md(m.from_user.first_name),
        media=await _start_media(),
        reply_markup=kb,
        message_thread_id=topic_id(m),
        media_below=CAPTION_ABOVE_MEDIA,
    )


async def _send_start_html(m: Message, kb: InlineKeyboardMarkup) -> None:
    """HTML fallback (media as caption, or plain text if there is no media / media fails)."""
    text = start_html(m.from_user.first_name)
    media = await _start_media()
    if media:
        fid, kind = media
        send = {"photo": m.reply_photo, "video": m.reply_video,
                "animation": m.reply_animation}[kind]
        try:
            await send(fid, caption=text, reply_markup=kb,
                       show_caption_above_media=CAPTION_ABOVE_MEDIA)
            return
        except TelegramBadRequest as e:
            if "button" in str(e).lower():
                raise            # let the caller retry with plain buttons
            log.warning("start media failed, falling back to text: %s", e)
    await m.reply(text, reply_markup=kb, link_preview_options=NO_PREVIEW)


def _button_error(e: Exception) -> bool:
    return "button" in str(e).lower()


async def send_start(m: Message) -> None:
    """Order: rich + coloured buttons, rich + plain buttons, HTML + coloured, HTML + plain."""
    for styled in (True, False):
        kb = start_kb(styled=styled)
        if RICH_MESSAGES:
            try:
                await _send_start_rich(m, kb)
                return
            except Exception as e:
                if styled and _button_error(e):
                    log.warning("coloured buttons rejected (rich start), retrying plain: %s", e)
                    continue
                log.warning("rich start failed, using HTML fallback: %s", e)
        try:
            await _send_start_html(m, kb)
            return
        except TelegramBadRequest as e:
            if styled and _button_error(e):
                log.warning("coloured buttons rejected (HTML start), retrying plain: %s", e)
                continue
            raise


GROUP_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)


def topic_id(m: Message) -> int | None:
    """Forum topic id (None outside topics), so replies land in the same topic."""
    return m.message_thread_id if m.is_topic_message else None


async def reply_rich(m: Message, md: str, html: str) -> None:
    """Rich message reply with HTML fallback."""
    if RICH_MESSAGES:
        try:
            await send_rich(m, md, message_thread_id=topic_id(m))
            return
        except Exception as e:
            log.warning("rich reply failed in chat %s, using HTML fallback: %s", m.chat.id, e)
    await m.reply(html)


async def notice(m: Message, title: str, text: str) -> None:
    """Short rich notice (heading + quote) with HTML fallback."""
    await reply_rich(
        m, f"### {esc(title)}\n\n> {esc(text)}",
        f"<b>{escape(title)}</b>\n<blockquote>{escape(text)}</blockquote>")


async def group_start(m: Message) -> None:
    """Groups get the exact same /start reply as PM (after registering the chat)."""
    if m.chat.type in GROUP_TYPES:
        try:
            await db.upsert_chat(m.chat.id, m.chat.title)
        except Exception:
            log.exception("upsert_chat failed (continuing)")
    if m.from_user:
        try:
            await db.upsert_user(m.from_user.id, m.from_user.username, m.from_user.first_name)
        except Exception:
            log.exception("upsert_user failed (continuing)")
    await send_start(m)


@router.message(CommandStart())
async def start_cmd(m: Message):
    try:
        if m.chat.type == ChatType.PRIVATE:
            u = m.from_user
            await db.upsert_user(u.id, u.username, u.first_name)
            await send_start(m)
        else:
            await group_start(m)
    except Exception:
        log.exception("/start failed in chat %s (%s)", m.chat.id, m.chat.type)
        try:                                  # last resort so the command never stays silent
            await m.reply(f"<b>{BOT_NAME}</b>\nWelcome. Open me in PM to get started.")
        except Exception:
            log.exception("/start last-resort reply failed")


# ───────────── /oweb: the website (mini app) ─────────────
WEB_URL = "https://t.me/Otakunx_bot/otakuapp"


@router.message(Command("oweb"))
async def oweb_cmd(m: Message):
    """Link to the Otaku Nexus mini app. Private chat: opens inside Telegram (web app button).
    Groups cannot use web app buttons, so there it is a normal link button."""
    text = ("<b>Otaku Nexus mini app</b>\n"
            "Browse the owner's collection, the daily shop and the games.")
    # t.me/<bot>/<app> is a direct link: it opens inside Telegram in private chats and in groups
    for styled in (True, False):
        extra = {"style": "primary"} if styled else {}
        btn = InlineKeyboardButton(text="Open the mini app", url=WEB_URL, **extra)
        try:
            await m.reply(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[btn]]))
            return
        except TelegramBadRequest as e:
            if styled and "button" in str(e).lower():
                continue
            raise


# ───────────── currency ─────────────
@router.message(Command("mynex"))
async def my_nex(m: Message):
    u = m.from_user
    if not u:
        return
    try:
        await db.upsert_user(u.id, u.username, u.first_name)
        amount = await db.get_nex(u.id)
    except Exception:
        log.exception("/mynex database error")
        return await notice(m, "Something went wrong", "Try again in a moment.")

    if RICH_MESSAGES:
        md = f"## Your {CURRENCY_NAME} : **{amount}** {CURRENCY_SYMBOL}"
        try:
            await send_rich(m, md, message_thread_id=topic_id(m))
            return
        except Exception as e:
            log.warning("rich /mynex failed, using HTML fallback: %s", e)

    await m.reply(f"<b>Your {CURRENCY_NAME} : {amount}</b> {CURRENCY_SYMBOL}")


_nex_lock = db.nex_lock         # shared with minigame.py so balances can't race


def mention(u) -> str:
    return f'<a href="tg://user?id={u.id}">{escape(u.first_name)}</a>'


def mention_md(u) -> str:
    return f"[{esc(u.first_name)}](tg://user?id={u.id})"


@router.message(Command("ngive"))
async def n_give(m: Message, command: CommandObject):
    """/ngive <amount> (as a reply) - send Nex to the replied user."""
    u = m.from_user
    if not u:
        return
    r = m.reply_to_message
    arg = (command.args or "").strip().split()

    async def fail(title: str, text: str):
        await reply_rich(m, f"### {esc(title)}\n\n{esc(text)}", f"<b>{escape(title)}</b>\n{escape(text)}")

    if not r or not r.from_user or r.forum_topic_created or len(arg) != 1:
        return await fail("Usage", "Reply to someone with /ngive amount. Example: /ngive 100")
    if not arg[0].isascii() or not arg[0].isdigit() or int(arg[0]) <= 0:
        return await fail("Invalid amount", "Use a whole number above 0.")

    amount = int(arg[0])
    target = r.from_user
    if target.is_bot:
        return await fail("Not allowed", f"You can't send {CURRENCY_NAME} to a bot.")
    if target.id == u.id:
        return await fail("Not allowed", f"You can't send {CURRENCY_NAME} to yourself.")

    await db.upsert_user(u.id, u.username, u.first_name)
    await db.upsert_user(target.id, target.username, target.first_name)

    async with _nex_lock:
        balance = await db.get_nex(u.id)
        if balance < amount:
            return await fail(
                f"Not enough {CURRENCY_NAME}",
                f"You have {balance} {CURRENCY_SYMBOL}, you tried to send {amount} {CURRENCY_SYMBOL}.")
        await db.add_nex(u.id, -amount)
        try:
            await db.add_nex(target.id, amount)
        except Exception:
            log.exception("/ngive credit failed, refunding %s to %s", amount, u.id)
            await db.add_nex(u.id, amount)
            return await fail("Transfer failed", "Nothing was taken. Try again.")
    md = (
        f"{mention_md(u)} sent **{amount}** {CURRENCY_SYMBOL} to {mention_md(target)}"
    )
    html = (
        f"{mention(u)} sent <b>{amount}</b> {CURRENCY_SYMBOL} to {mention(target)}"
    )
    await reply_rich(m, md, html)
    logs.log(m.bot, "nex_send", logs.block(
        f"{CURRENCY_NAME} sent",
        f"From : {logs.user_link(u.id, u.first_name, u.username)}",
        f"To : {logs.user_link(target.id, target.first_name, target.username)}",
        f"Amount : {amount} {CURRENCY_SYMBOL}",
        f"Group : {logs.chat_line(m.chat.id, m.chat.title, m.chat.username)}"
        if m.chat.type != ChatType.PRIVATE else "Chat : private"))


# ───────────── /daily ─────────────
async def bio_has_bot(bot, user_id: int) -> tuple[bool, str]:
    """(is @botusername in the user's bio?, bot username). Falls back to (False, ...) on any error."""
    uname = ""
    try:
        uname = (await bot.me()).username or ""
        bio = (await bot.get_chat(user_id)).bio or ""
        return bool(uname) and f"@{uname}".lower() in bio.lower(), uname
    except Exception as e:
        log.debug("bio check failed for %s: %s", user_id, e)
        return False, uname


@router.message(Command("daily"))
async def daily_cmd(m: Message):
    u = m.from_user
    if not u:
        return
    try:
        await db.upsert_user(u.id, u.username, u.first_name)
        bonus, uname = await bio_has_bot(m.bot, u.id)
        amount = DAILY_BIO_AMOUNT if bonus else DAILY_AMOUNT
        # daily resets at 00:00 UTC: claimable again once the last claim is older than today's UTC midnight
        now_utc = datetime.now(timezone.utc)
        since_midnight = int((now_utc - now_utc.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds())
        ok, balance, _ = await db.claim_daily(u.id, amount, max(1, since_midnight))
        left = 86400 - since_midnight
    except Exception:
        log.exception("/daily database error")
        return await notice(m, "Something went wrong", "Try again in a moment.")

    if not ok:
        return await notice(m, "Already claimed", f"Come back in {fmt_wait(left)} for your next daily {CURRENCY_NAME}.")

    sym = CURRENCY_SYMBOL
    if bonus:
        extra, extra_h = "Bio bonus applied", "Bio bonus applied"
    elif uname:
        extra = f"Put @{uname} in your bio to claim {DAILY_BIO_AMOUNT} {sym} daily"
        extra_h = escape(extra)
    else:
        extra = extra_h = ""
    md = (
        f"## Daily {esc(CURRENCY_NAME)} claimed\n\n"
        f"**{amount}** {sym} added to your wallet\n\n"
        + (f"{esc(extra)}\n\n" if extra else "")
        + f"<aside>Balance: {balance} {sym}<cite>{escape(u.first_name)}</cite></aside>"
    )
    html = (
        f"<b>Daily {CURRENCY_NAME} claimed</b>\n"
        f"<blockquote><b>{amount}</b> {sym} added to your wallet\n"
        + (f"{extra_h}\n" if extra_h else "")
        + f"Balance: <b>{balance}</b> {sym}</blockquote>"
    )
    await reply_rich(m, md, html)


# ───────────── /help ─────────────
HELP_USER = (
    ("daily", "Claim your daily Nex"),
    ("mynex", "Check your Nex balance"),
    ("ngive", "Send Nex to a player (reply)"),
    ("harem", "View your collection"),
    ("fav", "Set a favorite character"),
    ("gift", "Gift a character (reply)"),
    ("exo", "Exchange characters (reply)"),
    ("sort", "Change collection sorting"),
    ("search", "Find a character by name, series or ID"),
    ("waifuverse", "Browse all series"),
    ("rarity", "See the rarity list"),
    ("shop", "Daily character shop"),
    ("oweb", "Open the mini app"),
    ("topplayers", "Top collectors"),
    ("topwho", "Top Who Am I players"),
    ("topscramble", "Top Scramble players"),
    ("mines", "Play Mines"),
    ("slot", "Play the slot machine"),
    ("whoami", "Guess the character (groups)"),
    ("bind", "Claim a dropped character (groups)"),
    ("setdrop", "Set drop frequency (group admins)"),
)
HELP_ADMIN = (
    ("upload", "Upload a character"),
    ("edit", "Edit or delete a character"),
    ("uploaded", "List uploaded characters"),
    ("gaps", "Show missing character IDs"),
    ("dupes", "Find similar series"),
    ("dupids", "Find shared character IDs"),
    ("dupchars", "Find duplicate characters"),
    ("cancel", "Cancel a pending edit"),
    ("addadmin", "Add a bot admin"),
    ("rmadmin", "Remove a bot admin"),
    ("mergeseries", "Merge two series"),
    ("stats", "Bot stats (full in DM)"),
)
HELP_OWNER = (
    ("otbroad", "Broadcast: users, gcs, all, fusers, fgcs, fall"),
    ("stats", "Full bot stats (anywhere)"),
)


@router.message(Command("help"))
async def help_cmd(m: Message):
    """Everyone sees the player commands. Bot admins (owner, co-owners, /addadmin) also see the admin section."""
    uid = m.from_user.id if m.from_user else None
    try:
        is_admin = await waifu.allowed(uid)
    except Exception:
        log.exception("/help admin check failed")
        is_admin = False

    def section(title: str, items) -> tuple[str, str]:
        md = f"### {esc(title)}\n" + "\n".join(f"> /{c} - {esc(d)}" for c, d in items)
        html = f"<b>{escape(title)}</b>\n<blockquote>" + "\n".join(f"/{c} - {escape(d)}" for c, d in items) + "</blockquote>"
        return md, html

    parts = [section("Commands", HELP_USER)]
    if is_admin:
        parts.append(section("Admin commands", HELP_ADMIN))
    if uid == OWNER_ID:
        parts.append(section("Owner commands", HELP_OWNER))
    await reply_rich(m, f"## {esc(BOT_NAME)} help\n\n" + "\n\n".join(p[0] for p in parts),
                     f"<b>{escape(BOT_NAME)} help</b>\n\n" + "\n".join(p[1] for p in parts))


# ───────────── owner commands ─────────────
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


@router.message(Command("stats"))
async def stats_cmd(m: Message):
    """Staff only. Owner: full stats everywhere. Co-owners and bot admins: full stats in DM, total characters
    and ping in groups. Normal users are ignored (no reply)."""
    uid = m.from_user.id if m.from_user else 0
    if not uid:
        return
    if uid != OWNER_ID and uid not in CO_OWNERS:
        try:
            if not await waifu.allowed(uid):          # normal users: ignored, no reply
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
    await reply_rich(m, md.strip(), html)


# ───────────── /rarity (toggle: rarities <-> sub rarities) ─────────────
BLANK = "\u2800"               # Braille blank, keeps empty table cells valid
SUB_COLS = 3                    # sub rarities are laid out in a compact grid, 3 per row


def _pct(w) -> str:
    return f"{w:g}%"


def rarity_view(kind: str) -> tuple[str, str]:
    """(rich markdown, html fallback) for 'main' or 'sub'."""
    if kind == "sub":
        cells = [f"{emo} {esc(name)}" for name, emo, _ in SUB_RARITIES]
        plain = [f"{emo} {escape(name)}" for name, emo, _ in SUB_RARITIES]
        rows = [cells[i:i + SUB_COLS] for i in range(0, len(cells), SUB_COLS)]
        body = "\n".join("| " + " | ".join(r + [BLANK] * (SUB_COLS - len(r))) + " |" for r in rows)
        md = f"## Sub rarities\n\n| Version | {BLANK} | {BLANK} |\n|---|---|---|\n{body}"
        lines = "\n".join(" · ".join(plain[i:i + SUB_COLS]) for i in range(0, len(plain), SUB_COLS))
        return md, f"<b>Sub rarities</b>\n<blockquote>{lines}</blockquote>"
    rows = "\n".join(f"| {emo} {esc(name)} | {_pct(w)} |" for name, emo, w, _ in RARITIES)
    md = f"## Rarities\n\n| Rarity | Chance |\n|---|---:|\n{rows}"
    lines = "\n".join(f"{emo} {escape(name)} - {_pct(w)}" for name, emo, w, _ in RARITIES)
    return md, f"<b>Rarities</b>\n<blockquote>{lines}</blockquote>"


def rarity_kb(kind: str, uid: int, styled: bool = True) -> InlineKeyboardMarkup:
    to, text = ("main", "Back") if kind == "sub" else ("sub", "Sub rarities")
    extra = {"style": "primary"} if styled else {}
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=text, callback_data=f"rar:{to}:{uid}", **extra)]])


@router.message(Command("rarity"))
async def rarity_cmd(m: Message):
    uid = m.from_user.id if m.from_user else 0
    md, html = rarity_view("main")
    # order: rich + coloured button, rich + plain, HTML + coloured, HTML + plain
    for rich in ((True, False) if RICH_MESSAGES else (False,)):
        for styled in (True, False):
            kb = rarity_kb("main", uid, styled)
            try:
                if rich:
                    await send_rich(m, md, message_thread_id=topic_id(m), reply_markup=kb)
                else:
                    await m.reply(html, reply_markup=kb)
                return
            except Exception as e:
                log.warning("/rarity send failed (rich=%s styled=%s): %s", rich, styled, e)


@router.callback_query(F.data.startswith("rar:"))
async def rarity_cb(call: CallbackQuery):
    try:
        _, kind, uid = call.data.split(":")
        uid = int(uid)
    except ValueError:
        return await call.answer()
    if kind not in ("main", "sub") or not call.message:
        return await call.answer()
    if call.from_user.id != uid:
        return await call.answer("Only the person who used /rarity can switch this.", show_alert=True)

    md, html = rarity_view(kind)
    chat_id, msg_id = call.message.chat.id, call.message.message_id
    done = False
    for rich in ((True, False) if RICH_MESSAGES else (False,)):
        for styled in (True, False):
            kb = rarity_kb(kind, uid, styled)
            try:
                if rich:
                    await richmsg.edit_rich(call.bot, chat_id, msg_id, md, reply_markup=kb)
                else:
                    await call.bot.edit_message_text(html, chat_id=chat_id, message_id=msg_id, reply_markup=kb)
                done = True
            except TelegramBadRequest as e:
                if "not modified" in str(e).lower():
                    done = True
                else:
                    log.warning("/rarity edit failed (rich=%s styled=%s): %s", rich, styled, e)
            except Exception as e:
                log.warning("/rarity edit failed (rich=%s styled=%s): %s", rich, styled, e)
            if done:
                break
        if done:
            break
    await call.answer()


async def main():
    logging.basicConfig(level=logging.INFO)
    # default session timeout is 60 s, too short for get_file / file transfers from Railway: allow 5 minutes
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML),
              session=AiohttpSession(timeout=300))
    await backup.restore(bot)          # load the pinned backup BEFORE the database is opened
    await db.init_db()
    dp = Dispatcher()
    dp.message.outer_middleware(IgnoreOldMessages())
    dp.message.outer_middleware(drop.DropCounter())
    dp.include_router(backup.router)   # first: /import and /backup must never be swallowed by another handler
    dp.include_router(logs.router)
    dp.include_router(onlyowner.router)
    dp.include_router(router)
    dp.include_router(minigame.router)
    dp.include_router(shop.router)
    dp.include_router(waifu.router)
    dp.include_router(ads.router)
    dp.include_router(drop.router)
    dp.include_router(harem.router)
    dp.include_router(search.router)
    backup_task = None
    web_runner = None
    try:
        await bot.delete_webhook(drop_pending_updates=True)   # also clears old queued commands
        me = await bot.get_me()
        log.info("Started as @%s", me.username)
        if me.username and me.username.lower() != BOT_USERNAME.lower():
            log.warning("BOT_USERNAME (%s) does not match the token's bot (@%s)", BOT_USERNAME, me.username)
        backup_task = asyncio.create_task(backup.backup_loop(bot))
        web_runner = await webapi.start(bot)      # website + API on $PORT
        await dp.start_polling(bot, drop_pending_updates=True)
    finally:
        if backup_task:
            backup_task.cancel()
        if web_runner:
            await web_runner.cleanup()
        await db.close_db()


if __name__ == "__main__":
    asyncio.run(main())
