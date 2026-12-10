#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram video yuklovchi bot (bitta fayl).
aiogram 3 + yt-dlp + aiosqlite + ffmpeg

Birinchi ishga tushirishda token va admin ID'larni o'zi so'raydi
va config.json ga saqlaydi. Railway'da BOT_TOKEN va ADMIN_IDS
muhit o'zgaruvchilari berilsa, so'ramaydi.
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections import deque
from datetime import date, datetime
from urllib.parse import parse_qsl, quote

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from yt_dlp import YoutubeDL

# ----------------------------------------------------------------------
# Sozlamalar
# ----------------------------------------------------------------------
BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE, "config.json")
DATA_DIR = os.getenv("DATA_DIR", BASE)  # Railway'da Volume yo'li (masalan /data)
DB_FILE = os.path.join(DATA_DIR, "bot.db")
TMP_DIR = os.path.join(BASE, "tmp")
COOKIES = os.path.join(BASE, "cookies.txt")  # ixtiyoriy (Instagram uchun)

DEFAULT_ADMINS = [8035935862, 8492446131]
DEFAULT_CHANNELS = ["@u5zbek", "@maugli_servis"]

MAX_BYTES = 49 * 1024 * 1024        # Telegram bot limiti ~50 MB
MAX_DOWNLOAD = 300 * 1024 * 1024    # bundan kattasini yuklamaymiz
LIMIT_PER_MIN = 5                   # bitta foydalanuvchiga daqiqasiga
PARALLEL_DOWNLOADS = 3              # bir vaqtda nechta yuklash

URL_RE = re.compile(r"https?://\S+", re.I)
SUPPORTED = re.compile(
    r"(youtube\.com|youtu\.be|instagram\.com|tiktok\.com|facebook\.com|fb\.watch|fb\.com)",
    re.I,
)

VIDEO_FORMATS = [
    "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]/b",
    "bv*[height<=480]+ba/b[height<=480]/b",
    "bv*[height<=360]+ba/b[height<=360]/worst",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("videobot")

router = Router()
ADMINS: set[int] = set()
BOT_USERNAME = ""
BOT_ID = 0
BASE_ADMINS: set[int] = set()  # config'dagi asosiy adminlar
BOT_TOKEN = ""
BOT: Bot | None = None
WEBAPP_URL = ""  # Mini App manzili (https://...)

ACTIVE: set[int] = set()
HIST: dict[int, deque] = {}
URLS: dict[str, str] = {}
DL_SEM = asyncio.Semaphore(PARALLEL_DOWNLOADS)


# ----------------------------------------------------------------------
# Konfiguratsiya (token va admin ID'ni o'zi so'raydi)
# ----------------------------------------------------------------------
def parse_ids(text: str):
    parts = [p for p in re.split(r"[,\s]+", text.strip()) if p]
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return [int(p) for p in parts]


async def check_token(token: str):
    bot = None
    try:
        bot = Bot(token)
        me = await bot.get_me()
        return me.username
    except Exception:
        return None
    finally:
        if bot is not None:
            await bot.session.close()


def save_config(cfg: dict):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def get_config():
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    env_token = os.getenv("BOT_TOKEN")
    env_admins = os.getenv("ADMIN_IDS")

    token = env_token or cfg.get("token")
    admins = parse_ids(env_admins) if env_admins else cfg.get("admins")

    interactive = sys.stdin.isatty()
    changed = False

    if not token:
        if not interactive:
            print("BOT_TOKEN topilmadi. Muhit o'zgaruvchisini bering.")
            sys.exit(1)
        while True:
            t = input("Bot tokenini kiriting: ").strip()
            username = asyncio.run(check_token(t))
            if username:
                print(f"✅ Token to'g'ri: @{username}")
                token = t
                cfg["token"] = t
                changed = True
                break
            print("❌ Token noto'g'ri, qaytadan kiriting.")

    if not admins:
        if not interactive:
            admins = DEFAULT_ADMINS
        else:
            default = ",".join(str(i) for i in DEFAULT_ADMINS)
            while True:
                raw = input(
                    f"Admin ID'larni kiriting (vergul bilan) [{default}]: "
                ).strip() or default
                ids = parse_ids(raw)
                if ids:
                    admins = ids
                    cfg["admins"] = ids
                    changed = True
                    break
                print("❌ ID faqat raqam bo'lishi kerak.")

    if changed:
        save_config(cfg)
        print("💾 Sozlamalar config.json ga saqlandi.")
    return token, list(admins)


def forget_token():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.pop("token", None)
        save_config(cfg)
    except Exception:
        pass


# ----------------------------------------------------------------------
# Baza
# ----------------------------------------------------------------------
async def db_init():
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, joined TEXT)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS downloads("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, day TEXT)"
        )
        await db.execute("CREATE TABLE IF NOT EXISTS channels(username TEXT PRIMARY KEY)")
        await db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        await db.execute(
            "CREATE TABLE IF NOT EXISTS referrals("
            "invited_id INTEGER PRIMARY KEY, inviter_id INTEGER, "
            "created TEXT, confirmed INTEGER DEFAULT 0, confirmed_at TEXT)"
        )
        await db.execute("CREATE TABLE IF NOT EXISTS admins_extra(id INTEGER PRIMARY KEY)")
        cur = await db.execute("SELECT v FROM meta WHERE k='seeded'")
        if not await cur.fetchone():
            for ch in DEFAULT_CHANNELS:
                await db.execute("INSERT OR IGNORE INTO channels(username) VALUES(?)", (ch,))
            await db.execute("INSERT INTO meta(k, v) VALUES('seeded', '1')")
        await db.commit()


