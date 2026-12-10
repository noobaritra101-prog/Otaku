"""Character management: /upload, /uploaded (rich, toggle List/Series/Rarity/Sub-rarity), /edit (edit panel + delete), /addadmin, /rmadmin.

Own router: otaku.py only does `import waifu` and `dp.include_router(waifu.router)`.
Every upload is also posted with the picture to the database group (DB_GROUP).
"""
import asyncio
import json
import logging
import os
import time
import uuid
from types import SimpleNamespace
import re
import unicodedata
from collections import Counter
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery, LinkPreviewOptions, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaAnimation,
    BufferedInputFile, InputMediaPhoto, InputMediaVideo, Message,
)

import dbase as db
import watermark as wm
from configaration import OWNER_ID, CO_OWNERS, DB_GROUP, UPLOAD_CHAT_ID, UPLOAD_REWARD_NEX, RARITIES, SUB_RARITIES, SUB_RULES, RICH_MESSAGES
from minigame import notice
from richmsg import edit_rich, esc, send_rich

router = Router()
log = logging.getLogger("otaku.waifu")

DB_CHAT = f"@{DB_GROUP}"
TOP = {OWNER_ID, *CO_OWNERS}      # owner + co-owners
NONE_SUB = "None"

# admin id -> (field, char_id, panel chat_id, panel message_id). In memory, cleared on restart.
PENDING: dict[int, tuple[str, int, int, int]] = {}
FIELD_LABEL = {"name": "name", "anime": "series", "file_id": "new picture"}


# ───────────── helpers ─────────────
def media_of(msg: Message | None) -> tuple[str, str] | None:
    """(kind, file_id) of the picture / video / GIF in a message, else None."""
    if not msg:
        return None
    if msg.animation:
        return "animation", msg.animation.file_id
    if msg.video:
        return "video", msg.video.file_id
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    return None


def input_media(kind: str, file_id: str, caption: str, spoiler: bool = False):
    cls = {"video": InputMediaVideo, "animation": InputMediaAnimation}.get(kind, InputMediaPhoto)
    return cls(media=file_id, caption=caption, has_spoiler=spoiler)


async def send_media(target, kind: str, file_id: str, caption: str, spoiler: bool = False, **kw):
    """target is a Message (reply_*) or (bot, chat_id) for send_*. kind: photo | video | animation."""
    if isinstance(target, Message):
        fn = {"video": target.reply_video, "animation": target.reply_animation}.get(kind, target.reply_photo)
    else:
        bot, chat_id = target
        fn = {"video": bot.send_video, "animation": bot.send_animation}.get(kind, bot.send_photo)
        kw["chat_id"] = chat_id
    return await fn(**{kind: file_id}, caption=caption, has_spoiler=spoiler, **kw)


async def stamped_post(bot, c, kind: str, file_id: str):
    """Post a card to the database group. Photos get the watermark, and the watermarked
    picture's file_id replaces the stored one so every later card shows the watermark.
    Returns (post, watermarked)."""
    if kind == "photo":
        data = await wm.stamp(bot, file_id)
        if data:
            post = await bot.send_photo(DB_CHAT, BufferedInputFile(data, "card.jpg"),
                                        caption=db_caption(c), has_spoiler=True)
            await db.update_character(c["char_id"], file_id=post.photo[-1].file_id)
            return post, True
    return await send_media((bot, DB_CHAT), kind, file_id, db_caption(c), spoiler=True), False


async def allowed(user_id: int | None) -> bool:
    return bool(user_id) and (user_id in TOP or await db.is_admin(user_id))


def rarity_label(name: str) -> str:
    for n, emo, *_ in RARITIES:
        if n == name:
            return f"{emo} {n}"
    return name


def sub_label(name: str | None) -> str:
    if not name:
        return NONE_SUB
    for n, emo, *_ in SUB_RARITIES:
        if n == name:
            return f"{emo} {n}"
    return name


def find_rarity(s: str) -> str | None:
    """'legendary' or its list number (1-9) -> canonical name."""
    s = s.strip().lower()
    if s.isdigit() and 1 <= int(s) <= len(RARITIES):
        return RARITIES[int(s) - 1][0]
    return next((n for n, *_ in RARITIES if n.lower() == s), None)


def find_sub(s: str) -> str | None | bool:
    """'bunny' -> 'Bunny', '-' / 'none' -> None, unknown -> False."""
    s = s.strip().lower()
    if s in ("", "-", "none", "no"):
        return None
    return next((n for n, *_ in SUB_RARITIES if n.lower() == s), False)


def allowed_subs(rarity: str) -> list[str]:
    """Sub rarity names a main rarity may carry (see SUB_RULES in configaration.py)."""
    names = [n for n, *_ in SUB_RARITIES]
    rule = SUB_RULES.get(rarity)
    return names if rule is None else [n for n in names if n in rule]


def sub_rule_text(rarity: str) -> str:
    subs = allowed_subs(rarity)
    if not subs:
        return f"{rarity} cards can't have a sub-rarity."
    return f"{rarity} cards can only be {', '.join(subs)}."


def mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(name)}</a>'


def db_caption(c) -> str:
    """Caption posted in the database group: bold labels, plain values, italic artist line."""
    return (
        "<b>#NEWADDED</b>\n\n"
        f"<b>SERIES :</b> {escape(c['anime'])}\n"
        f"<b>NAME :</b> {escape(c['name'])}\n"
        f"<b>RARITY :</b> {rarity_label(c['rarity'])}\n"
        f"<b>SUB-RARITY :</b> {sub_label(c['sub_rarity'])}\n"
        f"<b>ID :</b> {c['char_id']}\n\n"
        f"<i><b>~ Artist 🎨 :</b> {mention(c['added_by'], c['artist_name'] or 'Unknown')}</i>"
    )


def panel_caption(c) -> str:
    return (
        f"<b>Edit waifu</b>  ·  ID <code>{c['char_id']}</code>\n\n"
        f"Name: <b>{escape(c['name'])}</b>\n"
        f"Series: <b>{escape(c['anime'])}</b>\n"
        f"Rarity: <b>{rarity_label(c['rarity'])}</b>\n"
        f"Sub-rarity: <b>{sub_label(c['sub_rarity'])}</b>"
    )


def _b(text: str, data: str, style: str | None, styled: bool) -> InlineKeyboardButton:
    extra = {"style": style} if (style and styled) else {}
    return InlineKeyboardButton(text=text, callback_data=data, **extra)


def panel_kb(cid: int, styled: bool = True) -> InlineKeyboardMarkup:
    b = lambda t, a, s=None: _b(t, f"ew:{a}:{cid}", s, styled)
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("Name", "name"), b("Series", "anime")],
        [b("Rarity", "rar"), b("Sub-rarity", "sub")],
        [b("Picture", "file_id")],
        [b("Delete", "del", "danger"), b("Close", "close")],
    ])


