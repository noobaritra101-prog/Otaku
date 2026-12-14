"""Otaku Nexus - Christmas event (xmas.py): /xquest daily Frost Coin quests, /xstore exchange and admin tools.

How it works
- Every user gets QUEST_COUNT (6) quests per day: the mandatory ones first (the web daily character), the rest picked
  at random from the pool. Each target is rolled inside its range when the quests are assigned.
- Every quest pays the same: QUEST_REWARD (10) Frost Coin. Rewards are claimed with the Claim button in /xquest.
- Quests reset at midnight of SHOP_UTC_OFFSET_MIN (the same clock as /shop). Unclaimed rewards do not carry over.
- Other modules report progress with one line:  await xquest.track(user_id, "slot", bot=..., chat_id=..., thread=...)
  track() never raises, so a quest problem can never break a game, a gift or a purchase.
- Frost Coin balance lives next to the quest state (db settings, so the existing backup covers it). The future /xstore
  uses frost_get / frost_add / frost_spend below.

/xstore (spend Frost Coin): Nex packs (XSTORE_NEX_RATE Nex per Frost Coin), a random Legendary or a random Mythic
character of the Christmas sub-rarity. The Frost Coin is taken first and refunded if the reward fails; a sold-out item
cannot be bought; one purchase per user at a time. The store follows /xq (open while on or paused, closed when off).
Extra configaration.py overrides: XSTORE_NEX_RATE (3), XSTORE_NEX_PACKS (50, 100, 200), XSTORE_LEGENDARY (210),
XSTORE_MYTHIC (400). The Christmas sub-rarity is shared with /xchars (XCHARS_SUBS).

Self-contained: imports only dbase, richmsg and configaration at the top (drop is imported lazily, because drop.py
imports this module).
- onlyowner.py does `import xmas` and `xmas.attach(router, user=False)` (the admin commands live there).
- main.py does `import xmas` and `dp.include_router(xmas.router)` (or `xmas.attach(dp)`): /xquest, /myfrost, /xstore.

/xmas opens the Christmas mini app (xmas.html). The page talks to webapi.py: GET /api/xmas/state, POST /api/xmas/claim,
POST /api/xmas/buy. The logic for all three lives here (web_state, web_claim, web_buy), so the chat commands and the
mini app share one balance, one quest set and one stock.
Set XMAS_URL in configaration.py to the public address of xmas.html (e.g. "https://yoursite.netlify.app/xmas.html").

Admin (owner, co-owners, bot admins): /xq on | off | pause, /xstats (full stats) and /xchars (Christmas characters).
  on     quests run normally.
  pause  progress is frozen (nothing new is counted) but players can still see and claim what they finished.
  off    the event is hidden: no progress, no /xquest, no claims. Balances and /myfrost keep working.

Optional configaration.py overrides (all have defaults here): FROST_NAME, FROST_SYMBOL, QUEST_REWARD, QUEST_COUNT,
XQUEST_START / XQUEST_END ("YYYY-MM-DD", inclusive; leave unset to always run),
XMAS_URL (address of xmas.html, for the /xmas button),
XCHARS_SUBS (names of the Christmas sub-rarities for /xchars; by default every sub-rarity with "christmas" or "xmas" in its name).
"""
import asyncio
import io
import inspect
import json
import logging
import random
import secrets
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo

import configaration as cfg
import dbase as db
import richmsg
from richmsg import esc

router = Router()            # player commands: /xquest, /myfrost
admin_router = Router()      # admin commands: /xq, /xstats, /xchars (attached from onlyowner.py)
log = logging.getLogger("otaku.xmas")


def attach(parent, *, admin: bool = True, user: bool = True) -> None:
    """Include the quest routers in `parent` (a Dispatcher or Router). Safe to call twice: a router that is already
    attached somewhere is skipped, so main.py and onlyowner.py can never clash."""
    for r, wanted in ((admin_router, admin), (router, user)):
        if wanted and r.parent_router is None:
            parent.include_router(r)

# ───────────── config ─────────────
FROST_NAME = getattr(cfg, "FROST_NAME", "Frost Coin")
FROST_SYMBOL = getattr(cfg, "FROST_SYMBOL", "❆")
QUEST_REWARD = int(getattr(cfg, "QUEST_REWARD", 10))
QUEST_COUNT = int(getattr(cfg, "QUEST_COUNT", 6))
XQUEST_START = getattr(cfg, "XQUEST_START", None)       # e.g. "2026-12-15"
XQUEST_END = getattr(cfg, "XQUEST_END", None)           # e.g. "2027-01-01"
OFFSET_MIN = int(getattr(cfg, "SHOP_UTC_OFFSET_MIN", 0))
RICH = bool(getattr(cfg, "RICH_MESSAGES", True))
XQUEST_IMG = getattr(cfg, "XQUEST_IMG", "https://i.ibb.co/60WyWt8v/file-000000000ddc821081e8378d840ac12b.png")  # picture shown on /xquest ("" = text only)
NEX = getattr(cfg, "CURRENCY_NAME", "Nex")
XMAS_URL = str(getattr(cfg, "XMAS_URL", "") or "").strip()      # public address of xmas.html (the mini app)
XMAS_LINK = str(getattr(cfg, "XMAS_LINK", "https://t.me/Otakunx_bot/xmas") or "").strip()   # Mini App direct link, works in groups too


def app_row() -> list:
    """One row with the Mini App button (empty when XMAS_LINK is blank). Works in groups and DMs."""
    return [[InlineKeyboardButton(text="Open Mini App", url=XMAS_LINK)]] if XMAS_LINK else []
SLOT_MAX = int(getattr(cfg, "SLOT_MAX_SPINS", 10))      # the slot target never goes above the spins a user can get

MSG_GAP = 3.0           # seconds between two counted chat messages from the same user (stops spam farming)
MSG_FLUSH = 5           # chat messages are batched in memory and saved every N messages
GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}
COUNTED = {"text", "photo", "video", "sticker", "animation", "voice", "audio", "document", "video_note"}


@dataclass(frozen=True)
class Quest:
    key: str
    lo: int
    hi: int
    text: str           # {n} = the rolled target


QUESTS: dict[str, Quest] = {q.key: q for q in (
    Quest("daily", 1, 1, "Claim your /daily"),
    Quest("slot", 8, 10, "Use /slot {n} times"),
    Quest("nex", 100, 300, f"Send {{n}} {NEX} to other players"),
    Quest("gift", 2, 3, "Gift {n} characters to other players"),
    Quest("shop", 1, 1, "Buy a character from /shop"),
    Quest("mines", 3, 5, "Play {n} games of Mines"),
    Quest("whoami", 10, 15, "Play {n} rounds of Who Am I"),
    Quest("guess", 5, 10, "Guess correctly {n} times in Who Am I"),
    Quest("cashout", 2, 4, "Cash out {n} times in Mines"),
    Quest("exchange", 2, 3, "Exchange characters {n} times"),
    Quest("web", 1, 1, "Claim your free daily character on the web"),
    Quest("scramble", 10, 15, "Play {n} rounds of Scramble"),
    Quest("chat", 100, 200, "Send {n} messages in groups with the bot"),
)}
MANDATORY = ("web",)

# Quests whose progress hook is not wired yet. They are never rolled, so nobody gets a quest that cannot be finished.
# Remove a key here once its hook exists:
#   (empty now: "web" is hooked in webapi.adreward_claim, "scramble" in webapi.scramble_solve)
UNWIRED: set[str] = set()


# ───────────── clock ─────────────
def _now() -> datetime:
    return datetime.now(timezone(timedelta(minutes=OFFSET_MIN)))


def today_key() -> str:
    return _now().strftime("%Y-%m-%d")


def seconds_to_reset() -> int:
    now = _now()
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((nxt - now).total_seconds()))