async def add_user(uid: int) -> bool:
    """Foydalanuvchi yangi bo'lsa True qaytaradi."""
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO users(id, joined) VALUES(?, ?)",
            (uid, date.today().isoformat()),
        )
        await db.commit()
        return cur.rowcount == 1


async def add_download(uid: int):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "INSERT INTO downloads(user_id, day) VALUES(?, ?)",
            (uid, date.today().isoformat()),
        )
        await db.commit()


async def get_channels() -> list[str]:
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT username FROM channels ORDER BY rowid")
        return [r[0] for r in await cur.fetchall()]


async def get_user_ids() -> list[int]:
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT id FROM users")
        return [r[0] for r in await cur.fetchall()]


# ----------------------------------------------------------------------
# Konkurs (referal)
# ----------------------------------------------------------------------
MEDALS = ["🥇", "🥈", "🥉"]


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


async def get_meta(key: str, default: str = "") -> str:
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT v FROM meta WHERE k=?", (key,))
        row = await cur.fetchone()
        return row[0] if row else default


async def set_meta(key: str, value: str):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)", (key, value))
        await db.commit()


async def get_extra_admins() -> list[int]:
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT id FROM admins_extra")
        return [r[0] for r in await cur.fetchall()]


async def register_referral(inviter: int, invited: int):
    """Taklif yozib qo'yiladi, lekin hali hisoblanmaydi (obuna bo'lgach hisoblanadi)."""
    if inviter == invited:
        return
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT 1 FROM users WHERE id=?", (inviter,))
        if not await cur.fetchone():
            return
        await db.execute(
            "INSERT OR IGNORE INTO referrals(invited_id, inviter_id, created) VALUES(?, ?, ?)",
            (invited, inviter, now_iso()),
        )
        await db.commit()


async def ref_count(uid: int) -> int:
    since = await get_meta("contest_since")
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM referrals "
            "WHERE inviter_id=? AND confirmed=1 AND confirmed_at>=?",
            (uid, since),
        )
        return (await cur.fetchone())[0]


async def leaderboard(limit: int = 10) -> list[tuple[int, int]]:
    since = await get_meta("contest_since")
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute(
            "SELECT inviter_id, COUNT(*) AS c FROM referrals "
            "WHERE confirmed=1 AND confirmed_at>=? "
            "GROUP BY inviter_id ORDER BY c DESC, MAX(confirmed_at) ASC LIMIT 100",
            (since,),
        )
        rows = await cur.fetchall()
    rows = [(u, c) for u, c in rows if u not in BASE_ADMINS]
    return rows[:limit]


async def confirm_referral(bot: Bot, invited: int):
    """Taklif qilingan odam kanallarga a'zo bo'lganda taklifni hisoblaydi."""
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute(
            "SELECT inviter_id FROM referrals WHERE invited_id=? AND confirmed=0",
            (invited,),
        )
        row = await cur.fetchone()
        if not row:
            return
        await db.execute(
            "UPDATE referrals SET confirmed=1, confirmed_at=? WHERE invited_id=?",
            (now_iso(), invited),
        )
        await db.commit()
    inviter = row[0]
    if await get_meta("contest_on") != "1":
        return
    total = await ref_count(inviter)
    try:
        await bot.send_message(
            inviter, f"🎉 Do'stingiz botga qo'shildi! Takliflaringiz: <b>{total}</b>"
        )
    except Exception:
        pass


def ref_link(uid: int) -> str:
    return f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"