def pick_kb(cid: int, kind: str, styled: bool = True, rarity: str | None = None) -> InlineKeyboardMarkup:
    """Grid of rarities (kind 'rar') or sub rarities (kind 'sub')."""
    if kind == "rar":
        items, cols, pre = [(f"{e} {n}", n) for n, e, *_ in RARITIES], 3, "r"
    else:
        ok = allowed_subs(rarity) if rarity else None
        items, cols, pre = [(f"{e} {n}", n) for n, e, *_ in SUB_RARITIES if ok is None or n in ok], 3, "s"
    btns = [InlineKeyboardButton(text=t, callback_data=f"ew:{pre}:{cid}:{n}") for t, n in items]
    rows = [btns[i:i + cols] for i in range(0, len(btns), cols)]
    if kind == "sub":
        rows.append([InlineKeyboardButton(text="No sub-rarity", callback_data=f"ew:s:{cid}:-")])
    rows.append([_b("Back", f"ew:back:{cid}", "primary", styled)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_kb(cid: int, styled: bool = True) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        _b("Yes, delete", f"ew:delyes:{cid}", "danger", styled),
        _b("No", f"ew:back:{cid}", "success", styled),
    ]])


async def edit_panel(bot, chat_id: int, msg_id: int, caption: str, make_kb) -> None:
    """Edit the panel caption + keyboard; coloured buttons first, plain if Telegram rejects them."""
    for styled in (True, False):
        try:
            await bot.edit_message_caption(chat_id=chat_id, message_id=msg_id,
                                           caption=caption, reply_markup=make_kb(styled))
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            if styled and "button" in str(e).lower():
                continue
            raise


async def sync_db_post(bot, c) -> None:
    """Keep the post in the database group in line with the card (caption, and picture if changed)."""
    if not c["db_msg_id"]:
        return
    try:
        await bot.edit_message_caption(chat_id=DB_CHAT, message_id=c["db_msg_id"], caption=db_caption(c))
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("db post caption edit failed for %s: %s", c["char_id"], e)


# ───────────── admins ─────────────
@router.message(Command("addadmin"), F.from_user.id.in_(TOP))
async def add_admin_cmd(m: Message):
    r = m.reply_to_message
    if not r or not r.from_user or r.from_user.is_bot:
        return await notice(m, "Usage", "Reply to a user with /addadmin")
    await db.add_admin(r.from_user.id)
    await notice(m, "Admin added", f"{r.from_user.first_name} can upload and edit characters.")


@router.message(Command("rmadmin"), F.from_user.id.in_(TOP))
async def rm_admin_cmd(m: Message):
    r = m.reply_to_message
    if not r or not r.from_user:
        return await notice(m, "Usage", "Reply to an admin with /rmadmin")
    await db.del_admin(r.from_user.id)
    await notice(m, "Admin removed", f"{r.from_user.first_name} can no longer upload.")


@router.message(Command("admins", "botadmins"))
async def admins_cmd(m: Message):
    if not await allowed(m.from_user.id if m.from_user else None):
        return

    async def line(i: int, uid: int) -> str:
        name = await db.get_user_name(uid) or str(uid)
        return f"{i}) {mention(uid, name)} · <code>{uid}</code>"

    owner = await line(1, OWNER_ID)
    co = [await line(i, uid) for i, uid in enumerate(sorted(set(CO_OWNERS) - {OWNER_ID}), 1)]
    adm_ids = [u for u in await db.list_admins() if u != OWNER_ID and u not in CO_OWNERS]
    adm = [await line(i, uid) for i, uid in enumerate(adm_ids, 1)]
    text = ("<b>Owner</b>\n" + owner +
            f"\n\n<b>Co-owners ({len(co)})</b>\n" + ("\n".join(co) if co else "None") +
            f"\n\n<b>Admins ({len(adm)})</b>\n" + ("\n".join(adm) if adm else "None"))
    await m.reply(text, link_preview_options=LinkPreviewOptions(is_disabled=True))


# ───────────── /upload ─────────────
# ───────────── series names: duplicate / typo protection ─────────────
# series_key("Re:Zero") == series_key("re-zero") == series_key("The Re Zero") == "rezero" (lower case, no "the",
# letters and digits only). _is_close() finds probable typos and longer / shorter titles ("rerezo").
# Used by /upload (preview with Use existing / Keep mine), /edit Series, /dupes and /mergeseries.
def series_key(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"\bthe\b", "", s)
    return "".join(ch for ch in s if ch.isalnum())


def _lev(a: str, b: str) -> int:
    """Edit distance (small strings only)."""
    if abs(len(a) - len(b)) > 3:
        return 99
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _is_close(a: str, b: str) -> bool:
    """Two different keys that probably mean the same series."""
    if not a or not b or a == b:
        return False
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 5 and short in long_:
        return True
    limit = 2 if min(len(a), len(b)) >= 6 else (1 if min(len(a), len(b)) >= 4 else 0)
    return limit > 0 and _lev(a, b) <= limit


async def series_catalog() -> dict[str, dict]:
    """key -> {"name": most used spelling, "n": characters, "spellings": {spelling: count}}."""
    cat: dict[str, dict] = {}
    for r in await db.series_counts():
        k = series_key(r["anime"])
        if not k:
            continue
        e = cat.setdefault(k, {"name": r["anime"], "n": 0, "spellings": {}, "best": 0})
        e["n"] += r["n"]
        e["spellings"][r["anime"]] = r["n"]
        if r["n"] > e["best"]:
            e["name"], e["best"] = r["anime"], r["n"]
    return cat


def series_close(k: str, cat: dict[str, dict], limit: int = 3) -> list[str]:
    """Spellings of existing series that look like key k (biggest series first)."""
    found = [(e["n"], e["name"]) for ck, e in cat.items() if _is_close(k, ck)]
    return [name for _, name in sorted(found, reverse=True)[:limit]]


def series_clusters(cat: dict[str, dict]) -> list[list[tuple[str, int]]]:
    """Groups of series that look like duplicates: [(spelling, characters), ...], biggest group first."""
    keys = sorted(cat)
    seen: set[str] = set()
    out = []
    for k in keys:
        if k in seen:
            continue
        group = [k] + [o for o in keys if o != k and o not in seen and _is_close(k, o)]
        seen.update(group)
        spell = [(s, n) for g in group for s, n in cat[g]["spellings"].items()]
        if len(spell) > 1:
            out.append(sorted(spell, key=lambda x: -x[1]))
    return sorted(out, key=lambda g: -sum(n for _, n in g))


USAGE = (
    "Reply to a picture, video or GIF (or send it with this as the caption):\n"
    "/upload Series | Character name | Rarity | Sub-rarity\n"
    "The SERIES comes first, then the CHARACTER NAME. Example: /upload Re:Zero | Rem | 4 | -\n"
    "Rarity: name or number 1-9. Sub-rarity: name or - for none.\n"
    "Optional 5th part: a free ID from /gaps to fill it, e.g. | 222"
)

