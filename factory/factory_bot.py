"""
Telegram Bot Factory - Admin Telegram Interface
Provides an interactive dashboard for provisioning, managing, and monitoring
isolated TikTok Bot instances on the same server.
"""
import sys
import os
import math
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Any

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllPrivateChats,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory.config import (
    FACTORY_BOT_TOKEN,
    ADMIN_IDS,
    MAX_INSTANCES,
    encrypt_token,
    mask_token,
    is_admin,
)
from factory.token_manager import validate_token_api, clear_bot_webhook
from factory.database_manager import (
    async_register_bot,
    async_get_bot,
    async_get_all_bots,
    async_get_factory_stats,
    async_get_bot_db_stats,
    async_delete_bot,
    async_update_bot_status,
)
from factory.runtime_manager import (
    start_instance,
    stop_instance,
    restart_instance,
    is_instance_running,
    read_instance_logs,
    start_all_instances,
    stop_all_instances,
)
from factory.monitoring import (
    get_server_metrics,
    get_process_metrics,
    format_uptime,
)
from group_guard import is_private_chat, install_group_mute_guard

log = logging.getLogger("factory.bot")

# User state storage for wizards
USER_STATES: Dict[int, str] = {}
PAGE_SIZE = 5


# ------------------------- Helper Formatters ------------------------- #

def get_status_badge(status: str) -> str:
    if status == "running":
        return "🟢 نشط"
    elif status == "stopped":
        return "🔴 متوقف"
    elif status == "error":
        return "⚠️ خطأ"
    return "⚪ غير معروف"


def build_dashboard_text(stats: Dict[str, int], server_info: Dict[str, Any]) -> str:
    total = stats.get("total", 0)
    running = stats.get("running", 0)
    stopped = stats.get("stopped", 0)
    error = stats.get("error", 0)

    cpu = server_info.get("cpu_percent", 0.0)
    ram_used = server_info.get("ram_used_mb", 0.0)
    ram_total = server_info.get("ram_total_mb", 0.0)
    ram_pct = server_info.get("ram_percent", 0.0)
    disk_pct = server_info.get("disk_percent", 0.0)
    uptime_str = format_uptime(server_info.get("uptime_seconds", 0))

    text = (
        "🏭 **مصنع بوتات تيك توك | Telegram Bot Factory**\n"
        "──────────────────────\n"
        "مرحباً بك في لوحة القيادة المركزية لإدارة وتشغيل نسخ بوت تيك توك المستقلة.\n\n"
        "📊 **إحصائيات البوتات:**\n"
        f"• إجمالي البوتات: `{total}` / `{MAX_INSTANCES}`\n"
        f"• 🟢 قيد التشغيل: `{running}`\n"
        f"• 🔴 متوقفة: `{stopped}`\n"
        f"• ⚠️ أخطاء تشغيل: `{error}`\n\n"
        "💻 **موارد السيرفر:**\n"
        f"• المعالج (CPU): `{cpu}%`\n"
        f"• الذاكرة (RAM): `{ram_used:.0f}` / `{ram_total:.0f} MB` (`{ram_pct}%`)\n"
        f"• مساحة القرص: `{disk_pct}%` مستهلك\n"
        f"• مدة عمل السيرفر: `{uptime_str}`\n"
        "──────────────────────\n"
        "اختر الإجراء المطلوب من الأزرار أدناه:"
    )
    return text


def build_dashboard_keyboard() -> InlineKeyboardMarkup:
    kb = [
        [
            InlineKeyboardButton("➕ إنشاء بوت جديد", callback_data="factory:new_bot")
        ],
        [
            InlineKeyboardButton("📋 قائمة البوتات", callback_data="factory:list_bots:0"),
            InlineKeyboardButton("📊 مراقبة السيرفر", callback_data="factory:server_metrics")
        ],
        [
            InlineKeyboardButton("▶️ تشغيل الكل", callback_data="factory:start_all"),
            InlineKeyboardButton("⏹️ إيقاف الكل", callback_data="factory:stop_all")
        ],
        [
            InlineKeyboardButton("🔄 تحديث اللوحة", callback_data="factory:refresh_dashboard")
        ],
        [
            InlineKeyboardButton("🔙 العودة للوحة الإدارة الرئيسية", callback_data="adm:home")
        ]
    ]
    return InlineKeyboardMarkup(kb)