def share_kb(uid: int) -> InlineKeyboardMarkup:
    text = "🎬 YouTube, Instagram, TikTok videolarini yuklab beruvchi bot!"
    url = f"https://t.me/share/url?url={quote(ref_link(uid), safe='')}&text={quote(text)}"
    rows = [[InlineKeyboardButton(text="📤 Do'stlarga yuborish", url=url)]]
    if WEBAPP_URL:
        rows.append(
            [InlineKeyboardButton(text="📱 Konkurs ilovasi", web_app=WebAppInfo(url=WEBAPP_URL))]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def user_label(bot: Bot, uid: int) -> str:
    try:
        ch = await bot.get_chat(uid)
        name = ch.first_name or ch.title or str(uid)
    except Exception:
        name = str(uid)
    return html.escape(name)


async def board_text(bot: Bot, rows: list[tuple[int, int]], with_ids: bool = False) -> str:
    names = await asyncio.gather(*(user_label(bot, u) for u, _ in rows))
    lines = []
    for i, ((u, c), name) in enumerate(zip(rows, names)):
        mark = MEDALS[i] if i < 3 else f"{i + 1}."
        extra = f" (<code>{u}</code>)" if with_ids else ""
        lines.append(f"{mark} {name}{extra} — <b>{c}</b>")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Yordamchi funksiyalar
# ----------------------------------------------------------------------
def is_admin(uid: int) -> bool:
    return uid in ADMINS


def norm_channel(s: str):
    s = s.strip()
    s = re.sub(r"^https?://t\.me/", "", s, flags=re.I)
    s = s.lstrip("@").split("/")[0].split("?")[0]
    return "@" + s if s else None


async def not_subscribed(bot: Bot, uid: int) -> list[str]:
    missing = []
    for ch in await get_channels():
        try:
            m = await bot.get_chat_member(ch, uid)
            if m.status in ("left", "kicked"):
                missing.append(ch)
        except Exception as e:
            # Bot kanalda admin emas bo'lsa tekshirib bo'lmaydi, o'tkazib yuboramiz
            log.warning("Obuna tekshirib bo'lmadi (%s): %s", ch, e)
    return missing


def sub_kb(channels: list[str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"📢 {c}", url=f"https://t.me/{c.lstrip('@')}")]
        for c in channels
    ]
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def audio_kb(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎵 Faqat audio (MP3)", callback_data=f"a:{key}")]
        ]
    )


SUB_TEXT = "🔒 Botdan foydalanish uchun quyidagi kanallarga a'zo bo'ling, so'ng «Tekshirish» tugmasini bosing:"


def flood_check(uid: int):
    if is_admin(uid):
        return None
    if uid in ACTIVE:
        return "⏳ Avvalgi yuklashingiz hali tugamadi, biroz kuting."
    now = time.time()
    dq = HIST.setdefault(uid, deque())
    while dq and now - dq[0] > 60:
        dq.popleft()
    if len(dq) >= LIMIT_PER_MIN:
        return f"🚫 Juda tez. Daqiqasiga {LIMIT_PER_MIN} tagacha yuklash mumkin, biroz kuting."
    dq.append(now)
    return None


def friendly_error(e: Exception) -> str:
    s = str(e).lower()
    if any(k in s for k in ("private", "login", "sign in", "cookies", "age-restricted", "confirm your age")):
        return "🔒 Bu kontent yopiq akkauntda yoki kirish talab qiladi. Yuklab bo'lmadi."
    if any(k in s for k in ("unsupported url", "not a valid url", "invalid url")):
        return "❌ Noto'g'ri havola. Havolani tekshirib, qaytadan yuboring."
    if any(k in s for k in ("not found", "404", "unavailable", "removed", "deleted", "no video")):
        return "🔍 Video topilmadi yoki o'chirilgan."
    if "too large" in s or isinstance(e, TooBig):
        return "📦 Video juda katta (50 MB dan oshdi). Qisqaroq video yuboring."
    return "⚠️ Yuklab bo'lmadi. Keyinroq qayta urinib ko'ring yoki boshqa havola yuboring."


class TooBig(Exception):
    pass


# ----------------------------------------------------------------------
# Yuklash (yt-dlp)
# ----------------------------------------------------------------------
def _pick_file(workdir: str):
    files = [
        os.path.join(workdir, f)
        for f in os.listdir(workdir)
        if not f.endswith((".part", ".ytdl", ".temp"))
    ]
    return max(files, key=os.path.getsize) if files else None


def _wipe(workdir: str):
    for f in os.listdir(workdir):
        try:
            os.remove(os.path.join(workdir, f))
        except OSError:
            pass


def _download(url: str, audio: bool, workdir: str):
    base = {
        "outtmpl": os.path.join(workdir, "media.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "max_filesize": MAX_DOWNLOAD,
    }
    if os.path.exists(COOKIES):
        base["cookiefile"] = COOKIES

    if audio:
        attempts = [
            {
                **base,
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "128",
                    }
                ],
            }
        ]
    else:
        attempts = [
            {**base, "format": f, "merge_output_format": "mp4"} for f in VIDEO_FORMATS
        ]

    title = "video"
    for opts in attempts:
        _wipe(workdir)
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        if info:
            title = info.get("title") or title
        path = _pick_file(workdir)
        if path and os.path.getsize(path) <= MAX_BYTES:
            return path, title
    raise TooBig("too large")


async def process(bot: Bot, chat_id: int, uid: int, url: str, audio: bool):
    ACTIVE.add(uid)
    status = await bot.send_message(chat_id, "⏳ Yuklanmoqda...")
    os.makedirs(TMP_DIR, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="dl_", dir=TMP_DIR)
    try:
        async with DL_SEM:
            path, title = await asyncio.to_thread(_download, url, audio, workdir)
        try:
            await status.edit_text("📤 Yuborilmoqda...")
        except Exception:
            pass

        caption = f"{'🎵' if audio else '🎬'} {html.escape(title[:200])}\n\n@{BOT_USERNAME}"
        if audio:
            await bot.send_audio(chat_id, FSInputFile(path), caption=caption)
        else:
            key = uuid.uuid4().hex[:10]
            URLS[key] = url
            while len(URLS) > 2000:
                URLS.pop(next(iter(URLS)))
            await bot.send_video(
                chat_id,
                FSInputFile(path),
                caption=caption,
                supports_streaming=True,
                reply_markup=audio_kb(key),
            )
        await add_download(uid)
        try:
            await status.delete()
        except Exception:
            pass
    except Exception as e:
        log.warning("Yuklashda xato (%s): %s", url, e)
        try:
            await status.edit_text(friendly_error(e))
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)  # fayllar darhol o'chadi
        ACTIVE.discard(uid)