# Upload preview state: token -> dict. In memory, cleared on restart.
UPLOADS: dict[str, dict] = {}
_upl_counter = 0


async def analyse(st: dict) -> dict:
    """Check the typed series / name against what already exists. Nothing is changed silently any more:
    - a series with the same letters (Re-Zero = Re:Zero = re zero) or a similar one (typo, longer title) is
      listed in st["similar"] and the uploader decides: use the existing one or keep their own;
    - name and series that look swapped (the name is an existing series, or the series is an existing name)."""
    cat = await series_catalog()
    k = series_key(st["series"])
    existing = cat.get(k)
    st["matched"] = bool(existing) and st["series"] == existing["name"]
    similar: list[str] = []
    if existing and not st["matched"]:
        similar.append(existing["name"])
    if not existing:
        similar += series_close(k, cat)
    if st.get("keep") == k:                              # the uploader chose to keep their own spelling
        similar = []
    st["similar"] = similar
    nkeys = {series_key(n) for n in await db.all_char_names()}
    nk = series_key(st["name"])
    name_is_series = nk in cat
    series_known = bool(existing) or bool(similar)
    series_is_name = k in nkeys
    st["swap"] = (name_is_series and not series_known) or (series_is_name and not existing and not name_is_series)
    st["gaps"] = await missing_ids()
    if st.get("fill_id") not in st["gaps"]:
        st["fill_id"] = None
    return st


def preview_text(st: dict) -> str:
    tag = " (existing series)" if st["matched"] else ("" if st["similar"] else " (new series)")
    text = (
        "<b>Check before uploading</b>\n<blockquote>"
        f"Series : {escape(st['series'])}{tag}\n"
        f"Character : {escape(st['name'])}\n"
        f"Rarity : {rarity_label(st['rarity'])}\n"
        f"Sub-rarity : {sub_label(st['sub'])}\n"
        f"ID : {st['fill_id'] if st.get('fill_id') else 'next free'}{' (gap)' if st.get('fill_id') else ''}</blockquote>"
    )
    if st["similar"]:
        text += "\n\n<b>A similar series is already in the database.</b>\n<blockquote>"
        text += "\n".join(f"Series : {escape(n)}" for n in st["similar"])
        text += f"\nYour series : {escape(st['series'])}</blockquote>\nWanna change?"
    if st["swap"]:
        text += ("\n\n<b>Series and character name look swapped.</b> Series comes first, then the character. "
                 "Press Swap if they are the wrong way round.")
    return text