# ------------------------- Handlers ------------------------- #

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Factory admin entry point."""
    if not is_private_chat(update):
        return
    user = update.effective_user
    if not user or not is_admin(user.id):
        await update.effective_message.reply_text(
            f"⛔ عذراً! هذا المصنع مخصص للمطور والمسؤولين فقط.\nمعرفك: `{user.id if user else 'N/A'}`",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    USER_STATES.pop(user.id, None)
    stats = await async_get_factory_stats()
    server_info = get_server_metrics()
    text = build_dashboard_text(stats, server_info)
    keyboard = build_dashboard_keyboard()

    await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)


async def cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel current operation."""
    if not is_private_chat(update):
        return
    user = update.effective_user
    if not user or not is_admin(user.id):
        return

    USER_STATES.pop(user.id, None)
    await update.effective_message.reply_text("✅ تم إلغاء العملية والعودة للوضع الطبيعي.")
    await start_handler(update, context)


async def message_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles text messages, mainly the Bot Token submission wizard."""
    if not is_private_chat(update):
        return
    user = update.effective_user
    msg = update.effective_message
    if not user or not is_admin(user.id) or not msg or not msg.text:
        return

    state = USER_STATES.get(user.id)

    if state == "AWAITING_TOKEN":
        token_candidate = msg.text.strip()
        status_msg = await msg.reply_text("⏳ **جارِ فحص التوكن والاتصال بخوادم تيليجرام...**", parse_mode=ParseMode.MARKDOWN)

        # 1. Validate token with Telegram Bot API
        validation = await validate_token_api(token_candidate)
        if not validation["valid"]:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ إلغاء", callback_data="factory:back_dashboard")]
            ])
            await status_msg.edit_text(
                f"❌ **فشل التحقق من التوكن:**\n{validation['error']}\n\nيرجى إرسال توكن صالح من @BotFather أو الضغط على إلغاء.",
                reply_markup=kb,
                parse_mode=ParseMode.MARKDOWN
            )
            return

        bot_id = validation["bot_id"]
        bot_name = validation["first_name"]
        username = validation["username"]

        master_token = os.environ.get("BOT_TOKEN", "").strip()
        if token_candidate == master_token or (master_token and str(master_token.split(":")[0]) == str(bot_id)):
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ إلغاء", callback_data="factory:back_dashboard")]
            ])
            await status_msg.edit_text(
                "⚠️ **هذا هو توكن البوت الأساسي الحالي!**\nلا يمكن تشغيل البوت الأساسي كنسخة فرعية من نفسه.\nيرجى إرسال توكن مستقل لإنشاء نسخة جديدة من @BotFather.",
                reply_markup=kb,
                parse_mode=ParseMode.MARKDOWN
            )
            return

        await status_msg.edit_text("⚙️ **التوكن صالح! جارِ تشفير البيانات وعزل قاعدة البيانات وإنشاء النسخة...**", parse_mode=ParseMode.MARKDOWN)

        # 2. Encrypt token and register bot
        enc_token = encrypt_token(token_candidate)
        masked = mask_token(token_candidate)
        db_name = f"tokspy_bot_{bot_id}"

        await async_register_bot(
            bot_id=bot_id,
            name=bot_name,
            username=username,
            encrypted_token=enc_token,
            masked_token=masked,
            db_name=db_name,
            auto_restart=True
        )

        # 3. Clear webhook
        await clear_bot_webhook(token_candidate)

        # 4. Spawn instance
        success, start_msg = start_instance(bot_id)

        USER_STATES.pop(user.id, None)

        if success:
            congrats_text = (
                "🎉 **تم إنشاء وتشغيل نسخة بوت تيك توك بنجاح!**\n"
                "──────────────────────\n"
                f"🤖 **اسم البوت:** `{bot_name}`\n"
                f"👤 **المعرف:** @{username}\n"
                f"🆔 **معرف البوت (ID):** `{bot_id}`\n"
                f"🔑 **التوكن (مشفر ومحمي):** `{masked}`\n"
                f"🗄️ **قاعدة البيانات المعزولة:** `{db_name}`\n"
                f"🟢 **الحالة:** نشط ويعمل كعملية مستقلة في الخلفية\n"
                "──────────────────────\n"
                "جميع الوظائف، الأوامر، مراقبة الحسابات، التحميل، ونظام الإدارة تعمل الآن بشكل مستقل تماماً."
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"🚀 فتح البوت @{username}", url=f"https://t.me/{username}")],
                [InlineKeyboardButton("⚙️ إدارة هذا البوت", callback_data=f"factory:bot_detail:{bot_id}")],
                [InlineKeyboardButton("🔙 العودة للوحة التحكم", callback_data="factory:back_dashboard")]
            ])
            await status_msg.edit_text(congrats_text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
        else:
            await status_msg.edit_text(
                f"⚠️ تم تسجيل البوت ولكن تعذر تشغيله تلقائياً:\n{start_msg}\nيمكنك مراجعة السجل من لوحة التحكم.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⚙️ إدارة البوت", callback_data=f"factory:bot_detail:{bot_id}")],
                    [InlineKeyboardButton("🔙 العودة للوحة التحكم", callback_data="factory:back_dashboard")]
                ]),
                parse_mode=ParseMode.MARKDOWN
            )


# ------------------------- Callback Query Router ------------------------- #

async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_admin(user.id):
        if query:
            await query.answer("⛔ ليس لديك صلاحية الوصول.", show_alert=True)
        return

    data = query.data or ""
    await query.answer()

    # Dashboard & Navigation
    if data in ("factory:dashboard", "factory:refresh_dashboard", "factory:back_dashboard"):
        USER_STATES.pop(user.id, None)
        stats = await async_get_factory_stats()
        server_info = get_server_metrics()
        text = build_dashboard_text(stats, server_info)
        keyboard = build_dashboard_keyboard()
        try:
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

    # New Bot Flow
    elif data == "factory:new_bot":
        stats = await async_get_factory_stats()
        if stats.get("total", 0) >= MAX_INSTANCES:
            await query.answer(f"⚠️ تم الوصول للحد الأقصى للنسخ ({MAX_INSTANCES}).", show_alert=True)
            return

        USER_STATES[user.id] = "AWAITING_TOKEN"
        text = (
            "➕ **إنشاء نسخة جديدة من بوت تيك توك**\n"
            "──────────────────────\n"
            "أرسل الآن **توكن البوت (Telegram Bot Token)** الخاص بالنسخة الجديدة المستخرج من @BotFather:\n\n"
            "📌 *مثال التوكن:*\n"
            "`123456789:ABCdefGhIjkLmNoPqRsTuvWxYz`\n\n"
            "المصنع سيقوم تلقائياً بـ:\n"
            "1. التحقق من التوكن مع تيليجرام واستخراج الاسم واليوزر.\n"
            "2. عزل قاعدة بيانات جديدة ومستقلة تماماً.\n"
            "3. تشفير التوكن وتشغيل البوت على السيرفر فوراً.\n\n"
            "للإلغاء، اضغط على الزر أدناه:"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء العملية", callback_data="factory:back_dashboard")]
        ])
        await query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)

    # Bot List (Paginated)
    elif data.startswith("factory:list_bots:"):
        page = int(data.split(":")[2])
        bots = await async_get_all_bots()
        total_bots = len(bots)

        if total_bots == 0:
            text = (
                "📋 **قائمة البوتات المنشأة:**\n"
                "──────────────────────\n"
                "لا توجد أي بوتات منشأة حتى الآن في المصنع.\n"
                "اضغط على زر (➕ إنشاء بوت جديد) للبدء."
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ إنشاء بوت جديد", callback_data="factory:new_bot")],
                [InlineKeyboardButton("🔙 العودة للوحة التحكم", callback_data="factory:back_dashboard")]
            ])
            await query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
            return

        total_pages = math.ceil(total_bots / PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        start_idx = page * PAGE_SIZE
        page_bots = bots[start_idx : start_idx + PAGE_SIZE]

        text = (
            f"📋 **قائمة البوتات المنشأة** (صفحة {page + 1}/{total_pages}):\n"
            "──────────────────────\n"
            "اضغط على أي بوت لعرض تفاصيله والتحكم به:\n"
        )

        buttons = []
        for b in page_bots:
            b_id = b.get("bot_id")
            b_name = b.get("name", "Unknown")
            b_user = b.get("username", "")
            badge = "🟢" if is_instance_running(b_id) else ("🔴" if b.get("status") == "stopped" else "⚠️")
            btn_title = f"{badge} {b_name} (@{b_user})"
            buttons.append([InlineKeyboardButton(btn_title, callback_data=f"factory:bot_detail:{b_id}")])

        # Pagination controls
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("◀️ السابق", callback_data=f"factory:list_bots:{page - 1}"))
        nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("التالي ▶️", callback_data=f"factory:list_bots:{page + 1}"))

        buttons.append(nav_row)
        buttons.append([
            InlineKeyboardButton("➕ إنشاء بوت جديد", callback_data="factory:new_bot"),
            InlineKeyboardButton("🔙 لوحة التحكم", callback_data="factory:back_dashboard")
        ])

        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.MARKDOWN)

    # Bot Detail View
    elif data.startswith("factory:bot_detail:"):
        bot_id = int(data.split(":")[2])
        bot = await async_get_bot(bot_id)
        if not bot:
            await query.answer("لم يتم العثور على هذا البوت.", show_alert=True)
            return

        is_running = is_instance_running(bot_id)
        status_label = "🟢 نشط (يعمل الآن)" if is_running else ("🔴 متوقف" if bot.get("status") == "stopped" else "⚠️ خطأ")

        # Process metrics
        proc_info = get_process_metrics(bot.get("pid"))
        mem_str = f"{proc_info.get('memory_mb', 0.0)} MB" if is_running else "0 MB"

        # Child DB stats
        db_stats = await async_get_bot_db_stats(bot_id)
        users_count = db_stats.get("users_count", 0)
        monitors_count = db_stats.get("monitors_count", 0)

        created_str = bot.get("created_at", "N/A")[:19].replace("T", " ")
        started_str = (bot.get("last_started_at") or "لم يبدأ بعد")[:19].replace("T", " ")

        err_section = f"\n⚠️ **آخر خطأ:** `{bot.get('error_message')}`\n" if bot.get("error_message") else ""

        text = (
            f"🤖 **إدارة البوت: {bot.get('name')}**\n"
            "──────────────────────\n"
            f"• **المعرف:** @{bot.get('username')}\n"
            f"• **الآيدي:** `{bot.get('bot_id')}`\n"
            f"• **الحالة:** {status_label}\n"
            f"• **معرف العملية (PID):** `{bot.get('pid') or 'غير نشط'}`\n"
            f"• **استهلاك الذاكرة:** `{mem_str}`\n"
            f"• **التوكن (محمي ومقنع):** `{bot.get('masked_token')}`\n"
            f"• **قاعدة البيانات:** `{bot.get('db_name')}`\n"
            f"• **المستخدمين المسجلين:** `{users_count}` مستخدم\n"
            f"• **الحسابات المراقبة:** `{monitors_count}` حساب\n"
            f"• **تاريخ الإنشاء:** `{created_str}`\n"
            f"• **آخر تشغيل:** `{started_str}`\n"
            f"{err_section}"
            "──────────────────────\n"
            "اختر الإجراء المطلوب لهذا البوت:"
        )

        buttons = []
        if is_running:
            buttons.append([
                InlineKeyboardButton("⏹️ إيقاف البوت", callback_data=f"factory:action_stop:{bot_id}"),
                InlineKeyboardButton("🔄 إعادة التشغيل", callback_data=f"factory:action_restart:{bot_id}")
            ])
        else:
            buttons.append([
                InlineKeyboardButton("▶️ تشغيل البوت", callback_data=f"factory:action_start:{bot_id}"),
                InlineKeyboardButton("🔄 إعادة التشغيل", callback_data=f"factory:action_restart:{bot_id}")
            ])

        buttons.append([
            InlineKeyboardButton("📜 سجل التشغيل (Logs)", callback_data=f"factory:logs:{bot_id}"),
            InlineKeyboardButton("📊 فحص قاعدة البيانات", callback_data=f"factory:db_inspect:{bot_id}")
        ])
        buttons.append([
            InlineKeyboardButton(f"🚀 فتح البوت @{bot.get('username')}", url=f"https://t.me/{bot.get('username')}")
        ])
        buttons.append([
            InlineKeyboardButton("🗑️ حذف البوت", callback_data=f"factory:confirm_delete:{bot_id}")
        ])
        buttons.append([
            InlineKeyboardButton("🔙 قائمة البوتات", callback_data="factory:list_bots:0"),
            InlineKeyboardButton("🏠 الرئيسية", callback_data="factory:back_dashboard")
        ])

        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.MARKDOWN)

    # Actions: Start, Stop, Restart
    elif data.startswith("factory:action_start:"):
        bot_id = int(data.split(":")[2])
        ok, msg = start_instance(bot_id)
        await query.answer(msg, show_alert=not ok)
        # Refresh detail view
        update.callback_query.data = f"factory:bot_detail:{bot_id}"
        await callback_router(update, context)

    elif data.startswith("factory:action_stop:"):
        bot_id = int(data.split(":")[2])
        ok, msg = stop_instance(bot_id)
        await query.answer(msg, show_alert=not ok)
        update.callback_query.data = f"factory:bot_detail:{bot_id}"
        await callback_router(update, context)

    elif data.startswith("factory:action_restart:"):
        bot_id = int(data.split(":")[2])
        ok, msg = restart_instance(bot_id)
        await query.answer(f"إعادة التشغيل: {msg}", show_alert=not ok)
        update.callback_query.data = f"factory:bot_detail:{bot_id}"
        await callback_router(update, context)

    # Actions: Logs
    elif data.startswith("factory:logs:"):
        bot_id = int(data.split(":")[2])
        logs_text = read_instance_logs(bot_id, max_lines=25)
        if len(logs_text) > 3500:
            logs_text = logs_text[-3500:]

        text = (
            f"📜 **سجل تشغيل البوت ID: `{bot_id}`**\n"
            "──────────────────────\n"
            f"```text\n{logs_text}\n```"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 تحديث السجل", callback_data=f"factory:logs:{bot_id}")],
            [InlineKeyboardButton("🔙 رجوع للبوت", callback_data=f"factory:bot_detail:{bot_id}")]
        ])
        await query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)

    # Actions: DB Inspect
    elif data.startswith("factory:db_inspect:"):
        bot_id = int(data.split(":")[2])
        db_stats = await async_get_bot_db_stats(bot_id)
        text = (
            f"📊 **تقرير قاعدة بيانات البوت ID: `{bot_id}`**\n"
            "──────────────────────\n"
            f"🗄️ **اسم قاعدة البيانات:** `{db_stats.get('db_name')}`\n"
            f"👥 **إجمالي المستخدمين:** `{db_stats.get('users_count')}`\n"
            f"👁️ **الحسابات المراقبة النشطة:** `{db_stats.get('monitors_count')}`\n"
            f"📸 **لقطات التتبع المخزنة:** `{db_stats.get('snapshots_count', 0)}`\n"
            "──────────────────────\n"
            "قاعدة البيانات معزولة 100% ولا تتداخل مع أي نسخة أخرى."
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔙 رجوع للبوت", callback_data=f"factory:bot_detail:{bot_id}")]
        ])
        await query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)

    # Actions: Delete Bot
    elif data.startswith("factory:confirm_delete:"):
        bot_id = int(data.split(":")[2])
        bot = await async_get_bot(bot_id)
        if not bot:
            await query.answer("لم يتم العثور على هذا البوت.", show_alert=True)
            return

        text = (
            f"⚠️ **تأكيد حذف البوت: {bot.get('name')} (@{bot.get('username')})**\n"
            "──────────────────────\n"
            "هل أنت متأكد من رغبتك في حذف هذا البوت من المصنع؟\n"
            "اختر إذا كنت ترغب في حذف البوت فقط أو حذف قاعدة بياناته أيضاً بشكل نهائي:"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🗑️ حذف البوت مع مسح البيانات", callback_data=f"factory:do_delete:{bot_id}:with_db")
            ],
            [
                InlineKeyboardButton("🗑️ حذف البوت مع إبقاء البيانات", callback_data=f"factory:do_delete:{bot_id}:keep_db")
            ],
            [
                InlineKeyboardButton("❌ إلغاء والتراجع", callback_data=f"factory:bot_detail:{bot_id}")
            ]
        ])
        await query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)

    elif data.startswith("factory:do_delete:"):
        parts = data.split(":")
        bot_id = int(parts[2])
        drop_db = (parts[3] == "with_db")

        # Stop process first
        stop_instance(bot_id)
        # Delete from DB
        await async_delete_bot(bot_id, drop_database=drop_db)

        db_note = "وتم مسح قاعدة بياناته المستقلة." if drop_db else "مع الاحتفاظ بقاعدة بياناته."
        await query.answer(f"تم حذف البوت {db_note}", show_alert=True)

        update.callback_query.data = "factory:list_bots:0"
        await callback_router(update, context)

    # Server Metrics View
    elif data == "factory:server_metrics":
        server_info = get_server_metrics()
        uptime_str = format_uptime(server_info.get("uptime_seconds", 0))

        text = (
            "💻 **لوحة مراقبة موارد السيرفر**\n"
            "──────────────────────\n"
            f"• **المعالج (CPU):** `{server_info.get('cpu_percent')}%`\n"
            f"• **الذاكرة العشوائية (RAM):**\n"
            f"  - المستخدم: `{server_info.get('ram_used_mb'):.0f} MB`\n"
            f"  - الإجمالي: `{server_info.get('ram_total_mb'):.0f} MB`\n"
            f"  - نسبة الاستهلاك: `{server_info.get('ram_percent')}%`\n"
            f"• **القرص الصلب (Disk):**\n"
            f"  - المساحة الحرة: `{server_info.get('disk_free_gb'):.1f} GB`\n"
            f"  - إجمالي المساحة: `{server_info.get('disk_total_gb'):.1f} GB`\n"
            f"  - نسبة الاستهلاك: `{server_info.get('disk_percent')}%`\n"
            f"• **مدة تشغيل الخادم:** `{uptime_str}`\n"
            "──────────────────────\n"
            "السيرفر يتمتع بموارد ممتازة لتشغيل عدة نسخ بالتوازي."
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 تحديث المؤشرات", callback_data="factory:server_metrics")],
            [InlineKeyboardButton("🔙 العودة للوحة التحكم", callback_data="factory:back_dashboard")]
        ])
        await query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)

    # Start All / Stop All
    elif data == "factory:start_all":
        succ, fail = start_all_instances()
        await query.answer(f"تم تشغيل {succ} بوت بنجاح! (فشل {fail})", show_alert=True)
        update.callback_query.data = "factory:refresh_dashboard"
        await callback_router(update, context)

    elif data == "factory:stop_all":
        stopped_count = stop_all_instances()
        await query.answer(f"تم إيقاف {stopped_count} بوت نشط.", show_alert=True)
        update.callback_query.data = "factory:refresh_dashboard"
        await callback_router(update, context)

    elif data == "noop":
        await query.answer()


# ------------------------- Factory Bot Builder ------------------------- #

async def _post_init_factory(app: Application):
    install_group_mute_guard(app.bot)
    await _set_factory_commands(app.bot)


from telegram.error import Conflict, NetworkError, TimedOut
import asyncio

async def factory_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, Conflict):
        log.warning("Factory bot polling conflict: %s. Pausing 10s...", err)
        await asyncio.sleep(10)
    elif isinstance(err, (TimedOut, NetworkError)):
        log.warning("Factory bot network glitch: %s", err)
    else:
        log.error("Unhandled exception in factory bot: %s", err, exc_info=err)


async def block_non_private_factory_updates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Stop all non-private updates in factory bot dispatcher before any handler runs."""
    if update is None or not is_private_chat(update):
        raise ApplicationHandlerStop()
    if update.message is None and update.callback_query is None:
        raise ApplicationHandlerStop()


def create_factory_application(token: str) -> Application:
    """Build and configure the Telegram Application for the Factory Bot."""
    app = (
        ApplicationBuilder()
        .token(token)
        .concurrent_updates(32)
        .post_init(_post_init_factory)
        .build()
    )
    install_group_mute_guard(app.bot)

    app.add_error_handler(factory_error_handler)
    app.add_handler(TypeHandler(Update, block_non_private_factory_updates), group=-1)
    app.add_handler(CommandHandler("start", start_handler, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("admin", start_handler, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("panel", start_handler, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("cancel", cancel_handler, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, message_router))

    return app


async def _set_factory_commands(bot):
    commands = [
        BotCommand("start", "لوحة تحكم المصنع"),
        BotCommand("admin", "إدارة البوتات والسيرفر"),
        BotCommand("panel", "لوحة القيادة"),
        BotCommand("cancel", "إلغاء العملية الحالية"),
    ]
    try:
        await bot.delete_my_commands(scope=BotCommandScopeDefault())
        await bot.delete_my_commands(scope=BotCommandScopeAllGroupChats())
        await bot.delete_my_commands(scope=BotCommandScopeAllChatAdministrators())
        await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
    except Exception as e:
        log.warning("Could not register factory bot commands: %s", e)