# ----------------------------------------------------------------------
# Foydalanuvchi buyruqlari
# ----------------------------------------------------------------------
@router.message(Command("start"))
async def cmd_start(m: Message, command: CommandObject):
    uid = m.from_user.id
    is_new = await add_user(uid)
    arg = command.args or ""
    if is_new and arg.startswith("ref_") and arg[4:].isdigit():
        if await get_meta("contest_on") == "1":
            await register_referral(int(arg[4:]), uid)
    if not is_admin(uid):
        missing = await not_subscribed(m.bot, uid)
        if missing:
            await m.answer(SUB_TEXT, reply_markup=sub_kb(missing))
            return
    await confirm_referral(m.bot, uid)
    text = (
        "👋 Salom! Men video yuklovchi botman.\n\n"
        "YouTube, Instagram, TikTok yoki Facebook havolasini yuboring, "
        "men videoni yuklab beraman. Video tagidagi tugma orqali faqat audio (MP3) ham olishingiz mumkin.\n\n"
        "ℹ️ Faqat o'zingizga ruxsat berilgan kontentni yuklang."
    )
    if await get_meta("contest_on") == "1":
        text += "\n\n🏆 Konkurs davom etmoqda! Do'stlarni taklif qiling va admin bo'ling: /konkurs"
    await m.answer(text)


