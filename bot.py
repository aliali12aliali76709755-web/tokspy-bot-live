"""Professional Arabic TikTok Info Telegram Bot.

Features: full public profile card, HD avatar, account level, engagement rate,
account comparison, favorites, growth tracking, live monitoring & alerts
(new video / deleted videos / name change / follower spikes), no-watermark
video download, and a Telegram Stars VIP subscription + admin tools.
"""
import sys
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
import dns_accelerator
import os
import time
import re
import gc
import logging
import asyncio
import difflib
import httpx
import hmac
import secrets
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    LabeledPrice,
    InputMediaPhoto,
    BotCommand,
    MenuButtonCommands,
    BotCommandScopeDefault,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeChat,
)
from telegram.constants import ParseMode
from telegram.request import HTTPXRequest
from telegram.error import RetryAfter, TimedOut, NetworkError, Conflict
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ChatJoinRequestHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

import tiktok_service as tk
import formatting as F
import reports as R
import i18n
from group_guard import is_private_chat, is_private_target_chat_id, install_group_mute_guard

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
_raw_admins = os.environ.get("ADMIN_ID", "7933086359,8625825633,6641619062,8871412834")
ADMIN_IDS: set[int] = {7933086359, 8625825633, 6641619062, 8871412834}
for _a in str(_raw_admins).replace(";", ",").split(","):
    _a = _a.strip()
    if _a.isdigit():
        ADMIN_IDS.add(int(_a))
ADMIN_ID = 7933086359
SUPPORT_ID = ADMIN_ID
SUPPORT_URL = f"tg://user?id={ADMIN_ID}"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
DEVELOPER = ""
ADMIN_SESSIONS: set[int] = set(ADMIN_IDS)
PRICE_MONTH = int(os.environ.get("VIP_PRICE_MONTH", "250"))
PRICE_LIFE = int(os.environ.get("VIP_PRICE_LIFETIME", "1500"))
INTERVAL = int(os.environ.get("MONITOR_INTERVAL_MIN", "30"))
FREE_LIMIT = int(os.environ.get("FREE_DAILY_LIMIT", "15"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
log = logging.getLogger("tiktokbot")

import certifi
client = None
db = None

def init_db(force: bool = False, custom_db_name: str = None):
    global client, db
    if client is None or force:
        try:
            if client:
                client.close()
        except Exception:
            pass
        client = AsyncIOMotorClient(
            os.environ["MONGO_URL"],
            tlsCAFile=certifi.where(),
            tlsAllowInvalidCertificates=True,
            maxPoolSize=15,
            minPoolSize=1,
            maxIdleTimeMS=45000,
            serverSelectionTimeoutMS=5000,
        )
        target_db = custom_db_name or os.environ.get("DB_NAME", "tokspy_db")
        db = client[target_db]
    return db

try:
    init_db()
except Exception:
    pass

# High-load in-memory caches
KNOWN_USERS: set[int] = set()
LAST_START_TIMES: dict[int, float] = {}
TELEGRAM_MEDIA_CACHE: dict[str, str] = {}  # post_id -> telegram file_id
TELEGRAM_AUDIO_CACHE: dict[str, str] = {}  # video_id -> telegram file_id
_ACTIVITY_CACHE: dict[int, float] = {}     # tid -> last DB write timestamp
_ACTIVITY_PENDING_COUNTS: dict[int, int] = {} # tid -> pending activity counter
_SUB_CACHE: dict[int, float] = {}          # tid -> subscription verification expiry

USER_SAVE_SEM = None

def get_user_save_sem():
    global USER_SAVE_SEM
    if USER_SAVE_SEM is None:
        USER_SAVE_SEM = asyncio.Semaphore(25)
    return USER_SAVE_SEM

async def _save_user_background(tid: int, tg_user):
    if not is_private_target_chat_id(tid):
        return
    async with get_user_save_sem():
        try:
            await db.users.update_one(
                {"telegram_id": tid},
                {
                    "$setOnInsert": {
                        "telegram_id": tid,
                        "username": getattr(tg_user, "username", None),
                        "first_name": getattr(tg_user, "first_name", None),
                        "is_vip": False,
                        "vip_until": None,
                        "favorites": [],
                        "joined_at": now().isoformat(),
                        "searches": 0,
                        "search_day": "",
                        "day_count": 0,
                    }
                },
                upsert=True,
            )
        except Exception as e:
            log.warning("Background user save failed for %s: %s", tid, e)

async def _record_web_conversion():
    try:
        await db.web_stats.update_one({"_id": "global"}, {"$inc": {"conversions": 1}}, upsert=True)
    except Exception as e:
        log.warning("Failed to record web conversion: %s", e)

async def _save_user_lang_bg(tid: int, lang: str):
    try:
        await db.users.update_one({"telegram_id": tid}, {"$set": {"lang": lang}}, upsert=True)
    except Exception as e:
        log.warning("Failed to save user lang for %s: %s", tid, e)

async def _handle_referral(tid: int, arg: str, bot_instance):
    try:
        ref = int(arg[4:])
        if ref and ref != tid and (ref in KNOWN_USERS or await db.users.find_one({"telegram_id": ref})):
            await db.users.update_one({"telegram_id": tid}, {"$set": {"referred_by": ref}})
            await db.users.update_one({"telegram_id": ref}, {"$inc": {"invites": 1}})
            ref_user = await db.users.find_one({"telegram_id": ref})
            invites = ref_user.get("invites", 1) if ref_user else 1
            try:
                await bot_instance.send_message(
                    ref,
                    f"🎁 <b>صديق جديد انضم عبر رابطك!</b> (إجمالي دعواتك: {invites})",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
    except Exception:
        pass


async def _touch_user_activity(tid: int):
    """Throttle activity updates in memory and write to DB at most once per 5 minutes per user."""
    if not is_private_target_chat_id(tid):
        return
    t_now = time.time()
    _ACTIVITY_PENDING_COUNTS[tid] = _ACTIVITY_PENDING_COUNTS.get(tid, 0) + 1
    if t_now - _ACTIVITY_CACHE.get(tid, 0.0) < 300:
        return
    _ACTIVITY_CACHE[tid] = t_now
    inc_count = _ACTIVITY_PENDING_COUNTS.pop(tid, 1)
    try:
        await db.users.update_one(
            {"telegram_id": tid},
            {
                "$set": {"last_active": now().isoformat()},
                "$inc": {"actions_count": inc_count}
            },
            upsert=True
        )
    except Exception:
        pass


async def _bg_update_media_cache(v_key: str, vid_file_id: str, cap: str, stats: dict = None, uid: str = None, audio_id: str = None):
    try:
        set_data = {
            "file_id": vid_file_id,
            "type": "video",
            "caption": cap,
            "saved_at": now().isoformat(),
        }
        if stats:
            set_data["stats"] = stats
        if uid:
            set_data["uid"] = uid
        if audio_id:
            set_data["audio_id"] = audio_id
        await db.media_cache.update_one(
            {"post_id": v_key},
            {"$set": set_data},
            upsert=True
        )
    except Exception:
        pass


async def _bg_update_audio_cache(video_id: str, file_id: str):
    try:
        await db.audio_cache.update_one(
            {"video_id": video_id},
            {"$set": {"file_id": file_id}}
        )
    except Exception:
        pass


async def _bg_verify_bot_user(tid: int, clean_bot: str):
    try:
        await db.users.update_one(
            {"telegram_id": tid},
            {"$addToSet": {"verified_bots": clean_bot}, "$set": {"verified": True}},
            upsert=True
        )
    except Exception:
        pass

# ------------------------- reply keyboard -------------------------
BTN_SEARCH = "🔍 بحث عن حساب"
BTN_MON = "🔔 مراقبتي"
BTN_DL = "🎬 تحميل فيديو"
BTN_HELP = "ℹ️ مساعدة"
BTN_INVITE = "🎁 دعوة الأصدقاء"
BTN_AGENCY = "🏢 لوحة الوكالة"
BTN_NOTICE = "⚠️ تنبيه هام"

MAIN_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("👁 مراقبة حساب تيك توك", callback_data="main_mon")]
])

START_TEXT = (
    "🎵 <b>أهلاً بك في بوت معلومات تيك توك</b>\n"
    "━━━━━━━━━━━━━━━━━━\n\n"
    "🔍 أرسل <b>اسم مستخدم</b> لمعرفة معلومات الحساب ومشاهدة الستوري.\n"
    "🎬 أرسل <b>رابط منشور</b> لتحميله بدون علامة مائية.\n\n"
    "👇 أو اضغط على الزر أدناه لمراقبة حساب تيك توك:\n"
)

REF_REWARD_DAYS = 3
AGENCY_MAX = 50


def now():
    return datetime.now(timezone.utc)


async def _download_bytes(url: str) -> bytes | None:
    """Download binary content (photo or video) with proper TikTok headers."""
    if not url or not isinstance(url, str) or not url.startswith("http"):
        return None
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
        "Referer": "https://www.tiktok.com/",
    }
    try:
        from curl_cffi.requests import AsyncSession
        async with AsyncSession(impersonate="safari15_5") as s:
            r = await s.get(url, headers=headers, timeout=20)
            if r.status_code == 200 and r.content:
                return r.content
    except Exception:
        pass
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as cx:
            r = await cx.get(url, headers=headers)
            if r.status_code == 200 and r.content:
                return r.content
    except Exception:
        pass
    return None


# ------------------------- db helpers -------------------------
async def get_user(tid: int, tg=None) -> dict:
    u = await db.users.find_one({"telegram_id": tid})
    if not u:
        u = {
            "telegram_id": tid,
            "username": getattr(tg, "username", None),
            "first_name": getattr(tg, "first_name", None),
            "is_vip": False,
            "vip_until": None,
            "favorites": [],
            "joined_at": now().isoformat(),
            "searches": 0,
            "search_day": "",
            "day_count": 0,
        }
        await db.users.insert_one(u)
    return u


async def is_vip(tid: int) -> bool:
    return True


async def cache_audio(video_id: str, music_url: str, title: str = ""):
    if video_id and music_url:
        await db.audio_cache.update_one(
            {"video_id": str(video_id)},
            {"$set": {"music_url": music_url, "title": title}},
            upsert=True
        )


async def grant_vip(tid: int, days: int | None):
    until = None if days is None else (now() + timedelta(days=days)).isoformat()
    await db.users.update_one(
        {"telegram_id": tid},
        {"$set": {"is_vip": True, "vip_until": until}},
        upsert=True,
    )


async def _extend_vip(tid: int, days: int):
    """Add days to VIP, stacking onto current expiry (keeps lifetime intact)."""
    u = await db.users.find_one({"telegram_id": tid}) or {}
    if u.get("is_vip") and u.get("vip_until") is None:
        return  # lifetime, nothing to extend
    base = now()
    vu = u.get("vip_until")
    if vu:
        try:
            cur = datetime.fromisoformat(vu)
            if cur > base:
                base = cur
        except Exception:
            pass
    await db.users.update_one(
        {"telegram_id": tid},
        {"$set": {"is_vip": True, "vip_until": (base + timedelta(days=days)).isoformat()}},
        upsert=True,
    )


async def check_free_quota(tid: int) -> bool:
    # All features are completely free and unlimited for all users
    await db.users.update_one(
        {"telegram_id": tid},
        {"$inc": {"searches": 1}},
        upsert=True,
    )
    return True


async def store_snapshot(p: dict, force=False):
    uid = p.get("uniqueId")
    if not uid:
        return
    last = await db.snapshots.find_one({"uniqueId": uid}, sort=[("ts", -1)])
    if last and not force:
        try:
            if datetime.fromisoformat(last["ts"]) > now() - timedelta(hours=1):
                return
        except Exception:
            pass
    await db.snapshots.insert_one({
        "uniqueId": uid,
        "ts": now().isoformat(),
        "followerCount": p.get("followerCount"),
        "followingCount": p.get("followingCount"),
        "heartCount": p.get("heartCount"),
        "videoCount": p.get("videoCount"),
        "nickname": p.get("nickname"),
    })


# ------------------------- keyboards -------------------------
def account_kb(uid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🖼 الصورة HD", callback_data=f"img:{uid}"),
         InlineKeyboardButton("🏆 مستوى الحساب", callback_data=f"level:{uid}")],
        [InlineKeyboardButton("📊 معدل التفاعل", callback_data=f"er:{uid}"),
         InlineKeyboardButton("📈 تتبّع النمو", callback_data=f"growth:{uid}")],
        [InlineKeyboardButton("📄 تقرير PDF", callback_data=f"pdf:{uid}"),
         InlineKeyboardButton("🛡 كشف المقلّدين", callback_data=f"imp:{uid}")],
        [InlineKeyboardButton("📸 مشاهدة الستوري", callback_data=f"story:{uid}"),
         InlineKeyboardButton("⭐ أبرز القصص", callback_data=f"high:{uid}")],
        [InlineKeyboardButton("🔔 مراقبة الحساب", callback_data=f"monitor:{uid}"),
         InlineKeyboardButton("⚖️ مقارنة الحسابات", callback_data=f"compare:{uid}")],
        [InlineKeyboardButton("💰 القيمة المالية للحساب", callback_data=f"val_calc:{uid}"),
         InlineKeyboardButton("🔄 تحديث البيانات", callback_data=f"refresh:{uid}")],
    ])


# ------------------------- commands -------------------------
async def get_effective_lang(context: ContextTypes.DEFAULT_TYPE, user) -> str:
    lang = context.user_data.get("lang") if context and context.user_data else None
    if not lang and user:
        lang = i18n.detect_lang(getattr(user, "language_code", None))
        if context and context.user_data is not None:
            context.user_data["lang"] = lang
    return lang or "ar"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    user = update.effective_user
    if not user:
        return
    tid = user.id

    args = getattr(context, "args", None)
    if args and args[0].startswith("web"):
        asyncio.create_task(_record_web_conversion())

    # Fast in-memory check: zero database round-trips for existing users
    if tid not in KNOWN_USERS:
        KNOWN_USERS.add(tid)
        asyncio.create_task(_save_user_background(tid, user))
        if args and args[0].startswith("ref_"):
            asyncio.create_task(_handle_referral(tid, args[0], context.bot))

    if not await ensure_subscribed(update, context):
        return

    user_lang = await get_effective_lang(context, user)
    start_text = i18n.get_start_text(user_lang, user=user)
    admin_user = is_admin(tid)
    main_kb = i18n.get_main_keyboard(user_lang, is_admin=admin_user)

    if admin_user:
        try:
            await context.bot.set_my_commands(
                commands=i18n.ADMIN_COMMANDS.get(user_lang, i18n.ADMIN_COMMANDS["ar"]),
                scope=BotCommandScopeChat(chat_id=tid)
            )
        except Exception:
            pass

    if update.callback_query:
        try:
            await update.callback_query.answer()
        except Exception:
            pass
        try:
            await update.callback_query.message.edit_text(start_text, parse_mode=ParseMode.HTML, reply_markup=main_kb)
            return
        except Exception:
            pass

    try:
        await update.effective_message.reply_text(start_text, parse_mode=ParseMode.HTML, reply_markup=main_kb)
    except Exception:
        # Resilient fallback without parse_mode
        await update.effective_message.reply_text(start_text, reply_markup=main_kb)