def in_window() -> bool:
    d = today_key()
    if XQUEST_START and d < XQUEST_START:
        return False
    if XQUEST_END and d > XQUEST_END:
        return False
    return True


MODES = ("on", "off", "pause")
MODE_KEY = "xq:mode"
_mode = "on"
_mode_loaded = False


async def _ensure_mode() -> None:
    """Load the saved on / off / pause switch once per process."""
    global _mode, _mode_loaded
    if _mode_loaded:
        return
    _mode_loaded = True
    try:
        raw = await db.get_setting(MODE_KEY)
        if raw in MODES:
            _mode = raw
    except Exception:
        log.exception("could not load the quest mode")


def can_track() -> bool:
    """Progress is counted only while the event is on and inside its dates."""
    return _mode == "on" and in_window()


def can_view() -> bool:
    """/xquest and claiming work while on or paused (not off) and inside the dates."""
    return _mode != "off" and in_window()


async def set_mode(mode: str) -> None:
    global _mode, _mode_loaded
    if mode not in MODES:
        raise ValueError(mode)
    await db.set_setting(MODE_KEY, mode)
    _mode, _mode_loaded = mode, True


def fmt_wait(sec: int) -> str:
    h, rem = divmod(int(sec), 3600)
    mi = rem // 60
    return f"{h}h {mi}m" if h else f"{max(mi, 1)}m"


# ───────────── storage (db settings, one JSON per user) ─────────────
_lock = asyncio.Lock()
_cache: dict[int, dict] = {}
_cache_day = ""
_got: dict[str, dict[int, set[int]]] = {"nex": {}, "gift": {}}      # kind -> recipient -> senders (today, in memory)
_msg_last: dict[int, float] = {}
_msg_pending: dict[int, int] = {}


def _new_day(day: str) -> None:
    global _cache_day
    if _cache_day != day:
        _cache_day = day
        _cache.clear()
        _got["nex"].clear()
        _got["gift"].clear()
        _msg_pending.clear()


def roll(day: str) -> dict:
    """A fresh quest set: mandatory (and wired) quests first, the rest random from the wired pool."""
    must = [k for k in MANDATORY if k not in UNWIRED]
    pool = [k for k in QUESTS if k not in must and k not in UNWIRED]
    keys = must + random.sample(pool, min(max(QUEST_COUNT - len(must), 0), len(pool)))
    rows = []
    for k in keys:
        q = QUESTS[k]
        hi = min(q.hi, SLOT_MAX) if k == "slot" else q.hi
        lo = min(q.lo, hi)
        rows.append([k, random.randint(lo, hi), 0, 0])          # key, target, progress, claimed
    return {"d": day, "q": rows}


async def _state(uid: int) -> dict:
    """Today's quest state (caller holds _lock). Creates and saves a new set after midnight."""
    day = today_key()
    _new_day(day)
    st, had = _cache.get(uid), True
    if st is None:
        try:
            raw = await db.get_setting(f"xq:{uid}")
            had = bool(raw)
            st = json.loads(raw) if raw else None
        except Exception:
            st = None
        if not isinstance(st, dict) or not isinstance(st.get("q"), list):
            st = None
    if st is None or st.get("d") != day:
        st = roll(day)
        await _save(uid, st)
        await _s_rolled(st, first_ever=not had)
    _cache[uid] = st
    return st


async def _save(uid: int, st: dict) -> None:
    await db.set_setting(f"xq:{uid}", json.dumps(st, separators=(",", ":")))


async def _bal_get(uid: int) -> int:
    try:
        raw = await db.get_setting(f"xf:{uid}")
        return max(0, int(raw)) if raw else 0
    except Exception:
        return 0


async def _bal_set(uid: int, value: int) -> None:
    await db.set_setting(f"xf:{uid}", str(int(value)))


# ───────────── stats (kept in memory, saved to db settings in batches; every call holds _lock) ─────────────
STATS_KEY = "xq:stats"
KEEP_DAYS = 40
_stats: dict | None = None
_dirty = 0
_flushed = 0.0


def _blank_stats() -> dict:
    return {"t": {"users": 0, "done": 0, "claimed": 0, "claims": 0, "issued": 0, "spent": 0},
            "qa": {}, "qd": {}, "days": {}}


async def _stats_get() -> dict:
    global _stats
    if _stats is None:
        try:
            raw = await db.get_setting(STATS_KEY)
            data = json.loads(raw) if raw else None
        except Exception:
            data = None
        base = _blank_stats()
        if isinstance(data, dict):
            for k, v in base.items():
                if isinstance(data.get(k), dict):
                    v.update(data[k])
        _stats = base
    return _stats


def _s_day(s: dict) -> dict:
    d = s["days"].setdefault(today_key(), {"users": 0, "done": 0, "claimers": 0, "claimed": 0, "frost": 0})
    if len(s["days"]) > KEEP_DAYS:
        for old in sorted(s["days"])[:-KEEP_DAYS]:
            s["days"].pop(old, None)
    return d


async def _s_flush() -> None:
    global _dirty, _flushed
    _flushed = time.monotonic()
    if _stats is None or not _dirty:
        return
    try:
        await db.set_setting(STATS_KEY, json.dumps(_stats, separators=(",", ":")))
        _dirty = 0
    except Exception:
        log.exception("quest stats save failed")


async def _s_mark(n: int = 1) -> None:
    global _dirty
    _dirty += n
    if _dirty >= 25 or time.monotonic() - _flushed > 60:
        await _s_flush()


async def _s_rolled(st: dict, first_ever: bool) -> None:
    try:
        s = await _stats_get()
        if first_ever:
            s["t"]["users"] += 1
        _s_day(s)["users"] += 1
        for q in st["q"]:
            s["qa"][q[0]] = s["qa"].get(q[0], 0) + 1
        await _s_mark()
    except Exception:
        log.exception("quest stats (roll) failed")


async def _s_done(done: list) -> None:
    try:
        s = await _stats_get()
        for q in done:
            s["t"]["done"] += 1
            s["qd"][q[0]] = s["qd"].get(q[0], 0) + 1
        _s_day(s)["done"] += len(done)
        await _s_mark(len(done))
    except Exception:
        log.exception("quest stats (done) failed")


async def _s_claim(n: int, gain: int, first_today: bool) -> None:
    try:
        s = await _stats_get()
        t, d = s["t"], _s_day(s)
        t["claims"] += 1
        t["claimed"] += n
        t["issued"] += gain
        d["claimed"] += n
        d["frost"] += gain
        if first_today:
            d["claimers"] += 1
        await _s_mark()
    except Exception:
        log.exception("quest stats (claim) failed")


async def _s_money(delta: int) -> None:
    """Frost Coin added or spent outside quest claims (the /xstore, admin grants)."""
    try:
        s = await _stats_get()
        s["t"]["issued" if delta > 0 else "spent"] += abs(delta)
        await _s_mark()
    except Exception:
        log.exception("quest stats (money) failed")


# ───────────── Frost Coin API (used by the future /xstore) ─────────────
async def frost_get(uid: int) -> int:
    async with _lock:
        return await _bal_get(uid)


async def frost_add(uid: int, amount: int) -> int:
    """Add (or with a negative amount, take) Frost Coin. Raises ValueError if the balance would go below 0."""
    async with _lock:
        bal = await _bal_get(uid) + int(amount)
        if bal < 0:
            raise ValueError("not enough Frost Coin")
        await _bal_set(uid, bal)
        await _s_money(int(amount))
        return bal


async def frost_spend(uid: int, amount: int) -> tuple[bool, int]:
    """(ok, balance). Takes the amount only when the user can afford it."""
    async with _lock:
        bal = await _bal_get(uid)
        if amount <= 0 or bal < amount:
            return False, bal
        await _bal_set(uid, bal - amount)
        await _s_money(-int(amount))
        return True, bal - amount