@router.callback_query(F.data == "check")
async def cb_check(c: CallbackQuery):
    missing = await not_subscribed(c.bot, c.from_user.id)
    if missing:
        await c.answer("❌ Hali hamma kanalga a'zo bo'lmadingiz.", show_alert=True)
        return
    await c.answer()
    await confirm_referral(c.bot, c.from_user.id)
    try:
        await c.message.edit_text("✅ Rahmat! Endi video havolasini yuboring.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("a:"))
async def cb_audio(c: CallbackQuery):
    uid = c.from_user.id
    url = URLS.get(c.data[2:])
    if not url:
        await c.answer("Havola eskirgan, uni qaytadan yuboring.", show_alert=True)
        return
    if not is_admin(uid):
        missing = await not_subscribed(c.bot, uid)
        if missing:
            await c.message.answer(SUB_TEXT, reply_markup=sub_kb(missing))
            await c.answer()
            return
    msg = flood_check(uid)
    if msg:
        await c.answer(msg, show_alert=True)
        return
    await c.answer()
    await process(c.bot, c.message.chat.id, uid, url, True)


@router.message(Command("konkurs"))
async def cmd_konkurs(m: Message):
    uid = m.from_user.id
    await add_user(uid)
    if await get_meta("contest_on") != "1":
        await m.answer("🏆 Hozircha faol konkurs yo'q. Yangiliklarni kuting!")
        return
    total = await ref_count(uid)
    rows = await leaderboard(10)
    board = (
        await board_text(m.bot, rows)
        if rows
        else "Hali hech kim do'st taklif qilmagan. Birinchi bo'ling!"
    )
    await m.answer(
        "🏆 <b>KONKURS</b>\n\n"
        "Do'stlaringizni botga taklif qiling. Eng ko'p do'st taklif qilgan "
        "<b>3 kishi</b> botda <b>admin</b> bo'ladi!\n\n"
        f"🔗 Sizning havolangiz:\n<code>{ref_link(uid)}</code>\n\n"
        f"👥 Sizning takliflaringiz: <b>{total}</b>\n"
        "<i>Do'st botga kirib, kanallarga a'zo bo'lgandan keyin hisoblanadi. "
        "Faqat botga birinchi marta kirgan odam hisobga olinadi.</i>\n\n"
        f"📊 <b>Top 10</b>\n{board}",
        reply_markup=share_kb(uid),
    )


# ----------------------------------------------------------------------
# Admin buyruqlari
# ----------------------------------------------------------------------
@router.message(Command("stats"))
async def cmd_stats(m: Message):
    if not is_admin(m.from_user.id):
        return
    async with aiosqlite.connect(DB_FILE) as db:
        users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        today = (
            await (
                await db.execute(
                    "SELECT COUNT(*) FROM downloads WHERE day=?",
                    (date.today().isoformat(),),
                )
            ).fetchone()
        )[0]
        total = (await (await db.execute("SELECT COUNT(*) FROM downloads")).fetchone())[0]
    chans = await get_channels()
    await m.answer(
        "📊 <b>Statistika</b>\n\n"
        f"👥 Foydalanuvchilar: {users}\n"
        f"⬇️ Bugungi yuklashlar: {today}\n"
        f"📦 Jami yuklashlar: {total}\n"
        f"📢 Majburiy kanallar: {', '.join(chans) if chans else 'yo`q'}"
    )


@router.message(Command("broadcast"))
async def cmd_broadcast(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    reply = m.reply_to_message
    text = command.args
    if not text and not reply:
        await m.answer(
            "Ishlatish:\n/broadcast matn\nyoki biror xabarga javob qilib /broadcast yozing."
        )
        return
    ids = await get_user_ids()
    await m.answer(f"📨 {len(ids)} ta foydalanuvchiga yuborilmoqda...")
    ok = fail = 0
    for uid in ids:
        try:
            if reply:
                await m.bot.copy_message(uid, m.chat.id, reply.message_id)
            else:
                await m.bot.send_message(uid, text, parse_mode=None)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"✅ Yuborildi: {ok}\n❌ Yuborilmadi: {fail}")


@router.message(Command("channels"))
async def cmd_channels(m: Message):
    if not is_admin(m.from_user.id):
        return
    chans = await get_channels()
    await m.answer("📢 Majburiy kanallar:\n" + ("\n".join(chans) if chans else "Ro'yxat bo'sh."))


@router.message(Command("addchannel"))
async def cmd_addchannel(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    ch = norm_channel(command.args or "")
    if not ch:
        await m.answer("Ishlatish: /addchannel @kanal_nomi")
        return
    try:
        await m.bot.get_chat(ch)
    except Exception:
        await m.answer("❌ Kanal topilmadi. Nomini tekshiring.")
        return
    warn = ""
    try:
        me = await m.bot.get_chat_member(ch, BOT_ID)
        if me.status not in ("administrator", "creator"):
            warn = "\n⚠️ Bot bu kanalda admin emas, obunani tekshira olmaydi."
    except Exception:
        warn = "\n⚠️ Bot bu kanalda admin emas, obunani tekshira olmaydi."
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT OR IGNORE INTO channels(username) VALUES(?)", (ch,))
        await db.commit()
    await m.answer(f"✅ {ch} qo'shildi.{warn}")


@router.message(Command("delchannel"))
async def cmd_delchannel(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    ch = norm_channel(command.args or "")
    if not ch:
        await m.answer("Ishlatish: /delchannel @kanal_nomi")
        return
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("DELETE FROM channels WHERE lower(username)=lower(?)", (ch,))
        await db.commit()
    await m.answer(f"🗑 {ch} o'chirildi." if cur.rowcount else "❌ Bunday kanal ro'yxatda yo'q.")


@router.message(Command("konkurs_start"))
async def cmd_konkurs_start(m: Message):
    if not is_admin(m.from_user.id):
        return
    if await get_meta("contest_on") == "1":
        await m.answer("Konkurs allaqachon ketyapti. Yakunlash uchun /konkurs_end.")
        return
    await set_meta("contest_on", "1")
    await set_meta("contest_since", now_iso())
    await m.answer(
        "🏆 Konkurs boshlandi! Hisob hozirdan noldan boshlanadi.\n\n"
        "Foydalanuvchilarga /broadcast orqali e'lon qiling va ularga /konkurs "
        "yozishni ayting."
    )


@router.message(Command("konkurs_end"))
async def cmd_konkurs_end(m: Message):
    if not is_admin(m.from_user.id):
        return
    await set_meta("contest_on", "0")
    rows = await leaderboard(3)
    if not rows:
        await m.answer("🏁 Konkurs tugadi. Hech kim do'st taklif qilmagan.")
        return
    board = await board_text(m.bot, rows, with_ids=True)
    ids = ",".join(str(u) for u, _ in rows)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👑 G'oliblarga adminlik berish", callback_data=f"grant:{ids}")]
        ]
    )
    await m.answer(
        f"🏁 Konkurs tugadi!\n\n<b>G'oliblar:</b>\n{board}\n\n"
        "Soxta akkauntlar bo'lsa, /konkurs_top bilan tekshiring va "
        "/konkurs_del ID bilan chetlating, so'ng /konkurs_end ni qayta yuboring.",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("grant:"))
async def cb_grant(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Faqat adminlar uchun.", show_alert=True)
        return
    ids = [int(x) for x in c.data[6:].split(",") if x.isdigit()]
    async with aiosqlite.connect(DB_FILE) as db:
        for i in ids:
            await db.execute("INSERT OR IGNORE INTO admins_extra(id) VALUES(?)", (i,))
        await db.commit()
    ADMINS.update(ids)
    for i in ids:
        try:
            await c.bot.send_message(
                i,
                "🎉 Tabriklaymiz! Siz konkurs g'olibi bo'ldingiz va botda admin bo'ldingiz.\n\n"
                "Buyruqlar: /stats, /broadcast, /channels",
            )
        except Exception:
            pass
    await c.answer("✅ Adminlik berildi.", show_alert=True)
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@router.message(Command("konkurs_top"))
async def cmd_konkurs_top(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = await leaderboard(20)
    if not rows:
        await m.answer("Hali hech kim do'st taklif qilmagan.")
        return
    await m.answer("📊 <b>Top 20</b>\n" + await board_text(m.bot, rows, with_ids=True))


@router.message(Command("konkurs_del"))
async def cmd_konkurs_del(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await m.answer("Ishlatish: /konkurs_del FOYDALANUVCHI_ID")
        return
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("DELETE FROM referrals WHERE inviter_id=?", (int(arg),))
        await db.commit()
    await m.answer(f"🗑 {cur.rowcount} ta taklif o'chirildi.")


@router.message(Command("deladmin"))
async def cmd_deladmin(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await m.answer("Ishlatish: /deladmin FOYDALANUVCHI_ID")
        return
    uid = int(arg)
    if uid in BASE_ADMINS:
        await m.answer("❌ Bu asosiy admin, uni o'chirib bo'lmaydi.")
        return
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("DELETE FROM admins_extra WHERE id=?", (uid,))
        await db.commit()
    ADMINS.discard(uid)
    await m.answer("✅ Adminlik olib tashlandi." if cur.rowcount else "❌ Bunday qo'shimcha admin yo'q.")


# ----------------------------------------------------------------------
# Havola kelganda
# ----------------------------------------------------------------------
@router.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    uid = m.from_user.id
    await add_user(uid)

    if not is_admin(uid):
        missing = await not_subscribed(m.bot, uid)
        if missing:
            await m.answer(SUB_TEXT, reply_markup=sub_kb(missing))
            return
    await confirm_referral(m.bot, uid)

    found = URL_RE.search(m.text)
    if not found:
        await m.answer("🔗 Iltimos, video havolasini yuboring.")
        return
    url = found.group(0)
    if not SUPPORTED.search(url):
        await m.answer("❌ Bu havola qo'llab-quvvatlanmaydi. YouTube, Instagram, TikTok yoki Facebook havolasini yuboring.")
        return

    msg = flood_check(uid)
    if msg:
        await m.answer(msg)
        return

    await process(m.bot, m.chat.id, uid, url, False)


# ----------------------------------------------------------------------
# Mini App (veb-ilova): sahifa + API
# ----------------------------------------------------------------------
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="uz">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<title>Konkurs</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root {
  --bg: var(--tg-theme-bg-color, #ffffff);
  --text: var(--tg-theme-text-color, #14141a);
  --hint: var(--tg-theme-hint-color, #7d7d88);
  --card: var(--tg-theme-secondary-bg-color, #f2f2f7);
  --btn: var(--tg-theme-button-color, #4f46e5);
  --btn-text: var(--tg-theme-button-text-color, #ffffff);
  --line: rgba(127, 127, 140, 0.22);
}
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text);
  font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
body { padding: 14px 14px calc(24px + env(safe-area-inset-bottom, 0px)); max-width: 520px; margin: 0 auto; }
.hero { border-radius: 22px; padding: 22px 20px; color: #fff; text-align: center;
  background: linear-gradient(135deg, #8b5cf6 0%, #2563eb 100%); }
.hero .cup { font-size: 44px; line-height: 1; }
.hero h1 { margin: 8px 0 4px; font-size: 22px; letter-spacing: 0.5px; }
.hero p { margin: 0; font-size: 14.5px; line-height: 1.45; opacity: 0.95; }
.stats { display: flex; gap: 10px; margin-top: 12px; }
.stat { flex: 1; background: var(--card); border-radius: 18px; padding: 14px 10px; text-align: center; }
.stat .num { font-size: 34px; font-weight: 800; line-height: 1.1; }
.stat .lbl { font-size: 12.5px; color: var(--hint); margin-top: 4px; }
.box { background: var(--card); border-radius: 18px; padding: 14px; margin-top: 12px; }
.box h2 { margin: 0 0 10px; font-size: 15px; }
.link { display: block; word-break: break-all; font-size: 13.5px; padding: 10px 12px; border-radius: 12px;
  background: var(--bg); border: 1px dashed var(--line); user-select: all; -webkit-user-select: all; }
.row { display: flex; gap: 8px; margin-top: 10px; }
button { font: inherit; border: 0; border-radius: 12px; padding: 12px 10px; cursor: pointer; flex: 1;
  font-weight: 600; font-size: 14.5px; }
button:active { transform: scale(0.98); }
.primary { background: var(--btn); color: var(--btn-text); }
.ghost { background: var(--bg); color: var(--text); border: 1px solid var(--line); }
.note { font-size: 12.5px; color: var(--hint); margin: 10px 2px 0; line-height: 1.45; }
.list { list-style: none; margin: 0; padding: 0; }
.list li { display: flex; align-items: center; gap: 10px; padding: 11px 6px; border-top: 1px solid var(--line); }
.list li:first-child { border-top: 0; }
.list .pos { width: 30px; text-align: center; font-size: 20px; font-weight: 700; color: var(--hint); }
.list .name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 15px; }
.list .cnt { font-weight: 800; font-size: 16px; }
.list li.me { background: rgba(79, 70, 229, 0.12); border-radius: 12px; border-top-color: transparent; }
.empty, .state { text-align: center; color: var(--hint); padding: 26px 10px; font-size: 14.5px; line-height: 1.5; }
.state .big { font-size: 40px; margin-bottom: 6px; }
.hidden { display: none !important; }
.chip { display: inline-block; margin-top: 8px; padding: 4px 12px; border-radius: 999px;
  background: rgba(255, 255, 255, 0.22); font-size: 13px; font-weight: 600; }
.toast { position: fixed; left: 50%; bottom: calc(26px + env(safe-area-inset-bottom, 0px)); transform: translateX(-50%);
  background: rgba(20, 20, 26, 0.92); color: #fff; padding: 10px 16px; border-radius: 12px; font-size: 14px;
  opacity: 0; pointer-events: none; transition: opacity 0.2s; }
.toast.show { opacity: 1; }
.refresh { display: block; margin: 14px auto 0; background: none; color: var(--hint); font-size: 13.5px; flex: none; }
</style>
</head>
<body>
<div id="loading" class="state"><div class="big">⏳</div>Yuklanmoqda...</div>
<div id="error" class="state hidden"><div class="big">⚠️</div><span id="errtext">Xatolik yuz berdi.</span></div>
<div id="off" class="state hidden"><div class="big">🏆</div>Hozircha faol konkurs yo'q.<br>Yangiliklarni kuting!</div>

<div id="app" class="hidden">
  <div class="hero">
    <div class="cup">🏆</div>
    <h1>KONKURS</h1>
    <p>Do'stlaringizni taklif qiling. Eng ko'p do'st taklif qilgan <b>3 kishi</b> botda <b>admin</b> bo'ladi!</p>
    <span class="chip" id="rankchip"></span>
  </div>

  <div class="stats">
    <div class="stat"><div class="num" id="count">0</div><div class="lbl">Sizning takliflaringiz</div></div>
    <div class="stat"><div class="num" id="rank">-</div><div class="lbl">Sizning o'rningiz</div></div>
  </div>

  <div class="box">
    <h2>🔗 Sizning havolangiz</h2>
    <span class="link" id="link"></span>
    <div class="row">
      <button class="ghost" id="copy">📋 Nusxa olish</button>
      <button class="primary" id="share">📤 Yuborish</button>
    </div>
    <p class="note">Do'st botga birinchi marta kirib, kanallarga a'zo bo'lgandan keyin hisoblanadi.</p>
  </div>

  <div class="box">
    <h2>📊 Top 10</h2>
    <ul class="list" id="board"></ul>
    <div class="empty hidden" id="boardempty">Hali hech kim do'st taklif qilmagan.<br>Birinchi bo'ling!</div>
  </div>

  <button class="refresh" id="refresh">↻ Yangilash</button>
</div>

<div class="toast" id="toast"></div>

<script>
(function () {
  var tg = window.Telegram && window.Telegram.WebApp;
  if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }
  var $ = function (id) { return document.getElementById(id); };
  var current = null;

  function show(which) {
    ["loading", "error", "off", "app"].forEach(function (id) {
      $(id).classList.toggle("hidden", id !== which);
    });
  }
  function fail(text) { $("errtext").textContent = text; show("error"); }
  function toast(text) {
    var t = $("toast"); t.textContent = text; t.classList.add("show");
    setTimeout(function () { t.classList.remove("show"); }, 1600);
  }
  function haptic(kind) {
    try { tg.HapticFeedback.notificationOccurred(kind); } catch (e) {}
  }

  function render(d) {
    current = d;
    if (!d.contest_on) { show("off"); return; }
    $("count").textContent = d.count;
    $("rank").textContent = d.rank ? "#" + d.rank : "-";
    $("rankchip").textContent = d.rank ? "Siz hozir " + d.rank + "-o'rindasiz" : "Birinchi taklifni yuboring!";
    $("link").textContent = d.link;
    var ul = $("board"); ul.innerHTML = "";
    var medals = ["🥇", "🥈", "🥉"];
    d.top.forEach(function (row, i) {
      var li = document.createElement("li");
      if (row.me) li.className = "me";
      var pos = document.createElement("span"); pos.className = "pos";
      pos.textContent = i < 3 ? medals[i] : String(i + 1);
      var name = document.createElement("span"); name.className = "name";
      name.textContent = row.me ? row.name + " (siz)" : row.name;
      var cnt = document.createElement("span"); cnt.className = "cnt";
      cnt.textContent = row.count;
      li.appendChild(pos); li.appendChild(name); li.appendChild(cnt);
      ul.appendChild(li);
    });
    $("boardempty").classList.toggle("hidden", d.top.length > 0);
    show("app");
  }

  function load(silent) {
    if (!tg || !tg.initData) {
      fail("Bu ilovani Telegram ichida, bot orqali oching.");
      return;
    }
    if (!silent) show("loading");
    fetch("/api/me", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ initData: tg.initData })
    }).then(function (r) {
      if (!r.ok) throw new Error("http " + r.status);
      return r.json();
    }).then(render).catch(function () {
      if (!silent || !current) fail("Ma'lumotni olib bo'lmadi. Keyinroq qayta urinib ko'ring.");
    });
  }

  $("copy").addEventListener("click", function () {
    if (!current) return;
    var done = function () { haptic("success"); toast("Havola nusxalandi ✅"); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(current.link).then(done, function () { fallbackCopy(done); });
    } else { fallbackCopy(done); }
  });
  function fallbackCopy(done) {
    var ta = document.createElement("textarea");
    ta.value = current.link; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); } catch (e) { toast("Havolani qo'lda belgilab nusxalang"); }
    document.body.removeChild(ta);
  }
  $("share").addEventListener("click", function () {
    if (!current) return;
    var text = "🎬 YouTube, Instagram, TikTok videolarini yuklab beruvchi bot!";
    var url = "https://t.me/share/url?url=" + encodeURIComponent(current.link) + "&text=" + encodeURIComponent(text);
    if (tg && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, "_blank");
  });
  $("refresh").addEventListener("click", function () { load(true); toast("Yangilandi"); });

  load(false);
  setInterval(function () { if (!document.hidden) load(true); }, 30000);
})();
</script>
</body>
</html>
"""

NAME_CACHE: dict[int, tuple[float, str]] = {}


def verify_init_data(init_data: str, token: str, max_age: int = 86400):
    """Telegram initData imzosini tekshiradi. To'g'ri bo'lsa user (dict), aks holda None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = pairs.pop("hash", None)
    if not received or not token:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(pairs["user"])
        return user if isinstance(user, dict) and "id" in user else None
    except Exception:
        return None


async def cached_name(uid: int) -> str:
    hit = NAME_CACHE.get(uid)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        ch = await BOT.get_chat(uid)
        name = ch.first_name or ch.title or "Foydalanuvchi"
    except Exception:
        name = "Foydalanuvchi"
    NAME_CACHE[uid] = (time.time(), name)
    return name


async def me_payload(uid: int) -> dict:
    on = await get_meta("contest_on") == "1"
    rows = await leaderboard(100)
    top = rows[:10]
    names = await asyncio.gather(*(cached_name(u) for u, _ in top))
    return {
        "contest_on": on,
        "link": ref_link(uid),
        "count": await ref_count(uid),
        "rank": next((i + 1 for i, (u, _) in enumerate(rows) if u == uid), None),
        "top": [
            {"name": n, "count": c, "me": u == uid} for (u, c), n in zip(top, names)
        ],
    }


async def web_index(request):
    return web.Response(
        text=INDEX_HTML, content_type="text/html", headers={"Cache-Control": "no-store"}
    )


async def web_health(request):
    return web.Response(text="ok")


async def web_me(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    user = verify_init_data(str(data.get("initData", "")), BOT_TOKEN)
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(user["id"])
    await add_user(uid)
    return web.json_response(await me_payload(uid), headers={"Cache-Control": "no-store"})


async def start_web() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", web_index)
    app.router.add_get("/health", web_health)
    app.router.add_post("/api/me", web_me)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner


def load_webapp_url() -> str:
    url = os.getenv("WEBAPP_URL", "")
    if not url:
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                url = json.load(f).get("webapp_url", "")
        except Exception:
            url = ""
    return url.strip().rstrip("/")


# ----------------------------------------------------------------------
# Ishga tushirish
# ----------------------------------------------------------------------
async def main(token: str, admins: list[int]):
    global BOT_USERNAME, BOT_ID, BOT_TOKEN, BOT, WEBAPP_URL
    ADMINS.update(admins)
    BASE_ADMINS.update(admins)

    session = AiohttpSession(timeout=300)
    bot = Bot(token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        me = await bot.get_me()
    except TelegramUnauthorizedError:
        forget_token()
        print("❌ Token yaroqsiz. Dasturni qayta ishga tushiring va yangi token kiriting.")
        await bot.session.close()
        return
    BOT_USERNAME, BOT_ID = me.username, me.id
    BOT_TOKEN, BOT = token, bot

    os.makedirs(DATA_DIR, exist_ok=True)
    await db_init()
    ADMINS.update(await get_extra_admins())
    os.makedirs(TMP_DIR, exist_ok=True)
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    os.makedirs(TMP_DIR, exist_ok=True)

    dp = Dispatcher()
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    print(f"🚀 Bot ishga tushdi: @{BOT_USERNAME}")
    print(f"👑 Adminlar: {', '.join(str(a) for a in admins)}")

    runner = None
    WEBAPP_URL = load_webapp_url()
    if WEBAPP_URL:
        if not WEBAPP_URL.startswith("https://"):
            print("⚠️ WEBAPP_URL https:// bilan boshlanishi kerak. Mini App o'chirildi.")
            WEBAPP_URL = ""
        else:
            runner = await start_web()
            try:
                await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(text="🏆 Konkurs", web_app=WebAppInfo(url=WEBAPP_URL))
                )
                print(f"📱 Mini App: {WEBAPP_URL}")
            except Exception as e:
                log.warning("Menyu tugmasini o'rnatib bo'lmadi: %s", e)
    try:
        await dp.start_polling(bot)
    finally:
        if runner:
            await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    tok, adm = get_config()
    try:
        asyncio.run(main(tok, adm))
    except KeyboardInterrupt:
        print("\nBot to'xtatildi.")