async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Automatically approve channel join requests only; stay completely silent in groups/supergroups."""
    req = update.chat_join_request
    if not req:
        return
    chat = getattr(req, "chat", None)
    ctype = getattr(getattr(chat, "type", None), "value", getattr(chat, "type", None))
    if ctype != "channel":
        log.info(
            "🔇 Muted non-channel join request in chat=%s type=%s",
            getattr(chat, "id", None),
            ctype,
        )
        return
    try:
        await req.approve()
        log.info("Auto-approved join request: user %s in chat %s", req.user_chat_id, req.chat.id)
        tid = req.user_chat_id
        if not is_private_target_chat_id(tid):
            return
        if tid not in KNOWN_USERS:
            KNOWN_USERS.add(tid)
            asyncio.create_task(_save_user_background(tid, req.from_user))
        user_lang = i18n.detect_lang(getattr(req.from_user, "language_code", None))
        start_text = i18n.get_start_text(user_lang, user=req.from_user)
        main_kb = i18n.get_main_keyboard(user_lang)

        # Auto-verify forced bots so user can use the bot immediately
        try:
            s = await get_settings()
            for ch in (s.get("forced_channels") or []):
                if is_bot_target(ch):
                    clean_b = ch.strip().rstrip("/").split("/")[-1].lstrip("@").lower()
                    asyncio.create_task(_bg_verify_bot_user(tid, clean_b))
        except Exception:
            pass

        async def _send_welcome_bg():
            try:
                await context.bot.send_message(
                    chat_id=tid,
                    text=start_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=main_kb,
                )
            except Exception:
                try:
                    await context.bot.send_message(
                        chat_id=tid,
                        text=start_text,
                        reply_markup=main_kb,
                    )
                except Exception:
                    pass

        asyncio.create_task(_send_welcome_bg())
    except Exception as e:
        log.warning("Failed to auto-approve join request: %s", e)


async def support_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    if not await ensure_subscribed(update, context):
        return
    user = update.effective_user
    user_lang = await get_effective_lang(context, user)
    txt = i18n.get_msg(user_lang, "support_text")
    kb = i18n.get_support_keyboard(user_lang, support_id=str(SUPPORT_ID))
    if update.callback_query:
        await update.callback_query.answer()
        try:
            await update.callback_query.message.edit_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        except Exception:
            pass
        try:
            await update.callback_query.message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            await update.callback_query.message.reply_text(txt, reply_markup=kb)
    else:
        try:
            await update.effective_message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            await update.effective_message.reply_text(txt, reply_markup=kb)


async def lang_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    if not await ensure_subscribed(update, context):
        return
    user = update.effective_user
    user_lang = await get_effective_lang(context, user)
    txt = i18n.get_msg(user_lang, "choose_lang")
    kb = i18n.get_language_selection_keyboard()
    if update.callback_query:
        await update.callback_query.answer()
        try:
            await update.callback_query.message.edit_text(txt, reply_markup=kb)
            return
        except Exception:
            pass
        await update.callback_query.message.reply_text(txt, reply_markup=kb)
    else:
        await update.effective_message.reply_text(txt, reply_markup=kb)


async def dev_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await support_cmd(update, context)


# ------------------------- core: show profile -------------------------
async def show_profile(update: Update, context: ContextTypes.DEFAULT_TYPE, username: str, edit=False):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    await check_free_quota(tid)
    msg = update.callback_query.message if edit else update.message
    wait = await context.bot.send_message(tid, "⏳ جاري جلب المعلومات...")
    p = await tk.fetch_profile(username)
    await context.bot.delete_message(tid, wait.message_id)
    if not p:
        await context.bot.send_message(tid, "❌ لم أجد هذا الحساب. تأكد من اسم المستخدم.")
        return
    await store_snapshot(p)
    await context.bot.send_message(
        tid,
        F.profile_card(p),
        parse_mode=ParseMode.HTML,
        reply_markup=account_kb(p["uniqueId"]),
        disable_web_page_preview=True,
    )


async def do_download(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    asyncio.create_task(_touch_user_activity(tid))
    wait = await update.effective_message.reply_text("⏳ جاري تحميل الفيديو بدون علامة مائية...")

    # Fast path: check Telegram Media CDN cache (0 server CPU & 0 bandwidth)
    m_pid = re.search(r'/(?:video|photo)/(\d+)', url)
    cached_post_id = m_pid.group(1) if m_pid else None
    cached_fid = TELEGRAM_MEDIA_CACHE.get(cached_post_id) if cached_post_id else None
    cached_doc = None
    if not cached_fid and cached_post_id:
        try:
            cached_doc = await db.media_cache.find_one({"post_id": cached_post_id})
            if cached_doc and cached_doc.get("file_id"):
                cached_fid = cached_doc["file_id"]
                TELEGRAM_MEDIA_CACHE[cached_post_id] = cached_fid
        except Exception:
            pass

    if cached_fid:
        try:
            await context.bot.delete_message(tid, wait.message_id)
        except Exception:
            pass
        try:
            cap_cached = (cached_doc.get("caption") if cached_doc else None) or "🎬 <b>تم تحميل الفيديو بدون علامة مائية</b>"
            cached_stats = (cached_doc.get("stats") if cached_doc else None) or {}
            c_views = cached_stats.get("views") or 0
            c_likes = cached_stats.get("likes") or 0
            c_comments = cached_stats.get("comments") or 0
            c_saves = cached_stats.get("saves") or 0
            c_shares = cached_stats.get("shares") or 0
            c_downloads = cached_stats.get("downloads") or 0
            c_uid = (cached_doc.get("uid") if cached_doc else None) or ""
            c_audio_id = (cached_doc.get("audio_id") if cached_doc else None) or cached_post_id

            rows_cached = [
                [InlineKeyboardButton(f"👁 المشاهدات: {F.fmt_num(c_views)}", callback_data="noop")],
                [InlineKeyboardButton(f"❤️ الإعجابات: {F.fmt_num(c_likes)}", callback_data="noop")],
                [InlineKeyboardButton(f"💬 التعليقات: {F.fmt_num(c_comments)}", callback_data="noop")],
                [InlineKeyboardButton(f"🔖 الحفظ: {F.fmt_num(c_saves)}", callback_data="noop")],
                [InlineKeyboardButton(f"🔗 المشاركات: {F.fmt_num(c_shares)}", callback_data="noop")],
                [InlineKeyboardButton(f"⬇️ التنزيلات: {F.fmt_num(c_downloads)}", callback_data="noop")]
            ]
            if c_audio_id:
                rows_cached.append([InlineKeyboardButton("🎵 تنزيل الأغنية (MP3)", callback_data=f"dl_audio:{c_audio_id}")])
            if c_uid:
                rows_cached.append([InlineKeyboardButton(f"👤 عرض حساب @{c_uid}", callback_data=f"open:{c_uid}")])
            kb_cached = InlineKeyboardMarkup(rows_cached)

            await context.bot.send_video(
                tid, video=cached_fid, caption=cap_cached, parse_mode=ParseMode.HTML, reply_markup=kb_cached
            )
            return
        except Exception as e_cache:
            log.info("Cached file_id expired, downloading fresh: %s", e_cache)

    data = await tk.download_video(url)
    try:
        await context.bot.delete_message(tid, wait.message_id)
    except Exception:
        pass
    if not data or (not data.get("play") and not data.get("images") and not data.get("video_path")):
        await update.effective_message.reply_text("❌ تعذّر تحميل المنشور. تأكد من الرابط.")
        return

    author = data.get("author", {})
    uid = author.get("unique_id", "") or author.get("uniqueId", "")
    prof = await tk.fetch_profile(uid) if uid else None
    if not uid and prof:
        uid = prof.get("uniqueId", "")

    likes = data.get("digg_count") or 0
    comments = data.get("comment_count") or 0
    saves = data.get("collect_count") or 0
    shares = data.get("share_count") or 0
    downloads = data.get("download_count") or 0
    views = data.get("play_count") or 0
    reposts = data.get("repost_count") or 0

    import datetime
    ts = data.get('create_time')
    if not ts and (data.get("id") or data.get("video_id")):
        ts = tk.extract_snowflake_timestamp(data.get("id") or data.get("video_id"))

    if ts:
        dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        date_str = dt.strftime("%Y-%m-%d")
        time_str = dt.strftime("%H:%M:%S (UTC)")
    else:
        date_str = "—"
        time_str = "—"

    def _clean_str(s: str) -> str:
        if not s:
            return ""
        return "".join(ch for ch in str(s) if ch not in ("\ufffc", "\ufffd") and not (0x200B <= ord(ch) <= 0x200F)).strip()

    raw_nick = _clean_str(data.get("author", {}).get("nickname", ""))
    if not raw_nick and prof:
        raw_nick = _clean_str(prof.get("nickname", ""))
    nickname = raw_nick or uid or "—"

    raw_bio = data.get("title") or ""
    if raw_bio.startswith("TikTok video #") or raw_bio.startswith("TikTok photo #"):
        raw_bio = ""
    bio = _clean_str(raw_bio) or "—"
    acc_id = (prof.get("id") if prof else None) or author.get("id") or "—"

    lines = [
        f"🎬 <b>منشور تيك توك</b>",
        f"👤 اسم الحساب: {F.esc(nickname)}",
        f"👤 يوزر الحساب: @{F.esc(uid)}",
        f"🆔 ايدي الحساب: {F.esc(acc_id)}",
        f"📅 تاريخ نشر المنشور: {date_str}",
        f"⏰ توقيت النشر: {time_str}",
        f"📝 البايو الخاص بالمنشور: {F.esc(bio)}"
    ]

    cap = "\n".join(lines)

    rows = [
        [InlineKeyboardButton(f"👁 المشاهدات: {F.fmt_num(views)}", callback_data="noop")],
        [InlineKeyboardButton(f"❤️ الإعجابات: {F.fmt_num(likes)}", callback_data="noop")],
        [InlineKeyboardButton(f"💬 التعليقات: {F.fmt_num(comments)}", callback_data="noop")],
        [InlineKeyboardButton(f"🔖 الحفظ: {F.fmt_num(saves)}", callback_data="noop")],
        [InlineKeyboardButton(f"🔗 المشاركات: {F.fmt_num(shares)}", callback_data="noop")],
        [InlineKeyboardButton(f"⬇️ التنزيلات: {F.fmt_num(downloads)}", callback_data="noop")]
    ]
    music_url = (data.get("music_info") or {}).get("play") or data.get("music")
    video_id = data.get("id") or data.get("video_id")
    if isinstance(music_url, str) and music_url.startswith("http") and video_id:
        await cache_audio(str(video_id), music_url, title=(data.get("title") or "TikTok Audio"))
        rows.append([InlineKeyboardButton("🎵 تنزيل الأغنية (MP3)", callback_data=f"dl_audio:{video_id}")])
    if uid:
        rows.append([InlineKeyboardButton(f"👤 عرض حساب @{uid}", callback_data=f"open:{uid}")])
    kb = InlineKeyboardMarkup(rows)

    imgs = data.get("images") or []
    if imgs:
        # Offload photo fetching directly to Telegram CDN via direct URLs
        media_urls = []
        for i, u in enumerate(imgs[:10]):
            if i == 0:
                media_urls.append(InputMediaPhoto(media=u, caption=cap, parse_mode=ParseMode.HTML))
            else:
                media_urls.append(InputMediaPhoto(media=u))
        try:
            if len(media_urls) == 1:
                await context.bot.send_photo(tid, photo=media_urls[0].media, caption=cap, parse_mode=ParseMode.HTML)
            else:
                await context.bot.send_media_group(tid, media=media_urls)
            await context.bot.send_message(tid, "📊 إحصائيات وأدوات المنشور:", reply_markup=kb)
            return
        except Exception:
            # Fallback to downloading bytes if Telegram is blocked from URL
            media = []
            for i, u in enumerate(imgs[:10]):
                b = await _download_bytes(u)
                item_media = b if b else u
                if i == 0:
                    media.append(InputMediaPhoto(media=item_media, caption=cap, parse_mode=ParseMode.HTML))
                else:
                    media.append(InputMediaPhoto(media=item_media))
            try:
                if len(media) == 1:
                    await context.bot.send_photo(tid, photo=media[0].media, caption=cap, parse_mode=ParseMode.HTML)
                else:
                    await context.bot.send_media_group(tid, media=media)
                await context.bot.send_message(tid, "📊 إحصائيات وأدوات المنشور:", reply_markup=kb)
            except Exception as e:
                log.warning("Failed to send slideshow media group: %s", e)
                await update.effective_message.reply_text(
                    cap + f"\n\n⚠️ تعذّر تحميل الصور تلقائياً كملفات، إليك رابط أول صورة:\n{imgs[0]}",
                    parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True,
                )
            return

    video_path = data.get("video_path")
    sent_msg = None
    try:
        if video_path and os.path.exists(video_path):
            with open(video_path, "rb") as vf:
                sent_msg = await context.bot.send_video(
                    tid, video=vf, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb
                )
        elif data.get("play"):
            try:
                sent_msg = await context.bot.send_video(
                    tid, video=data["play"], caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb
                )
            except Exception:
                b = await _download_bytes(data["play"])
                if b:
                    sent_msg = await context.bot.send_video(
                        tid, video=b, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb
                    )
                else:
                    raise
        else:
            raise ValueError("No video source available")

        # Offload future deliveries: save Telegram file_id to cache
        if sent_msg and getattr(sent_msg, "video", None) and (data.get("id") or cached_post_id):
            vid_file_id = sent_msg.video.file_id
            v_key = str(data.get("id") or cached_post_id)
            TELEGRAM_MEDIA_CACHE[v_key] = vid_file_id
            st_dict = {
                "views": views,
                "likes": likes,
                "comments": comments,
                "saves": saves,
                "shares": shares,
                "downloads": downloads,
            }
            c_aid = str(video_id) if video_id else v_key
            asyncio.create_task(_bg_update_media_cache(v_key, vid_file_id, cap, stats=st_dict, uid=uid, audio_id=c_aid))
    except Exception as e:
        log.warning("send_video error: %s", e)
        if data.get("play"):
            await update.effective_message.reply_text(
                cap + f"\n\n🔗 رابط التحميل:\n{data['play']}",
                parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True,
            )
        else:
            await update.effective_message.reply_text("❌ تعذّر إرسال الفيديو.")
    finally:
        import gc
        if video_path and os.path.exists(video_path):
            try:
                os.remove(video_path)
            except Exception:
                pass
            try:
                d = os.path.dirname(video_path)
                if os.path.basename(d).startswith("tokspy_"):
                    import shutil
                    shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass
        gc.collect()


# ------------------------- text router -------------------------
async def router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    msg = update.effective_message
    if not msg or not update.effective_user:
        return
    text = (msg.text or msg.caption or "").strip()
    tid = update.effective_user.id
    asyncio.create_task(_touch_user_activity(tid))

    if is_admin(tid):
        ADMIN_SESSIONS.add(tid)

    # ---- admin: pending states (password / broadcast / channel / grant) ----
    if msg.entities:
        for ent in msg.entities:
            if ent.type == "custom_emoji":
                await msg.reply_text(f"💡 ID الرمز التعبيري:\n`{ent.custom_emoji_id}`\n\n_اضغط لنسخه_", parse_mode="Markdown")
                return
    
    st = context.user_data.get("await")
    if is_admin(tid):
        import factory.factory_bot as fb
        if tid in fb.USER_STATES:
            return await fb.message_router(update, context)
    if st == "broadcast" and is_admin(tid):
        context.user_data.pop("await", None)
        return await _do_broadcast(update, context)
    if st == "add_channel" and is_admin(tid):
        context.user_data.pop("await", None)
        return await _add_channel(update, context, text)
    if st == "grant" and is_admin(tid):
        context.user_data.pop("await", None)
        return await _do_grant(update, context, text)

    # Enforce forced subscription immediately for non-admins before any user actions
    if not is_admin(tid):
        if not await ensure_subscribed(update, context):
            return

    if st == "add_monitor":
        context.user_data.pop("await", None)
        uid = tk.clean_username(text)
        if not uid or len(uid) < 2:
            return await msg.reply_text("❌ يوزر غير صالح. أرسل يوزر أو رابط حساب تيك توك صحيح.")
        # Enforce max monitors
        count = await db.monitors.count_documents({"telegram_id": tid})
        if count >= MAX_MONITORS:
            return await msg.reply_text(
                f"⚠️ وصلت للحد الأقصى ({MAX_MONITORS} حسابات مراقبة).\n"
                "أوقف مراقبة حساب قديم أولاً لإضافة حساب جديد."
            )
        exists = await db.monitors.find_one({"telegram_id": tid, "uniqueId": uid})
        if exists:
            return await msg.reply_text(f"🔔 @{uid} مراقب بالفعل.")
        p = await tk.fetch_profile(uid)
        if not p:
            return await msg.reply_text("❌ تعذّر جلب الحساب. تأكد من صحة اليوزر.")
        
        # Check active stories and existing videos right away
        author_id = (p.get("id") if p else None) or (p.get("uid") if p else None)
        stories = await tk.fetch_stories(uid, author_id=author_id)
        known_s = [s["id"] for s in stories] if stories else []
        try:
            curr_posts = await tk.fetch_posts(uid, 6)
            known_v = [pp["id"] for pp in curr_posts if pp.get("id")] if curr_posts else []
        except Exception:
            known_v = []

        cur_track = _track(p)
        init_vc = cur_track.get("videoCount") or 0
        await db.monitors.update_one(
            {"telegram_id": tid, "uniqueId": uid},
            {
                "$setOnInsert": {
                    "telegram_id": tid,
                    "uniqueId": uid,
                    "created_at": now().isoformat(),
                    "last": cur_track,
                    "max_video_count": init_vc,
                    "pending_drop_count": 0,
                    "known_stories": known_s,
                    "known_videos": known_v,
                }
            },
            upsert=True
        )
        await msg.reply_text(
            f"✅ بدأت مراقبة @{uid} ({count + 1}/{MAX_MONITORS}).\n\n"
            "سأنبّهك فوراً عند:\n"
            "• ستوري جديدة أو منشور جديد\n"
            "• تغيير الاسم أو اليوزر أو البايو أو الصورة\n"
            "• تغيّر المتابعين أو تحويل الحساب لخاص/عام\n\n"
            "🔄 (فحص سريع كل دقيقة ونصف)"
        )
        if stories:
            for s in stories:
                try:
                    await _send_media(context, tid, uid, s, "story")
                except Exception as e:
                    log.warning("send active story on add error: %s", e)
        return

    # ---- admin entry triggers ----
    if text.lower() in ("صويري", "صوري", "ادمن", "الادمن", "admin", "/admin", "/panel", "لوحة التحكم"):
        if not is_admin(tid):
            return
        ADMIN_SESSIONS.add(tid)
        return await admin_panel(update, context)

    if text.lower() in ("اذاعة", "إذاعة", "اداعة", "broadcast", "/broadcast", "/bc"):
        if not is_admin(tid):
            return
        ADMIN_SESSIONS.add(tid)
        context.user_data["await"] = "broadcast"
        return await msg.reply_text(
            "📢 <b>قسم الإذاعة الجماعية</b>\n\n"
            "أرسل الآن الرسالة (نص، صورة، فيديو، أو رسالة محولة) التي تريد إذاعتها لكل مستخدمي البوت:",
            parse_mode=ParseMode.HTML
        )

    if not text:
        return

    # ---- forced subscription gate (applies to everything below) ----
    if not await ensure_subscribed(update, context):
        return

    # ---- quick text navigation triggers ----
    if text.lower() in ("بدء", "start", "/start", "القائمة الرئيسية", "الرئيسية", "رجوع"):
        return await start(update, context)
    if text.lower() in ("الدعم الفني", "الدعم", "دعم", "/support", "support"):
        return await support_cmd(update, context)

    if tk.is_video_link(text):
        return await do_download(update, context, text)

    # compare second account
    if context.user_data.get("await") == "compare":
        context.user_data.pop("await", None)
        first = context.user_data.pop("compare_a", None)
        b = await tk.fetch_profile(text)
        a = await tk.fetch_profile(first) if first else None
        if not a or not b:
            await update.effective_message.reply_text("❌ تعذّر جلب أحد الحسابين.")
            return
        await update.effective_message.reply_text(F.compare_card(a, b), parse_mode=ParseMode.HTML)
        return

    await show_profile(update, context, text)


# ------------------------- Notice -------------------------
async def show_notice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    txt = (
        "⚠️ <b>تنبيه هام حول الخدمة وأداء البوت</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "عزيزي المستخدم، نود إحاطتك بالنقاط التالية لضمان أفضل تجربة استخدام:\n\n"
        "⚡ <b>أداء البوت والسرعة:</b>\n"
        "بسبب الضغط الشديد على البوت وكثرة طلبات البحث والتحميل المتزامنة من المستخدمين، قد يواجه البوت بطئاً مؤقتاً في بعض الأوقات أثناء معالجة طلبك.\n\n"
        "❌ <b>حدوث أخطاء بسيطة:</b>\n"
        "قد تنتج أخطاء بسيطة وغير متوقعة أثناء تحميل مقاطع الفيديو، الصور، أو الستوري؛ وذلك نتيجة للتغييرات المستمرة التي تجريها خوادم تيك توك لحظر البوتات، أو بسبب الضغط الكبير على خادمنا.\n\n"
        "🔄 <b>ماذا تفعل في حال حدوث خطأ أو بطء؟</b>\n"
        "يرجى عدم تكرار إرسال الرابط عدة مرات متتالية. فقط انتظر <b>بضع دقائق</b> ثم أعد المحاولة مجدداً وسيعمل معك البوت بنجاح تام.\n\n"
        "شكراً لتفهمكم ودعمكم المستمر! ❤️"
    )
    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_text(txt, parse_mode=ParseMode.HTML)


# ------------------------- Free Service Info -------------------------
async def show_vip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    if not await ensure_subscribed(update, context):
        return
    txt = (
        "🎉 <b>البوت مجاني بالكامل 100%!</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "جميع مميزات البوت متاحة لجميع المستخدمين بلا أي قيود وبدون أي اشتراك مدفوع:\n\n"
        "• 🔍 بحث فوري وجلب بطاقة الحساب الكاملة\n"
        "• 🎬 تحميل الفيديوهات والصور بأعلى دقة وبدون علامة مائية\n"
        "• 🔔 مراقبة الحسابات والتنبيهات المباشرة والتلقائية\n"
        "• ⚖️ مقارنة الحسابات وتحليل معدل النمو والتفاعل\n"
        "• 📄 استخراج تقارير PDF احترافية متكاملة\n"
        "• 🛡 فحص وكشف الحسابات المنتحلة وتنبيهات الانتحال\n\n"
        "استمتع باستخدام كافة الميزات بلا حدود! ❤️"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 بحث عن حساب", callback_data="main_search"),
         InlineKeyboardButton("🎬 تحميل فيديو", callback_data="main_dl")],
    ])
    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)


# ------------------------- monitors -------------------------
async def my_monitors(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    mons = await db.monitors.find({"telegram_id": tid}).to_list(100)
    if not mons:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ إضافة حساب للمراقبة", callback_data="add_mon_prompt")]])
        await update.effective_message.reply_text(
            "👁 <b>مراقبة الحسابات</b>\n━━━━━━━━━━\n\n"
            "لا يوجد حسابات مراقبة حالياً.\n"
            f"يمكنك مراقبة حتى <b>{MAX_MONITORS}</b> حسابات.\n\n"
            "اضغط الزر أدناه أو أرسل يوزر الحساب مباشرة:",
            parse_mode=ParseMode.HTML, reply_markup=kb
        )
        return
    count = len(mons)
    lines = "\n".join(f"• @{m['uniqueId']}" for m in mons)
    kb_rows = [[InlineKeyboardButton(f"🗑 إيقاف @{m['uniqueId']}", callback_data=f"unmon:{m['uniqueId']}")] for m in mons]
    if count < MAX_MONITORS:
        kb_rows.append([InlineKeyboardButton("➕ إضافة حساب للمراقبة", callback_data="add_mon_prompt")])
    kb = InlineKeyboardMarkup(kb_rows)
    await update.effective_message.reply_text(
        f"👁 <b>حساباتك المراقبة ({count}/{MAX_MONITORS})</b>\n━━━━━━━━━━\n{lines}",
        parse_mode=ParseMode.HTML, reply_markup=kb
    )


# ------------------------- callbacks -------------------------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    q = update.callback_query
    if not q or not q.from_user:
        return
    await q.answer()
    tid = q.from_user.id
    asyncio.create_task(_touch_user_activity(tid))
    data = q.data or ""
    if data.startswith("factory:"):
        import factory.factory_bot as fb
        return await fb.callback_router(update, context)

    action, _, arg = data.partition(":")

    user_lang = await get_effective_lang(context, q.from_user)

    if action not in ("checksub", "buy"):
        if not await ensure_subscribed(update, context):
            return

    if action == "buy":
        return await show_vip(update, context)

    if action == "set_lang":
        return await lang_cmd(update, context)

    if action == "lang":
        new_lang = arg if arg in i18n.SUPPORTED_LANGUAGES else "ar"
        if context and context.user_data is not None:
            context.user_data["lang"] = new_lang
        asyncio.create_task(_save_user_lang_bg(tid, new_lang))
        confirm_txt = i18n.get_msg(new_lang, "lang_selected")
        await q.answer(confirm_txt)
        start_txt = i18n.get_start_text(new_lang, user=q.from_user)
        kb = i18n.get_main_keyboard(new_lang, is_admin=is_admin(tid))
        try:
            return await q.message.edit_text(start_txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            try:
                return await q.message.reply_text(start_txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                return await q.message.reply_text(start_txt, reply_markup=kb)

    if action in ("back_home", "main_back_start"):
        start_txt = i18n.get_start_text(user_lang, user=q.from_user)
        kb = i18n.get_main_keyboard(user_lang, is_admin=is_admin(tid))
        try:
            return await q.message.edit_text(start_txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            try:
                return await q.message.reply_text(start_txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                return await q.message.reply_text(start_txt, reply_markup=kb)

    if action == "add_mon_prompt":
        context.user_data["await"] = "add_monitor"
        return await q.message.reply_text(
            "👁 <b>مراقبة حساب تيك توك</b>\n\n"
            "أرسل يوزر أو رابط الحساب الذي تريد مراقبته.\n"
            "البوت سيراقب الحساب ويُنبهك فوراً إذا:\n"
            "• غيّر معلومات الحساب (اسم/صورة/بايو)\n"
            "• نشر منشور أو ستوري جديدة\n"
            "• تغيّر عدد المتابعين بشكل ملحوظ",
            parse_mode=ParseMode.HTML
        )
    if action == "main_search":
        return await q.message.reply_text(i18n.get_msg(user_lang, "prompt_search"))
    if action == "main_dl":
        return await q.message.reply_text(i18n.get_msg(user_lang, "prompt_dl"))
    if action in ("main_mon", "main_monitors"):
        return await my_monitors(update, context)
    if action == "main_agency":
        return await agency_panel(update, context)
    if action == "main_vip":
        return await show_vip(update, context)
    if action == "main_invite":
        return await show_invite(update, context)
    if action == "main_support":
        return await support_cmd(update, context)
    if action == "main_notice":
        return await show_notice(update, context)

    if action == "dl_audio":
        await q.answer("⏳ جاري جلب ملف الأغنية...")
        cached_afid = TELEGRAM_AUDIO_CACHE.get(arg)
        entry = None
        if not cached_afid:
            entry = await db.audio_cache.find_one({"video_id": arg})
            if entry and entry.get("file_id"):
                cached_afid = entry["file_id"]
                TELEGRAM_AUDIO_CACHE[arg] = cached_afid

        title = (entry.get("title") if entry else None) or "TikTok Audio"
        title = title[:45] + "..." if len(title) > 45 else title

        # Fast path: instant re-delivery from Telegram CDN (0 server bandwidth)
        if cached_afid:
            try:
                await context.bot.send_audio(
                    chat_id=tid,
                    audio=cached_afid,
                    title=title,
                    performer="TikTok",
                )
                return
            except Exception as e_afid:
                log.info("Cached audio file_id failed, re-downloading: %s", e_afid)

        if not entry:
            entry = await db.audio_cache.find_one({"video_id": arg})
        if not entry or not entry.get("music_url"):
            return await q.message.reply_text("❌ تعذّر العثور على رابط الأغنية.")
        url = entry["music_url"]
        b = await _download_bytes(url)
        if not b:
            return await q.message.reply_text("❌ فشل تنزيل ملف الأغنية. يرجى المحاولة لاحقاً.")
        try:
            sent_aud = await context.bot.send_audio(
                chat_id=tid,
                audio=b,
                filename=f"audio_{arg}.mp3",
                title=title,
                performer="TikTok",
            )
            if sent_aud and getattr(sent_aud, "audio", None) and sent_aud.audio.file_id:
                new_afid = sent_aud.audio.file_id
                TELEGRAM_AUDIO_CACHE[arg] = new_afid
                asyncio.create_task(_bg_update_audio_cache(arg, new_afid))
        except Exception as e:
            log.warning("Failed to send audio file: %s", e)
            await q.message.reply_text("❌ تعذّر إرسال ملف الأغنية كملف صوتي.")
    if action == "val_calc":
        await q.answer()
        return await show_valuation(q, arg)

    if action == "open":
        p = await tk.fetch_profile(arg)
        if not p:
            return await q.message.reply_text("❌ تعذّر جلب الحساب.")
        await store_snapshot(p)
        return await context.bot.send_message(
            tid, F.profile_card(p), parse_mode=ParseMode.HTML,
            reply_markup=account_kb(p["uniqueId"]), disable_web_page_preview=True,
        )

    if action == "checksub":
        if await ensure_subscribed(update, context, is_checksub=True):
            try:
                await q.answer("✅ تم التحقق بنجاح!")
            except Exception:
                pass
            try:
                await q.message.delete()
            except Exception:
                pass
            txt = (
                "✅ <b>تم التحقق بنجاح!</b>\n\n"
                "🎵 <b>أهلاً بك في بوت معلومات تيك توك</b>\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "🔍 أرسل <b>اسم مستخدم</b> لمعرفة معلومات الحساب ومشاهدة الستوري.\n"
                "🎬 أرسل <b>رابط منشور</b> لتحميله بدون علامة مائية.\n\n"
                "👇 أو اضغط على الزر أدناه لمراقبة حساب تيك توك:\n"
            )
            return await context.bot.send_message(
                chat_id=tid, text=txt, parse_mode=ParseMode.HTML, reply_markup=i18n.get_main_keyboard("ar", is_admin=is_admin(tid))
            )
        else:
            try:
                await q.answer("⚠️ لم تشترك في جميع القنوات أو البوتات المطلوبة بعد!", show_alert=True)
            except Exception:
                pass
        return

    if action == "adm":
        if not is_admin(tid):
            return
        if arg in ("home", "stats"):
            txt = await admin_stats_text()
            kb = admin_kb()
            try:
                return await q.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                return await q.message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        if arg == "broadcast":
            context.user_data["await"] = "broadcast"
            return await q.message.reply_text("📢 أرسل نص الإذاعة الآن (سيُرسل لكل المستخدمين):")
        if arg == "grant":
            context.user_data["await"] = "grant"
            return await q.message.reply_text("🎁 أرسل: <code>الآيدي عدد_الأيام</code> (أو <code>الآيدي life</code>):", parse_mode=ParseMode.HTML)
        if arg == "vip":
            vips = await db.users.find({"is_vip": True}).to_list(1000)
            lines = [f"⭐ <b>مشتركو VIP:</b> {len(vips)}", "━━━━━━━━━━"]
            for u in vips[:50]:
                until = u.get("vip_until") or "دائم"
                lines.append(f"• <code>{u['telegram_id']}</code> — {until[:10] if until != 'دائم' else 'دائم'}")
            return await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=admin_kb())
        if arg == "forced":
            s = await get_settings()
            chans = s.get("forced_channels") or []
            kb = [[InlineKeyboardButton(f"🗑 {c}", callback_data=f"adm:rmch:{c}")] for c in chans]
            kb.append([InlineKeyboardButton("➕ إضافة قناة / قروب", callback_data="adm:addch")])
            kb.append([InlineKeyboardButton("⬅️ رجوع", callback_data="adm:home")])
            body = "🔒 <b>الاشتراك الإجباري (قنوات وقروبات)</b>\n\n" + ("\n".join(f"• {c}" for c in chans) if chans else "لا توجد قنوات أو قروبات مضافة حالياً.")
            return await q.message.reply_text(body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))
        if arg == "addch":
            context.user_data["await"] = "add_channel"
            return await q.message.reply_text(
                "➕ <b>إضافة قناة أو قروب للاشتراك الإجباري</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "أرسل يوزر القناة أو القروب (مثال: <code>@mychannel</code> أو <code>@mygroup</code>):\n\n"
                "⚠️ <b>ملاحظة هامة جداً:</b>\n"
                "تأكد من رفع البوت <b>مشرفاً (أدمن)</b> داخل القناة أو القروب ليتمكن تليجرام من التحقق من اشتراك الأعضاء بنجاح.",
                parse_mode=ParseMode.HTML
            )
        if arg.startswith("rmch:"):
            ch = arg.split("rmch:", 1)[1]
            s = await get_settings()
            chans = [c for c in (s.get("forced_channels") or []) if c != ch]
            global _settings_cache_time
            _settings_cache_time = 0
            _SUB_CACHE.clear()
            await db.settings.update_one({"_id": "settings"}, {"$set": {"forced_channels": chans}}, upsert=True)
            return await q.message.reply_text(f"🗑 حُذفت {ch}.", reply_markup=admin_kb())
        return

    if action in ("img", "level", "er", "growth", "monitor", "compare", "refresh", "pdf", "imp", "story", "high"):
        if action == "story":
            return await send_stories(q, context, arg)
        if action == "high":
            return await send_highlights(q, context, arg)
        if action == "compare":
            context.user_data["await"] = "compare"
            context.user_data["compare_a"] = arg
            return await q.message.reply_text(f"⚖️ أرسل اسم الحساب الثاني لمقارنته مع @{arg}:")

        if action == "monitor":
            return await add_monitor(q, tid, arg, context)

        if action == "growth":
            return await show_growth(q, arg)

        if action == "pdf":
            return await send_pdf_report(q, context, arg)

        if action == "imp":
            return await impersonation_scan(q, context, arg)

        # img / level / er / refresh need a fresh profile
        p = await tk.fetch_profile(arg)
        if not p:
            return await q.message.reply_text("❌ تعذّر جلب الحساب.")
        if action == "img":
            try:
                await context.bot.send_photo(tid, photo=p["avatar"], caption=f"🖼 صورة @{arg} بالجودة الأصلية")
            except Exception:
                await q.message.reply_text(f"🖼 رابط الصورة:\n{p['avatar']}")
        elif action == "level":
            await q.message.reply_text(F.level_card(p), parse_mode=ParseMode.HTML)
        elif action == "er":
            await q.message.reply_text(F.engagement_card(p), parse_mode=ParseMode.HTML)
        elif action == "refresh":
            await store_snapshot(p, force=True)
            try:
                await q.edit_message_text(
                    F.profile_card(p), parse_mode=ParseMode.HTML,
                    reply_markup=account_kb(arg), disable_web_page_preview=True,
                )
            except Exception:
                pass
        return

    if action == "unmon":
        await db.monitors.delete_one({"telegram_id": tid, "uniqueId": arg})
        return await q.edit_message_text(f"🗑 تم إيقاف مراقبة @{arg}.")

    if action == "impmon":
        p = await tk.fetch_profile(arg)
        if not p:
            return await q.message.reply_text("❌ تعذّر جلب الحساب.")
        exists = await db.brands.find_one({"telegram_id": tid, "uniqueId": arg})
        if exists:
            return await q.message.reply_text(f"🛡 @{arg} مسجّل بالفعل لتنبيه الانتحال.")
        await db.brands.insert_one({
            "telegram_id": tid,
            "uniqueId": arg,
            "nickname": p.get("nickname"),
            "known": [],
            "created_at": now().isoformat(),
        })
        return await q.message.reply_text(
            f"🛡 فعّلت تنبيه الانتحال لحساب @{arg}.\nسأنبّهك فوراً لو ظهر حساب يقلّد اسمك أو علامتك."
        )

    if action == "unimp":
        await db.brands.delete_one({"telegram_id": tid, "uniqueId": arg})
        return await q.edit_message_text(f"🛡 أوقفت تنبيه الانتحال لـ @{arg}.")


async def _vip_gate(q):
    await q.message.reply_text("🔒 هذه الميزة متاحة للجميع مجاناً!")


MAX_MONITORS = 3


async def add_monitor(q, tid, uid, context=None):
    exists = await db.monitors.find_one({"telegram_id": tid, "uniqueId": uid})
    if exists:
        return await q.message.reply_text(f"🔔 @{uid} مراقب بالفعل.")
    # Enforce max 3 monitored accounts
    count = await db.monitors.count_documents({"telegram_id": tid})
    if count >= MAX_MONITORS:
        return await q.message.reply_text(
            f"⚠️ وصلت للحد الأقصى ({MAX_MONITORS} حسابات مراقبة).\n"
            "أوقف مراقبة حساب قديم أولاً لإضافة حساب جديد."
        )
    p = await tk.fetch_profile(uid)
    if not p:
        return await q.message.reply_text("❌ تعذّر جلب الحساب.")

    stories = await tk.fetch_stories(uid)
    known_s = [s["id"] for s in stories] if stories else []
    try:
        curr_posts = await tk.fetch_posts(uid, 6)
        known_v = [pp["id"] for pp in curr_posts if pp.get("id")] if curr_posts else []
    except Exception:
        known_v = []

    cur_track = _track(p)
    init_vc = cur_track.get("videoCount") or 0
    await db.monitors.update_one(
        {"telegram_id": tid, "uniqueId": uid},
        {
            "$setOnInsert": {
                "telegram_id": tid,
                "uniqueId": uid,
                "created_at": now().isoformat(),
                "last": cur_track,
                "max_video_count": init_vc,
                "pending_drop_count": 0,
                "known_stories": known_s,
                "known_videos": known_v,
            }
        },
        upsert=True
    )
    await q.message.reply_text(
        f"✅ بدأت مراقبة @{uid} ({count + 1}/{MAX_MONITORS}).\n\n"
        "سأنبّهك فوراً عند:\n"
        "• ستوري جديدة أو منشور جديد\n"
        "• تغيير الاسم أو اليوزر أو البايو أو الصورة\n"
        "• تغيّر المتابعين أو تحويل الحساب لخاص/عام\n\n"
        "🔄 (فحص سريع كل دقيقة ونصف)"
    )
    if stories:
        bot = getattr(context, "bot", None) or q.get_bot()
        for s in stories:
            try:
                await _send_media(bot, tid, uid, s, "story")
            except Exception as e:
                log.warning("send active story on add error: %s", e)


def _akey(url):
    """Most stable avatar identity: the image hash segment only.
    (TikTok rotates CDN host p16/p19/alisg, signature query, and size suffix.)"""
    if not url:
        return None
    try:
        from urllib.parse import urlparse
        seg = urlparse(url).path.rstrip("/").split("/")[-1]
        return seg.split("~")[0].split(".")[0] or seg
    except Exception:
        return url


def _track(p: dict) -> dict:
    """Fields watched for changes on monitored accounts."""
    return {
        "_source": p.get("_source", "unknown"),
        "followerCount": p.get("followerCount"),
        "followingCount": p.get("followingCount"),
        "heartCount": p.get("heartCount"),
        "videoCount": p.get("videoCount"),
        "nickname": p.get("nickname"),
        "uniqueId": p.get("uniqueId"),
        "signature": p.get("signature"),
        "bioLink": p.get("bioLink"),
        "avatar": _akey(p.get("avatar")),
        "avatar_url": p.get("avatar"),
        "privateAccount": p.get("privateAccount"),
        "verified": p.get("verified"),
        "storyStatus": p.get("storyStatus"),
    }


async def show_growth(q, uid):
    snaps = await db.snapshots.find({"uniqueId": uid}).sort("ts", 1).to_list(500)
    if len(snaps) < 2:
        return await q.message.reply_text(
            f"📈 لا توجد بيانات كافية لنمو @{uid} بعد.\nراقب الحساب وسأجمع بياناته تلقائياً 👑"
        )
    first, last = snaps[0], snaps[-1]
    d_follow = (last.get("followerCount") or 0) - (first.get("followerCount") or 0)
    d_video = (last.get("videoCount") or 0) - (first.get("videoCount") or 0)
    t0 = datetime.fromisoformat(first["ts"]).strftime("%Y-%m-%d")
    t1 = datetime.fromisoformat(last["ts"]).strftime("%Y-%m-%d")
    sign = "📈 +" if d_follow >= 0 else "📉 "
    txt = (
        f"📈 <b>تتبّع النمو</b> @{uid}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"الفترة: {t0} ← {t1}\n"
        f"👥 المتابعون: {F.fmt_num(first.get('followerCount'))} ← {F.fmt_num(last.get('followerCount'))}\n"
        f"{sign}{F.fmt_num(abs(d_follow))} متابع\n"
        f"🎬 الفيديوهات: {d_video:+d}\n"
        f"📊 عدد اللقطات المسجّلة: {len(snaps)}"
    )
    chart = await asyncio.to_thread(R.build_growth_chart, snaps, uid)
    if chart:
        try:
            with open(chart, "rb") as f:
                await q.message.reply_photo(photo=f, caption=txt, parse_mode=ParseMode.HTML)
            return
        except Exception:
            pass
    await q.message.reply_text(txt, parse_mode=ParseMode.HTML)


# ------------------------- Valuation -------------------------
async def show_valuation(q, uid: str):
    wait = await q.message.reply_text("⏳ جاري تحليل بيانات الحساب وحساب القيمة التسويقية...")
    p = await tk.fetch_profile(uid)
    try:
        await wait.delete()
    except Exception:
        pass
    if not p:
        return await q.message.reply_text("❌ تعذّر جلب بيانات الحساب.")

    followers = int(p.get("followerCount") or 0)
    hearts = int(p.get("heartCount") or 0)
    videos = int(p.get("videoCount") or 0)

    # Calculate Engagement Rate (ER)
    avg_likes = hearts / max(1, videos)
    er = (avg_likes / max(1, followers)) * 100 if followers > 0 else 0

    # ER Modifier (تأثير التفاعل على السعر)
    if er < 1.5:
        er_mod = 0.55
        er_desc = "منخفض جداً (يقلل القيمة)"
    elif er < 3.0:
        er_mod = 0.85
        er_desc = "متوسط (طبيعي)"
    elif er < 6.0:
        er_mod = 1.15
        er_desc = "جيد (يرفع القيمة)"
    elif er < 12.0:
        er_mod = 1.45
        er_desc = "ممتاز جداً (يرفع القيمة بقوة)"
    else:
        er_mod = 1.85
        er_desc = "تفاعل فيروسي خارق! 🔥 (مضاعفة القيمة)"

    # Account Equity Value (سعر شراء/بيع الحساب بالكامل)
    # Industry standard baseline: $0.0035 per follower + $0.0004 per heart, adjusted by ER
    base_val = (followers * 0.0035) + (hearts * 0.0004)
    est_val = base_val * er_mod

    # Ensure reasonable minimums for very small accounts
    if followers < 1000:
        min_acc = 5
        max_acc = 20
    else:
        min_acc = int(est_val * 0.85)
        max_acc = int(est_val * 1.15)

    # Sponsored Post Rate (سعر المنشور الإعلاني للعلامات التجارية)
    # Standard formula based on views (views approx 4x likes on average) and followers
    val_post = (followers * 0.006) + (avg_likes * 0.12)
    val_post = val_post * er_mod

    # Constrain sponsored rates to realistic industry tiers
    if followers < 5000:
        min_post = max(5, int(val_post * 0.8))
        max_post = max(10, int(val_post * 1.2))
        if min_post > 50:
            min_post, max_post = 10, 40
    elif followers < 25000:
        min_post = max(25, int(val_post * 0.85))
        max_post = max(50, int(val_post * 1.15))
        if min_post > 150:
            min_post, max_post = 40, 120
    elif followers < 100000:
        min_post = max(100, int(val_post * 0.85))
        max_post = max(200, int(val_post * 1.15))
        if min_post > 600:
            min_post, max_post = 150, 450
    elif followers < 500000:
        min_post = max(500, int(val_post * 0.9))
        max_post = max(1000, int(val_post * 1.1))
        if min_post > 2500:
            min_post, max_post = 600, 1800
    else:
        min_post = int(val_post * 0.9)
        max_post = int(val_post * 1.1)

    # Account Authority Score (قوة التأثير)
    import math
    followers_log = math.log10(max(10, followers))
    score = int(er * 8 + (followers_log * 8))
    score = min(99, max(10, score))

    if score >= 80:
        quality = "أسطوري 🔥"
    elif score >= 60:
        quality = "ممتاز ✅"
    elif score >= 40:
        quality = "متوسط 🙂"
    else:
        quality = "ضعيف ⚠️"

    txt = (
        f"💰 <b>التقييم المالي والتسويقي للحساب</b> @{F.esc(uid)}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"💸 <b>القيمة التقديرية للحساب:</b>\n"
        f"← <code>${min_acc:,} - ${max_acc:,}</code>\n"
        f"<i>(سعر بيع/شراء الحساب بالكامل ملكية مطلقة)</i>\n\n"
        f"📢 <b>سعر المنشور الإعلاني المقترح:</b>\n"
        f"← <code>${min_post:,} - ${max_post:,}</code>\n"
        f"<i>(سعر الفيديو المروج أو رعاية العلامة التجارية)</i>\n\n"
        f"⭐ <b>قوة تأثير الحساب:</b>\n"
        f"← <code>{score}/100</code> ({quality})\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📊 <b>تحليل الأسباب والبيانات المعتمدة:</b>\n\n"
        f"• <b>حجم الجمهور ({F.fmt_num(followers)} follower):</b> "
        f"يمنح الحساب وصولاً أساسياً وقاعدة انتشار أولية.\n"
        f"• <b>جودة التفاعل ({er:.2f}% ER):</b> "
        f"تعد نسبة التفاعل هذه <b>{er_desc}</b>. التفاعل المرتفع هو العامل الأقوى لرفع قيمة الحساب لدى الشركات لأن المشاهدات تكون حقيقية ومتحفزة.\n"
        f"• <b>متوسط الإعجابات ({F.fmt_num(int(avg_likes))} إعجاب/فيديو):</b> "
        f"يعكس شعبية المحتوى المنشور وثبات المشاهدات الفردية.\n\n"
        "💡 <i>ملاحظة: هذا التقييم مبني على أسعار السوق العالمية القياسية للرعاية (CPM $12-$18). قد تتضاعف هذه القيمة إذا كان الحساب متخصصاً بمجال ذي قيمة عالية (مثل المال والأعمال، التقنية، أو العقارات) أو تنخفض إذا كان المحتوى عشوائياً.</i>"
    )

    await q.message.reply_text(txt, parse_mode=ParseMode.HTML)


# ------------------------- PDF report -------------------------
async def send_pdf_report(q, context, uid):
    await q.message.reply_text("📄 جاري إنشاء التقرير الاحترافي...")
    p = await tk.fetch_profile(uid)
    if not p:
        return await q.message.reply_text("❌ تعذّر جلب الحساب.")
    png, pdf = None, None
    try:
        png, pdf = await asyncio.to_thread(R.build_report, p)
        with open(pdf, "rb") as f:
            await context.bot.send_document(
                q.from_user.id, document=f, filename=f"tiktok_report_{uid}.pdf",
                caption=f"📄 تقرير احترافي لحساب @{uid}",
                parse_mode=ParseMode.HTML,
            )
    except Exception as e:
        log.warning("pdf/send failed: %s", e)
        await q.message.reply_text("❌ تعذّر إنشاء أو إرسال التقرير.")
    finally:
        try:
            if png and os.path.exists(png):
                os.remove(png)
            if pdf and os.path.exists(pdf):
                os.remove(pdf)
        except Exception:
            pass


# ------------------------- stories & highlights -------------------------
async def send_stories(q, context, uid):
    tid = q.from_user.id
    wait = await q.message.reply_text(f"📸 جاري فحص ستوريات @{uid} بشكل مخفي...")
    stories = await tk.fetch_stories(uid)
    try:
        await context.bot.delete_message(tid, wait.message_id)
    except Exception:
        pass
    if stories:
        for s in stories:
            await _send_media(context, tid, uid, s, "story")
        return

    kb_mon = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔔 تفعيل مراقبة الستوريات والمنشورات", callback_data=f"monitor:{uid}")],
        [InlineKeyboardButton("🔙 رجوع للحساب", callback_data=f"open:{uid}")]
    ])
    await q.message.reply_text(
        f"ℹ️ <b>لا توجد ستوريات نشطة حالياً لحساب @{F.esc(uid)}</b>\n\n"
        "🔒 <b>ملاحظة:</b> الستوريات في تيك توك مؤقتة وتختفي تلقائياً بعد 24 ساعة من نشرها.\n\n"
        "💡 <b>ميزة المراقبة التلقائية:</b> يمكنك تفعيل المراقبة بالزر أدناه، وسيقوم البوت برصد أي ستوري جديدة فور نشرها وإرسالها لك مباشرة وبشكل مخفي وسري دون علم صاحب الحساب!",
        parse_mode=ParseMode.HTML,
        reply_markup=kb_mon
    )


async def send_highlights(q, context, uid):
    tid = q.from_user.id
    await q.message.reply_text(f"⭐ جاري جلب أبرز القصص لحساب @{uid}...")
    posts = await tk.fetch_posts(uid, 12)
    if not posts:
        return await q.message.reply_text("🚫 لا توجد أبرز قصص/مقاطع متاحة لهذا الحساب.")
    top = sorted(posts, key=lambda x: x.get("play_count") or 0, reverse=True)[:5]
    await q.message.reply_text(f"⭐ أبرز {len(top)} مقاطع في @{uid}:")
    for pp in top:
        media = pp
        if not media.get("play") and not media.get("images"):
            dl = await tk.download_video(f"https://www.tiktok.com/@{uid}/video/{pp['id']}")
            if dl:
                media = tk._pick_media(dl)
        await _send_media(context, tid, uid, media, "high")


# ------------------------- impersonation -------------------------
def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


async def _find_impersonators(uid: str, nickname: str) -> list[dict]:
    real_u, real_n = _norm(uid), _norm(nickname)
    seen, results = set(), []
    for kw in {nickname, uid}:
        if not kw:
            continue
        for c in await tk.search_users(kw, count=25):
            cu = c.get("uniqueId", "")
            if not cu or cu.lower() == uid.lower() or cu in seen:
                continue
            nu, nn = _norm(cu), _norm(c.get("nickname", ""))
            name_sim = difflib.SequenceMatcher(None, real_n, nn).ratio() if real_n else 0
            user_sim = difflib.SequenceMatcher(None, real_u, nu).ratio() if real_u else 0
            if (real_n and (nn == real_n or name_sim >= 0.8)) or (real_u and (real_u in nu or user_sim >= 0.85)):
                seen.add(cu)
                results.append(c)
    results.sort(key=lambda x: x.get("followerCount", 0), reverse=True)
    return results[:15]


async def impersonation_scan(q, context, uid):
    await q.message.reply_text(f"🛡 جاري فحص المقلّدين لحساب @{uid}...")
    p = await tk.fetch_profile(uid)
    if not p:
        return await q.message.reply_text("❌ تعذّر جلب الحساب.")
    sus = await _find_impersonators(uid, p.get("nickname", ""))
    if not sus:
        return await q.message.reply_text(
            f"✅ ما لقيت حسابات مشبوهة تقلّد @{uid} حالياً.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛡 تفعيل تنبيه تلقائي", callback_data=f"impmon:{uid}")]]),
        )
    lines = [f"🛡 <b>حسابات محتملة تقلّد @{uid}</b>\n━━━━━━━━━━"]
    for s in sus:
        v = "✔️" if s.get("verified") else ""
        lines.append(f"• @{F.esc(s['uniqueId'])} {v} — {F.esc(s.get('nickname'))} ({F.fmt_num(s.get('followerCount')).split(' ')[0]} متابع)")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔔 تفعيل تنبيه تلقائي للانتحال", callback_data=f"impmon:{uid}")]])
    await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb)


# ------------------------- invite / referral -------------------------
async def show_invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    if not await ensure_subscribed(update, context):
        return
    tid = update.effective_user.id
    u = await get_user(tid)
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{tid}"
    invites = u.get("invites", 0)
    rem = 20 - (invites % 20)
    txt = (
        "🎁 <b>دعوة الأصدقاء ومشاركة البوت</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🎉 <b>البوت مجاني 100% لجميع المستخدمين بلا حدود وبدون أي اشتراك مدفوع!</b>\n\n"
        "شارك البوت مع أصدقائك ليستفيدوا من جميع الميزات (البحث عن الحسابات، تحميل الفيديوهات والصور بدون علامة مائية، المراقبة اللحظية، والتقارير الاحترافية):\n\n"
        f"📊 عدد الأشخاص الذين دعوتهم: <b>{invites}</b>\n\n"
        "👇 <b>رابط الدعوة الخاص بك:</b>\n"
        f"<code>{link}</code>"
    )
    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_text(txt, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ------------------------- agency dashboard -------------------------
async def agency_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    if not await ensure_subscribed(update, context):
        return
    tid = update.effective_user.id
    clients = await db.agency.find({"telegram_id": tid}).to_list(AGENCY_MAX)
    lines = [
        "🏢 <b>لوحة الوكالة</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"العملاء: <b>{len(clients)}/{AGENCY_MAX}</b>",
        "",
        "الأوامر:",
        "<code>/agency add @user</code> — إضافة عميل",
        "<code>/agency del @user</code> — حذف عميل",
        "<code>/agency report</code> — تقرير فوري لكل العملاء",
        "",
        "📅 يصلك تقرير أسبوعي تلقائي لكل عميل.",
    ]
    if clients:
        lines.append("\n<b>عملاؤك:</b>")
        lines += [f"• @{c['uniqueId']}" for c in clients]
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def agency_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    if not await ensure_subscribed(update, context):
        return
    tid = update.effective_user.id
    parts = (update.message.text or "").split()
    if len(parts) < 2:
        return await agency_panel(update, context)
    sub = parts[1].lower()
    if sub == "add" and len(parts) >= 3:
        uid = tk.clean_username(parts[2])
        count = await db.agency.count_documents({"telegram_id": tid})
        if count >= AGENCY_MAX:
            return await update.effective_message.reply_text(f"⚠️ وصلت للحد الأقصى ({AGENCY_MAX} عميل).")
        p = await tk.fetch_profile(uid)
        if not p:
            return await update.effective_message.reply_text("❌ تعذّر جلب هذا الحساب.")
        if await db.agency.find_one({"telegram_id": tid, "uniqueId": uid}):
            return await update.effective_message.reply_text(f"@{uid} مضاف بالفعل.")
        await store_snapshot(p, force=True)
        await db.agency.insert_one({"telegram_id": tid, "uniqueId": uid, "added_at": now().isoformat()})
        return await update.effective_message.reply_text(f"✅ أضفت @{uid} لعملائك.")
    if sub in ("del", "delete", "remove") and len(parts) >= 3:
        uid = tk.clean_username(parts[2])
        await db.agency.delete_one({"telegram_id": tid, "uniqueId": uid})
        return await update.effective_message.reply_text(f"🗑 حذفت @{uid}.")
    if sub == "report":
        return await _agency_report(context, tid, immediate=True)
    return await agency_panel(update, context)


async def _agency_report(context, tid, immediate=False):
    clients = await db.agency.find({"telegram_id": tid}).to_list(AGENCY_MAX)
    if not clients:
        if immediate:
            await context.bot.send_message(tid, "🏢 لا يوجد عملاء بعد. أضف عبر /agency add @user")
        return
    header = "🏢 <b>تقرير الوكالة</b> " + ("(فوري)" if immediate else "(أسبوعي)") + "\n━━━━━━━━━━━━━━━━━━\n"
    lines = []
    for c in clients:
        uid = c["uniqueId"]
        p = await tk.fetch_profile(uid)
        if not p:
            lines.append(f"• @{uid}: تعذّر الجلب")
            continue
        await store_snapshot(p)
        wk = now() - timedelta(days=7)
        old = await db.snapshots.find_one(
            {"uniqueId": uid, "ts": {"$lte": wk.isoformat()}}, sort=[("ts", -1)]
        )
        base = await db.snapshots.find_one({"uniqueId": uid}, sort=[("ts", 1)])
        ref = old or base
        delta = (p.get("followerCount") or 0) - ((ref or {}).get("followerCount") or p.get("followerCount") or 0)
        er = F.engagement(p)["er"]
        lines.append(
            f"• <b>@{uid}</b>\n   👥 {F.fmt_num(p.get('followerCount')).split(' ')[0]} "
            f"({'+' if delta>=0 else ''}{delta:,}) | 📈 {er:.1f}% | 🎬 {p.get('videoCount')}"
        )
    await context.bot.send_message(tid, header + "\n".join(lines), parse_mode=ParseMode.HTML)


# ------------------------- jobs: weekly report + impersonation -------------------------
async def weekly_report_job(context: ContextTypes.DEFAULT_TYPE):
    owners = await db.agency.distinct("telegram_id")
    for tid in owners:
        try:
            await _agency_report(context, tid, immediate=False)
        except Exception as e:
            log.warning("weekly report failed for %s: %s", tid, e)


async def impersonation_job(context: ContextTypes.DEFAULT_TYPE):
    brands = await db.brands.find({}).to_list(1000)
    for b in brands:
        uid = b["uniqueId"]
        sus = await _find_impersonators(uid, b.get("nickname", ""))
        known = set(b.get("known") or [])
        new = [s for s in sus if s["uniqueId"] not in known]
        if new:
            lines = [f"🛡 <b>تنبيه انتحال!</b> حسابات جديدة تقلّد @{uid}\n━━━━━━━━━━"]
            for s in new:
                v = "✔️" if s.get("verified") else ""
                lines.append(f"• @{F.esc(s['uniqueId'])} {v} — {F.esc(s.get('nickname'))} ({F.fmt_num(s.get('followerCount')).split(' ')[0]})")
            try:
                await context.bot.send_message(b["telegram_id"], "\n".join(lines), parse_mode=ParseMode.HTML)
            except Exception:
                pass
            known.update(s["uniqueId"] for s in sus)
            await db.brands.update_one({"_id": b["_id"]}, {"$set": {"known": list(known)}})


# ------------------------- monitoring job -------------------------
async def _download_bytes(url, limit=48 * 1024 * 1024):
    if not url or not str(url).startswith("http"):
        return None
    try:
        from curl_cffi.requests import AsyncSession
        async with AsyncSession(impersonate="chrome120", timeout=60, verify=False) as cx:
            r = await cx.get(url, headers={"Referer": "https://www.tiktok.com/"})
            if r.status_code == 200 and 0 < len(r.content) <= limit:
                return r.content
    except Exception:
        pass
    
    # Fallback to httpx if curl_cffi fails (just in case)
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True, verify=False) as cx:
            r = await cx.get(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.tiktok.com/"})
            if r.status_code == 200 and 0 < len(r.content) <= limit:
                return r.content
    except Exception:
        pass
    return None


async def _send_media(context, chat_id, uid, m, kind):
    """Download and send a story/post as actual video/photos (never raw links)."""
    bot = getattr(context, "bot", context)
    label = {"story": "📸 ستوري جديدة", "high": "⭐ مقطع مميّز"}.get(kind, "🎬 منشور جديد")
    parts = [
        f"🔔 <b>تنبيه مراقبة: {label}</b>",
        f"👤 <b>الحساب:</b> @{F.esc(uid)}",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if m.get("title"):
        parts.append(f"📝 <b>الوصف:</b> {F.esc(m['title'])}")
    if m.get("create_time"):
        parts.append(f"📅 <b>الوقت:</b> {F.fmt_ts(m['create_time'])}")
    if m.get("play_count") is not None and m.get("play_count") > 0:
        parts.append(
            f"<tg-emoji emoji-id=\"6037397706505195857\">👁</tg-emoji> {F.fmt_num(m.get('play_count')).split(' ')[0]}  "
            f"<tg-emoji emoji-id=\"5920332441502883031\">❤️</tg-emoji> {F.fmt_num(m.get('digg_count')).split(' ')[0]}  "
            f"💬 {F.fmt_num(m.get('comment_count')).split(' ')[0]}"
        )
    cap = "\n".join(parts)
    
    # If media lacks direct stream or images, try to resolve via downloader
    if not m.get("play") and not m.get("images") and m.get("id"):
        try:
            dl = await tk.download_video(f"https://www.tiktok.com/@{uid}/video/{m['id']}")
            if dl:
                if dl.get("play"):
                    m["play"] = dl["play"]
                if dl.get("images"):
                    m["images"] = dl["images"]
                if dl.get("cover") and not m.get("cover"):
                    m["cover"] = dl["cover"]
                if dl.get("music") and not m.get("music"):
                    m["music"] = dl["music"]
        except Exception as e:
            log.warning("failed to fetch full media download in _send_media: %s", e)

    kb = None
    if isinstance(m.get("music"), str) and m["music"].startswith("http") and m.get("id"):
        await cache_audio(str(m["id"]), m["music"], title=(m.get("title") or "TikTok Audio"))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎵 تنزيل الأغنية (MP3)", callback_data=f"dl_audio:{m['id']}")]])

    try:
        imgs = m.get("images") or []
        if len(imgs) == 1:
            u = imgs[0]
            try:
                await bot.send_photo(chat_id, photo=u, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
                return
            except Exception:
                b = await _download_bytes(u)
                if b:
                    await bot.send_photo(chat_id, photo=b, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
                    return
        elif len(imgs) > 1:
            media = []
            for i, u in enumerate(imgs[:10]):
                if i == 0:
                    media.append(InputMediaPhoto(media=u, caption=cap, parse_mode=ParseMode.HTML))
                else:
                    media.append(InputMediaPhoto(media=u))
            try:
                await bot.send_media_group(chat_id, media=media)
                if kb:
                    await bot.send_message(chat_id, "📊 أدوات المنشور:", reply_markup=kb)
                return
            except Exception as e:
                # Fallback to downloading bytes
                media_bytes = []
                for i, u in enumerate(imgs[:10]):
                    b = await _download_bytes(u)
                    item_media = b if b else u
                    if i == 0:
                        media_bytes.append(InputMediaPhoto(media=item_media, caption=cap, parse_mode=ParseMode.HTML))
                    else:
                        media_bytes.append(InputMediaPhoto(media=item_media))
                try:
                    await bot.send_media_group(chat_id, media=media_bytes)
                    if kb:
                        await bot.send_message(chat_id, "📊 أدوات المنشور:", reply_markup=kb)
                    return
                except Exception:
                    pass

        play_url = m.get("play")
        if play_url and not str(play_url).endswith(".mp3"):
            try:
                await bot.send_video(
                    chat_id, video=play_url, caption=cap,
                    parse_mode=ParseMode.HTML, reply_markup=kb,
                )
                return
            except Exception:
                b = await _download_bytes(play_url)
                if b:
                    await bot.send_video(
                        chat_id, video=b, caption=cap,
                        parse_mode=ParseMode.HTML, reply_markup=kb,
                    )
                    return

        if m.get("cover"):
            try:
                await bot.send_photo(
                    chat_id, photo=m["cover"], caption=cap,
                    parse_mode=ParseMode.HTML, reply_markup=kb,
                )
                return
            except Exception:
                b = await _download_bytes(m["cover"])
                if b:
                    await bot.send_photo(
                        chat_id, photo=b, caption=cap,
                        parse_mode=ParseMode.HTML, reply_markup=kb,
                    )
                    return

        await bot.send_message(chat_id, cap, parse_mode=ParseMode.HTML)
    except Exception as e:
        log.warning("send media failed: %s", e)
        try:
            await bot.send_message(chat_id, cap + "\n⚠️ تعذّر إرسال الوسائط.", parse_mode=ParseMode.HTML)
        except Exception:
            pass


async def _process_single_monitor(context: ContextTypes.DEFAULT_TYPE, m: dict):
    uid = m.get("uniqueId") or m.get("unique_id")
    chat = m.get("telegram_id")
    if not uid or not is_private_target_chat_id(chat):
        return
    p = await tk.fetch_profile(uid)
    if not p:
        return
    await store_snapshot(p)
    last = m.get("last") or {}
    cur = _track(p)
    alerts = []

    # Multi-cycle confirmation dict to eliminate 100% of provider bounce & false positives
    pending = m.get("pending_changes") or {}
    new_pending = {}
    update = {}

    src = cur.get("_source", "unknown")
    is_countik = (src == "countik")

    # Protect against empty/glitched stats from upstream APIs
    ov, nv = last.get("videoCount") or 0, cur.get("videoCount") or 0
    if nv == 0 and ov > 0:
        nv = ov
        cur["videoCount"] = ov

    max_v = max(m.get("max_video_count") or 0, ov)

    # 1) Deleted videos (Anti-flap 2-cycle confirmation across checks)
    drop_count = ov - nv
    pending_drop = pending.get("drop_count") or 0
    if drop_count > 0:
        if pending_drop == drop_count:
            # Confirmed drop across consecutive checks!
            alerts.append(f"🗑 <b>قام بحذف {drop_count} فيديو من الحساب!</b>")
            update["max_video_count"] = nv
        else:
            # First time seeing this drop, wait for next cycle to confirm it's not a CDN bounce
            new_pending["drop_count"] = drop_count
            cur["videoCount"] = ov  # Do not drop last.videoCount yet

    # 2) Nickname / Display Name (2-cycle confirmation)
    old_nick = (last.get("nickname") or "").strip()
    new_nick = (cur.get("nickname") or "").strip()
    if old_nick and new_nick and old_nick != new_nick:
        if pending.get("nickname") == new_nick:
            alerts.append(f"📛 <b>غيّر الاسم:</b>\n<b>السابق:</b> {F.esc(old_nick)}\n<b>الجديد:</b> {F.esc(new_nick)}")
        else:
            new_pending["nickname"] = new_nick
            cur["nickname"] = old_nick

    # 3) Username / Handle (update monitor record so future checks work)
    old_u = last.get("uniqueId") or ""
    new_u = cur.get("uniqueId") or ""
    if old_u and new_u and old_u.lower() != new_u.lower():
        if pending.get("uniqueId") == new_u:
            alerts.append(f"✏️ <b>غيّر اليوزر:</b> @{old_u} ← @{new_u}")
            update["uniqueId"] = new_u
            uid = new_u
        else:
            new_pending["uniqueId"] = new_u
            cur["uniqueId"] = old_u

    # 4) Bio / Signature (Normalized whitespace + 2-cycle confirmation)
    old_bio_raw = (last.get("signature") or "").strip()
    new_bio_raw = (cur.get("signature") or "").strip()
    old_bio_norm = " ".join(old_bio_raw.split())
    new_bio_norm = " ".join(new_bio_raw.split())
    if "signature" in last and old_bio_norm != new_bio_norm:
        if pending.get("signature") == new_bio_norm:
            old_bio = F.esc(old_bio_raw) or "—"
            new_bio = F.esc(new_bio_raw) or "—"
            alerts.append(f"📝 <b>غيّر البايو (الوصف):</b>\n<b>السابق:</b> <i>{old_bio}</i>\n<b>الجديد:</b> <i>{new_bio}</i>")
        else:
            new_pending["signature"] = new_bio_norm
            cur["signature"] = last.get("signature")

    # 5) Bio Link (Countik does NOT return bioLink - ignore countik deletions! + 2-cycle confirmation)
    if is_countik:
        # Preserve last known bioLink when fetched via countik
        cur["bioLink"] = last.get("bioLink")
    elif "bioLink" in last and last.get("bioLink") != cur.get("bioLink"):
        new_link = cur.get("bioLink")
        if pending.get("bioLink") == new_link:
            if new_link:
                alerts.append(f"🔗 <b>أضاف/غيّر الرابط في البايو:</b>\n{F.esc(new_link)}")
            else:
                alerts.append("🔗 <b>قام بحذف الرابط من البايو.</b>")
        else:
            new_pending["bioLink"] = new_link
            cur["bioLink"] = last.get("bioLink")

    # 6) Avatar (Profile Picture) - Anti-flap CDN key + 2-cycle confirmation
    avatar_changed = False
    old_av = last.get("avatar")
    new_av = cur.get("avatar")
    if old_av and new_av and old_av != new_av:
        if pending.get("avatar") == new_av:
            avatar_changed = True
            alerts.append("🖼 <b>قام بتغيير صورة الملف الشخصي!</b>")
        else:
            new_pending["avatar"] = new_av
            cur["avatar"] = old_av
            cur["avatar_url"] = last.get("avatar_url")

    # 7) Privacy (Public / Private) - Countik does NOT support privacy flag
    if is_countik:
        cur["privateAccount"] = last.get("privateAccount")
    elif last.get("privateAccount") is not None and last.get("privateAccount") != cur.get("privateAccount"):
        new_priv = cur.get("privateAccount")
        if pending.get("privateAccount") == new_priv:
            alerts.append("🔒 <b>حوّل الحساب إلى خاص (Private).</b>" if new_priv else "🔓 <b>حوّل الحساب إلى عام (Public).</b>")
        else:
            new_pending["privateAccount"] = new_priv
            cur["privateAccount"] = last.get("privateAccount")

    # 8) Verification Badge - Countik is not reliable for verified status
    if is_countik:
        cur["verified"] = last.get("verified")
    elif last.get("verified") is not None and last.get("verified") != cur.get("verified"):
        new_ver = cur.get("verified")
        if pending.get("verified") == new_ver:
            alerts.append("✔️ <b>أصبح الحساب موثّقاً رسمياً!</b>" if new_ver else "❌ <b>تمت إزالة علامة التوثيق.</b>")
        else:
            new_pending["verified"] = new_ver
            cur["verified"] = last.get("verified")

    # 9) Followers Count (Anti-spam threshold)
    of, nf = last.get("followerCount") or 0, cur.get("followerCount") or 0
    if of and nf and nf != of:
        diff_f = abs(nf - of)
        threshold_f = max(10, int(of * 0.01)) if of >= 500 else 5
        if diff_f >= threshold_f:
            arrow = "📈" if nf > of else "📉"
            alerts.append(f"{arrow} <b>المتابعون:</b> {nf-of:+,} (الإجمالي الآن: {F.fmt_num(nf)})")
        else:
            cur["followerCount"] = of  # Keep previous count so small changes accumulate

    # 10) Following Count (Anti-spam threshold)
    og, ng = last.get("followingCount") or 0, cur.get("followingCount") or 0
    if og and ng and ng != og:
        diff_g = abs(ng - og)
        if diff_g >= 5:
            alerts.append(f"➡️ <b>قائمة المتابَعين (Following):</b> {ng-og:+,} (الآن {F.fmt_num(ng)})")
        else:
            cur["followingCount"] = og  # Keep previous count until threshold

    # Send text alert if profile changed
    if alerts:
        header = f"🔔 <b>تنبيه مراقبة</b> @{F.esc(uid)}\n━━━━━━━━━━\n"
        try:
            await context.bot.send_message(
                chat, header + "\n\n".join(alerts), parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as e:
            log.warning("alert send failed: %s", e)
            err_str = str(e).lower()
            if "blocked" in err_str or "deactivated" in err_str or "chat not found" in err_str:
                log.info("Auto-pruning dead monitor for user %s", chat)
                try:
                    await db.monitors.delete_many({"telegram_id": chat})
                except Exception:
                    pass
                return

    # If avatar changed, send the new photo directly
    if avatar_changed:
        av_target = p.get("avatar") or cur.get("avatar_url")
        if av_target:
            try:
                b_av = await _download_bytes(av_target)
                if b_av:
                    await context.bot.send_photo(
                        chat,
                        photo=b_av,
                        caption=f"🖼 <b>الصورة الجديدة لملف @{F.esc(uid)} الشخصي:</b>",
                        parse_mode=ParseMode.HTML,
                    )
            except Exception as e:
                log.warning("avatar photo alert failed: %s", e)

    # --- stories: fetch & send new ones directly ---
    try:
        author_id = (p.get("id") if p else None) or (p.get("uid") if p else None)
        stories = await tk.fetch_stories(uid, author_id=author_id)
        known_s = m.get("known_stories")
        if known_s is not None:
            ks = set(known_s)
            new_stories = [s for s in stories if s["id"] not in ks]
            for s in new_stories:
                await _send_media(context, chat, uid, s, "story")
        else:
            # First run: initialize known_stories only; do not send old stories
            new_stories = []
        update["known_stories"] = list(dict.fromkeys((known_s or []) + [s["id"] for s in stories]))[-60:]
    except Exception as e:
        log.warning("story handling failed: %s", e)

    # --- posts: fetch & send new ones directly ONLY IF genuine new post exists or confirmed ---
    if nv > max_v and max_v > 0:
        new_cnt = nv - max_v
        posts = None
        try:
            posts = await tk.fetch_posts(uid, 6)
        except Exception as e:
            log.warning("posts fetch failed: %s", e)

        known_v = m.get("known_videos") or []
        kv = set(known_v)
        new_posts = [pp for pp in (posts or []) if pp.get("id") and pp["id"] not in kv]
        if new_posts:
            # Actual new posts verified! Send them!
            for pp in reversed(new_posts):  # oldest first
                await _send_media(context, chat, uid, pp, "post")
            update["known_videos"] = list(dict.fromkeys(known_v + [pp["id"] for pp in posts if pp.get("id")]))[-80:]
            update["max_video_count"] = nv
        else:
            # No new post returned by fetch_posts (could be CDN glitch or private/repost)
            # Require 2-cycle confirmation before claiming a new video was posted!
            if pending.get("new_video_count") == nv:
                await context.bot.send_message(
                    chat,
                    f"🎬 <b>تنبيه مراقبة: منشور جديد!</b>\n"
                    f"👤 <b>الحساب:</b> @{F.esc(uid)}\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"قام بنشر <b>{new_cnt}</b> فيديو جديد للتو! 🚀\n"
                    f"يمكنك فتح الحساب مباشرة لمشاهدته أو إرسال رابطه لتحميله بدون علامة مائية.",
                    parse_mode=ParseMode.HTML,
                )
                update["max_video_count"] = nv
            else:
                new_pending["new_video_count"] = nv
                cur["videoCount"] = ov  # Hold previous count until confirmed
    elif m.get("max_video_count") is None:
        update["max_video_count"] = max(ov, nv)
    elif m.get("known_videos") is None:
        update["known_videos"] = []

    update["last"] = cur
    update["pending_changes"] = new_pending
    await db.monitors.update_one({"_id": m["_id"]}, {"$set": update})


_MONITOR_RUNNING = False


async def monitor_job(context: ContextTypes.DEFAULT_TYPE):
    global _MONITOR_RUNNING
    if _MONITOR_RUNNING:
        log.info("Monitor job already running, skipping overlapping run.")
        return
    _MONITOR_RUNNING = True
    try:
        mons = await db.monitors.find({}).to_list(10000)
        if not mons:
            return
        sem = asyncio.Semaphore(5)

        async def worker(m):
            async with sem:
                try:
                    await asyncio.wait_for(_process_single_monitor(context, m), timeout=25.0)
                except Exception as e:
                    log.warning("monitor job worker error for %s: %s", m.get("uniqueId"), e)
                await asyncio.sleep(0.05)

        await asyncio.gather(*(worker(m) for m in mons), return_exceptions=True)
    except Exception as e:
        log.warning("monitor job error: %s", e)
    finally:
        _MONITOR_RUNNING = False


# ------------------------- settings & forced subscription -------------------------
def is_admin(tid: int) -> bool:
    return tid in ADMIN_IDS


_settings_cache: dict = {"_id": "settings", "forced_channels": []}
_settings_cache_time: float = 0.0

async def get_settings() -> dict:
    global _settings_cache, _settings_cache_time
    import time
    t_now = time.time()
    if t_now - _settings_cache_time < 60:
        return _settings_cache
    try:
        s = await db.settings.find_one({"_id": "settings"})
        _settings_cache = s or {"_id": "settings", "forced_channels": []}
        _settings_cache_time = t_now
    except Exception:
        pass
    return _settings_cache


def is_bot_target(ch: str) -> bool:
    clean = ch.strip().rstrip("/").split("/")[-1].lstrip("@").lower()
    return clean.endswith("bot")


async def ensure_subscribed(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    is_checksub: bool = False,
) -> bool:
    if not is_private_chat(update) or not update.effective_user:
        return False
    tid = update.effective_user.id
    if is_admin(tid):
        return True

    t_now = time.time()
    # Micro-cache (10 seconds only) to prevent Telegram flood limits during rapid double-clicks, while preventing users from leaving and using the bot
    if not is_checksub and _SUB_CACHE.get(tid, 0.0) > t_now:
        return True

    s = await get_settings()
    chans = s.get("forced_channels") or []
    if not chans:
        _SUB_CACHE[tid] = t_now + 10
        return True

    # Retrieve or initialize verified bots for this user
    verified_bots = context.user_data.get("verified_bots") if (context and context.user_data is not None) else None
    if verified_bots is None:
        try:
            u = await db.users.find_one({"telegram_id": tid}, {"verified_bots": 1})
            verified_bots = set(u.get("verified_bots", [])) if u else set()
        except Exception:
            verified_bots = set()
        if context and context.user_data is not None:
            context.user_data["verified_bots"] = verified_bots

    # If user pressed "تحقّقت" (checksub callback), mark all required bots as verified
    if is_checksub:
        for ch in chans:
            if is_bot_target(ch):
                clean_bot = ch.strip().rstrip("/").split("/")[-1].lstrip("@").lower()
                verified_bots.add(clean_bot)
                asyncio.create_task(_bg_verify_bot_user(tid, clean_bot))

    missing = []
    for ch in chans:
        clean_ch = ch.strip().rstrip("/").split("/")[-1].lstrip("@")
        if is_bot_target(ch):
            if clean_ch.lower() not in verified_bots:
                missing.append((ch, "bot", clean_ch))
        else:
            try:
                mem = await context.bot.get_chat_member(ch, tid)
                # Strict check: User MUST be creator, administrator, or active member.
                # If they left, got kicked, or are not a member, immediately block!
                if mem.status not in ("creator", "administrator", "member"):
                    missing.append((ch, "channel", clean_ch))
            except Exception as e_mem:
                log.warning("get_chat_member error for chat %s, user %s: %s", ch, tid, e_mem)
                missing.append((ch, "channel", clean_ch))

    if not missing:
        _SUB_CACHE[tid] = t_now + 10  # Only valid for 10 seconds before re-verifying
        return True

    kb = []
    for ch, kind, clean in missing:
        if ch.startswith("http"):
            target_url = ch
        else:
            target_url = f"https://t.me/{clean}"

        if kind == "bot":
            kb.append([InlineKeyboardButton(f"🤖 دخول البوت: @{clean}", url=f"{target_url}?start=tokspy")])
        elif kind == "group" or "group" in clean.lower() or "قروب" in clean:
            kb.append([InlineKeyboardButton(f"👥 انضم للقروب: @{clean}", url=target_url)])
        else:
            kb.append([InlineKeyboardButton(f"📢 اشترك بالقناة: @{clean}", url=target_url)])

    kb.append([InlineKeyboardButton("✅ تم الاشتراك — تفعيل البوت", callback_data="checksub")])
    
    has_bot = any(m[1] == "bot" for m in missing)
    if has_bot:
        prompt_txt = (
            "🔒 <b>تفعيل البوت مطلوب</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "لاستخدام ميزات البوت مجاناً، يرجى أولاً إتمام الاشتراك أو الدخول للبوت والضغط على (<b>ابدأ / Start</b>):\n\n"
            "ثم اضغط على زر <b>«✅ تم الاشتراك — تفعيل البوت»</b> أدناه للمتابعة مباشرة."
        )
    else:
        prompt_txt = (
            "🔒 <b>الاشتراك الإجباري مطلوب</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "لاستخدام ميزات البوت مجاناً، يرجى أولاً الاشتراك في القناة أو القروب المطلوب أدناه:\n\n"
            "ثم اضغط على زر <b>«✅ تم الاشتراك — تفعيل البوت»</b> أدناه للمتابعة مباشرة."
        )
    markup = InlineKeyboardMarkup(kb)

    if update.callback_query and update.callback_query.message:
        try:
            await update.callback_query.message.edit_text(prompt_txt, parse_mode=ParseMode.HTML, reply_markup=markup)
        except Exception:
            pass
    elif update.effective_message:
        try:
            await update.effective_message.reply_text(prompt_txt, parse_mode=ParseMode.HTML, reply_markup=markup)
        except Exception:
            pass
    return False


# ------------------------- admin panel -------------------------
def admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 الإحصائيات الشاملة", callback_data="adm:stats"),
         InlineKeyboardButton("📢 إذاعة جماعية", callback_data="adm:broadcast")],
        [InlineKeyboardButton("🔒 الاشتراك الإجباري", callback_data="adm:forced"),
         InlineKeyboardButton("🔄 تحديث اللوحة", callback_data="adm:home")],
        [InlineKeyboardButton("🏭 مصنع البوتات (إنشاء وإدارة النسخ)", callback_data="factory:dashboard")],
        [InlineKeyboardButton("🔙 العودة للرئيسية", callback_data="back_home")]
    ])


async def _stats_counts():
    tz = timezone(timedelta(hours=3))  # UTC+3 local time (Baghdad / Riyadh)
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)

    today_00_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    today_00_utc = today_00_local.astimezone(timezone.utc)

    yesterday_00_local = today_00_local - timedelta(days=1)
    yesterday_00_utc = yesterday_00_local.astimezone(timezone.utc)
    yesterday_end_utc = today_00_utc

    last_24h_utc = now_utc - timedelta(hours=24)
    last_7d_utc = now_utc - timedelta(days=7)
    month_00_local = today_00_local.replace(day=1)
    month_00_utc = month_00_local.astimezone(timezone.utc)

    total_users = await db.users.count_documents({})
    users_today = await db.users.count_documents({"joined_at": {"$gte": today_00_utc.isoformat()}})
    users_yesterday = await db.users.count_documents({
        "joined_at": {"$gte": yesterday_00_utc.isoformat(), "$lt": yesterday_end_utc.isoformat()}
    })
    users_7d = await db.users.count_documents({"joined_at": {"$gte": last_7d_utc.isoformat()}})
    users_month = await db.users.count_documents({"joined_at": {"$gte": month_00_utc.isoformat()}})

    # Snapshots / Account Scans
    total_snaps = await db.snapshots.count_documents({})
    snaps_today = await db.snapshots.count_documents({"ts": {"$gte": today_00_utc.isoformat()}})
    snaps_yesterday = await db.snapshots.count_documents({
        "ts": {"$gte": yesterday_00_utc.isoformat(), "$lt": yesterday_end_utc.isoformat()}
    })

    # Monitors & Active users
    total_monitors = await db.monitors.count_documents({})
    mon_users = await db.monitors.distinct("telegram_id")
    mon_users_cnt = len(mon_users)

    searched_users = await db.users.distinct("telegram_id", {
        "$or": [
            {"searches": {"$gt": 0}},
            {"actions_count": {"$gt": 0}},
            {"last_active": {"$exists": True}}
        ]
    })
    active_users_cnt = len(set(searched_users).union(set(mon_users)))

    return {
        "total_users": total_users,
        "active_users": active_users_cnt,
        "mon_users_cnt": mon_users_cnt,
        "users_today": users_today,
        "users_yesterday": users_yesterday,
        "users_7d": users_7d,
        "users_month": users_month,
        "total_snaps": total_snaps,
        "snaps_today": snaps_today,
        "snaps_yesterday": snaps_yesterday,
        "total_monitors": total_monitors,
    }


async def admin_stats_text() -> str:
    s = await _stats_counts()

    return (
        "🛠 <b>لوحة التحكم — الإحصائيات الشاملة</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>إجمالي المشتركين المسجلين:</b> <code>{s['total_users']:,}</code> مستخدم\n"
        f"⚡ <b>المستخدمين المتفاعلين فعلياً:</b> <code>{s['active_users']:,}</code> مستخدم (استخدموا ميزات البوت)\n\n"
        f"📈 <b>حركة المشتركين الجدد:</b>\n"
        f"• 📅 <b>اليوم (منذ 12:00 ص):</b> <code>{s['users_today']:,}</code> مستخدم جديد\n"
        f"• 📆 <b>أمس:</b> <code>{s['users_yesterday']:,}</code> مستخدم\n"
        f"• 🗓 <b>آخر 7 أيام:</b> <code>{s['users_7d']:,}</code> مستخدم\n"
        f"• 📊 <b>هذا الشهر:</b> <code>{s['users_month']:,}</code> مستخدم\n\n"
        f"⚡ <b>نشاط البوت وعمليات الفحص:</b>\n"
        f"• 🔍 <b>إجمالي عمليات الفحص:</b> <code>{s['total_snaps']:,}</code> فحص\n"
        f"• 🔎 <b>فحوصات اليوم:</b> <code>{s['snaps_today']:,}</code> فحص (أمس: <code>{s['snaps_yesterday']:,}</code>)\n"
        f"• 🔔 <b>حسابات تحت المراقبة (24/7):</b> <code>{s['total_monitors']}</code> حساب (لـ <code>{s['mon_users_cnt']}</code> مستخدم)"
    )


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    target = update.callback_query.message if update.callback_query else update.message
    if not is_admin(tid):
        return
    await target.reply_text(await admin_stats_text(), parse_mode=ParseMode.HTML, reply_markup=admin_kb())


async def admin_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    if not is_admin(tid):
        return
    await admin_panel(update, context)


async def _broadcast_worker(bot, admin_chat_id: int, status_msg_id: int, source_chat_id: int, source_msg_id: int, text_fallback: str):
    import time
    users = await db.users.find({}, {"telegram_id": 1}).to_list(100000)
    total = len(users)
    sent = 0
    blocked = 0
    last_update = time.time()

    for i, u in enumerate(users):
        t_user = u.get("telegram_id")
        if not is_private_target_chat_id(t_user):
            continue
        try:
            if source_chat_id and source_msg_id:
                await bot.copy_message(chat_id=t_user, from_chat_id=source_chat_id, message_id=source_msg_id)
            else:
                await bot.send_message(chat_id=t_user, text=text_fallback, parse_mode=ParseMode.HTML)
            sent += 1
            await asyncio.sleep(0.04)  # ~25 msg/sec to prevent hitting Telegram rate limits
        except RetryAfter as e:
            log.warning("Broadcast FloodControl hit, waiting %s seconds", e.retry_after)
            await asyncio.sleep(e.retry_after + 0.5)
            try:
                if source_chat_id and source_msg_id:
                    await bot.copy_message(chat_id=t_user, from_chat_id=source_chat_id, message_id=source_msg_id)
                else:
                    await bot.send_message(chat_id=t_user, text=text_fallback, parse_mode=ParseMode.HTML)
                sent += 1
            except Exception:
                blocked += 1
        except Exception:
            blocked += 1

        if (i + 1) % 250 == 0 or (time.time() - last_update > 6):
            last_update = time.time()
            try:
                pct = int(((i + 1) / total) * 100) if total else 0
                await bot.edit_message_text(
                    chat_id=admin_chat_id,
                    message_id=status_msg_id,
                    text=(
                        f"⏳ <b>جاري إرسال الإذاعة الجماعية...</b>\n\n"
                        f"📊 التقدّم: <b>{sent} / {total}</b> مستخدم\n"
                        f"🚫 المحظورين/الملغيين: {blocked}\n"
                        f"⏱ نسبة الإنجاز: {pct}%"
                    ),
                    parse_mode=ParseMode.HTML
                )
            except Exception:
                pass

    try:
        await bot.edit_message_text(
            chat_id=admin_chat_id,
            message_id=status_msg_id,
            text=(
                f"✅ <b>اكتملت الإذاعة الجماعية بنجاح!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👥 إجمالي المستهدفين: <b>{total}</b> مستخدم\n"
                f"📤 تم التسليم بنجاح: <b>{sent}</b> مستخدم\n"
                f"🚫 حسابات محظورة/ملغية: <b>{blocked}</b>"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=admin_kb()
        )
    except Exception:
        try:
            await bot.send_message(
                chat_id=admin_chat_id,
                text=f"✅ اكتملت الإذاعة الجماعية بنجاح!\n\nتم الإرسال إلى {sent} من أصل {total} مستخدم.",
                reply_markup=admin_kb()
            )
        except Exception:
            pass


async def _do_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    tid = update.effective_user.id
    source_chat_id = update.effective_chat.id
    source_msg_id = msg.message_id
    text_fallback = (msg.text or msg.caption or "").strip()

    status_msg = await msg.reply_text(
        "🚀 <b>جاري بدء الإذاعة الجماعية...</b>\nيرجى الانتظار، سيتم إشعارك بالتقدّم مباشرة.",
        parse_mode=ParseMode.HTML
    )

    asyncio.create_task(
        _broadcast_worker(context.bot, tid, status_msg.message_id, source_chat_id, source_msg_id, text_fallback)
    )


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    if not is_admin(tid):
        return
    ADMIN_SESSIONS.add(tid)
    context.user_data["await"] = "broadcast"
    await update.effective_message.reply_text(
        "📢 <b>قسم الإذاعة الجماعية</b>\n\n"
        "أرسل الآن الرسالة (نص، صورة، فيديو، أو رسالة محولة) التي تريد إذاعتها لكل مستخدمي البوت:",
        parse_mode=ParseMode.HTML
    )


async def factory_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    if not is_admin(tid):
        return
    import factory.factory_bot as fb
    return await fb.start_handler(update, context)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    tid = update.effective_user.id
    if not is_admin(tid):
        return
    ADMIN_SESSIONS.add(tid)
    await admin_panel(update, context)


async def _add_channel(update: Update, context: ContextTypes.DEFAULT_TYPE, ch: str):
    ch = ch.strip()
    if ch.startswith("https://t.me/"):
        target = ch.split("t.me/")[1].strip("/")
        if not target.startswith("+") and not target.startswith("joinchat/"):
            ch = "@" + target
    elif not ch.startswith("@") and not ch.startswith("-100") and not ch.startswith("+"):
        ch = "@" + ch

    chat_title = ch
    chat_type = "القناة/القروب"
    bot_is_admin = False
    try:
        chat_obj = await context.bot.get_chat(ch)
        chat_title = chat_obj.title or ch
        if chat_obj.type in ("group", "supergroup"):
            chat_type = "القروب"
        elif chat_obj.type == "channel":
            chat_type = "القناة"
        
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat_obj.id, me.id)
        if member.status in ("administrator", "creator"):
            bot_is_admin = True
    except Exception as e:
        log.warning("get_chat check warning for %s: %s", ch, e)

    s = await get_settings()
    chans = s.get("forced_channels") or []
    if ch not in chans:
        chans.append(ch)
    global _settings_cache_time
    _settings_cache_time = 0
    _SUB_CACHE.clear()
    await db.settings.update_one({"_id": "settings"}, {"$set": {"forced_channels": chans}}, upsert=True)

    clean = ch.strip().rstrip("/").split("/")[-1].lstrip("@").lower()
    if clean.endswith("bot"):
        msg = (
            f"✅ أُضيف البوت <b>{ch}</b> إلى الاشتراك الإجباري بنجاح!\n"
            f"ℹ️ سيطلب البوت من المستخدمين الدخول للبوت والضغط على ابدأ، ثم العودة وتأكيد التحقق."
        )
    elif bot_is_admin:
        msg = (
            f"✅ أُضيف {chat_type} <b>{chat_title}</b> ({ch}) إلى الاشتراك الإجباري بنجاح!\n"
            f"🛡 تم التأكد من أن البوت <b>مشرف (أدمن)</b> فيه وجاهز للتحقق من انضمام الأعضاء."
        )
    else:
        msg = (
            f"✅ أُضيف {chat_type} <b>{chat_title}</b> ({ch}) إلى الاشتراك الإجباري.\n\n"
            f"⚠️ <b>تنبيه هام جداً:</b> البوت ليس مشرفاً حالياً داخل {chat_type}! تأكّد من رفع البوت <b>مشرفاً (أدمن)</b> داخل {chat_type} ليتمكن من فحص اشتراك المستخدمين."
        )
    await update.effective_message.reply_text(
        msg,
        parse_mode=ParseMode.HTML, reply_markup=admin_kb(),
    )


async def _do_grant(update: Update, context: ContextTypes.DEFAULT_TYPE, txt: str):
    parts = txt.split()
    if len(parts) < 2:
        return await update.effective_message.reply_text("الصيغة: <code>الآيدي عدد_الأيام</code> أو <code>الآيدي life</code>", parse_mode=ParseMode.HTML)
    try:
        target = int(parts[0])
        days = None if parts[1].lower() in ("life", "دائم", "مدى") else int(parts[1])
    except ValueError:
        return await update.effective_message.reply_text("❌ صيغة غير صحيحة.")
    await grant_vip(target, days)
    await update.effective_message.reply_text(f"✅ مُنح VIP للمستخدم {target}.", reply_markup=admin_kb())


# ------------------------- main -------------------------
async def _preload_known_users():
    """Load existing users into in-memory set to prevent database queries during /start."""
    try:
        count = 0
        async for doc in db.users.find({}, {"telegram_id": 1}):
            tid = doc.get("telegram_id")
            if tid:
                KNOWN_USERS.add(tid)
                count += 1
        log.info("Preloaded %d known users into fast-path memory cache", count)
    except Exception as e:
        log.warning("Failed preloading users: %s", e)


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Gracefully handle Telegram FloodControl (429) and network timeouts without crashing."""
    err = context.error
    if isinstance(err, RetryAfter):
        log.warning("Telegram FloodControl: Retrying after %s seconds", err.retry_after)
        await asyncio.sleep(err.retry_after)
    elif isinstance(err, (TimedOut, NetworkError)):
        log.warning("Telegram network glitch: %s", err)
    elif isinstance(err, Conflict):
        log.warning("Telegram polling conflict (temporary drain delay): %s. Pausing 10s...", err)
        await asyncio.sleep(10)
    else:
        log.error("Unhandled exception: %s", err, exc_info=err)

    if isinstance(update, Update):
        if not is_private_chat(update):
            return
        if update.callback_query:
            try:
                await update.callback_query.answer("⚠️ حدث خطأ مؤقت، يرجى إعادة المحاولة.", show_alert=False)
            except Exception:
                pass
        elif update.effective_message:
            try:
                await update.effective_message.reply_text("⚠️ حدث خطأ مؤقت أثناء معالجة الطلب، يرجى إرسال /start للمتابعة.")
            except Exception:
                pass