# ───────────── progress ─────────────
def label(key: str, target: int) -> str:
    return QUESTS[key].text.format(n=target)


async def _notify(bot, chat_id: int, thread: int | None, done: list) -> None:
    for key, target, *_ in done:
        try:
            await bot.send_message(
                chat_id, f"<b>Quest complete</b>\n<blockquote>{escape(label(key, target))}</blockquote>\n"
                         f"Claim your {FROST_SYMBOL} {FROST_NAME} with /xquest",
                message_thread_id=thread)
        except Exception as e:
            log.debug("quest notice failed in %s: %s", chat_id, e)


async def track(uid: int, key: str, n: int = 1, *, bot=None, chat_id: int | None = None,
                thread: int | None = None) -> None:
    """Add progress to today's quest `key` for a user. Never raises."""
    try:
        if n <= 0 or key not in QUESTS:
            return
        await _ensure_mode()
        if not can_track():
            return
        done = []
        async with _lock:
            st = await _state(uid)
            changed = False
            for q in st["q"]:
                if q[0] == key and q[2] < q[1]:
                    q[2] = min(q[1], q[2] + int(n))
                    changed = True
                    if q[2] >= q[1]:
                        done.append(list(q))
            if changed:
                await _save(uid, st)
            if done:
                await _s_done(done)
        if done and bot and chat_id:
            await _notify(bot, chat_id, thread, done)
    except Exception:
        log.exception("quest track failed (%s, user %s)", key, uid)


def _pair_ok(kind: str, sender: int, recipient: int) -> bool:
    """False when the recipient already sent to the sender today (A -> B -> A back and forth does not count)."""
    _new_day(today_key())
    g = _got[kind]
    if recipient in g.get(sender, ()):
        return False
    g.setdefault(recipient, set()).add(sender)
    return True


async def on_nex_send(sender: int, recipient: int, amount: int, **ctx) -> None:
    if sender != recipient and _pair_ok("nex", sender, recipient):
        await track(sender, "nex", amount, **ctx)


async def on_gift(sender: int, recipient: int, **ctx) -> None:
    if sender != recipient and _pair_ok("gift", sender, recipient):
        await track(sender, "gift", 1, **ctx)


async def on_message(m: Message) -> None:
    """Group chat messages for the chat quest. Called from the drop message middleware. Never raises."""
    try:
        u = m.from_user
        if not u or u.is_bot or m.chat.type not in GROUPS or m.content_type not in COUNTED:
            return
        if m.text and m.text.startswith("/"):
            return
        await _ensure_mode()
        if not can_track():
            return
        st = _cache.get(u.id)
        if st is not None and st.get("d") == today_key() and not any(q[0] == "chat" for q in st["q"]):
            return                                           # known not to have this quest today: skip all work
        now = time.monotonic()
        if now - _msg_last.get(u.id, -1e9) < MSG_GAP:
            return
        if len(_msg_last) > 5000:
            _msg_last.clear()
        _msg_last[u.id] = now
        pending = _msg_pending.get(u.id, 0) + 1
        if pending >= MSG_FLUSH:
            _msg_pending[u.id] = 0
            await track(u.id, "chat", pending, bot=m.bot, chat_id=m.chat.id,
                        thread=m.message_thread_id if m.is_topic_message else None)
        else:
            _msg_pending[u.id] = pending
    except Exception:
        log.exception("quest message count failed")


async def _flush_messages(uid: int) -> None:
    pending = _msg_pending.pop(uid, 0)
    if pending:
        await track(uid, "chat", pending)


# ───────────── claiming ─────────────
async def claim(uid: int) -> tuple[int, int, int]:
    """Pay every finished, unclaimed quest. Returns (quests claimed, Frost Coin gained, balance)."""
    async with _lock:
        st = await _state(uid)
        ready = [q for q in st["q"] if q[2] >= q[1] and not q[3]]
        if not ready:
            return 0, 0, await _bal_get(uid)
        gain = QUEST_REWARD * len(ready)
        first_today = not any(q[3] for q in st["q"])
        for q in ready:
            q[3] = 1
        try:
            await _save(uid, st)                              # mark first, so a crash can never pay twice
            bal = await _bal_get(uid) + gain
            await _bal_set(uid, bal)
        except Exception:
            for q in ready:
                q[3] = 0
            try:
                await _save(uid, st)
            except Exception:
                log.exception("quest claim rollback failed for %s", uid)
            raise
        await _s_claim(len(ready), gain, first_today)
        return len(ready), gain, bal


# ───────────── views ─────────────
def view(st: dict, balance: int) -> tuple[str, str, int]:
    """(rich markdown checklist, html fallback, number of claimable quests).
    Rich: a real task list (- [x] / - [ ]). HTML fallback: ☑ / ☐ lines in a quote."""
    sym, rows_md, rows_html, ready = FROST_SYMBOL, [], [], 0
    for key, target, prog, claimed in st["q"]:
        text, done = label(key, target), prog >= target
        if claimed:
            state = "Claimed"
        elif done:
            state, ready = "Ready to claim", ready + 1
        else:
            state = f"{prog}/{target}"
        rows_md.append(f"- [{'x' if done else ' '}] {esc(text)} · **{esc(state)}**")
        rows_html.append(f"{'☑' if done else '☐'} {escape(text)} · <b>{escape(state)}</b>")
    foot = f"Each quest pays {QUEST_REWARD} {sym} · Resets in {fmt_wait(seconds_to_reset())}"
    if _mode == "pause":
        foot += " · Paused: new progress is not counted right now"
    md = (f"## Daily Quests\n\n{esc(FROST_NAME)}: **{balance:,}** {sym}\n\n---\n\n"
          + "\n".join(rows_md) + f"\n\n---\n\n###### {esc(foot)}")
    html = (f"<b>Daily Quests</b>\n{escape(FROST_NAME)}: <b>{balance:,}</b> {sym}\n"
            f"<blockquote>" + "\n".join(rows_html) + f"</blockquote>\n{escape(foot)}")
    return md, html, ready