def preview_kb(tok: str, st: dict, styled: bool = True) -> InlineKeyboardMarkup:
    b = lambda t, a, s=None: _b(t, f"up:{tok}:{a}", s, styled)
    rows = []
    for i, name in enumerate(st["similar"]):
        rows.append([b(f"Use: {name[:40]}", f"us{i}", "primary")])
    if st["similar"]:
        rows.append([b("Keep mine", "kp")])
    else:
        rows.append([b("Upload", "ok", "success")])
    rows.append([b("Swap series and name", "sw", "primary" if st["swap"] else None)])
    if st.get("gaps"):
        if st.get("fill_id"):
            rows.append([b(f"✓ Filling gap ID {st['fill_id']} · use next ID", "gp", "primary")])
        else:
            rows.append([b(f"Fill gap: ID {st['gaps'][0]}", "gp")])
    rows.append([b("Cancel", "no", "danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("upload"))
async def upload_cmd(m: Message, command: CommandObject):
    global _upl_counter
    u = m.from_user
    if not u:
        return
    if not await allowed(u.id):
        return await submit_upload(m, command)         # members: sent to the upload group for approval
    if m.chat.id != UPLOAD_CHAT_ID:                    # admins upload only in the upload group
        return
    found = media_of(m.reply_to_message) or media_of(m)
    if not found:
        return await notice(m, "Usage", USAGE)

    parts = [p.strip() for p in (command.args or "").split("|")]
    if len(parts) < 3 or not parts[0] or not parts[1]:
        return await notice(m, "Usage", USAGE)
    series, name = parts[0], parts[1]
    rarity = find_rarity(parts[2])
    if not rarity:
        return await notice(m, "Unknown rarity", "Use /rarity to see the list, or a number 1-9.")
    sub = find_sub(parts[3]) if len(parts) > 3 else None
    if sub is False:
        return await notice(m, "Unknown sub-rarity", "Use /rarity then Sub rarities, or - for none.")
    if sub and sub not in allowed_subs(rarity):
        return await notice(m, "Sub-rarity not allowed", sub_rule_text(rarity))

    fill_id = None
    if len(parts) > 4 and parts[4]:
        if not parts[4].isdigit() or int(parts[4]) not in await missing_ids():
            return await notice(m, "ID not free", "That ID is already used or beyond the last one. Use /gaps to see the free IDs.")
        fill_id = int(parts[4])

    kind, file_id = found
    st = await analyse({"uid": u.id, "series": series, "name": name, "rarity": rarity, "sub": sub,
                        "kind": kind, "file_id": file_id, "fill_id": fill_id})
    _upl_counter += 1
    tok = format(_upl_counter, "x")
    UPLOADS[tok] = st
    while len(UPLOADS) > 200:
        UPLOADS.pop(next(iter(UPLOADS)))
    await with_styles(lambda s: m.reply(preview_text(st), reply_markup=preview_kb(tok, st, s)))


async def finish_upload(bot, st: dict, user) -> str:
    cid = await db.add_character(st["name"], st["series"], "waifu", st["rarity"], st["sub"], st["file_id"],
                                 user.id, user.first_name, st["kind"], st.get("fill_id"))
    c = await db.get_character(cid)
    st["_cid"] = cid
    warn = ""
    try:
        post, stamped = await stamped_post(bot, c, st["kind"], st["file_id"])
        await db.update_character(cid, db_msg_id=post.message_id)
        if st["kind"] == "photo" and not stamped:
            err = wm.LAST_ERROR or "unknown error"
            if "timeout" in err.lower() or "network" in err.lower():
                warn = ("\nWatermark skipped: Telegram timed out while sending the picture to the bot. "
                        f"Fix it later with /edit {cid} then Picture (send the picture again).")
            else:
                warn = (f"\nWatermark could not be added: {escape(err)}"
                        "\n(watermark.ttf must be next to watermark.py, and Pillow installed)")
    except Exception as e:
        log.warning("post to %s failed: %s", DB_CHAT, e)
        warn = f"\nCould not post to {DB_CHAT}, make the bot admin there."
    return (f"<b>Uploaded</b>\nID {cid} · {escape(st['name'])}\nSeries : {escape(st['series'])}\n"
            f"{rarity_label(st['rarity'])} · {sub_label(st['sub'])}{warn}")


@router.callback_query(F.data.startswith("up:"))
async def upload_cb(call: CallbackQuery):
    p = (call.data or "").split(":")
    if len(p) != 3 or not call.message or call.message.chat.id != UPLOAD_CHAT_ID:
        return await call.answer()
    tok, act = p[1], p[2]
    st = UPLOADS.get(tok)
    if not st:
        return await call.answer("This upload expired, send /upload again.", show_alert=True)
    if call.from_user.id != st["uid"]:
        return await call.answer("Only the person who started this upload can use these buttons.", show_alert=True)
    msg = call.message

    if act == "no":
        UPLOADS.pop(tok, None)
        await msg.edit_text("<b>Upload cancelled</b>")
        return await call.answer()
    if act == "ok":
        if st.get("similar"):
            return await call.answer("Choose the existing series or press Keep mine first.", show_alert=True)
        if UPLOADS.pop(tok, None) is None:               # double tap
            return await call.answer()
        await call.answer("Uploading...")                 # stops the button spinner right away
        try:
            await msg.edit_text("<b>Uploading...</b>")    # also removes the buttons (no double taps)
        except TelegramBadRequest:
            pass
        try:
            text = await finish_upload(call.bot, st, call.from_user)
        except Exception:
            log.exception("upload failed")
            UPLOADS[tok] = st
            try:
                await with_styles(lambda s: msg.edit_text("<b>Upload failed, press Upload again.</b>\n\n" + preview_text(st),
                                                          reply_markup=preview_kb(tok, st, s)))
            except Exception:
                pass
            return
        await msg.edit_text(text)
        return
    if act == "sw":
        st["series"], st["name"] = st["name"], st["series"]
    elif act.startswith("us") and act[2:].isdigit() and int(act[2:]) < len(st["similar"]):
        st["series"] = st["similar"][int(act[2:])]
    elif act == "kp":
        st["keep"] = series_key(st["series"])
    elif act == "gp":
        st["fill_id"] = None if st.get("fill_id") else (st.get("gaps") or [None])[0]
    else:
        return await call.answer()
    await analyse(st)
    try:
        await with_styles(lambda s: msg.edit_text(preview_text(st), reply_markup=preview_kb(tok, st, s)))
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            raise
    await call.answer()


# ───────────── member uploads: approval in the upload group ─────────────
# A member's /upload is posted in UPLOAD_CHAT_ID with Accept / Reject / Contact Artist and pinned.
# Accept adds the character (artist = the member) and pays UPLOAD_REWARD_NEX. Saved to a file so
# pending requests survive a restart.
SUBS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pending_uploads.json")
MAX_PENDING_PER_USER = 5
CSTATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cupload_state.json")
SUB_EXPIRE_SECS = 24 * 3600          # no answer in 24 hours = rejected automatically


def _subs_load() -> dict[str, dict]:
    try:
        with open(SUBS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


SUBS: dict[str, dict] = _subs_load()
for _e in SUBS.values():
    _e.setdefault("ts", time.time())     # requests saved before the 24h rule start their clock now


def _cstate_load() -> dict:
    try:
        with open(CSTATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return {"on": bool(d.get("on", True)), "banned": {str(k): v for k, v in d.get("banned", {}).items()}}
    except Exception:
        return {"on": True, "banned": {}}


CSTATE: dict = _cstate_load()      # {"on": community uploads enabled, "banned": {user_id: name}}


def cstate_save() -> None:
    try:
        with open(CSTATE_FILE, "w", encoding="utf-8") as f:
            json.dump(CSTATE, f)
    except Exception as e:
        log.warning("could not save %s: %s", CSTATE_FILE, e)


def post_link(msg_id: int) -> str:
    """Link to a message in the upload group (supergroup id -100XXXXXXXXXX)."""
    return f"https://t.me/c/{str(UPLOAD_CHAT_ID).removeprefix('-100')}/{msg_id}"


def _subs_save() -> None:
    try:
        with open(SUBS_FILE, "w", encoding="utf-8") as f:
            json.dump(SUBS, f)
    except Exception as e:
        log.warning("could not save %s: %s", SUBS_FILE, e)


async def pay_nex(uid: int, amount: int, username: str | None = None, first_name: str = "") -> bool:
    """Add Nex with dbase.add_nex (creates the user row first if the member never used the bot)."""
    try:
        async with db.nex_lock:
            if await db.get_user_name(uid) is None:
                await db.upsert_user(uid, username or None, first_name or "Unknown")
            await db.add_nex(uid, amount)
        return True
    except Exception:
        log.exception("could not pay %s Nex to %s", amount, uid)
        return False


def sub_caption(sub: dict, status: str = "") -> str:
    c = {"anime": sub["series"], "name": sub["name"], "rarity": sub["rarity"], "sub_rarity": sub["sub"]}
    text = (
        "<b>New upload request</b>\n\n"
        f"<b>SERIES :</b> {escape(sub['series'])}\n"
        f"<b>NAME :</b> {escape(sub['name'])}\n"
        f"<b>RARITY :</b> {rarity_label(c['rarity'])}\n"
        f"<b>SUB-RARITY :</b> {sub_label(c['sub_rarity'])}\n\n"
        f"<b>~ Artist 🎨 :</b> {mention(sub['uid'], sub['uname'])}"
    )
    if sub.get("similar"):
        text += (f"\n\n<i>Similar series exists: {escape(', '.join(sub['similar']))}\n"
                 "If it is the same one, use an Accept as button to save it with that spelling.</i>")
    if status:
        text += f"\n\n{status}"
    return text


def sub_kb(tok: str, sub: dict, styled: bool = True) -> InlineKeyboardMarkup:
    rows = [[_b("Accept", f"sb:{tok}:a", "success", styled), _b("Reject", f"sb:{tok}:r", "danger", styled)]]
    for i, name in enumerate((sub.get("similar") or [])[:3]):
        rows.append([_b(f"Accept as: {name[:40]}", f"sb:{tok}:u{i}", "primary", styled)])
    if not sub.get("nocontact"):      # Telegram refuses tg://user buttons for members with strict privacy
        link = f"https://t.me/{sub['uusername']}" if sub.get("uusername") else f"tg://user?id={sub['uid']}"
        rows.append([InlineKeyboardButton(text="Contact Artist", url=link)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def submit_upload(m: Message, command: CommandObject):
    u = m.from_user
    if str(u.id) in CSTATE["banned"]:
        return await notice(m, "Not allowed", "You are banned from community uploads.")
    if not CSTATE["on"]:
        return await notice(m, "Uploads are off", "Community uploads are turned off right now.")
    found = media_of(m.reply_to_message) or media_of(m)
    if not found:
        return await notice(m, "Usage", USAGE.split("Optional 5th")[0].rstrip())
    parts = [p.strip() for p in (command.args or "").split("|")]
    if len(parts) < 3 or not parts[0] or not parts[1]:
        return await notice(m, "Usage", USAGE.split("Optional 5th")[0].rstrip())
    series, name = parts[0], parts[1]
    rarity = find_rarity(parts[2])
    if not rarity:
        return await notice(m, "Unknown rarity", "Use /rarity to see the list, or a number 1-9.")
    sub = find_sub(parts[3]) if len(parts) > 3 else None
    if sub is False:
        return await notice(m, "Unknown sub-rarity", "Use /rarity then Sub rarities, or - for none.")
    if sub and sub not in allowed_subs(rarity):
        return await notice(m, "Sub-rarity not allowed", sub_rule_text(rarity))
    if sum(1 for s_ in SUBS.values() if s_["uid"] == u.id) >= MAX_PENDING_PER_USER:
        return await notice(m, "Too many pending", f"You already have {MAX_PENDING_PER_USER} uploads waiting for approval.")

    cat = await series_catalog()
    k = series_key(series)
    similar: list[str] = []
    if k in cat:
        series = cat[k]["name"]                     # reuse the existing spelling
    else:
        similar = series_close(k, cat)

    kind, file_id = found
    tok = uuid.uuid4().hex[:8]
    entry = {"uid": u.id, "uname": u.first_name or "Unknown", "uusername": u.username or "",
             "series": series, "name": name, "rarity": rarity, "sub": sub,
             "kind": kind, "file_id": file_id, "similar": similar, "ts": time.time()}
    post = None
    for attempt in (0, 1):             # attempt 1 = without the Contact Artist button
        entry["nocontact"] = bool(attempt)
        try:
            post = await with_styles(lambda s: send_media(
                (m.bot, UPLOAD_CHAT_ID), kind, file_id, sub_caption(entry), reply_markup=sub_kb(tok, entry, s)))
            break
        except Exception as e:
            log.warning("could not post upload request to %s (attempt %s, user %s): %s",
                        UPLOAD_CHAT_ID, attempt + 1, u.id, e)
    if post is None:
        return await notice(m, "Failed", "Could not send your upload for approval. Try again later.")
    entry["msg_id"] = post.message_id
    SUBS[tok] = entry
    _subs_save()
    ensure_sweeper(m.bot)
    try:
        await m.bot.pin_chat_message(UPLOAD_CHAT_ID, post.message_id, disable_notification=False)
    except Exception as e:
        log.warning("could not pin upload request: %s (bot needs Pin Messages right)", e)
    await notice(m, "Sent for approval",
                 f"{name} is waiting for an admin. If it is accepted you get {UPLOAD_REWARD_NEX} Nex.")


async def _unpin(bot, msg_id: int) -> None:
    try:
        await bot.unpin_chat_message(UPLOAD_CHAT_ID, msg_id)
    except Exception:
        pass


@router.callback_query(F.data.startswith("sb:"))
async def submission_cb(call: CallbackQuery):
    p = (call.data or "").split(":")
    if len(p) != 3 or not call.message or call.message.chat.id != UPLOAD_CHAT_ID:
        return await call.answer()
    if not await allowed(call.from_user.id):
        return await call.answer("Admins only.", show_alert=True)
    tok, act = p[1], p[2]
    if act[:1] == "u" and act[1:].isdigit():          # Accept as: <existing similar series>
        cur = SUBS.get(tok)
        i = int(act[1:])
        if cur and i < len(cur.get("similar") or []):
            cur["series"], act = cur["similar"][i], "a"
            cur["similar"] = []
    sub = SUBS.pop(tok, None)                        # also stops double taps
    if not sub:
        return await call.answer("Already handled or expired.", show_alert=True)
    _subs_save()
    bot, msg = call.bot, call.message
    who = mention(call.from_user.id, call.from_user.first_name or "Admin")

    async def set_caption(text: str):
        try:
            await bot.edit_message_caption(chat_id=UPLOAD_CHAT_ID, message_id=msg.message_id,
                                           caption=text, reply_markup=None)
        except Exception as e:
            log.warning("caption edit failed: %s", e)

    async def tell_artist(text: str):
        try:
            await bot.send_message(sub["uid"], text)
        except Exception:
            pass                                      # artist never started the bot

    if act == "r":
        await set_caption(sub_caption(sub, f"❌ <b>Rejected</b> by {who}"))
        await _unpin(bot, msg.message_id)
        await tell_artist(f"<b>Upload rejected</b>\n{escape(sub['name'])} ({escape(sub['series'])}) was not accepted.")
        return await call.answer("Rejected")

    if act != "a":
        SUBS[tok] = sub
        _subs_save()
        return await call.answer()
    await call.answer("Uploading...")
    await set_caption(sub_caption(sub, "<b>Uploading...</b>"))
    st = {"name": sub["name"], "series": sub["series"], "rarity": sub["rarity"], "sub": sub["sub"],
          "kind": sub["kind"], "file_id": sub["file_id"], "fill_id": None}
    try:
        await finish_upload(bot, st, SimpleNamespace(id=sub["uid"], first_name=sub["uname"]))
    except Exception:
        log.exception("accepting upload failed")
        SUBS[tok] = sub                               # put it back, buttons again
        _subs_save()
        try:
            await with_styles(lambda s: bot.edit_message_caption(
                chat_id=UPLOAD_CHAT_ID, message_id=msg.message_id,
                caption=sub_caption(sub, "⚠️ <b>Upload failed, press Accept again.</b>"),
                reply_markup=sub_kb(tok, sub, s)))
        except Exception:
            pass
        return
    paid = await pay_nex(sub["uid"], UPLOAD_REWARD_NEX, sub.get("uusername"), sub["uname"])
    cid = st.get("_cid")
    status = f"✅ <b>Accepted</b> by {who} · ID <code>{cid}</code>\n"
    status += f"+{UPLOAD_REWARD_NEX} Nex paid" if paid else "⚠️ Nex could not be paid (check the bot log)"
    await set_caption(sub_caption(sub, status))
    await _unpin(bot, msg.message_id)
    await tell_artist(f"<b>Upload accepted</b>\n{escape(sub['name'])} is now ID {cid}."
                      + (f"\nYou got {UPLOAD_REWARD_NEX} Nex." if paid else ""))


_sweeper: asyncio.Task | None = None


async def expire_old(bot) -> None:
    """Reject (and unpin) every request that has waited longer than SUB_EXPIRE_SECS."""
    now = time.time()
    for tok in [t for t, e in SUBS.items() if now - e.get("ts", now) >= SUB_EXPIRE_SECS]:
        sub = SUBS.pop(tok, None)
        if not sub:
            continue
        _subs_save()
        try:
            await bot.edit_message_caption(
                chat_id=UPLOAD_CHAT_ID, message_id=sub["msg_id"], reply_markup=None,
                caption=sub_caption(sub, "⏰ <b>Rejected automatically</b>\nNo answer within 24 hours."))
        except Exception as e:
            log.warning("expiry caption edit failed: %s", e)
        await _unpin(bot, sub["msg_id"])
        try:
            await bot.send_message(sub["uid"], f"<b>Upload rejected</b>\n{escape(sub['name'])} "
                                   f"({escape(sub['series'])}) got no answer within 24 hours. You can send it again.")
        except Exception:
            pass


async def _sweep_loop(bot) -> None:
    while True:
        try:
            await expire_old(bot)
        except Exception:
            log.exception("upload expiry sweep failed")
        await asyncio.sleep(60)


def ensure_sweeper(bot) -> None:
    global _sweeper
    if _sweeper is None or _sweeper.done():
        _sweeper = asyncio.create_task(_sweep_loop(bot))


@router.startup()
async def _start_sweeper(bot: Bot):
    ensure_sweeper(bot)


# ───────────── duplicate series tools ─────────────
@router.message(Command("dupes"))
async def dupes_cmd(m: Message):
    if not await allowed(m.from_user.id if m.from_user else None):
        return
    groups = series_clusters(await series_catalog())
    if not groups:
        return await notice(m, "Series", "No duplicate or similar series found.")
    lines = []
    for g in groups[:15]:
        lines.append(" = ".join(f"{escape(s)} ({n})" for s, n in g[:4]))
    await m.reply("<b>Series that look the same</b>\n\n" + "\n".join(lines) +
                  "\n\nFix one with /mergeseries Wrong name | Right name")


@router.message(Command("mergeseries"), F.from_user.id.in_(TOP))
async def mergeseries_cmd(m: Message, command: CommandObject):
    """/mergeseries Old | New : every character whose series is Old (any spelling of it) gets the series New."""
    parts = [x.strip() for x in (command.args or "").split("|")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return await notice(m, "Usage", "/mergeseries Wrong series | Right series", quote=False)
    old, new = parts
    cat = await series_catalog()
    entry = cat.get(series_key(old))
    if not entry:
        return await notice(m, "Not found", f"No series called {old}.", quote=False)
    target = cat.get(series_key(new))
    new = target["name"] if target else new          # reuse the existing spelling when the target exists
    ids = await db.rename_series(list(entry["spellings"]), new)
    if not ids:
        return await notice(m, "Nothing to change", "Those characters already use that series name.", quote=False)
    await notice(m, "Series merged", f"{len(ids)} characters moved to {new}. Database posts are updating.", quote=False)
    for cid in ids:                                   # keep the posts in the database group in line
        c = await db.get_character(cid)
        if c:
            await sync_db_post(m.bot, c)
        await asyncio.sleep(0.5)


# ───────────── duplicate characters / change ID ─────────────
def _dup_lines(groups: list[list], limit: int = 25) -> list[str]:
    out = []
    for g in groups[:limit]:
        ids = ", ".join(f"<code>{r['char_id']}</code>" for r in g[:12])
        out.append(f"{escape(g[0]['name'])} ({escape(g[0]['anime'])}): {ids}")
    if len(groups) > limit:
        out.append(f"and {len(groups) - limit} more groups")
    return out


@router.message(Command("dupids"))
async def dupids_cmd(m: Message):
    """Characters that share the same ID (two different characters stored under one ID)."""
    if not await allowed(m.from_user.id if m.from_user else None):
        return
    groups, enforced = await db.duplicate_ids()
    if not groups:
        note = "" if enforced else "\nNote: the characters table does not enforce unique IDs."
        return await notice(m, "Same IDs", "No two characters share an ID." + note)
    lines = []
    for g in groups[:20]:
        lines.append(f"<b>ID {g[0]['char_id']}</b>")
        for r in g[:8]:
            lines.append(f"row <code>{r['rid']}</code> : {escape(r['name'])} ({escape(r['anime'])}), {escape(r['rarity'])}")
    if len(groups) > 20:
        lines.append(f"and {len(groups) - 20} more IDs")
    await m.reply(f"<b>IDs used by more than one character ({len(groups)})</b>\n<blockquote expandable>"
                  + "\n".join(lines) + "</blockquote>\n"
                  "Free IDs: /gaps.")


@router.message(Command("dupchars"))
async def dupchars_cmd(m: Message):
    """Same character uploaded more than once under different IDs (same name and series, or same picture)."""
    if not await allowed(m.from_user.id if m.from_user else None):
        return
    same_name, same_file = await db.duplicate_characters()
    if not same_name and not same_file:
        return await notice(m, "Duplicates", "No duplicate characters found.")
    parts = ["<b>Duplicate characters</b>"]
    if same_name:
        parts.append(f"Same name and series ({len(same_name)})\n<blockquote expandable>"
                     + "\n".join(_dup_lines(same_name)) + "</blockquote>")
    if same_file:
        parts.append(f"Same picture ({len(same_file)})\n<blockquote expandable>"
                     + "\n".join(_dup_lines(same_file)) + "</blockquote>")
    await m.reply("\n".join(parts))


# ───────────── /uploaded: rich list with List / Series / Rarity / Sub-rarity toggle ─────────────
PAGE = 15          # rows per page in the List view
GROUP_PAGE = 20    # rows per page in the Series view
VIEWS = (("list", "List"), ("series", "Series"), ("rar", "Rarity"), ("sub", "Sub-rarity"))
VIEW_TITLE = {"list": "All characters", "series": "By series", "rar": "By rarity", "sub": "By sub-rarity"}

async def with_styles(call):
    """call(styled) -> awaitable. Coloured buttons first, plain if Telegram rejects them."""
    for styled in (True, False):
        try:
            return await call(styled)
        except TelegramBadRequest as e:
            if styled and "button" in str(e).lower():
                continue
            raise


async def build_view(view: str, page: int) -> dict:
    total = await db.count_characters()
    rows = await db.list_characters(0, max(total, 1))
    if view == "list":
        pages = max(1, -(-total // PAGE))
        page = min(max(page, 1), pages)
        body = []
        for r in rows[(page - 1) * PAGE: page * PAGE]:
            sub = f" · {sub_label(r['sub_rarity'])}" if r["sub_rarity"] else ""
            body.append((str(r["char_id"]), r["name"], r["anime"], f"{rarity_label(r['rarity'])}{sub}"))
        head = ("ID", "Name", "Series", "Rarity")
    elif view == "series":
        counts = Counter(r["anime"] for r in rows)
        items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
        pages = max(1, -(-len(items) // GROUP_PAGE))
        page = min(max(page, 1), pages)
        body = [(n, str(c)) for n, c in items[(page - 1) * GROUP_PAGE: page * GROUP_PAGE]]
        head = ("Series", "Characters")
    elif view == "rar":
        counts, pages, page = Counter(r["rarity"] for r in rows), 1, 1
        body = [(f"{e} {n}", str(counts.get(n, 0))) for n, e, *_ in RARITIES]
        head = ("Rarity", "Characters")
    else:
        counts, pages, page = Counter(r["sub_rarity"] for r in rows if r["sub_rarity"]), 1, 1
        body = [(f"{e} {n}", str(counts.get(n, 0))) for n, e, *_ in SUB_RARITIES]
        body.append((NONE_SUB, str(sum(1 for r in rows if not r["sub_rarity"]))))
        head = ("Sub-rarity", "Characters")
    return {"view": view, "page": page, "pages": pages, "total": total, "head": head, "body": body}


def view_md(d: dict) -> str:
    out = ["## Uploaded characters", f"{d['total']} total · {esc(VIEW_TITLE[d['view']])}", ""]
    if not d["body"]:
        out.append("Nothing uploaded yet.")
    else:
        n = len(d["head"])
        aligns = ["---"] * n if d["view"] == "list" else ["---"] * (n - 1) + ["---:"]
        out.append("| " + " | ".join(esc(h) for h in d["head"]) + " |")
        out.append("| " + " | ".join(aligns) + " |")
        out += ["| " + " | ".join(esc(c) for c in row) + " |" for row in d["body"]]
    if d["pages"] > 1:
        out += ["", f"###### Page {d['page']}/{d['pages']}"]
    return "\n".join(out)


def view_html(d: dict) -> str:
    if not d["body"]:
        inner = "Nothing uploaded yet."
    elif d["view"] == "list":
        inner = "\n".join(f"<code>{escape(i)}</code> · <b>{escape(n)}</b> · {escape(s)} · {escape(r)}"
                          for i, n, s, r in d["body"])
    else:
        inner = "\n".join(f"{escape(a)} · <b>{escape(b)}</b>" for a, b in d["body"])
    foot = f"\n<b>Page {d['page']}/{d['pages']}</b>" if d["pages"] > 1 else ""
    return (f"<b>Uploaded characters</b>  ·  {d['total']} total\n<b>{VIEW_TITLE[d['view']]}</b>\n"
            f"<blockquote expandable>{inner}</blockquote>{foot}")


def uploaded_kb(d: dict, styled: bool = True) -> InlineKeyboardMarkup:
    v = d["view"]
    tabs = []
    for key, label in VIEWS:
        on = key == v
        text = f"• {label}" if (on and not styled) else label
        tabs.append(_b(text, f"ul:{key}:1", "primary" if on else None, styled))
    rows = [tabs]
    nav = []
    if d["page"] > 1:
        nav.append(InlineKeyboardButton(text="Prev", callback_data=f"ul:{v}:{d['page'] - 1}"))
    if d["page"] < d["pages"]:
        nav.append(InlineKeyboardButton(text="Next", callback_data=f"ul:{v}:{d['page'] + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_view(m: Message, d: dict) -> None:
    if RICH_MESSAGES:
        try:
            await with_styles(lambda s: send_rich(
                m.bot, m.chat.id, view_md(d), reply_markup=uploaded_kb(d, s),
                message_thread_id=m.message_thread_id if m.is_topic_message else None,
                reply_to_message_id=m.message_id))
            return
        except Exception as e:
            log.warning("rich /uploaded failed, using HTML: %s", e)
    await with_styles(lambda s: m.reply(view_html(d), reply_markup=uploaded_kb(d, s)))


async def edit_view(msg: Message, d: dict) -> None:
    if RICH_MESSAGES:
        try:
            await with_styles(lambda s: edit_rich(
                msg.bot, msg.chat.id, msg.message_id, view_md(d), reply_markup=uploaded_kb(d, s)))
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.warning("rich /uploaded edit failed, using HTML: %s", e)
        except Exception as e:
            log.warning("rich /uploaded edit failed, using HTML: %s", e)
    try:
        await with_styles(lambda s: msg.edit_text(view_html(d), reply_markup=uploaded_kb(d, s)))
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            raise


@router.message(Command("uploaded", "chars"))
async def uploaded_cmd(m: Message):
    if not await allowed(m.from_user.id if m.from_user else None):
        return
    await send_view(m, await build_view("list", 1))


@router.callback_query(F.data.startswith("ul:"))
async def uploaded_cb(call: CallbackQuery):
    if not await allowed(call.from_user.id):
        return await call.answer("Admins only.", show_alert=True)
    if not call.message:
        return await call.answer()
    parts = call.data.split(":")
    view, page = "list", 1
    try:
        if len(parts) == 2:          # old buttons: ul:<page>
            page = int(parts[1])
        else:
            view, page = parts[1], int(parts[2])
    except (ValueError, IndexError):
        return await call.answer()
    if view not in VIEW_TITLE:
        return await call.answer()
    await edit_view(call.message, await build_view(view, page))
    await call.answer()


# ───────────── /gaps: missing character IDs ─────────────
def id_ranges(ids: list[int]) -> list[str]:
    """[222, 224, 225, 226] -> ['222', '224-226']"""
    out, start, prev = [], None, None
    for i in ids + [None]:
        if start is None:
            start = prev = i
        elif i is not None and i == prev + 1:
            prev = i
        else:
            out.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = i
    return out


async def missing_ids() -> list[int]:
    total = await db.count_characters()
    rows = await db.list_characters(0, max(total, 1))
    have = {r["char_id"] for r in rows}
    top = max(have, default=0)
    return [i for i in range(1, top + 1) if i not in have]


@router.message(Command("gaps"))
async def gaps_cmd(m: Message):
    if not await allowed(m.from_user.id if m.from_user else None):
        return
    gone = await missing_ids()
    ranges = id_ranges(gone)
    body = ", ".join(ranges) if ranges else "None"
    md = f"## 🕳 ID gaps\n{len(gone)} missing\n\n> {esc(body)}"
    html = f"<b>🕳 ID gaps</b>\n{len(gone)} missing\n<blockquote>{escape(body)}</blockquote>"
    if RICH_MESSAGES:
        try:
            await send_rich(m.bot, m.chat.id, md,
                            message_thread_id=m.message_thread_id if m.is_topic_message else None,
                            reply_to_message_id=m.message_id)
            return
        except Exception as e:
            log.warning("rich /gaps failed, using HTML: %s", e)
    await m.reply(html)


# ───────────── /edit panel ─────────────
@router.message(Command("edit"), F.chat.id == UPLOAD_CHAT_ID)
async def edit_cmd(m: Message, command: CommandObject):
    if not await allowed(m.from_user.id if m.from_user else None):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        return await notice(m, "Usage", "/edit ID")
    c = await db.get_character(int(arg))
    if not c:
        return await notice(m, "Not found", f"No character with ID {arg}.")
    for styled in (True, False):
        try:
            await send_media(m, c["media_type"], c["file_id"], panel_caption(c), reply_markup=panel_kb(c["char_id"], styled))
            return
        except TelegramBadRequest as e:
            if styled and "button" in str(e).lower():
                continue
            raise


@router.callback_query(F.data.startswith("ew:"))
async def edit_cb(call: CallbackQuery):
    if not await allowed(call.from_user.id):
        return await call.answer("Admins only.", show_alert=True)
    if not call.message or call.message.chat.id != UPLOAD_CHAT_ID:
        return await call.answer()
    try:
        _, act, cid, *rest = call.data.split(":")
        cid = int(cid)
    except ValueError:
        return await call.answer()
    chat_id, msg_id = call.message.chat.id, call.message.message_id
    bot = call.bot

    if act == "close":
        PENDING.pop(call.from_user.id, None)
        try:
            await call.message.delete()
        except Exception:
            pass
        return await call.answer()

    c = await db.get_character(cid)
    if not c:
        await call.answer("This character no longer exists.", show_alert=True)
        try:
            await call.message.delete()
        except Exception:
            pass
        return

    async def show_panel():
        c2 = await db.get_character(cid)
        await edit_panel(bot, chat_id, msg_id, panel_caption(c2), lambda s: panel_kb(cid, s))

    if act == "back":
        PENDING.pop(call.from_user.id, None)
        await show_panel()
        return await call.answer()

    if act in ("name", "anime", "file_id"):
        PENDING[call.from_user.id] = (act, cid, chat_id, msg_id)
        what = "a new picture, video or GIF" if act == "file_id" else f"the new {FIELD_LABEL[act]}"
        await edit_panel(
            bot, chat_id, msg_id,
            f"<b>Edit {FIELD_LABEL[act]}</b>  ·  ID <code>{cid}</code>\n\n"
            f"Send {what} now.\nTap Back or send /cancel to stop.",
            lambda s: InlineKeyboardMarkup(inline_keyboard=[[_b("Back", f"ew:back:{cid}", "primary", s)]]))
        return await call.answer()

    if act == "rar":
        await edit_panel(bot, chat_id, msg_id, "<b>Pick a rarity</b>", lambda s: pick_kb(cid, "rar", s))
        return await call.answer()

    if act == "sub":
        if not allowed_subs(c["rarity"]):
            return await call.answer(sub_rule_text(c["rarity"]), show_alert=True)
        await edit_panel(bot, chat_id, msg_id, "<b>Pick a sub-rarity</b>", lambda s: pick_kb(cid, "sub", s, c["rarity"]))
        return await call.answer()

    if act in ("r", "s") and rest:
        val = ":".join(rest)
        if act == "r":
            if not find_rarity(val):
                return await call.answer()
            fields, note = {"rarity": val}, "Updated"
            if c["sub_rarity"] and c["sub_rarity"] not in allowed_subs(val):
                fields["sub_rarity"], note = None, "Updated, sub-rarity removed"
            await db.update_character(cid, **fields)
        else:
            sub = find_sub(val)
            if sub is False or (sub and sub not in allowed_subs(c["rarity"])):
                return await call.answer(sub_rule_text(c["rarity"]), show_alert=True)
            await db.update_character(cid, sub_rarity=sub)
            note = "Updated"
        await sync_db_post(bot, await db.get_character(cid))
        await show_panel()
        return await call.answer(note)

    if act == "del":
        await edit_panel(
            bot, chat_id, msg_id,
            f"<b>Delete {escape(c['name'])}?</b>\nID {cid}. This also removes it from every "
            "collection and from the database group. It can't be undone.",
            lambda s: confirm_kb(cid, s))
        return await call.answer()

    if act == "delyes":
        await db.delete_character(cid)
        if c["db_msg_id"]:
            try:
                await bot.delete_message(DB_CHAT, c["db_msg_id"])
            except Exception as e:
                log.warning("db post delete failed for %s: %s", cid, e)
        try:
            await bot.edit_message_caption(chat_id=chat_id, message_id=msg_id,
                                           caption=f"<b>Deleted</b>\n{escape(c['name'])} · ID {cid}",
                                           reply_markup=None)
        except Exception:
            pass
        return await call.answer("Deleted")

    await call.answer()


# ───────────── text / picture input for the panel ─────────────
def _waiting(m: Message) -> bool:
    if m.chat.id != UPLOAD_CHAT_ID or not m.from_user or m.from_user.id not in PENDING:
        return False
    return not (m.text and m.text.startswith("/"))


@router.message(Command("cancel"), F.chat.id == UPLOAD_CHAT_ID, F.from_user.id.func(lambda i: i in PENDING))
async def cancel_cmd(m: Message):
    _, cid, chat_id, msg_id = PENDING.pop(m.from_user.id)
    c = await db.get_character(cid)
    if c:
        try:
            await edit_panel(m.bot, chat_id, msg_id, panel_caption(c), lambda s: panel_kb(cid, s))
        except Exception as e:
            log.warning("panel restore failed: %s", e)
    await notice(m, "Cancelled", "Nothing was changed.")


@router.message(_waiting)
async def pending_input(m: Message):
    field, cid, chat_id, msg_id = PENDING[m.from_user.id]
    if field == "file_id":
        found = media_of(m)
        if not found:
            return await notice(m, "Picture needed", "Send a photo, video or GIF, or /cancel.")
        kind, value = found
    else:
        if not m.text or not m.text.strip():
            return await notice(m, "Text needed", f"Send the new {FIELD_LABEL[field]}, or /cancel.")
        value = m.text.strip()
        if field == "anime":                          # reuse the spelling that already exists (no duplicate series)
            cat = await series_catalog()
            k = series_key(value)
            if k in cat:
                value = cat[k]["name"]
            elif series_close(k, cat):
                await notice(m, "Similar series exists", ", ".join(series_close(k, cat))
                             + ". If it is the same one, set the series again with that exact spelling.")
    PENDING.pop(m.from_user.id, None)

    c = await db.get_character(cid)
    if not c:
        return await notice(m, "Not found", "That character no longer exists.")
    if field == "file_id" and kind == "photo" and c["db_msg_id"]:      # watermark the new picture
        data = await wm.stamp(m.bot, value)
        if data:
            try:
                res = await m.bot.edit_message_media(
                    InputMediaPhoto(media=BufferedInputFile(data, "card.jpg"),
                                    caption=db_caption(c), has_spoiler=True),
                    chat_id=DB_CHAT, message_id=c["db_msg_id"])
                value = res.photo[-1].file_id
            except Exception as e:
                log.warning("watermarked swap failed for %s: %s", cid, e)
    await db.update_character(cid, **{field: value}, **({"media_type": kind} if field == "file_id" else {}))
    c = await db.get_character(cid)

    bot = m.bot
    if field == "file_id":
        try:
            await bot.edit_message_media(
                input_media(kind, value, panel_caption(c)),
                chat_id=chat_id, message_id=msg_id, reply_markup=panel_kb(cid, False))
        except Exception as e:
            log.warning("panel picture swap failed: %s", e)
        if c["db_msg_id"]:
            try:
                await bot.edit_message_media(
                    input_media(kind, value, db_caption(c), spoiler=True),
                    chat_id=DB_CHAT, message_id=c["db_msg_id"])
            except Exception as e:
                log.warning("db post picture swap failed for %s: %s", cid, e)
    else:
        await sync_db_post(bot, c)
        try:
            await edit_panel(bot, chat_id, msg_id, panel_caption(c), lambda s: panel_kb(cid, s))
        except Exception as e:
            log.warning("panel refresh failed: %s", e)
    try:
        await m.delete()          # keep the chat tidy: remove the admin's input message
    except Exception:
        pass