_WEBHOOK_APPS: dict[str, tuple[Application, asyncio.AbstractEventLoop, str, str]] = {}
_RUNTIME_WEBHOOK_SECRET: str = ""
_NON_PRIVATE_CHAT_FIELDS = (
    "message",
    "edited_message",
    "channel_post",
    "edited_channel_post",
    "my_chat_member",
    "chat_member",
    "message_reaction",
    "message_reaction_count",
    "chat_boost",
    "removed_chat_boost",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
)


def get_webhook_secret() -> str:
    """Return configured Telegram webhook secret or per-process generated secret."""
    global _RUNTIME_WEBHOOK_SECRET
    env_sec = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if env_sec:
        return env_sec
    if not _RUNTIME_WEBHOOK_SECRET:
        _RUNTIME_WEBHOOK_SECRET = secrets.token_urlsafe(32)
    return _RUNTIME_WEBHOOK_SECRET


def _payload_chat_is_non_private(obj: dict) -> bool:
    chat = obj.get("chat") if isinstance(obj, dict) else None
    if not isinstance(chat, dict):
        return False
    ctype = chat.get("type")
    if ctype and ctype != "private":
        return True
    cid = chat.get("id")
    return cid is not None and not is_private_target_chat_id(cid)


def _is_channel_join_request(update: Any) -> bool:
    cjr = getattr(update, "chat_join_request", None)
    if cjr is None:
        return False
    chat = getattr(cjr, "chat", None)
    ctype = getattr(getattr(chat, "type", None), "value", getattr(chat, "type", None))
    return ctype == "channel"