def kb(uid: int, ready: int, styled: bool = True) -> InlineKeyboardMarkup:
    def b(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=data, **({"style": style} if styled and style else {}))

    rows = []
    if ready:
        rows.append([b(f"Claim {ready * QUEST_REWARD} {FROST_SYMBOL}", f"xq:{uid}:c", "success")])
    rows += app_row()
    rows.append([b("Refresh", f"xq:{uid}:r", "primary"), b("Close", f"xq:{uid}:x", "danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _load_view(uid: int):
    await _flush_messages(uid)
    async with _lock:
        st = await _state(uid)
        bal = await _bal_get(uid)
        st = json.loads(json.dumps(st))                       # a snapshot, so rendering never races with tracking
    md, html, ready = view(st, bal)
    return md, html, ready


# ───────────── commands ─────────────
_CAN_REPLY = "reply_to_message_id" in inspect.signature(richmsg.send_rich).parameters


def _topic(m: Message) -> int | None:
    return m.message_thread_id if m.is_topic_message else None


async def _say(m: Message, title: str, text: str) -> None:
    md, html = f"### {esc(title)}\n\n> {esc(text)}", f"<b>{escape(title)}</b>\n<blockquote>{escape(text)}</blockquote>"
    if RICH:
        try:
            kw = {"reply_to_message_id": m.message_id} if _CAN_REPLY else {}
            await richmsg.send_rich(m.bot, m.chat.id, md, message_thread_id=_topic(m), **kw)
            return
        except Exception as e:
            log.warning("rich quest notice failed, using HTML: %s", e)
    await m.reply(html)


# ───────────── /xquest picture ─────────────
_img: dict = {"fid": None, "data": None}      # cached Telegram file_id (fast) and downloaded bytes (fallback)


async def _fetch_img() -> bytes:
    """Download the picture ourselves (Telegram often cannot fetch image-host links or rejects big files),
    shrink it to a light JPEG when Pillow is installed."""
    import aiohttp
    hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
    async with aiohttp.ClientSession(headers=hdr, timeout=aiohttp.ClientTimeout(total=25)) as s:
        async with s.get(XQUEST_IMG) as r:
            r.raise_for_status()
            raw = await r.read()
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        im.thumbnail((1280, 1280))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85, optimize=True)
        return out.getvalue()
    except Exception as e:
        log.warning("xquest image not resized (%s); sending original %s bytes", e, len(raw))
        return raw


async def _reply_quest_photo(m: Message, caption: str, markup) -> None:
    """Send the /xquest picture. Order: cached file_id, the link, then our own download. Raises if all fail."""
    for src in (_img["fid"], XQUEST_IMG):
        if not src:
            continue
        try:
            sent = await m.reply_photo(src, caption=caption, reply_markup=markup)
            _img["fid"] = sent.photo[-1].file_id
            return
        except Exception as e:
            was_fid = src == _img["fid"]
            if was_fid:
                _img["fid"] = None
            log.warning("/xquest photo by %s failed: %s", "file_id" if was_fid else "link", e)
    if _img["data"] is None:
        _img["data"] = await _fetch_img()
    sent = await m.reply_photo(BufferedInputFile(_img["data"], filename="xquest.jpg"),
                               caption=caption, reply_markup=markup)
    _img["fid"] = sent.photo[-1].file_id



@router.message(Command("xquest"))
async def xquest_cmd(m: Message):
    u = m.from_user
    if not u or u.is_bot:
        return
    await _ensure_mode()
    if not can_view():
        return await _say(m, "Quests", "The quest event is not running right now.")
    try:
        await db.upsert_user(u.id, u.username, u.first_name)
        md, html, ready = await _load_view(u.id)
    except Exception:
        log.exception("/xquest failed")
        return await _say(m, "Something went wrong", "Try again in a moment.")
    # picture first: photo + HTML caption (coloured buttons, then plain). Falls back to the text view below.
    if XQUEST_IMG:
        for styled in (True, False):
            try:
                await _reply_quest_photo(m, html, kb(u.id, ready, styled))
                return
            except Exception as e:
                log.warning("/xquest photo send failed (styled=%s): %s", styled, e)
    # order: rich + coloured buttons, rich + plain, HTML + coloured, HTML + plain
    for rich in ((True, False) if RICH else (False,)):
        for styled in (True, False):
            try:
                if rich:
                    kw = {"reply_to_message_id": m.message_id} if _CAN_REPLY else {}
                    await richmsg.send_rich(m.bot, m.chat.id, md, reply_markup=kb(u.id, ready, styled),
                                            message_thread_id=_topic(m), **kw)
                else:
                    await m.reply(html, reply_markup=kb(u.id, ready, styled))
                return
            except Exception as e:
                log.warning("/xquest send failed (rich=%s styled=%s): %s", rich, styled, e)


@router.message(Command("myfrost"))
async def myfrost_cmd(m: Message):
    u = m.from_user
    if not u or u.is_bot:
        return
    try:
        bal = await frost_get(u.id)
    except Exception:
        log.exception("/myfrost failed")
        return await _say(m, "Something went wrong", "Try again in a moment.")
    md = f"## Your {esc(FROST_NAME)} : **{bal:,}** {FROST_SYMBOL}"
    if RICH:
        try:
            kw = {"reply_to_message_id": m.message_id} if _CAN_REPLY else {}
            await richmsg.send_rich(m.bot, m.chat.id, md, message_thread_id=_topic(m), **kw)
            return
        except Exception as e:
            log.warning("rich /myfrost failed, using HTML: %s", e)
    await m.reply(f"<b>Your {escape(FROST_NAME)} : {bal:,}</b> {FROST_SYMBOL}")


async def _edit(call: CallbackQuery, uid: int) -> None:
    md, html, ready = await _load_view(uid)
    chat_id, msg_id = call.message.chat.id, call.message.message_id
    if call.message.photo:                                    # the /xquest picture message: edit its caption
        for styled in (True, False):
            try:
                await call.bot.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=html,
                                                    reply_markup=kb(uid, ready, styled))
                return
            except Exception as e:
                if "not modified" in str(e).lower():
                    return
                log.debug("/xquest caption edit failed (styled=%s): %s", styled, e)
        return
    for rich in ((True, False) if RICH else (False,)):
        for styled in (True, False):
            try:
                if rich:
                    await richmsg.edit_rich(call.bot, chat_id, msg_id, md, reply_markup=kb(uid, ready, styled))
                else:
                    await call.bot.edit_message_text(html, chat_id=chat_id, message_id=msg_id,
                                                     reply_markup=kb(uid, ready, styled))
                return
            except Exception as e:
                if "not modified" in str(e).lower():
                    return
                log.debug("/xquest edit failed (rich=%s styled=%s): %s", rich, styled, e)


@router.callback_query(F.data.startswith("xq:"))
async def xquest_cb(call: CallbackQuery):
    parts = (call.data or "").split(":")
    if len(parts) != 3 or not call.message:
        return await call.answer()
    try:
        uid = int(parts[1])
    except ValueError:
        return await call.answer()
    if call.from_user.id != uid:
        return await call.answer("Only the person who used /xquest can press this.", show_alert=True)
    act = parts[2]
    try:
        if act == "x":
            try:
                await call.message.delete()
            except Exception:
                pass
            return await call.answer()
        await _ensure_mode()
        if not can_view():
            return await call.answer("The quest event is not running right now.", show_alert=True)
        if act == "c":
            n, gain, bal = await claim(uid)
            await _edit(call, uid)
            if not n:
                return await call.answer("Nothing to claim yet.")
            return await call.answer(f"Claimed {gain} {FROST_SYMBOL}. Balance: {bal:,} {FROST_SYMBOL}")
        await _edit(call, uid)
        await call.answer("Updated")
    except Exception:
        log.exception("/xquest callback failed (%s)", call.data)
        await call.answer("Something went wrong.", show_alert=True)



# ───────────── admin: /xq on|off|pause and /xstats ─────────────
_TOP = {int(getattr(cfg, "OWNER_ID", 0)), *[int(x) for x in getattr(cfg, "CO_OWNERS", ())]}


async def _is_admin(uid: int) -> bool:
    """Owner, co-owners and bot admins (the same people waifu.allowed() lets in)."""
    if uid in _TOP:
        return True
    try:
        return bool(await db.is_admin(uid))
    except Exception:
        return False


async def _reply(m: Message, md: str, html: str) -> None:
    """Rich message first, HTML if rich is off or fails."""
    if RICH:
        try:
            kw = {"reply_to_message_id": m.message_id} if _CAN_REPLY else {}
            await richmsg.send_rich(m.bot, m.chat.id, md, message_thread_id=_topic(m), **kw)
            return
        except Exception as e:
            log.warning("rich reply failed, using HTML: %s", e)
    await m.reply(html)


MODE_TEXT = {
    "on": "Quests are running. Progress counts again.",
    "pause": "Quests are paused. Players can still see and claim what they finished, but new progress is not counted.",
    "off": "Quests are off. Nothing is counted and /xquest is hidden. Balances are kept.",
}


@admin_router.message(Command("xq"))
async def xq_cmd(m: Message):
    u = m.from_user
    if not u or u.is_bot or not await _is_admin(u.id):
        return
    await _ensure_mode()
    parts = (m.text or "").split()
    arg = parts[1].lower() if len(parts) > 1 else ""
    if arg not in MODES:
        return await _say(m, "Quests", f"Mode: {_mode}. Use /xq on, /xq off or /xq pause.")
    try:
        await set_mode(arg)
    except Exception:
        log.exception("/xq failed")
        return await _say(m, "Something went wrong", "The mode was not changed. Try again.")
    log.info("quest mode set to %s by %s", arg, u.id)
    await _say(m, f"Quests: {arg}", MODE_TEXT[arg])


SHORT = {"daily": "Daily", "slot": "Slots", "nex": "Send Nex", "gift": "Gift", "shop": "Shop buy",
         "mines": "Mines play", "whoami": "Who Am I play", "guess": "Who Am I guess", "cashout": "Mines cashout",
         "exchange": "Exchange", "web": "Web character", "scramble": "Scramble", "chat": "Group chat"}


def _pct(a: int, b: int) -> str:
    return f"{round(100 * a / b)}%" if b else "-"


def stats_view(s: dict) -> tuple[str, str]:
    """(rich markdown, html fallback) for the admin /xstats."""
    t, sym = s["t"], FROST_SYMBOL
    day = s["days"].get(today_key(), {})
    g = lambda d, k: int(d.get(k, 0))                         # noqa: E731
    circ = max(0, g(t, "issued") - g(t, "spent"))
    window = f" · {XQUEST_START or '...'} to {XQUEST_END or '...'}" if (XQUEST_START or XQUEST_END) else ""
    head = f"Mode: {_mode}{window} · Resets in {fmt_wait(seconds_to_reset())}"
    today = [("Players", f"{g(day, 'users'):,}"), ("Quests done", f"{g(day, 'done'):,}"),
             ("Quests claimed", f"{g(day, 'claimed'):,} by {g(day, 'claimers'):,} players"),
             (f"{FROST_NAME} paid", f"{g(day, 'frost'):,} {sym}")]
    life = [("Players", f"{g(t, 'users'):,}"), ("Quests done", f"{g(t, 'done'):,}"),
            ("Quests claimed", f"{g(t, 'claimed'):,} ({_pct(g(t, 'claimed'), g(t, 'done'))} of done) in {g(t, 'claims'):,} claims"),
            (f"{FROST_NAME} issued", f"{g(t, 'issued'):,} {sym}"), ("Spent", f"{g(t, 'spent'):,} {sym}"),
            ("In circulation (approx)", f"{circ:,} {sym}")]
    rows = [(SHORT[k], int(s["qa"].get(k, 0)), int(s["qd"].get(k, 0))) for k in QUESTS]
    days = sorted(s["days"], reverse=True)[:7]

    bullets = lambda rows_: "\n".join(f"- {esc(a)}: **{esc(b)}**" for a, b in rows_)   # noqa: E731
    md = [f"## Quest Stats\n\n{esc(head)}", "### Today\n\n" + bullets(today), "### Lifetime\n\n" + bullets(life),
          "### By quest\n\n| Quest | Given | Done | Rate |\n|---|---:|---:|---:|\n" +
          "\n".join(f"| {esc(n)} | {a:,} | {d:,} | {_pct(d, a)} |" for n, a, d in rows)]
    if days:
        md.append(f"### Recent days\n\n| Day | Players | Done | Claimed | Paid {sym} |\n|---|---:|---:|---:|---:|\n" +
                  "\n".join(f"| {esc(d)} | {g(s['days'][d], 'users'):,} | {g(s['days'][d], 'done'):,} | "
                            f"{g(s['days'][d], 'claimed'):,} | {g(s['days'][d], 'frost'):,} |" for d in days))
    html = [f"<b>Quest Stats</b>\n{escape(head)}",
            "<b>Today</b>\n" + "\n".join(f"{escape(a)}: <b>{escape(b)}</b>" for a, b in today),
            "<b>Lifetime</b>\n" + "\n".join(f"{escape(a)}: <b>{escape(b)}</b>" for a, b in life),
            "<b>By quest</b>\n<blockquote>" + "\n".join(
                f"{escape(n)}: {a:,} given, {d:,} done ({_pct(d, a)})" for n, a, d in rows) + "</blockquote>"]
    if days:
        html.append(f"<b>Recent days</b>\n<blockquote>" + "\n".join(
            f"{escape(d)}: {g(s['days'][d], 'users'):,} players, {g(s['days'][d], 'done'):,} done, "
            f"{g(s['days'][d], 'claimed'):,} claimed, {g(s['days'][d], 'frost'):,} {sym}" for d in days) + "</blockquote>")
    return "\n\n".join(md), "\n\n".join(html)


@admin_router.message(Command("xstats"))
async def xstats_cmd(m: Message):
    u = m.from_user
    if not u or u.is_bot or not await _is_admin(u.id):
        return
    await _ensure_mode()
    try:
        async with _lock:
            s = await _stats_get()
            await _s_flush()
            s = json.loads(json.dumps(s))                     # a snapshot, so rendering never races with tracking
        md, html = stats_view(s)
    except Exception:
        log.exception("/xstats failed")
        return await _say(m, "Something went wrong", "Try again in a moment.")
    await _reply(m, md, html)



# ───────────── admin: /xchars (every Christmas sub-rarity character with its ID and rarity) ─────────────
XCHARS_SUBS = getattr(cfg, "XCHARS_SUBS", None)
XCHARS_AUTO = ("christmas", "xmas")
XCHARS_PAGE = 20
SUBS = tuple(getattr(cfg, "SUB_RARITIES", ()))
RARS = tuple(getattr(cfg, "RARITIES", ()))


def _emo(table: tuple, name: str) -> str:
    return next((row[1] for row in table if row[0] == name), "")


def christmas_subs() -> list[str]:
    """Names of the Christmas sub-rarities: XCHARS_SUBS if set, else every sub-rarity named christmas / xmas."""
    if XCHARS_SUBS:
        return list(XCHARS_SUBS)
    return [row[0] for row in SUBS if any(w in row[0].lower() for w in XCHARS_AUTO)]


async def christmas_chars(subs: list[str]) -> list:
    """Every character whose sub-rarity is one of `subs`, ordered by rarity then ID."""
    total = await db.count_characters()
    rows = await db.list_characters(0, max(total, 1))
    want = {x.lower() for x in subs}
    hit = [r for r in rows if str(r["sub_rarity"] or "").lower() in want]
    order = {row[0].lower(): i for i, row in enumerate(RARS)}
    hit.sort(key=lambda r: (order.get(str(r["rarity"]).lower(), 99), r["char_id"]))
    return hit


def xchars_view(subs: list[str], hit: list, page: int) -> tuple[str, str, int, int]:
    """(rich markdown, html fallback, page, pages)."""
    pages = max(1, -(-len(hit) // XCHARS_PAGE))
    page = min(max(page, 1), pages)
    part = hit[(page - 1) * XCHARS_PAGE: page * XCHARS_PAGE]
    multi = len({str(r["sub_rarity"]).lower() for r in hit}) > 1

    def rar(r) -> str:
        name = str(r["rarity"])
        return f"{_emo(RARS, name)} {name}".strip() + (f" · {r['sub_rarity']}" if multi else "")

    sub_txt = " · ".join(f"{_emo(SUBS, n)} {n}".strip() for n in subs)
    counts = Counter(str(r["rarity"]) for r in hit)
    ordered = [n for n, *_ in RARS if n in counts] + [n for n in counts if n not in {x[0] for x in RARS}]
    by_rar = " · ".join(f"{_emo(RARS, n)} {n} {counts[n]}".strip() for n in ordered)

    md = [f"## Christmas Characters\n\n{len(hit):,} characters · {esc(sub_txt)}", esc(by_rar),
          "| ID | Name | Rarity |\n|---:|---|---|\n" +
          "\n".join(f"| {r['char_id']} | {esc(r['name'])} | {esc(rar(r))} |" for r in part)]
    if pages > 1:
        md.append(f"###### Page {page}/{pages}")
    html = [f"<b>Christmas Characters</b> · {len(hit):,} characters · {escape(sub_txt)}", escape(by_rar),
            "<blockquote expandable>" + "\n".join(
                f"<code>{r['char_id']}</code> · <b>{escape(str(r['name']))}</b> · {escape(rar(r))}"
                for r in part) + "</blockquote>"]
    if pages > 1:
        html.append(f"<b>Page {page}/{pages}</b>")
    return "\n\n".join(md), "\n\n".join(html), page, pages


def xchars_kb(idx: int, page: int, pages: int, styled: bool = True) -> InlineKeyboardMarkup:
    def b(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=data, **({"style": style} if styled and style else {}))

    nav = []
    if page > 1:
        nav.append(b("Prev", f"xc:{idx}:{page - 1}", "primary"))
    if page < pages:
        nav.append(b("Next", f"xc:{idx}:{page + 1}", "primary"))
    rows = ([nav] if nav else []) + [[b("Close", "xc:x:0", "danger")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _xc_subs(idx: int) -> list[str]:
    """idx -1 = every Christmas sub-rarity; otherwise the sub-rarity at that position in SUB_RARITIES."""
    return christmas_subs() if idx < 0 else [SUBS[idx][0]]


@admin_router.message(Command("xchars"))
async def xchars_cmd(m: Message):
    u = m.from_user
    if not u or u.is_bot or not await _is_admin(u.id):
        return
    idx, parts = -1, (m.text or "").split(maxsplit=1)
    if len(parts) > 1:                                       # /xchars Snowy  -> one specific sub-rarity
        wanted = parts[1].strip().lower()
        idx = next((i for i, row in enumerate(SUBS) if row[0].lower() == wanted), None)
        if idx is None:
            names = ", ".join(row[0] for row in SUBS) or "none"
            return await _say(m, "Christmas Characters", f"Unknown sub-rarity. Sub-rarities: {names}")
    subs = _xc_subs(idx)
    if not subs:
        names = ", ".join(row[0] for row in SUBS) or "none"
        return await _say(m, "Christmas Characters",
                          f"No Christmas sub-rarity found. Use /xchars <sub-rarity> or set XCHARS_SUBS in "
                          f"configaration.py. Sub-rarities: {names}")
    try:
        hit = await christmas_chars(subs)
    except Exception:
        log.exception("/xchars failed")
        return await _say(m, "Something went wrong", "Try again in a moment.")
    if not hit:
        return await _say(m, "Christmas Characters", f"No characters with {', '.join(subs)} yet.")
    md, html, page, pages = xchars_view(subs, hit, 1)
    for rich in ((True, False) if RICH else (False,)):
        for styled in (True, False):
            try:
                if rich:
                    kw = {"reply_to_message_id": m.message_id} if _CAN_REPLY else {}
                    await richmsg.send_rich(m.bot, m.chat.id, md, reply_markup=xchars_kb(idx, page, pages, styled),
                                            message_thread_id=_topic(m), **kw)
                else:
                    await m.reply(html, reply_markup=xchars_kb(idx, page, pages, styled))
                return
            except Exception as e:
                log.warning("/xchars send failed (rich=%s styled=%s): %s", rich, styled, e)


@admin_router.callback_query(F.data.startswith("xc:"))
async def xchars_cb(call: CallbackQuery):
    parts = (call.data or "").split(":")
    if len(parts) != 3 or not call.message:
        return await call.answer()
    if not await _is_admin(call.from_user.id):
        return await call.answer("Admins only.", show_alert=True)
    if parts[1] == "x":
        try:
            await call.message.delete()
        except Exception:
            pass
        return await call.answer()
    try:
        idx, page = int(parts[1]), int(parts[2])
        if idx >= len(SUBS):
            return await call.answer()
        subs = _xc_subs(idx)
        hit = await christmas_chars(subs) if subs else []
        md, html, page, pages = xchars_view(subs, hit, page)
    except Exception:
        log.exception("/xchars callback failed (%s)", call.data)
        return await call.answer("Something went wrong.", show_alert=True)
    chat_id, msg_id = call.message.chat.id, call.message.message_id
    for rich in ((True, False) if RICH else (False,)):
        for styled in (True, False):
            try:
                if rich:
                    await richmsg.edit_rich(call.bot, chat_id, msg_id, md,
                                            reply_markup=xchars_kb(idx, page, pages, styled))
                else:
                    await call.bot.edit_message_text(html, chat_id=chat_id, message_id=msg_id,
                                                     reply_markup=xchars_kb(idx, page, pages, styled))
                return await call.answer()
            except Exception as e:
                if "not modified" in str(e).lower():
                    return await call.answer()
                log.debug("/xchars edit failed (rich=%s styled=%s): %s", rich, styled, e)
    await call.answer()



# ───────────── /xstore config ─────────────
FROST = FROST_SYMBOL
NEX_NAME = NEX
NEX_RATE = int(getattr(cfg, "XSTORE_NEX_RATE", 3))
NEX_PACKS = tuple(int(x) for x in getattr(cfg, "XSTORE_NEX_PACKS", (50, 100, 200)))
PRICE_LEGENDARY = int(getattr(cfg, "XSTORE_LEGENDARY", 210))
PRICE_MYTHIC = int(getattr(cfg, "XSTORE_MYTHIC", 400))
LEGENDARY, MYTHIC = "Legendary", "Mythic"
BLANK = "\u2800"                      # Braille blank, keeps empty table cells valid
POOL_TTL = 30.0


@dataclass(frozen=True)
class Item:
    key: str
    kind: str            # "nex" or "card"
    cost: int            # Frost Coin
    label: str
    gain: int = 0        # Nex received (nex packs)
    rarity: str = ""     # card items


ITEMS: dict[str, Item] = {i.key: i for i in (
    *[Item(f"n{c}", "nex", c, f"{c * NEX_RATE:,} {NEX_NAME}", gain=c * NEX_RATE) for c in NEX_PACKS],
    Item("leg", "card", PRICE_LEGENDARY, "Random Legendary Christmas", rarity=LEGENDARY),
    Item("myt", "card", PRICE_MYTHIC, "Random Mythic Christmas", rarity=MYTHIC),
)}
_busy: set[int] = set()


def money(n: int) -> str:
    return f"{n:,} {FROST}"


# ───────────── the Christmas pool ─────────────
_pool: dict[str, list] = {}
_pool_at = -1e9


async def pools(force: bool = False) -> dict[str, list]:
    """{rarity: [Christmas characters]} for the card items, cached for POOL_TTL seconds."""
    global _pool, _pool_at
    if force or time.monotonic() - _pool_at > POOL_TTL:
        subs = christmas_subs()
        rows = await christmas_chars(subs) if subs else []
        _pool = {r: [c for c in rows if str(c["rarity"]).lower() == r.lower()] for r in (LEGENDARY, MYTHIC)}
        _pool_at = time.monotonic()
    return _pool


def in_stock(item: Item, pool: dict[str, list]) -> bool:
    return item.kind == "nex" or bool(pool.get(item.rarity))


# ───────────── buying ─────────────
async def buy(uid: int, key: str) -> tuple[str, dict]:
    """Exchange Frost Coin for an item. Returns (status, info); status: ok | poor | empty | closed | error."""
    item = ITEMS.get(key)
    if not item or not can_view():
        return "closed", {}
    card = None
    if item.kind == "card":
        pool = (await pools(force=True)).get(item.rarity) or []
        if not pool:
            return "empty", {}
        pick = secrets.SystemRandom().choice(pool)
        try:
            card = await db.get_character(pick["char_id"]) or pick       # the full row carries the picture
        except Exception:
            card = pick
    ok, bal = await frost_spend(uid, item.cost)
    if not ok:
        return "poor", {"balance": bal}
    try:
        if item.kind == "nex":
            async with db.nex_lock:
                await db.add_nex(uid, item.gain)
        else:
            await db.add_to_collection(uid, card["char_id"])
    except Exception:
        log.exception("xstore reward failed for %s (%s), refunding", uid, key)
        try:
            bal = await frost_add(uid, item.cost)
        except Exception:
            log.exception("xstore REFUND FAILED for %s: %s %s", uid, item.cost, FROST_NAME)
        return "error", {}
    return "ok", {"balance": bal, "card": card, "item": item}


# ───────────── views ─────────────
def main_view(balance: int, pool: dict[str, list]) -> tuple[str, str]:
    rows_md, rows_html = [], []
    for it in ITEMS.values():
        price = money(it.cost) if in_stock(it, pool) else "Sold out"
        rows_md.append(f"| {esc(it.label)} | {esc(price)} |")
        rows_html.append(f"{escape(it.label)} - <b>{escape(price)}</b>")
    foot = "Earn Frost Coin every day with /xquest"
    md = (f"## Frost Store\n\n{esc(FROST_NAME)}: **{balance:,}** {FROST}\n\n---\n\n| Item | Price |\n|---|---:|\n"
          + "\n".join(rows_md) + f"\n\n---\n\n###### {esc(foot)}")
    html = (f"<b>Frost Store</b>\n{escape(FROST_NAME)}: <b>{balance:,}</b> {FROST}\n<blockquote>"
            + "\n".join(rows_html) + f"</blockquote>\n{escape(foot)}")
    return md, html


def main_kb(uid: int, balance: int, pool: dict[str, list], styled: bool = True) -> InlineKeyboardMarkup:
    rows = []
    for it in ITEMS.values():
        if not in_stock(it, pool):
            continue
        can = balance >= it.cost
        rows.append([InlineKeyboardButton(text=f"{it.label} · {it.cost:,} {FROST}", callback_data=f"xs:{uid}:i:{it.key}",
                                          **({"style": "primary"} if styled and can else {}))])
    rows += app_row()
    rows.append([InlineKeyboardButton(text="Close", callback_data=f"xs:{uid}:x",
                                      **({"style": "danger"} if styled else {}))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_view(item: Item, balance: int) -> tuple[str, str]:
    what = f"**{esc(item.label)}**" if item.kind == "nex" else f"a **{esc(item.label)} character**"
    what_html = (f"<b>{escape(item.label)}</b>" if item.kind == "nex"
                 else f"a <b>{escape(item.label)} character</b>")
    lines = [("Price", money(item.cost)), (FROST_NAME, money(balance)), ("After", money(max(balance - item.cost, 0)))]
    md = (f"## Confirm exchange\n\nExchange **{esc(money(item.cost))}** for {what}?\n\n| {BLANK} | {BLANK} |\n|---|---|\n"
          + "\n".join(f"| {esc(k)} | {esc(v)} |" for k, v in lines))
    html = (f"<b>Confirm exchange</b>\nExchange <b>{escape(money(item.cost))}</b> for {what_html}?\n<blockquote>"
            + "\n".join(f"{escape(k)}: {escape(v)}" for k, v in lines) + "</blockquote>")
    return md, html


def confirm_kb(uid: int, key: str, styled: bool = True) -> InlineKeyboardMarkup:
    def b(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=data, **({"style": style} if styled and style else {}))

    return InlineKeyboardMarkup(inline_keyboard=[[b("Confirm", f"xs:{uid}:b:{key}", "success"),
                                                  b("Cancel", f"xs:{uid}:m", "danger")]])


def done_view(item: Item, balance: int) -> tuple[str, str]:
    got = f"**{esc(item.label)}**" if item.kind == "nex" else "your character, shown below"
    got_html = f"<b>{escape(item.label)}</b>" if item.kind == "nex" else "your character, shown below"
    md = f"## Exchanged\n\nYou received {got}.\n\n{esc(FROST_NAME)} left: **{balance:,}** {FROST}"
    html = f"<b>Exchanged</b>\nYou received {got_html}.\n{escape(FROST_NAME)} left: <b>{balance:,}</b> {FROST}"
    return md, html


def done_kb(uid: int, styled: bool = True) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Back to store", callback_data=f"xs:{uid}:m", **({"style": "primary"} if styled else {}))]])


def card_view(c) -> tuple[str, str]:
    """The reveal message for a character: name, rarity, ID, series."""
    import drop                                   # lazy: drop.py imports this module
    name = str(c["name"]) + (f" ({drop.sub_emoji(c['sub_rarity'])})" if c["sub_rarity"] else "")
    rar = f"{_emo(RARS, str(c['rarity']))} {c['rarity']}".strip()
    lines = [("Rarity", rar), ("ID", str(c["char_id"])), ("Series", str(c["anime"] or "")[:40])]
    md = (f"## Christmas Exchange\n\nYou got **{esc(name)}**\n\n| {BLANK} | {BLANK} |\n|---|---|\n"
          + "\n".join(f"| {esc(k)} | {esc(v)} |" for k, v in lines))
    html = (f"<b>Christmas Exchange</b>\nYou got <b>{escape(name)}</b>\n<blockquote>"
            + "\n".join(f"{escape(k)}: {escape(v)}" for k, v in lines) + "</blockquote>")
    return md, html


# ───────────── sending / editing ─────────────
async def _xs_edit(call: CallbackQuery, md: str, html: str, kb_factory) -> None:
    chat_id, msg_id = call.message.chat.id, call.message.message_id
    for rich in ((True, False) if RICH else (False,)):
        for styled in (True, False):
            try:
                if rich:
                    await richmsg.edit_rich(call.bot, chat_id, msg_id, md, reply_markup=kb_factory(styled))
                else:
                    await call.bot.edit_message_text(html, chat_id=chat_id, message_id=msg_id,
                                                     reply_markup=kb_factory(styled))
                return
            except Exception as e:
                if "not modified" in str(e).lower():
                    return
                log.debug("xstore edit failed (rich=%s styled=%s): %s", rich, styled, e)


async def _xs_main(call: CallbackQuery, uid: int) -> None:
    bal, pool = await frost_get(uid), await pools()
    md, html = main_view(bal, pool)
    await _xs_edit(call, md, html, lambda s: main_kb(uid, bal, pool, s))


async def _xs_card(call: CallbackQuery, c) -> None:
    """The picture message for a won character (a new message, so the store message stays plain text)."""
    import drop                                   # lazy: drop.py imports this module
    md, html = card_view(c)
    msg = call.message
    if RICH:
        try:
            await richmsg.send_rich(call.bot, msg.chat.id, md, media=drop.card_media(c), message_thread_id=_topic(msg))
            return
        except Exception as e:
            log.warning("xstore rich card failed: %s", e)
    try:
        await drop.reply_card(msg, c, html, lambda s: None)
    except Exception:
        await call.bot.send_message(msg.chat.id, html, message_thread_id=_topic(msg))


# ───────────── handlers ─────────────
@router.message(Command("xstore"))
async def xstore_cmd(m: Message):
    u = m.from_user
    if not u or u.is_bot:
        return
    await _ensure_mode()
    if not can_view():
        return await _say(m, "Frost Store", "The Christmas event is not running right now.")
    try:
        await db.upsert_user(u.id, u.username, u.first_name)
        bal, pool = await frost_get(u.id), await pools()
    except Exception:
        log.exception("/xstore failed")
        return await _say(m, "Something went wrong", "Try again in a moment.")
    md, html = main_view(bal, pool)
    for rich in ((True, False) if RICH else (False,)):
        for styled in (True, False):
            kb = main_kb(u.id, bal, pool, styled)
            try:
                if rich:
                    kw = {"reply_to_message_id": m.message_id} if _CAN_REPLY else {}
                    await richmsg.send_rich(m.bot, m.chat.id, md, reply_markup=kb, message_thread_id=_topic(m), **kw)
                else:
                    await m.reply(html, reply_markup=kb)
                return
            except Exception as e:
                log.warning("/xstore send failed (rich=%s styled=%s): %s", rich, styled, e)


@router.callback_query(F.data.startswith("xs:"))
async def xstore_cb(call: CallbackQuery):
    parts = (call.data or "").split(":")          # xs:<uid>:<action>[:<item>]
    if len(parts) < 3 or not call.message:
        return await call.answer()
    try:
        uid = int(parts[1])
    except ValueError:
        return await call.answer()
    if call.from_user.id != uid:
        return await call.answer("Only the person who used /xstore can press this.", show_alert=True)
    act, key = parts[2], (parts[3] if len(parts) > 3 else "")
    try:
        if act == "x":
            try:
                await call.message.delete()
            except Exception:
                pass
            return await call.answer()
        await _ensure_mode()
        if not can_view():
            return await call.answer("The Christmas event is not running right now.", show_alert=True)
        if act == "m":
            await _xs_main(call, uid)
            return await call.answer()
        item = ITEMS.get(key)
        if not item:
            return await call.answer()
        if act == "i":                                        # confirm screen
            bal, pool = await frost_get(uid), await pools()
            if not in_stock(item, pool):
                await call.answer("Sold out right now.", show_alert=True)
                return await _xs_main(call, uid)
            if bal < item.cost:
                return await call.answer(f"Not enough {FROST_NAME}. You have {bal:,} {FROST}, you need "
                                         f"{item.cost:,} {FROST}.", show_alert=True)
            md, html = confirm_view(item, bal)
            await _xs_edit(call, md, html, lambda s: confirm_kb(uid, key, s))
            return await call.answer()
        if act == "b":                                        # buy
            if uid in _busy:
                return await call.answer("One moment...")
            _busy.add(uid)
            try:
                status, info = await buy(uid, key)
            finally:
                _busy.discard(uid)
            if status == "ok":
                md, html = done_view(item, info["balance"])
                await _xs_edit(call, md, html, lambda s: done_kb(uid, s))
                if info.get("card") is not None:
                    await _xs_card(call, info["card"])
                return await call.answer("Exchanged")
            msg = {"poor": f"Not enough {FROST_NAME}. You have {info.get('balance', 0):,} {FROST}, you need "
                           f"{item.cost:,} {FROST}.",
                   "empty": "Sold out right now.",
                   "closed": "The Christmas event is not running right now.",
                   "error": f"Something went wrong. Your {FROST_NAME} was not spent."}.get(status, "Could not exchange.")
            await call.answer(msg, show_alert=True)
            return await _xs_main(call, uid)
        await call.answer()
    except Exception:
        log.exception("/xstore callback failed (%s)", call.data)
        await call.answer("Something went wrong.", show_alert=True)


# ───────────── mini app (webapi.py serves /api/xmas/*; the page is xmas.html) ─────────────
# These return plain data (or a status string). webapi.py turns a status into an HTTP error, so this module never
# imports webapi (webapi imports this module).
def web_shop_rows(pool: dict[str, list]) -> list[dict]:
    rows = []
    for it in ITEMS.values():
        if it.kind == "nex":
            rows.append({"key": it.key, "label": it.label, "desc": f"{NEX_NAME} pack", "cost": it.cost,
                         "icon": "coins", "stock": True})
        else:
            rows.append({"key": it.key, "label": f"Random {it.rarity}", "desc": f"A Christmas {it.rarity} character",
                         "cost": it.cost, "icon": "gem" if it.rarity == LEGENDARY else "crown",
                         "stock": in_stock(it, pool), "wide": True})
    return rows


async def web_state(uid: int) -> dict | None:
    """Everything the page needs in one call. None while the event is off (webapi answers 403)."""
    await _ensure_mode()
    if not can_view():
        return None
    await _flush_messages(uid)                                # count batched chat messages before showing progress
    async with _lock:
        st = await _state(uid)
        bal = await _bal_get(uid)
        quests = [{"key": k, "label": label(k, t), "prog": min(p, t), "target": t, "claimed": bool(c)}
                  for k, t, p, c, *_ in st["q"]]
    return {"frost": bal, "reward": QUEST_REWARD, "resetIn": seconds_to_reset(), "paused": _mode == "pause",
            "quests": quests, "shop": web_shop_rows(await pools())}


async def web_claim(uid: int) -> dict | None:
    """Pay every finished quest, same as the Claim button in /xquest. None while the event is off."""
    await _ensure_mode()
    if not can_view():
        return None
    n, gain, bal = await claim(uid)
    return {"frost": bal, "gain": gain, "claimed": n}


async def _dm_card(bot, uid: int, c) -> None:
    """The mini app cannot show the picture, so the won character is sent to the player's private chat. Best effort."""
    if bot is None:
        return
    import drop                                               # lazy: drop.py imports this module
    md, html = card_view(c)
    if RICH:
        try:
            await richmsg.send_rich(bot, uid, md, media=drop.card_media(c))
            return
        except Exception as e:
            log.warning("mini app card (rich) failed: %s", e)
    try:
        await bot.send_message(uid, html)
    except Exception as e:
        log.warning("mini app card failed: %s", e)


async def web_buy(uid: int, key: str, bot=None) -> tuple[str, dict]:
    """(status, data) with status ok | poor | empty | closed | busy | error | unknown."""
    await _ensure_mode()
    item = ITEMS.get(key)
    if not item:
        return "unknown", {}
    if not can_view():
        return "closed", {}
    if uid in _busy:
        return "busy", {}
    _busy.add(uid)
    try:
        status, info = await buy(uid, key)
    finally:
        _busy.discard(uid)
    if status != "ok":
        return status, info
    card = info.get("card")
    if item.kind == "nex":
        msg = f"You received {item.label}"
    else:
        name = str(card["name"]) if card is not None else item.label
        msg = f"You got {name}! It was sent to your chat with the bot."
        await _dm_card(bot, uid, card)
    return "ok", {"frost": info["balance"], "message": msg, "shop": web_shop_rows(await pools())}


@router.message(Command("xmas"))
async def xmas_cmd(m: Message):
    u = m.from_user
    if not u or u.is_bot:
        return
    await _ensure_mode()
    if not can_view():
        return await _say(m, "Christmas", "The Christmas event is not running right now.")
    if XMAS_LINK:                                             # Mini App direct link: same button in groups and DMs
        btn = InlineKeyboardButton(text="Open Christmas", url=XMAS_LINK)
    elif XMAS_URL and m.chat.type == ChatType.PRIVATE:        # old way: web_app buttons only work in private chats
        btn = InlineKeyboardButton(text="Open Christmas", web_app=WebAppInfo(url=XMAS_URL))
    else:
        return await _say(m, "Christmas", "The Christmas page is not set up yet. Try /xquest and /xstore for now.")
    kb_ = InlineKeyboardMarkup(inline_keyboard=[[btn]])
    try:
        await m.reply(f"<b>Christmas event</b>\nQuests and the {escape(FROST_NAME)} store, in one place.", reply_markup=kb_)
    except Exception:
        log.exception("/xmas failed")


def ctx(ev) -> dict:
    """Notification context for track(): works with a Message or a CallbackQuery. Empty dict if it cannot be built."""
    try:
        msg = getattr(ev, "message", None) or ev
        return {"bot": ev.bot, "chat_id": msg.chat.id,
                "thread": msg.message_thread_id if msg.is_topic_message else None}
    except Exception:
        return {}