def is_non_private_webhook_payload(payload: dict) -> bool:
    """Return True if a raw Telegram webhook update payload targets a non-private chat (excluding channel join requests)."""
    if not isinstance(payload, dict):
        return False
    for key in _NON_PRIVATE_CHAT_FIELDS:
        if _payload_chat_is_non_private(payload.get(key)):
            return True
    cb = payload.get("callback_query")
    if isinstance(cb, dict) and _payload_chat_is_non_private(cb.get("message")):
        return True
    cjr = payload.get("chat_join_request")
    if isinstance(cjr, dict):
        chat = cjr.get("chat")
        ctype = chat.get("type") if isinstance(chat, dict) else None
        if ctype != "channel":
            return True
    iq = payload.get("inline_query")
    if isinstance(iq, dict):
        iq_ctype = iq.get("chat_type")
        if iq_ctype and iq_ctype != "sender":
            return True
    return False


async def block_non_private_updates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Root dispatcher gatekeeper: mute all non-private / group events (joins, leaves, messages, callbacks)."""
    if update is None:
        raise ApplicationHandlerStop()
    if getattr(update, "chat_join_request", None) is not None:
        if _is_channel_join_request(update):
            return
        chat = getattr(update.chat_join_request, "chat", None)
        log.info(
            "🔇 Muted non-channel join request in chat=%s type=%s",
            getattr(chat, "id", None),
            getattr(chat, "type", None),
        )
        raise ApplicationHandlerStop()
    if not is_private_chat(update):
        chat = getattr(update, "effective_chat", None)
        log.info(
            "🔇 Muted non-private update in chat=%s type=%s",
            getattr(chat, "id", None),
            getattr(chat, "type", None),
        )
        raise ApplicationHandlerStop()
    msg = getattr(update, "message", None)
    if msg is not None and (getattr(msg, "new_chat_members", None) or getattr(msg, "left_chat_member", None)):
        raise ApplicationHandlerStop()
    if msg is None and getattr(update, "callback_query", None) is None:
        raise ApplicationHandlerStop()


async def _safe_process_webhook_update(target_app: Application, payload: dict):
    try:
        upd = Update.de_json(payload, target_app.bot)
        if not upd:
            return
        if upd.chat_join_request is not None:
            if not _is_channel_join_request(upd):
                return
        elif not is_private_chat(upd):
            return
        await target_app.process_update(upd)
    except Exception as e:
        log.warning("Webhook update processing error: %s", e, exc_info=True)


def dispatch_webhook_update(bot_id: str, payload: dict) -> str:
    """Dispatch a verified Telegram webhook update to a registered muted bot Application."""
    entry = _WEBHOOK_APPS.get(str(bot_id))
    if not entry:
        return "not_found"
    if is_non_private_webhook_payload(payload):
        log.info("🔇 Muted non-private webhook update for bot_id=%s", bot_id)
        return "muted_non_private"
    target_app, loop, _, _ = entry
    asyncio.run_coroutine_threadsafe(_safe_process_webhook_update(target_app, payload), loop)
    return "queued"


async def _configure_scoped_commands(target_bot):
    """Clear group/default command scopes and register private-only commands."""
    install_group_mute_guard(target_bot)
    try:
        await target_bot.delete_my_commands(scope=BotCommandScopeDefault())
        await target_bot.delete_my_commands(scope=BotCommandScopeAllGroupChats())
        await target_bot.delete_my_commands(scope=BotCommandScopeAllChatAdministrators())
        await target_bot.set_my_commands(commands=i18n.BOT_COMMANDS["ar"], scope=BotCommandScopeAllPrivateChats())
        await target_bot.set_chat_menu_button(menu_button=MenuButtonCommands())

        for adm_id in ADMIN_IDS:
            try:
                await target_bot.set_my_commands(
                    commands=i18n.ADMIN_COMMANDS["ar"],
                    scope=BotCommandScopeChat(chat_id=adm_id)
                )
            except Exception as e_adm:
                log.warning("Could not set admin commands for %s: %s", adm_id, e_adm)
        log.info("Commands and menu button registered successfully (scoped).")
    except Exception as e:
        log.warning("Menu / commands registration notice: %s", e)


async def _start_extra_webhook_apps(host_bot_id: int | None):
    """Initialize muted webhook Applications for any EXTRA_WEBHOOK_BOT_TOKENS."""
    raw_tokens = os.environ.get("EXTRA_WEBHOOK_BOT_TOKENS", "").strip()
    if not raw_tokens:
        return
    base_url = (os.environ.get("WEBHOOK_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if not base_url:
        log.warning("EXTRA_WEBHOOK_BOT_TOKENS set without WEBHOOK_BASE_URL/RENDER_EXTERNAL_URL; skipping webhooks.")
        return
    secret = get_webhook_secret()
    loop = asyncio.get_running_loop()
    tokens = [t.strip() for t in re.split(r"[\s,;]+", raw_tokens) if ":" in t]
    for tok in tokens:
        bid = tok.split(":", 1)[0].strip()
        if not bid or (host_bot_id is not None and bid == str(host_bot_id)) or bid in _WEBHOOK_APPS:
            continue
        try:
            extra_app = build_application(token=tok, register_jobs=False, attach_lifecycle=False)
            await extra_app.initialize()
            await _configure_scoped_commands(extra_app.bot)
            await extra_app.start()
            wh_url = f"{base_url}/tg/webhook/{bid}"
            await extra_app.bot.set_webhook(
                url=wh_url,
                secret_token=secret,
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
            )
            _WEBHOOK_APPS[bid] = (extra_app, loop, tok, wh_url)
            log.info("Registered muted webhook bot_id=%s -> %s", bid, wh_url)
        except Exception as e_wh:
            log.warning("Failed to start extra webhook bot_id=%s: %s", bid, e_wh)


async def _ensure_extra_webhooks_job(context: ContextTypes.DEFAULT_TYPE):
    """Periodically ensure external legacy pollers have not cleared extra bot webhooks."""
    if not _WEBHOOK_APPS:
        return
    secret = get_webhook_secret()
    for bid, (extra_app, _, _, wh_url) in list(_WEBHOOK_APPS.items()):
        try:
            info = await extra_app.bot.get_webhook_info()
            if (getattr(info, "url", None) or "").rstrip("/") != wh_url.rstrip("/"):
                log.warning("Re-asserting muted webhook for bot_id=%s (was %r)", bid, getattr(info, "url", None))
                await extra_app.bot.set_webhook(
                    url=wh_url,
                    secret_token=secret,
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=False,
                )
        except Exception as e_chk:
            log.warning("Webhook watchdog notice for bot_id=%s: %s", bid, e_chk)


async def _post_init(app: Application):
    install_group_mute_guard(app.bot)
    init_db()
    try:
        await asyncio.gather(
            db.users.create_index("telegram_id", unique=True, background=True),
            db.monitors.create_index([("telegram_id", 1), ("uniqueId", 1)], unique=True, background=True),
            db.monitors.create_index("uniqueId", background=True),
            db.snapshots.create_index([("uniqueId", 1), ("ts", -1)], background=True),
            db.audio_cache.create_index("video_id", unique=True, background=True),
            db.media_cache.create_index("post_id", unique=True, background=True),
            return_exceptions=True
        )
        log.info("MongoDB indexes verified / ensured.")
    except Exception as e_idx:
        log.warning("MongoDB index creation notice: %s", e_idx)

    await _preload_known_users()
    await _configure_scoped_commands(app.bot)
    try:
        me = await app.bot.get_me()
        host_bot_id = me.id
    except Exception:
        host_bot_id = None
    await _start_extra_webhook_apps(host_bot_id)


async def _post_shutdown(app: Application):
    for bid, (extra_app, _, _, _) in list(_WEBHOOK_APPS.items()):
        try:
            await extra_app.stop()
            await extra_app.shutdown()
        except Exception as e_sd:
            log.warning("Shutdown notice for extra webhook bot_id=%s: %s", bid, e_sd)
    _WEBHOOK_APPS.clear()


def build_application(
    token: str = None,
    register_jobs: bool = True,
    attach_lifecycle: bool = True,
) -> Application:
    """Build a group-muted TikTok bot Application for polling or webhook mode."""
    tok = (token or BOT_TOKEN or os.environ.get("BOT_TOKEN", "")).strip()
    httpx_req = HTTPXRequest(
        connection_pool_size=30,
        pool_timeout=15.0,
        connect_timeout=5.0,
        read_timeout=30.0,
        write_timeout=15.0,
        http_version="1.1",
        httpx_kwargs={"verify": False},
    )
    get_updates_req = HTTPXRequest(
        connection_pool_size=4,
        pool_timeout=15.0,
        connect_timeout=15.0,
        read_timeout=45.0,
        write_timeout=15.0,
        http_version="1.1",
        httpx_kwargs={"verify": False},
    )
    builder = (
        ApplicationBuilder()
        .token(tok)
        .request(httpx_req)
        .get_updates_request(get_updates_req)
        .concurrent_updates(256)
    )
    if attach_lifecycle:
        builder = builder.post_init(_post_init).post_shutdown(_post_shutdown)
    app: Application = builder.build()
    install_group_mute_guard(app.bot)
    app.add_error_handler(global_error_handler)
    app.add_handler(TypeHandler(Update, block_non_private_updates), group=-1)
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("factory", factory_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("admin", admin_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("panel", admin_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("bc", broadcast_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("lang", lang_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("support", support_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("vip", show_vip, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("dev", support_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("invite", show_invite, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("agency", agency_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(ChatJoinRequestHandler(on_join_request))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, router))

    if register_jobs:
        app.job_queue.run_repeating(monitor_job, interval=180, first=10)
        app.job_queue.run_repeating(impersonation_job, interval=6 * 3600, first=300)
        app.job_queue.run_repeating(weekly_report_job, interval=7 * 24 * 3600, first=600)
        if os.environ.get("EXTRA_WEBHOOK_BOT_TOKENS", "").strip():
            app.job_queue.run_repeating(_ensure_extra_webhooks_job, interval=120, first=60)
    return app


def main(token: str = None, db_name: str = None):
    global BOT_TOKEN
    if token:
        BOT_TOKEN = token
        os.environ["BOT_TOKEN"] = token
    if db_name:
        os.environ["DB_NAME"] = db_name

    instance_log = os.environ.get("INSTANCE_LOG_FILE")
    if instance_log:
        try:
            from logging.handlers import RotatingFileHandler
            os.makedirs(os.path.dirname(instance_log), exist_ok=True)
            rf_h = RotatingFileHandler(instance_log, maxBytes=3 * 1024 * 1024, backupCount=2, encoding="utf-8")
            rf_h.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
            logging.getLogger().addHandler(rf_h)
            log.info("Attached per-instance file logger: %s", instance_log)
        except Exception as e_log:
            log.warning("Could not set up instance log file: %s", e_log)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    init_db(force=True, custom_db_name=db_name)
    app = build_application(token=BOT_TOKEN, register_jobs=True, attach_lifecycle=True)

    log.info("Bot starting (high-concurrency polling)...")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
        timeout=20,
        poll_interval=1.0,
        bootstrap_retries=-1,
        stop_signals=None,
        close_loop=False
    )


if __name__ == "__main__":
    main()